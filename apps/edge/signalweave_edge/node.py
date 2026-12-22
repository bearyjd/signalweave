from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from signalweave_events import Event, make_event, parse_ts
from signalweave_events.commands import open_command, validate_settings
from signalweave_events.privacy import redact
from signalweave_sdk import SensorAdapter, not_after, seconds_since

from .privacy import PrivacyFilter
from .remote import RemoteControl
from .restart_guard import RestartGuard
from .spool import Spool
from .transport import Backpressure, Transport

log = logging.getLogger("signalweave.edge")
MAX_CONSECUTIVE_FAILURES = 5


class EdgeNode:
    """Supervises adapters, applies privacy filtering, spools, and publishes.

    An adapter that raises is marked degraded (then failed) and reported through a
    `sensor.health` event; other adapters keep running.
    """

    def __init__(self, node_id: str, adapters: list[SensorAdapter], privacy: PrivacyFilter,
                 spool: Spool, transport: Transport, *, require_ack: bool = False,
                 retry_after: float = 30.0, heartbeat_s: float = 300.0, settle_s: float = 120.0,
                 remote: RemoteControl | None = None, command_clock: Callable[[], datetime] | None = None,
                 status_s: float = 0.0, instance: int = 0, salt_ids: bool = True,
                 guard: RestartGuard | None = None):
        if not require_ack and not transport.confirms_delivery:
            raise ValueError("this transport does not confirm delivery: require_ack must be on, "
                             "or events would be delivered at most once")
        self.node_id, self.adapters = node_id, adapters
        self.instance = instance  # this install's number (ADR-0016); 0: none
        spool.losses.bind(instance)
        self._id_instance = instance if salt_ids else 0  # in event ids only if it survives a restart
        # A command's expiry is judged on the wall clock, not on a simulated tick clock.
        self.command_clock = command_clock or (lambda: datetime.now(timezone.utc))
        for a in adapters:
            a.protected_zones = privacy.policy.masked_zones
        self.remote = remote  # None: this node takes no settings from the server
        self.disabled: set[str] = set()
        self.remote_refused: dict[str, int] = {}
        self.privacy, self.spool, self.transport = privacy, spool, transport
        self.require_ack, self.retry_after = require_ack, retry_after
        self.heartbeat_s = heartbeat_s
        self._beats: dict[str, datetime] = {}
        self.guard = guard  # reports earlier unclean starts and the wait this start made (restart_guard.py)
        self.status_s = status_s  # how often to report this node's own state; 0: never
        self._status_at: datetime | None = None
        # which process run, and which report of it: core orders reports by these when they arrive out of order, and
        # they keep event ids apart if the clock repeats a second
        self._boot, self._status_count = 1 + secrets.randbelow(2**31 - 1), 0
        self.settle_s = settle_s
        self._failed_at: dict[str, datetime] = {}
        self._described: dict[str, datetime] = {}
        self._not_ready: set[str] = set()  # logged once
        self.topic = f"signalweave/v1/{node_id}/events"

    def start(self) -> None:
        if self.remote:  # what the server last set, before anything starts
            by_id = {a.sensor_id: a for a in self.adapters}
            for sensor, zones in self.remote.state.zones.items():
                a = by_id.get(sensor)
                if a and "zones" in a.remote_settings and not self._masked_names(zones):
                    try:
                        a.apply_remote("zones", zones)
                    except ValueError:
                        log.warning("saved zones for %s are not valid any more", sensor)
            self.disabled = {s for s, enabled in self.remote.state.adapters.items() if not enabled and s in by_id}
        for a in self.adapters:
            if a.sensor_id not in self.disabled:
                try:
                    a.start()
                except Exception as exc:  # noqa: BLE001 - one adapter must never keep the others from starting
                    log.warning("adapter %s did not start: %s", a.sensor_id, type(exc).__name__)

    def stop(self, now: datetime) -> None:
        for a in self.adapters:
            try:
                a.stop()
            except Exception as exc:  # noqa: BLE001 - the others must still stop, and the acks still be kept
                log.warning("adapter %s did not stop cleanly: %s", a.sensor_id, type(exc).__name__)
        self._settle()  # keep what is already acknowledged; hand nothing more over on the way out
        self.spool.finish()

    def tick(self, now: datetime) -> None:
        collected: list[Event] = []
        for raw in self.transport.drain_commands():
            try:
                collected.extend(self._on_command(raw, now))
            except Exception as exc:  # noqa: BLE001 - a bad command must never stop the node
                log.warning("could not handle a settings command: %s", type(exc).__name__)
        for a in self.adapters:
            collected.extend(self._describe(a, now))
            if a.sensor_id in self.disabled:  # off on purpose: say so, so that silence is not read as a fault
                if self.heartbeat_s and seconds_since(now, self._beats.get(a.sensor_id)) >= self.heartbeat_s:
                    self._beats[a.sensor_id] = now
                    collected.append(self._health_event(a, now, "disabled"))
                continue
            began = time.perf_counter()
            try:
                events = a.poll(now)
                a.health.resource["poll_ms"] = round((time.perf_counter() - began) * 1000, 1)
            except Exception as exc:  # noqa: BLE001 - isolation boundary
                collected.extend(self._on_failure(a, exc, now))
                collected.extend(getattr(exc, "partial_events", ()))  # what was observed before the failure
                continue
            collected.extend(events)
            if not events and not a.ready:
                continue  # nothing observed yet: neither "ok" nor "recovered"
            if a.fault_pending:  # these events came with a fault the next poll raises: not a recovery
                continue
            if a.health.consecutive_failures:
                # A poll that merely did not raise proves nothing (it may not have touched the device).
                # Recovered means it produced data, or has stayed quiet and error-free for a while.
                self._failed_at[a.sensor_id] = not_after(self._failed_at.get(a.sensor_id), now)
                if not events and seconds_since(now, self._failed_at[a.sensor_id]) < self.settle_s:
                    continue
                collected.append(self._health_event(a, now, "recovered"))
            a.health.consecutive_failures = 0
            a.health.state = "running"
            a.health.last_error = None
            # Heartbeat: separates "nothing happened" from "nobody was watching".
            if self.heartbeat_s and seconds_since(now, self._beats.get(a.sensor_id)) >= self.heartbeat_s:
                first = a.sensor_id not in self._beats  # tells core that earlier tracks are gone
                self._beats[a.sensor_id] = now
                collected.append(self._health_event(a, now, "ok", started=first))
        report = self.status_s and seconds_since(now, self._status_at) >= self.status_s
        if report:  # the backlog before this tick's events are added: they have had no chance to leave yet
            self.spool.confirm(self.transport.drain_acks())
            waiting = self.spool.backlog()
        for e in self.privacy.apply(collected, now):
            self.spool.enqueue(e)
        if report:  # built after the filter, so that the counts include this tick
            status = self._status_event(now, started=self._status_at is None, backlog=waiting)
            self._status_at = now
            for e in self.privacy.apply([status], now):
                self.spool.enqueue(e)
        self.flush()

    # -- settings from the server (ADR-0010) ---------------------------------
    def _masked_names(self, zones: list[dict]) -> list[str]:
        masked = self.privacy.policy.masked_zones
        return [z["name"] for z in zones if z["name"] in masked]

    def _refused(self, why: str) -> None:
        """Count a refused command and say so at the first one and at every power of ten after it, so that a
        stale key or a replaying attacker is visible in the log without filling it."""
        n = self.remote_refused[why] = self.remote_refused.get(why, 0) + 1
        if n in (1, 10, 100, 1000, 10_000, 100_000):
            log.warning("refused a settings command: %s (%d so far)", why, n)

    def _on_command(self, raw: bytes, now: datetime) -> list[Event]:
        rc = self.remote
        if rc is None:
            return []
        doc, why = open_command(rc.key, raw, self.node_id)
        if doc is None:  # not from core, or not for us: no answer, only a count
            self._refused(why)
            return []
        state, seq = rc.state, doc["seq"]
        if seq < state.last_seq:
            self._refused("replay")
            return []
        if seq == state.last_seq:  # core is asking again: repeat the answer
            return [self._command_result(now, seq, state.last_result, state.last_reason)]
        events: list[Event] = []
        try:
            wall = self.command_clock()
            expires = parse_ts(doc["expires"])
            expired = wall > expires or expires - wall > timedelta(hours=25)  # core never issues more than 24 h
        except ValueError:
            expired = True
        if expired:
            result, reason = "rejected", "expired"
        else:
            try:
                result, reason = self._apply_settings(doc["set"], now, events)
            except Exception as exc:  # noqa: BLE001 - answer instead of crashing, or core would send it again forever
                log.warning("settings command %d failed: %s", seq, type(exc).__name__)
                result, reason = "rejected", "failed"
        state.last_seq, state.last_result, state.last_reason = seq, result, reason
        try:
            state.save()
        except OSError as exc:  # kept in memory; the node answers either way
            log.warning("could not save remote settings: %s", type(exc).__name__)
        log.warning("settings command %d: %s%s", seq, result, f" ({reason})" if reason else "")
        events.append(self._command_result(now, seq, result, reason))
        return events

    def _apply_settings(self, settings: dict, now: datetime, events: list[Event]) -> tuple[str, str | None]:
        """All or nothing: every change is checked first, so a bad one leaves the node untouched."""
        if validate_settings(settings):
            return "rejected", "invalid_setting"
        by_id = {a.sensor_id: a for a in self.adapters}
        adapters, zones = settings.get("adapters", {}), settings.get("zones", {})
        if any(s not in by_id for s in (*adapters, *zones)):  # only adapters this node already has
            return "rejected", "invalid_setting"
        for sensor, listed in zones.items():
            a = by_id[sensor]
            if "zones" not in a.remote_settings:
                return "rejected", "unsupported"
            if self._masked_names(listed):  # a zone must not reuse the name of a masked one
                return "rejected", "invalid_setting"
            try:
                a.check_remote("zones", listed)
            except ValueError:
                return "rejected", "invalid_setting"
        state = self.remote.state  # type: ignore[union-attr]
        for sensor, change in adapters.items():
            events.extend(self._set_enabled(by_id[sensor], change["enabled"], now))
            state.adapters[sensor] = change["enabled"]
        for sensor, listed in zones.items():
            by_id[sensor].apply_remote("zones", listed)
            state.zones[sensor] = listed
            self._described.pop(sensor, None)  # report the new zones now, not in an hour
        return "applied", None

    def _set_enabled(self, a: SensorAdapter, enabled: bool, now: datetime) -> list[Event]:
        off = a.sensor_id in self.disabled
        if enabled == (not off):
            return []
        self._beats[a.sensor_id] = now
        if enabled:
            self.disabled.discard(a.sensor_id)
            a.health.consecutive_failures, a.health.last_error = 0, None
            try:
                a.start()
            except Exception as exc:  # noqa: BLE001 - polling will report it like any other fault
                log.warning("adapter %s did not start: %s", a.sensor_id, type(exc).__name__)
            if not a.ready and self.heartbeat_s:  # the first heartbeat says "ok", once something was observed
                self._beats.pop(a.sensor_id, None)
                return []
            return [self._health_event(a, now, "ok", started=True)]
        try:
            a.stop()
        except Exception as exc:  # noqa: BLE001 - it is switched off either way
            log.warning("adapter %s did not stop cleanly: %s", a.sensor_id, type(exc).__name__)
        self.disabled.add(a.sensor_id)
        a.health.consecutive_failures, a.health.last_error = 0, None
        return [self._health_event(a, now, "disabled")]

    def _event_id(self, key: str) -> str:
        """An id for the supervisor's own events: the same for the same install and key."""
        if self._id_instance:
            key = f"{key}:{self._id_instance}"
        return hashlib.sha1(key.encode()).hexdigest()[:32]

    def _command_result(self, now: datetime, seq: int, result: str, reason: str | None) -> Event:
        key = f"{self.node_id}:command:{seq}:{result}:{reason}"
        return make_event(
            sensor_id=f"{self.node_id}-supervisor", node_id=self.node_id, event_type="node.command", when=now,
            adapter="edge-supervisor", stage="normalized", retention_category="standard",
            privacy_class="operational", synthetic=all(a.synthetic for a in self.adapters),
            event_id=self._event_id(key),
            metadata={"seq": seq, "result": result, "reason": reason})

    def _status_event(self, now: datetime, *, started: bool, backlog: int) -> Event:
        refused = self.remote_refused
        self._status_count += 1
        key = f"{self.node_id}:status:{self._boot}:{self._status_count}:{int(now.timestamp())}:{started}"
        return make_event(
            sensor_id=f"{self.node_id}-supervisor", node_id=self.node_id, event_type="node.status", when=now,
            adapter="edge-supervisor", stage="aggregate", retention_category="short",
            privacy_class="operational", synthetic=all(a.synthetic for a in self.adapters),
            event_id=self._event_id(key),
            metadata={"remote_settings": self.remote is not None, "commands_refused": sum(refused.values()),
                      **{f"refused_{why}": refused.get(why, 0)
                         for why in ("bad_signature", "bad_format", "wrong_node", "replay")},
                      "spool_backlog": backlog, "spool_evicted": self.spool.evicted,
                      # of events that passed the privacy filter only: a masked zone is not in any of these either
                      "spool_held": self.spool.held, "spool_fault": self.spool.state(),
                      "events_lost": self.spool.losses.lost, "spool_damaged": self.spool.losses.damaged,
                      # never the masked-zone drops: a count over time would say when masked activity happened
                      "privacy_dropped": sum(v for why, v in self.privacy.dropped.items() if why != "masked_zone"),
                      "started": started, "instance": self.instance,
                      "session_takeovers": self.transport.session_takeovers,
                      "boot": self._boot, "seq": self._status_count,
                      **({"restarts_recent": self.guard.recent(now), "restart_backoff_s": self.guard.backoff_s}
                         if self.guard else {})})

    def _describe(self, a: SensorAdapter, now: datetime) -> list[Event]:
        """What this sensor is and which zones it watches, once an hour. Not a sign of life: core
        ignores these when judging whether a sensor is silent."""
        if seconds_since(now, not_after(self._described.get(a.sensor_id), now)) < 3600:
            return []
        try:
            caps = a.capabilities()
        except Exception as exc:  # noqa: BLE001 - not ready (a plugin still starting): ask again next tick
            if a.sensor_id not in self._not_ready:
                self._not_ready.add(a.sensor_id)
                log.debug("sensor %s cannot describe itself yet: %s", a.sensor_id, type(exc).__name__)
            return []
        self._described[a.sensor_id] = now

        def make(event_type, metadata, zone=None):
            # the time and not the hour: after a restart in the same hour, core would drop what it has already and keep
            # the old zones, so that one masked meanwhile went on being reported until the next hour
            key = f"{a.sensor_id}:{event_type}:{zone}:{now.isoformat()}:{json.dumps(metadata, sort_keys=True)}"
            return make_event(
                sensor_id=a.sensor_id, node_id=self.node_id, event_type=event_type, when=now, zone=zone,
                adapter="edge-supervisor", stage="normalized", retention_category="standard",
                privacy_class="operational", synthetic=a.synthetic, metadata=metadata,
                event_id=self._event_id(key))

        try:  # a plugin that cannot describe itself must never disturb polling
            out = [make("sensor.adapter", {
                "adapter": a.adapter_name, "version": a.adapter_version, "synthetic": a.synthetic,
                "requires_hardware": caps.requires_hardware,
                "timestamp_precision_ms": caps.timestamp_precision_ms,
                "vision_events": any(t.startswith("vision.") for t in caps.event_types),
                "vehicle_events": any(t.startswith("vision.vehicle.") for t in caps.event_types)})]
            masked = self.privacy.policy.masked_zones
            out += [make("sensor.zones", {"polygon": polygon}, zone=name)
                    for name, polygon in a.describe_zones() if name not in masked]
            return out
        except Exception as exc:  # noqa: BLE001 - isolation boundary
            log.debug("sensor %s could not describe itself: %s", a.sensor_id, type(exc).__name__)
            return []

    def _on_failure(self, a: SensorAdapter, exc: Exception, now: datetime) -> list[Event]:
        h = a.health
        self._failed_at[a.sensor_id] = now
        h.consecutive_failures += 1
        h.last_error = redact(f"{type(exc).__name__}: {exc}")[:300]
        h.state = "failed" if h.consecutive_failures >= MAX_CONSECUTIVE_FAILURES else "degraded"
        # warn on state changes only: a dead sensor would otherwise fill the journal
        level = logging.WARNING if h.consecutive_failures in (1, MAX_CONSECUTIVE_FAILURES) else logging.DEBUG
        log.log(level, "adapter %s failed: %s", a.sensor_id, h.last_error)
        # Emit a health event only on state transitions to keep outage noise bounded.
        if h.consecutive_failures in (1, MAX_CONSECUTIVE_FAILURES):
            return [self._health_event(a, now, h.state)]
        return []

    def _health_event(self, a: SensorAdapter, now: datetime, state: str, *, started: bool = False) -> Event:
        return make_event(
            sensor_id=a.sensor_id, node_id=self.node_id, event_type="sensor.health", when=now,
            adapter="edge-supervisor", stage="normalized",
            retention_category="standard" if state in ("ok", "disabled") else "long",
            privacy_class="operational", confidence=1.0, synthetic=a.synthetic,
            event_id=self._event_id(f"{a.sensor_id}:{state}:{int(now.timestamp())}"),
            # the class name only: messages can carry addresses, names or credentials. Detail is logged here.
            metadata={"state": state, "error": (a.health.last_error or "").split(":")[0] or None,
                      "consecutive_failures": a.health.consecutive_failures,
                      **({"started": True} if started else {}),
                      **({"poll_ms": a.health.resource["poll_ms"]}
                         if state == "ok" and "poll_ms" in a.health.resource else {})})

    def _settle(self) -> None:
        """Record what core has confirmed and what the broker has acknowledged."""
        self.spool.confirm(self.transport.drain_acks())
        self.spool.mark_published_many(self.transport.drain_published())

    def flush(self) -> int:
        """Hand the transport as many spooled events as it will take now. Returns how many."""
        t = self.transport
        self._settle()
        published = 0
        free = t.window_free()
        if free > 0:
            busy = t.in_flight()
            for seq, payload in self.spool.pending(limit=free + len(busy),
                                                   retry_after=self.retry_after if self.require_ack else 0):
                if published >= free:
                    break
                if seq in busy:
                    continue
                try:
                    t.publish(self.topic, payload.encode(), token=seq)
                except Backpressure:
                    break
                except Exception as exc:  # noqa: BLE001 - keep spooling while offline
                    if log.isEnabledFor(logging.INFO):
                        log.info("publish failed (%s); %d buffered", exc, self.spool.backlog())
                    break
                if not t.pipelined:  # accepted means acknowledged; a pipelined one says so later
                    self.spool.mark_published(seq) if self.require_ack else self.spool.mark_sent(seq)
                published += 1
        self.spool.confirm(t.drain_acks())
        return published

    def status(self) -> dict:
        return {"node_id": self.node_id, "backlog": self.spool.backlog(),
                "commands_refused": dict(self.remote_refused),
                "broker_problem": getattr(self.transport, "problem", None),
                "in_flight": len(self.transport.in_flight()), "publish_window": self.transport.publish_window,
                "stalled": self.transport.stalled, "publish_refused": self.transport.publish_refused,
                "instance": self.instance, "session_takeovers": self.transport.session_takeovers,
                "spool_evicted": self.spool.evicted, "spool_held": self.spool.held,
                "spool_dropped": self.spool.dropped, "spool_fault": self.spool.state(),
                "events_lost": self.spool.losses.lost, "spool_damaged": self.spool.losses.damaged,
                "privacy_dropped": dict(self.privacy.dropped),
                "adapters": {a.sensor_id: json.loads(json.dumps(vars(a.health)))
                             for a in self.adapters}}
