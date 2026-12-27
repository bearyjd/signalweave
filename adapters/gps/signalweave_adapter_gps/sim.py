"""Simulated GPS/time source. See gpsd.py for the real adapter."""
from __future__ import annotations

from datetime import datetime

from signalweave_sdk import Capabilities
from signalweave_sdk.simulated import PeriodicMixin, SimulatedAdapter

from .gpsd import sends_position, tells_motion


class SimGps(PeriodicMixin, SimulatedAdapter):
    adapter_name = "sim-gps"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sends_position = sends_position(self.config)  # the configured place can be the real one
        if tells_motion(self.config):  # a simulated journey: `moving = true` or false, as configured
            self.moving = bool(self.config.get("moving", False))

    def capabilities(self) -> Capabilities:
        return Capabilities(("gps.fix",), timestamp_precision_ms=1.0 if self.config.get("pps") else 20.0)

    def poll(self, now: datetime):
        self._check_outage(now)
        period = float(self.config.get("period_s", 60))
        drift_ppm = float(self.config.get("clock_drift_ppm", 0.0))
        pps = bool(self.config.get("pps", False))
        events = []
        for t in self._due_times(now, period):
            elapsed = t.timestamp() - float(self.config.get("drift_epoch", 0))
            offset_ms = elapsed * drift_ppm / 1000.0  # ppm * seconds -> microseconds -> ms
            lat, lon = self.config.get("lat", 40.0), self.config.get("lon", -75.0)
            locked = self.rng.random() > 0.01
            flags = [] if locked else ["no_fix"]
            events.append(self.mk(
                "gps.fix", t, zone=None, confidence=1.0 if locked else 0.0,
                quality_score=1.0 if locked else 0.2, quality_flags=flags,
                timestamp_uncertainty_ms=1.0 if pps and locked else 25.0,
                stage="normalized", retention_category="standard", privacy_class="sensitive",
                metadata={
                    **({"lat": round(lat + self.rng.gauss(0, 1e-6), 7),
                        "lon": round(lon + self.rng.gauss(0, 1e-6), 7)} if self._sends_position else {}),
                    **({} if self.moving is None else {"moving": self.moving}),
                    "fix": "3d" if locked else "none",
                    "satellites": self.rng.randint(8, 14) if locked else 0,
                    "pps": pps and locked,
                    "clock_offset_ms": round(offset_ms, 3),
                },
            ))
        self.health.events_emitted += len(events)
        return events
