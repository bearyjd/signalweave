"""Helpers for deterministic simulated adapters (no hardware required)."""
from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta
from typing import Any

from signalweave_events import Event, make_event, parse_ts

from .adapter import Reason, SensorAdapter


class DeterministicIds:
    def __init__(self, seed: int, namespace: str, salt: str = ""):
        self._seed, self._ns, self._n = seed, namespace, 0
        self._salt = f":{salt}" if salt else ""  # no salt: the ids of earlier versions

    def __call__(self, when: datetime | None = None) -> str:
        self._n += 1
        # the event time keeps ids unique when a restarted node starts counting again
        stamp = when.isoformat() if when else ""
        return hashlib.sha1(f"{self._seed}:{self._ns}:{self._n}:{stamp}{self._salt}".encode()).hexdigest()[:32]


class SimulatedAdapter(SensorAdapter):
    """Base for simulated adapters.

    config keys: seed (int), outages (list of [start_iso, end_iso]) during which poll()
    raises, simulating a hardware fault, id_salt (text mixed into event ids only, so that two
    installs with one node id do not make the same ids).
    """

    synthetic = True

    def __init__(self, sensor_id: str, node_id: str, config: dict[str, Any] | None = None):
        super().__init__(sensor_id, node_id, config)
        seed = int(self.config.get("seed", 0))
        self.rng = random.Random(f"{seed}:{sensor_id}")
        self.ids = DeterministicIds(seed, sensor_id, str(self.config.get("id_salt", "")))
        self._outages = [(parse_ts(a), parse_ts(b)) for a, b in self.config.get("outages", [])]

    def on_outage(self, now: datetime) -> None:
        """Hook: a real device loses data while offline; subclasses drop queued output."""

    def _check_outage(self, now: datetime) -> None:
        for start, end in self._outages:
            if start <= now < end:
                self._last = now  # no backfill of periodic measurements after recovery
                self.on_outage(now)
                raise RuntimeError(Reason(f"{self.sensor_id}: simulated hardware outage"))

    def mk(self, event_type: str, when: datetime, **kw: Any) -> Event:
        return make_event(
            sensor_id=self.sensor_id, node_id=self.node_id, event_type=event_type, when=when,
            adapter=self.adapter_name, adapter_version=self.adapter_version, synthetic=True,
            id_factory=lambda: self.ids(when), **kw,
        )


class PeriodicMixin:
    """Emits at fixed period boundaries elapsed since the previous poll."""

    def _due_times(self, now: datetime, period_s: float) -> list[datetime]:
        last: datetime | None = getattr(self, "_last", None)
        if last is None or last > now + timedelta(seconds=period_s):  # first poll, or clock stepped back
            # Align to the period grid on first poll.
            epoch = now.timestamp() // period_s * period_s
            self._last = datetime.fromtimestamp(epoch, tz=now.tzinfo)
            return [self._last]
        out = []
        t = last + timedelta(seconds=period_s)
        while t <= now:
            out.append(t)
            t += timedelta(seconds=period_s)
        if out:
            self._last = out[-1]
        return out
