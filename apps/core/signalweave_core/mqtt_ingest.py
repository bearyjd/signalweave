"""Core MQTT subscriber.

For every event it has dealt with, core publishes `signalweave/v1/<node>/acks`. The edge keeps an
event until it sees that acknowledgement, so delivery does not depend on broker queueing. The
node identity comes from the topic (enforced by broker ACLs), not from the payload.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import ssl
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from signalweave_events import parse_ts
from signalweave_events.commands import COMMAND_VERSION, MIN_KEY_LENGTH, sign

from . import homeassistant, privacy_surface
from .attention import Attention
from .attention import reference as attention_reference
from .service import MAX_PAYLOAD, CoreService
from .storage import SchemaTooNew

SESSION_EXPIRY_S = 7 * 24 * 3600
SWEEP_EVERY_S = 3600
SWEEP_RETRY_S = 60
SWEEP_MAX_FAILURES = 5  # in a row: then core exits, so that deletion cannot stop unnoticed
READY_FILE = Path("/tmp/sw-core-ready")
COMMAND_EVERY_S = 10
ATTENTION_EVERY_S = 30
NODE_NAME = re.compile(r"[a-z][a-z0-9-]{0,40}")
log = logging.getLogger("signalweave.core")


def handle(core: CoreService, topic: str, payload: bytes, now: datetime) -> tuple[str, bytes] | None:
    """Ingest one message; return the (topic, payload) acknowledgement to publish, if possible."""
    parts = topic.split("/")
    if len(parts) != 4 or parts[0] != "signalweave" or parts[3] != "events":
        return None
    node = parts[2]
    outcome = core.ingest(payload, now, source_node=node)
    if outcome == "deferred" or len(payload) > MAX_PAYLOAD:  # no ack: the edge keeps and retries
        return None
    try:
        event_id = json.loads(payload)["event_id"]
        event_id.encode()
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
        return None
    if not isinstance(event_id, str):
        return None
    return f"signalweave/v1/{node}/acks", json.dumps({"event_id": event_id, "outcome": outcome}).encode()


def publish_commands(core: CoreService, keys_dir: Path | None, publish: Callable[[str, bytes], None],
                     now: datetime) -> int:
    """Sign and publish the commands that are due (new, or not yet answered after 30 s). A node without a
    key file cannot be commanded: that command is closed as rejected, so nothing waits for nothing."""
    sent = 0
    for cmd in core.due_commands(now):
        node, seq = cmd["node_id"], cmd["seq"]
        key = None
        if keys_dir and NODE_NAME.fullmatch(node):
            try:
                key = (keys_dir / f"{node}.key").read_text().strip().encode()
            except OSError:
                key = None
        if key is None or len(key) < MIN_KEY_LENGTH:
            core.fail_command(node, seq, "no_key", now)
            continue
        doc = {"v": COMMAND_VERSION, "id": hashlib.sha1(f"{node}:{seq}".encode()).hexdigest()[:32], "node": node,
               "seq": seq, "expires": parse_ts(cmd["expires"]).strftime("%Y-%m-%dT%H:%M:%SZ"), "set": cmd["settings"]}
        try:
            publish(f"signalweave/v1/{node}/commands", sign(key, doc))
        except Exception:  # noqa: BLE001 - published again in 30 s
            log.warning("could not publish a command to %s", node)
            continue
        core.mark_published(node, seq, now)
        sent += 1
    return sent


def sweep(core: CoreService, now: datetime, warn_bytes: int, failures: int) -> int:
    """Automatic deletion; returns how many sweeps in a row have now failed. A passing fault (say, the
    database stayed locked) is logged and must not stop ingest. A lasting one is raised."""
    try:
        core.apply_retention(now)
        if (size := core.storage_stats()["database_bytes"]) > warn_bytes:
            log.warning("database is %d MB, over SW_DB_WARN_MB", size // 1_000_000)
    except Exception:  # noqa: BLE001 - tried again soon
        log.exception("retention sweep failed")
        core.db.rollback()  # a half-done delete must not stay open, holding the write lock
        if failures + 1 >= SWEEP_MAX_FAILURES:
            raise
        return failures + 1
    return 0


def main() -> None:
    import paho.mqtt.client as mqtt
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties

    env = os.environ
    try:
        core = CoreService(env.get("SW_DB_PATH", "/data/core.db"), profile=env.get("SW_PROFILE", "production"),
                           max_future_s=float(env.get("SW_MAX_FUTURE_S", "3600")),
                           node_rate=float(env.get("SW_NODE_RATE", "50")))
    except SchemaTooNew as exc:
        sys.exit(f"core did not start: {exc}")
    warn_bytes = int(env.get("SW_DB_WARN_MB", "2048")) * 1_000_000
    READY_FILE.unlink(missing_ok=True)
    keys_dir = Path(env["SW_COMMAND_KEYS_DIR"]) if env.get("SW_COMMAND_KEYS_DIR") else None
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sw-core", protocol=mqtt.MQTTv5)
    if env.get("SW_MQTT_USER"):
        c.username_pw_set(env["SW_MQTT_USER"], Path(env["SW_MQTT_PASSWORD_FILE"]).read_text().strip())
    if env.get("SW_MQTT_CAFILE"):
        c.tls_set(ca_certs=env["SW_MQTT_CAFILE"], tls_version=ssl.PROTOCOL_TLS_CLIENT)

    def on_connect(client, *_a):
        client.subscribe("signalweave/v1/+/events", qos=1)

    def on_subscribe(*_a):
        READY_FILE.touch()

    def on_disconnect(*_a):
        READY_FILE.unlink(missing_ok=True)

    def on_message(client, _u, msg):
        # Runs on the loop thread, as does the sweep below, so the SQLite connection stays on one thread.
        try:
            ack = handle(core, msg.topic, msg.payload, datetime.now(timezone.utc))
        except Exception:  # noqa: BLE001 - stay up; unacknowledged events are published again
            log.exception("could not store an event")
            return
        if ack:
            client.publish(ack[0], ack[1], qos=1)

    c.on_connect, c.on_subscribe = on_connect, on_subscribe
    c.on_disconnect, c.on_message = on_disconnect, on_message
    c.reconnect_delay_set(min_delay=1, max_delay=5)
    props = Properties(PacketTypes.CONNECT)
    props.SessionExpiryInterval = SESSION_EXPIRY_S
    c.connect(env.get("SW_MQTT_HOST", "mqtt"), int(env.get("SW_MQTT_PORT", "1883")),
              clean_start=False, properties=props)
    stop: list[int] = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    next_sweep = next_publish = next_commands = next_attention = 0.0
    home_assistant = env.get("SW_HOMEASSISTANT") == "1"
    sweep_failures = 0
    while not stop:
        if time.monotonic() >= next_sweep:
            sweep_failures = sweep(core, datetime.now(timezone.utc), warn_bytes, sweep_failures)
            next_sweep = time.monotonic() + (SWEEP_RETRY_S if sweep_failures else SWEEP_EVERY_S)
        if time.monotonic() >= next_attention:  # so that debounce runs whether or not anyone has the dashboard open
            try:
                Attention(core).evaluate(attention_reference(core, datetime.now(timezone.utc)))
            except Exception:  # noqa: BLE001 - a side list must not stop ingest
                log.exception("could not update the needs-attention list")
                core.db.rollback()
            next_attention = time.monotonic() + ATTENTION_EVERY_S
        if c.is_connected() and time.monotonic() >= next_commands:
            try:
                publish_commands(core, keys_dir, lambda t, p: c.publish(t, p, qos=1), datetime.now(timezone.utc))
            except Exception:  # noqa: BLE001 - a settings problem must not stop ingest
                log.exception("could not publish commands")
            try:  # ends the consent that has run out, and queues the command that stops the collection
                privacy_surface.consent_sweep(core, datetime.now(timezone.utc))
            except Exception:  # noqa: BLE001 - tried again at the next tick
                log.exception("consent sweep failed")
                core.db.rollback()
            next_commands = time.monotonic() + COMMAND_EVERY_S
        if home_assistant and c.is_connected() and time.monotonic() >= next_publish:
            try:
                for topic, body in homeassistant.messages(core, datetime.now(timezone.utc),
                                                          ZoneInfo(env.get("SW_TIMEZONE", "UTC"))):
                    c.publish(topic, body, qos=1, retain=True)
            except Exception:  # noqa: BLE001 - an optional integration must not stop ingest
                log.exception("Home Assistant publish failed")
            next_publish = time.monotonic() + 60
        if c.loop(timeout=1.0) != mqtt.MQTT_ERR_SUCCESS and not stop:
            READY_FILE.unlink(missing_ok=True)
            time.sleep(1)
            try:
                c.reconnect()
            except OSError:
                pass
    c.disconnect()
    sys.exit(0)


if __name__ == "__main__":
    main()
