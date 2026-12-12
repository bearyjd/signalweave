from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime

from signalweave_events import Event, make_event
from signalweave_events.privacy import redact
from signalweave_sdk import SensorAdapter, not_after, seconds_since

from .privacy import PrivacyFilter
from .spool import Spool
from .transport import Transport

log = logging.getLogger("signalweave.edge")
MAX_CONSECUTIVE_FAILURES = 5


class EdgeNode:
    """Supervises adapters, applies privacy filtering, spools, and publishes.

    An adapter that raises is marked degraded (then failed) and reported through a
    `sensor.health` event; other adapters keep running.
    """

    def __init__(self, node_id: str, adapters: list[SensorAdapter], privacy: PrivacyFilter,
                 spool: Spool, transport: Transport, *, require_ack: bool = False,
                 retry_after: float = 30.0, heartbeat_s: float = 300.0, settle_s: float = 120.0):
        self.node_id, self.adapters = node_id, adapters
        self.privacy, self.spool, self.transport = privacy, spool, transport
        self.require_ack, self.retry_after = require_ack, retry_after
        self.heartbeat_s = heartbeat_s
        self._beats: dict[str, datetime] = {}
        self.settle_s = settle_s
        self._failed_at: dict[str, datetime] = {}
        self._described: dict[str, datetime] = {}
        self.topic = f"signalweave/v1/{node_id}/events"

    def start(self) -> None:
        for a in self.adapters:
            a.start()

    def stop(self, now: datetime) -> None:
        for a in self.adapters:
            a.stop()
        self.flush()

    def tick(self, now: datetime) -> None:
        collected: list[Event] = []
        for a in self.adapters:
            collected.extend(self._describe(a, now))
            began = time.perf_counter()
            try:
                events = a.poll(now)
                a.health.resource["poll_ms"] = round((time.perf_counter() - began) * 1000, 1)
            except Exception as exc:  # noqa: BLE001 - isolation boundary
                collected.extend(self._on_failure(a, exc, now))
                continue
            collected.extend(events)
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
        for e in self.privacy.apply(collected, now):
            self.spool.enqueue(e)
        self.flush()

    def _describe(self, a: SensorAdapter, now: datetime) -> list[Event]:
        """What this sensor is and which zones it watches, once an hour. Not a sign of life: core
        ignores these when judging whether a sensor is silent."""
        if seconds_since(now, not_after(self._described.get(a.sensor_id), now)) < 3600:
            return []
        self._described[a.sensor_id] = now
        hour = int(now.timestamp()) // 3600

        def make(event_type, metadata, zone=None):
            key = f"{a.sensor_id}:{event_type}:{zone}:{hour}:{json.dumps(metadata, sort_keys=True)}"
            return make_event(
                sensor_id=a.sensor_id, node_id=self.node_id, event_type=event_type, when=now, zone=zone,
                adapter="edge-supervisor", stage="normalized", retention_category="standard",
                privacy_class="operational", synthetic=a.synthetic, metadata=metadata,
                event_id=hashlib.sha1(key.encode()).hexdigest()[:32])

        try:  # a plugin that cannot describe itself must never disturb polling
            caps = a.capabilities()
            out = [make("sensor.adapter", {
                "adapter": a.adapter_name, "version": a.adapter_version, "synthetic": a.synthetic,
                "requires_hardware": caps.requires_hardware,
                "timestamp_precision_ms": caps.timestamp_precision_ms})]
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
            adapter="edge-supervisor", stage="normalized", retention_category="standard" if state == "ok" else "long",
            privacy_class="operational", confidence=1.0, synthetic=a.synthetic,
            event_id=hashlib.sha1(f"{a.sensor_id}:{state}:{int(now.timestamp())}".encode()).hexdigest()[:32],
            # the class name only: messages can carry addresses, names or credentials. Detail is logged here.
            metadata={"state": state, "error": (a.health.last_error or "").split(":")[0] or None,
                      "consecutive_failures": a.health.consecutive_failures,
                      **({"started": True} if started else {}),
                      **({"poll_ms": a.health.resource["poll_ms"]}
                         if state == "ok" and "poll_ms" in a.health.resource else {})})

    def flush(self) -> int:
        self.spool.confirm(self.transport.drain_acks())
        published = 0
        for seq, payload in self.spool.pending(retry_after=self.retry_after if self.require_ack else 0):
            try:
                self.transport.publish(self.topic, payload.encode())
            except Exception as exc:  # noqa: BLE001 - keep spooling while offline
                log.info("publish failed (%s); %d buffered", exc, self.spool.backlog())
                break
            self.spool.mark_published(seq) if self.require_ack else self.spool.mark_sent(seq)
            published += 1
        self.spool.confirm(self.transport.drain_acks())
        return published

    def status(self) -> dict:
        return {"node_id": self.node_id, "backlog": self.spool.backlog(),
                "spool_evicted": self.spool.evicted, "privacy_dropped": dict(self.privacy.dropped),
                "adapters": {a.sensor_id: json.loads(json.dumps(vars(a.health)))
                             for a in self.adapters}}
