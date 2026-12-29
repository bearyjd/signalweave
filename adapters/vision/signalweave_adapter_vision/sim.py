"""Simulated property-activity detector (vehicles and people in named zones).

Emits what a real detector would: class, zone, track id, vehicle category/color. It never
emits identity (no plates, no faces). Real V4L2/ONNX adapter is NOT implemented.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from signalweave_sdk import Capabilities
from signalweave_sdk.simulated import SimulatedAdapter

from .lines import parse_lines
from .zones import parse_zones

# Relative arrival weight by UTC hour (a commuter-ish household).
HOUR_WEIGHT = [0.1] * 6 + [1, 3, 4, 1, 1, 1, 2, 1, 1, 2, 3, 4, 3, 2, 1, 0.5, 0.3, 0.2]
TO_LINE = timedelta(seconds=4)  # between a line and the zone
CATEGORIES = ["sedan", "suv", "pickup", "van", "motorcycle"]
COLORS = ["white", "black", "gray", "blue", "red", "silver"]


class SimVision(SimulatedAdapter):
    adapter_name = "sim-vision"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._pending: list[tuple[datetime, str, dict, str]] = []
        self._planned_days: set = set()
        self._inside: set[str] = set()  # entries reported, exit still owed
        self._lines = parse_lines(self.config.get("lines", []))
        self._leaving: list[datetime] = []  # when a vehicle that has left passes the lines

    def capabilities(self) -> Capabilities:
        return Capabilities(
            ("vision.vehicle.entered", "vision.vehicle.exited", "vision.person.detected"),
            timestamp_precision_ms=200.0, notes="simulated; no identity, no plates")

    remote_settings = frozenset({"zones", "lines"})
    _DEFAULT_ZONES = (("driveway", [0, 0.5, 1, 0.5, 1, 1, 0, 1]), ("walkway", [0.6, 0.2, 0.9, 0.2, 0.9, 0.5, 0.6, 0.5]))

    def check_remote(self, key, value):
        if key not in self.remote_settings:
            raise ValueError(f"{key} cannot be changed remotely")
        (parse_lines if key == "lines" else parse_zones)(value)

    def apply_remote(self, key, value):
        self.check_remote(key, value)
        if key == "lines":
            self._lines = parse_lines(value)
            return
        kept = [z for z in self.describe_zones() if z[0] in self.protected_zones]
        self._zones = kept + [(z.name, [v for p in z.polygon for v in p]) for z in parse_zones(value)
                              if z.name not in self.protected_zones]

    def describe_zones(self):
        return list(getattr(self, "_zones", self._DEFAULT_ZONES))

    def describe_lines(self):
        return [(line.name, [*line.start, *line.end]) for line in self._lines]

    def _plan_day(self, day) -> None:
        if day in self._planned_days:
            return
        self._planned_days.add(day)
        visits = int(self.config.get("visits_per_day", 8))
        if day.isoformat() in self.config.get("anomaly_days", []):
            visits *= 4
        base = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        for _ in range(visits):
            hour = self.rng.choices(range(24), weights=HOUR_WEIGHT)[0]
            t = base + timedelta(hours=hour, seconds=self.rng.randrange(3600))
            dwell = timedelta(minutes=self.rng.choice([3, 5, 10, 45, 120, 480]))
            looks = {"category": self.rng.choice(CATEGORIES), "color": self.rng.choice(COLORS)}
            # made of the visit, so that a restart never uses the number for another one
            what = repr((self.sensor_id, self.config.get("seed"), t, dwell, looks))
            tid = "trk" + hashlib.sha256(what.encode()).hexdigest()[:10]
            meta = {"track_id": tid, **looks}
            self._pending.append((t, "vision.vehicle.entered", dict(meta), "driveway"))
            self._pending.append((t + dwell, "vision.vehicle.exited",
                                  {**meta, "dwell_s": int(dwell.total_seconds())}, "driveway"))
            if self.rng.random() < 0.7:
                self._pending.append((t + timedelta(seconds=20), "vision.person.detected",
                                      {"track_id": f"p{tid}", "direction": "inbound",
                                       "upper_color": "blue", "lower_color": "gray"}, "walkway"))
        # A passer-by on the neighbouring (masked) property; the edge privacy mask must drop it.
        for _ in range(3):
            t = base + timedelta(seconds=self.rng.randrange(86400))
            self._pending.append((t, "vision.person.detected",
                                  {"track_id": f"pmask{day:%y%m%d}", "direction": "unknown"}, "neighbor_masked"))

    def on_outage(self, now: datetime) -> None:
        self._plan_day(now.date())
        self._leaving.clear()
        # detections during an outage are lost, except exits of vehicles already reported present
        self._pending = [p for p in self._pending if p[0] > now
                         or (p[1] == "vision.vehicle.exited" and p[2]["track_id"] in self._inside)]

    def poll(self, now: datetime):
        self._check_outage(now)
        day = now.date()
        self._plan_day(day)
        due = sorted((p for p in self._pending if p[0] <= now), key=lambda p: (p[0], p[1]))
        self._pending = [p for p in self._pending if p[0] > now]
        events = []
        for t, etype, meta, zone in due:
            if late := any(start <= t < end for start, end in self._outages):
                t = now  # noticed only after recovery
            if etype == "vision.vehicle.entered":
                self._inside.add(meta["track_id"])
                events += [] if late else self._pass_lines("crossed_in", t - TO_LINE)
            elif etype == "vision.vehicle.exited":
                self._inside.discard(meta["track_id"])
                self._leaving += [] if late else [t + TO_LINE]
            events.append(self.mk(
                etype, t, zone=zone, confidence=round(self.rng.uniform(0.7, 0.99), 2),
                stage="derived", retention_category="standard", privacy_class="sensitive",
                timestamp_uncertainty_ms=200.0, metadata=meta))
        gone = [t for t in self._leaving if t <= now]
        self._leaving = [t for t in self._leaving if t > now]
        events += [e for t in gone for e in self._pass_lines("crossed_out", t)]
        self.health.events_emitted += len(events)
        return events

    def _pass_lines(self, way: str, when: datetime) -> list:
        """A vehicle passes every line. Nothing here draws from `rng`: the visits are the same without a line."""
        return [self.mk(f"vision.vehicle.{way}", when, zone=line.name, stage="derived", retention_category="standard",
                        privacy_class="sensitive", timestamp_uncertainty_ms=200.0, metadata={}) for line in self._lines]
