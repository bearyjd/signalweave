from __future__ import annotations

import math
import random
from datetime import datetime

from signalweave_sdk import Capabilities
from signalweave_sdk.simulated import PeriodicMixin, SimulatedAdapter


class SimWeather(PeriodicMixin, SimulatedAdapter):
    adapter_name = "sim-weather"

    def capabilities(self) -> Capabilities:
        return Capabilities(("weather.observation",), timestamp_precision_ms=1000.0)

    def poll(self, now: datetime):
        self._check_outage(now)
        events = []
        for t in self._due_times(now, float(self.config.get("period_s", 300))):
            hour = t.hour + t.minute / 60
            temp = 12 + 6 * math.sin((hour - 9) / 24 * 2 * math.pi) + self.rng.gauss(0, 0.3)
            events.append(self.mk(
                "weather.observation", t, stage="normalized", privacy_class="public",
                timestamp_uncertainty_ms=1000.0,
                metadata={"temp_c": round(temp, 2),
                          "raining": self.rng.random() < self._rain_chance(t)},
            ))
        self.health.events_emitted += len(events)
        return events

    def _rain_chance(self, t: datetime) -> float:
        wet_day = random.Random(f"{self.config.get('seed', 0)}:rain:{t.date()}").random() < 0.25
        return 0.6 if wet_day else 0.01
