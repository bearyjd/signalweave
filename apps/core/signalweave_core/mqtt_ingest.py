"""Core MQTT subscriber.

For every event it has dealt with, core publishes `signalweave/v1/<node>/acks`. The edge keeps an
event until it sees that acknowledgement, so delivery does not depend on broker queueing. The
node identity comes from the topic (enforced by broker ACLs), not from the payload.
"""
from __future__ import annotations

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
from typing import Any, Callable
from zoneinfo import ZoneInfo

from signalweave_events import parse_ts
from signalweave_events.commands import MIN_KEY_LENGTH, command, sign, too_large, validate_settings

from . import cameras, delivery, homeassistant, maildelivery, privacy_surface
from .advisories import disk_warn_bytes
from .attention import Attention
from .attention import reference as attention_reference
from .countcheck import CountChecks
from .service import MAX_PAYLOAD, CoreService
from .storage import SchemaTooNew
from .storagewatch import LossClock, StorageWatch

SESSION_EXPIRY_S = 7 * 24 * 3600
SWEEP_EVERY_S = 3600
SWEEP_RETRY_S = 60
SWEEP_MAX_FAILURES = 5  # in a row: then core exits, so that deletion cannot stop unnoticed
READY_FILE = Path("/tmp/sw-core-ready")
COMMAND_EVERY_S = 10
ATTENTION_EVERY_S = 30
CAMERAS_EVERY_S = 300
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
        # core signs nothing on the word of whoever wrote the row
        if validate_settings(cmd["settings"]) or not cmd["sent"] and core.became_real(node, cmd["settings"]):
            core.fail_command(node, seq, "invalid_setting", now)
            continue
        doc = command(node, seq, parse_ts(cmd["expires"]), cmd["settings"])
        if too_large(doc):  # the node would not answer, and what waits behind it would wait for nothing
            core.fail_command(node, seq, "too_large", now)
            continue
        try:
            publish(f"signalweave/v1/{node}/commands", sign(key, doc))
        except Exception:  # noqa: BLE001 - published again in 30 s
            log.warning("could not publish a command to %s", node)
            continue
        core.mark_published(node, seq, now)
        sent += 1
    return sent


def publish_states(client, messages: list[tuple[str, str]]) -> dict[str, Any]:
    """The states for Home Assistant, retained; the broker drops those that `kept_s` limits when core stops. Returns
    what paho says of each removal (an empty message), by topic: see `acknowledged`."""
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties

    removals = {}
    for topic, body in messages:
        props = None
        if kept := homeassistant.kept_s(topic):
            props = Properties(PacketTypes.PUBLISH)
            props.MessageExpiryInterval = kept
        info = client.publish(topic, body, qos=1, retain=True, properties=props)
        if not body:
            removals[topic] = info
    return removals


def acknowledged(sent: dict[str, Any]) -> set[str]:
    """The topics whose message the broker has confirmed."""
    return {topic for topic, info in sent.items() if info.rc == 0 and info.is_published()}


def sweep(core: CoreService, now: datetime, warn_bytes: int, failures: int, free_warn: int) -> int:
    """Automatic deletion; returns how many sweeps in a row have now failed. A passing fault (say, the
    database stayed locked) is logged and must not stop ingest. A lasting one is raised."""
    try:
        core.apply_retention(now)
        stats = core.storage_stats()
        if (size := stats["used_bytes"]) > warn_bytes:  # not the size of the file, which never shrinks
            log.warning("database is %d MB, over SW_DB_WARN_MB", size // 1_000_000)
        free = stats["free_disk_bytes"]
        if free is not None and free < free_warn:
            log.warning("the disk of the database has %d MB left, under SW_DISK_WARN_MB", free // 1_000_000)
    except Exception:  # noqa: BLE001 - tried again soon
        log.exception("retention sweep failed")
        core.db.rollback()  # a half-done delete must not stay open, holding the write lock
        if failures + 1 >= SWEEP_MAX_FAILURES:
            raise
        return failures + 1
    return 0


def main() -> None:
    try:
        run()
    finally:
        READY_FILE.unlink(missing_ok=True)  # also when a lasting fault ends core


def run() -> None:
    import paho.mqtt.client as mqtt
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.properties import Properties

    env = os.environ
    READY_FILE.unlink(missing_ok=True)  # before the database, which may be what fails
    warn_bytes, free_warn = int(env.get("SW_DB_WARN_MB", "2048")) * 1_000_000, disk_warn_bytes(env)
    try:
        core = CoreService(env.get("SW_DB_PATH", "/data/core.db"), profile=env.get("SW_PROFILE", "production"),
                           max_future_s=float(env.get("SW_MAX_FUTURE_S", "3600")),
                           node_rate=float(env.get("SW_NODE_RATE", "50")))
    except SchemaTooNew as exc:
        sys.exit(f"core did not start: {exc}")
    watch, loss_clock, subscribed = StorageWatch(core), LossClock(core), []
    keys_dir = Path(env["SW_COMMAND_KEYS_DIR"]) if env.get("SW_COMMAND_KEYS_DIR") else None
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sw-core", protocol=mqtt.MQTTv5)
    if env.get("SW_MQTT_USER"):
        c.username_pw_set(env["SW_MQTT_USER"], Path(env["SW_MQTT_PASSWORD_FILE"]).read_text().strip())
    if env.get("SW_MQTT_CAFILE"):
        c.tls_set(ca_certs=env["SW_MQTT_CAFILE"], tls_version=ssl.PROTOCOL_TLS_CLIENT)

    def show_ready() -> None:
        """Ready: subscribed, and what arrives can be stored."""
        try:
            if subscribed and not watch.fault:
                READY_FILE.touch()
            else:
                READY_FILE.unlink(missing_ok=True)
        except OSError:  # a full /tmp must not end core; without the file it is not ready
            pass

    def failed(what: str) -> bool:
        """In an `except`: was it the store's fault? Logged unless the store was known to be failing already: the log
        may be on the same full disk."""
        known = watch.fault
        exc = sys.exc_info()[1]
        mine = watch.failed(exc)
        if not (mine and known):
            log.exception(what)
        if not mine:
            core.db.rollback()
        show_ready()
        return mine

    def check_clock() -> None:
        if watch.fault:
            return
        try:
            loss_clock.check(datetime.now(timezone.utc))
        except Exception:  # noqa: BLE001 - tried again at the next call
            failed("could not correct the times of the losses")

    def on_connect(client, *_a):
        client.subscribe("signalweave/v1/+/events", qos=1)

    def on_subscribe(*_a):
        subscribed[:] = [True]
        show_ready()

    def on_disconnect(*_a):
        subscribed.clear()
        show_ready()

    def on_message(client, _u, msg):
        # Runs on the loop thread, as does the sweep below, so the SQLite connection stays on one thread.
        check_clock()
        before = core.counters["accepted"]
        try:
            ack = handle(core, msg.topic, msg.payload, datetime.now(timezone.utc))
        except Exception:  # noqa: BLE001 - stay up; unacknowledged events are published again
            failed("could not store an event")
            return
        if core.counters["accepted"] > before:
            watch.stored()
            show_ready()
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
    db_path, profile = env.get("SW_DB_PATH", "/data/core.db"), env.get("SW_PROFILE", "production")
    sending = {"fault": lambda: watch.fault, "cafile": env.get("SW_MQTT_CAFILE"), "ports": env.get("SW_OWN_PORTS", ""),
               "names": ("mqtt", "core", "api", "edge", "prometheus", env.get("SW_MQTT_HOST", "mqtt"))}
    site_tz = ZoneInfo(env.get("SW_TIMEZONE") or "UTC")

    def connect() -> CoreService:  # a connection of its own for each thread that sends
        return CoreService(db_path, profile=profile, backfill=False)

    alerts = delivery.start(connect, site_tz, **sending)
    maildelivery.start(connect, site_tz, alerts, **sending)  # the same event ends both
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    next_sweep = next_publish = next_commands = next_attention = next_cameras = 0.0
    home_assistant = env.get("SW_HOMEASSISTANT") == "1"
    sweep_failures = 0
    removals: dict[str, Any] = {}  # of Home Assistant entities, sent last round
    while not stop:
        if time.monotonic() >= next_sweep:
            sweep_failures = sweep(core, datetime.now(timezone.utc), warn_bytes, sweep_failures, free_warn)
            next_sweep = time.monotonic() + (SWEEP_RETRY_S if sweep_failures else SWEEP_EVERY_S)
        watch.check()
        check_clock()
        show_ready()
        # so that debounce runs whether or not anyone has the dashboard open; not while nothing can be stored, when
        # the silence of the nodes is core's own doing (storagewatch.py)
        if time.monotonic() >= next_attention and not watch.fault:
            try:
                Attention(core).evaluate(attention_reference(core, datetime.now(timezone.utc)))
            except Exception:  # noqa: BLE001 - a side list must not stop ingest
                failed("could not update the needs-attention list")
            try:  # the results of the count checks; it also deletes the single taps in time
                CountChecks(core).tidy(datetime.now(timezone.utc))
            except Exception:  # noqa: BLE001 - as above
                failed("could not work out the count checks")
            next_attention = time.monotonic() + ATTENTION_EVERY_S
        if time.monotonic() >= next_cameras and not watch.fault:
            try:
                cameras.update(core, attention_reference(core, datetime.now(timezone.utc)))
            except Exception:  # noqa: BLE001 - as above
                failed("could not update the list of cameras")
            next_cameras = time.monotonic() + CAMERAS_EVERY_S
        if c.is_connected() and time.monotonic() >= next_commands:
            try:
                publish_commands(core, keys_dir, lambda t, p: c.publish(t, p, qos=1), datetime.now(timezone.utc))
            except Exception:  # noqa: BLE001 - a settings problem must not stop ingest
                failed("could not publish commands")
            try:  # ends the consent that has run out, and queues the command that stops the collection
                privacy_surface.consent_sweep(core, datetime.now(timezone.utc))
            except Exception:  # noqa: BLE001 - tried again at the next tick
                failed("consent sweep failed")
            next_commands = time.monotonic() + COMMAND_EVERY_S
        if home_assistant and c.is_connected() and time.monotonic() >= next_publish:
            try:
                homeassistant.removed(core, acknowledged(removals))
                removals = publish_states(c, homeassistant.messages(core, datetime.now(timezone.utc),
                                                                    ZoneInfo(env.get("SW_TIMEZONE", "UTC"))))
            except Exception:  # noqa: BLE001 - an optional integration must not stop ingest
                log.exception("Home Assistant publish failed")
            next_publish = time.monotonic() + 60
        if c.loop(timeout=1.0) != mqtt.MQTT_ERR_SUCCESS and not stop:
            subscribed.clear()
            show_ready()
            time.sleep(1)
            try:
                c.reconnect()
            except OSError:
                pass
    alerts.set()
    c.disconnect()
    sys.exit(0)


if __name__ == "__main__":
    main()
