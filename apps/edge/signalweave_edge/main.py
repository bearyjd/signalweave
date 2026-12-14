"""Edge node process: python -m signalweave_edge.main [config.toml]"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import build_adapters, load
from .instance import load_instance
from .node import EdgeNode
from .privacy import PrivacyFilter, PrivacyPolicy
from .remote import RemoteControl, RemoteState, load_key
from .spool import Spool
from .transport import MqttTransport

FLUSH_EVERY_S = 0.1


def wait_and_flush(node: EdgeNode, seconds: float, stop: list[int]) -> None:
    """Wait until the next tick is due, flushing about every 100 ms: a publish window that PUBACKs have
    freed is filled again without waiting for the tick. Returns within one step of a stop request."""
    due = time.monotonic() + seconds
    while not stop and (left := due - time.monotonic()) > 0:
        time.sleep(min(left, FLUSH_EVERY_S))
        if not stop:
            node.flush()


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    env = os.environ
    cfg = load(sys.argv[1] if len(sys.argv) > 1 else env.get("SW_EDGE_CONFIG"), dict(env))
    password = env.get("SW_MQTT_PASSWORD_FILE")
    key = load_key(env.get("SW_COMMAND_KEY_FILE"))  # without a key this node takes no settings from the server
    key_file = env.get("SW_COMMAND_KEY_FILE")
    if key_file and key is None and os.path.exists(key_file) and os.path.getsize(key_file) > 0:
        logging.getLogger("signalweave.edge").warning("SW_COMMAND_KEY_FILE is unreadable or too short: "
                                                      "remote settings are off")
    remote = RemoteControl(key, RemoteState(env.get("SW_REMOTE_STATE", "/data/remote.json"))) if key else None
    transport = MqttTransport(
        env.get("SW_MQTT_HOST", "mqtt"), int(env.get("SW_MQTT_PORT", "1883")), client_id=cfg.node_id,
        username=env.get("SW_MQTT_USER"), password=Path(password).read_text().strip() if password else None,
        cafile=env.get("SW_MQTT_CAFILE"), ack_topic=f"signalweave/v1/{cfg.node_id}/acks",
        command_topic=f"signalweave/v1/{cfg.node_id}/commands" if remote else None,
        window=int(env.get("SW_PUBLISH_WINDOW") or 16))
    spool_path = env.get("SW_SPOOL_PATH", "/data/spool.db")
    instance, kept = load_instance(env.get("SW_INSTANCE_FILE")
                                   or (None if spool_path == ":memory:" else f"{spool_path}.instance"))
    # a number that will not survive a restart is reported, but kept out of event ids (ADR-0016)
    node = EdgeNode(cfg.node_id, build_adapters(cfg, instance if kept else 0),
                    PrivacyFilter(PrivacyPolicy(cfg.profile, frozenset(cfg.masked_zones)), cfg.node_id),
                    Spool(spool_path), transport, require_ack=True,
                    remote=remote,  # command expiry uses the wall clock
                    status_s=300,  # the server learns whether pushes are on, refusals and backlog
                    instance=instance, salt_ids=kept)
    node.start()
    stop: list[int] = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    sim_now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    while not stop:
        if cfg.clock == "real":
            node.tick(datetime.now(timezone.utc))
            wait_and_flush(node, cfg.tick_s, stop)
        else:
            node.tick(sim_now)
            sim_now += timedelta(seconds=60)
            wait_and_flush(node, 60 / cfg.sim_speed, stop)
    node.stop(sim_now if cfg.clock == "sim" else datetime.now(timezone.utc))


if __name__ == "__main__":
    main()
