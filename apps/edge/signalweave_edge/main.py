"""Edge node process: python -m signalweave_edge.main [config.toml]"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import load
from .instance import load_instance
from .node import EdgeNode
from .options import sensors_and_options
from .privacy import PrivacyFilter, PrivacyPolicy
from .remote import RemoteControl, RemoteState, load_key
from .restart_guard import RestartGuard
from .software import Software
from .spool import Spool
from .transport import MqttTransport

FLUSH_EVERY_S = 0.1
LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"  # scripts/pi_install.py reads such lines


def wait_and_flush(node: EdgeNode, seconds: float, stop: list[int]) -> None:
    """Wait until the next tick is due, flushing about every 100 ms: a publish window that PUBACKs have
    freed is filled again without waiting for the tick. Returns within one step of a stop request."""
    due = time.monotonic() + seconds
    while not stop and (left := due - time.monotonic()) > 0:
        time.sleep(min(left, FLUSH_EVERY_S))
        if not stop:
            node.flush()


# systemd: RestartPreventExitStatus=78 (infrastructure/systemd): a bad configuration is not fixed by a restart
EX_CONFIG = 78


def wait_out(seconds: float, stop: list[int]) -> None:
    """Sleep `seconds` (monotonic), returning at once on a stop request."""
    due = time.monotonic() + seconds
    while not stop and (left := due - time.monotonic()) > 0:
        time.sleep(min(left, 0.5))


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format=LOG_FORMAT)
    env = os.environ
    spool_path = env.get("SW_SPOOL_PATH", "/data/spool.db")
    guard = RestartGuard(None if spool_path == ":memory:"
                         else env.get("SW_RESTART_GUARD_FILE") or f"{spool_path}.restarts")
    stop: list[int] = []
    if wait := guard.begin(datetime.now(timezone.utc)):  # a crash loop: wait before using the broker or the devices
        logging.getLogger("signalweave.edge").warning(
            "this node has crashed %d times in the last 30 minutes: waiting %d s before starting", guard.prior, wait)
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        wait_out(wait, stop)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if stop:
            return  # told to stop while waiting: a clean exit, and this start was never recorded
    guard.mark_started(datetime.now(timezone.utc))
    try:
        cfg = load(sys.argv[1] if len(sys.argv) > 1 else env.get("SW_EDGE_CONFIG"), dict(env))
    except OSError as exc:  # a file that is missing or unreadable may be a mount that is not ready yet
        logging.getLogger("signalweave.edge").error("the configuration cannot be read (%s): will retry",
                                                    type(exc).__name__)
        sys.exit(1)  # not EX_CONFIG: systemd must restart this (the restart guard backs it off)
    except ValueError as exc:  # includes a TOML syntax error: the file was read and is wrong
        logging.getLogger("signalweave.edge").error("the configuration cannot be used (%s): a restart will not fix it",
                                                    type(exc).__name__)
        sys.exit(EX_CONFIG)
    password = env.get("SW_MQTT_PASSWORD_FILE")
    key = load_key(env.get("SW_COMMAND_KEY_FILE"))  # without a key this node takes no settings from the server
    key_file = env.get("SW_COMMAND_KEY_FILE")
    if key_file and key is None and os.path.exists(key_file) and os.path.getsize(key_file) > 0:
        logging.getLogger("signalweave.edge").warning("SW_COMMAND_KEY_FILE is unreadable or too short: "
                                                      "remote settings are off")
    remote = RemoteControl(key, RemoteState(env.get("SW_REMOTE_STATE", "/data/remote.json"))) if key else None
    # only a node that was installed with --remote-updates has this directory in its environment (ADR-0037)
    updates = env.get("SW_UPDATES_DIR")
    software = Software(updates, cfg.node_id) if remote and updates else None
    transport = MqttTransport(
        env.get("SW_MQTT_HOST", "mqtt"), int(env.get("SW_MQTT_PORT", "1883")), client_id=cfg.node_id,
        username=env.get("SW_MQTT_USER"), password=Path(password).read_text().strip() if password else None,
        cafile=env.get("SW_MQTT_CAFILE"), ack_topic=f"signalweave/v1/{cfg.node_id}/acks",
        command_topic=f"signalweave/v1/{cfg.node_id}/commands" if remote else None,
        window=int(env.get("SW_PUBLISH_WINDOW") or 16))
    instance, kept = load_instance(env.get("SW_INSTANCE_FILE")
                                   or (None if spool_path == ":memory:" else f"{spool_path}.instance"))
    # a number that will not survive a restart is reported, but kept out of event ids (ADR-0016)
    try:
        # what the dashboard may choose by name (ADR-0031): the node takes it only with a command key.
        # The masks in the options count without a key too.
        options, adapters = sensors_and_options(cfg, instance if kept else 0)
    except ValueError as exc:
        logging.getLogger("signalweave.edge").error("the configuration cannot be used (%s): a restart will not fix it",
                                                    type(exc).__name__)
        # left unclean on purpose: under a compose restart policy (which ignores 78) the loop is still backed off
        sys.exit(EX_CONFIG)
    node = EdgeNode(cfg.node_id, adapters,
                    PrivacyFilter(PrivacyPolicy(cfg.profile, frozenset(cfg.masked_zones)), cfg.node_id),
                    Spool(spool_path), transport, require_ack=True,
                    remote=remote,  # command expiry uses the wall clock
                    status_s=300,  # the server learns whether pushes are on, refusals and backlog
                    instance=instance, salt_ids=kept, guard=guard, options=options,
                    software=software)
    node.start()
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
    guard.clean_stop()  # left on SIGTERM: a deliberate restart is not a crash


if __name__ == "__main__":
    main()
