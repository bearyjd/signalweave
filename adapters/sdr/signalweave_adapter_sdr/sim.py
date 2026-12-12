"""Simulated receive-only SDR producing AGGREGATE band measurements.

Real bladeRF adapter is NOT implemented. With `emit_synthetic_identifiers: true` the sim
also emits fake identifier events so the privacy filter can be tested; those carry
provenance.synthetic=true and must never survive the production privacy profile.
"""
from __future__ import annotations

import math
import random
from datetime import datetime

from signalweave_sdk import Capabilities
from signalweave_sdk.simulated import PeriodicMixin, SimulatedAdapter

BANDS = {
    "wifi_2g4": {"center_hz": 2.437e9, "bandwidth_hz": 20e6, "base_occ": 0.25},
    "ism_433": {"center_hz": 433.92e6, "bandwidth_hz": 1e6, "base_occ": 0.03},
}


class SimSdr(PeriodicMixin, SimulatedAdapter):
    adapter_name = "sim-sdr"

    def capabilities(self) -> Capabilities:
        return Capabilities(("rf.band_power", "rf.spectrum"), timestamp_precision_ms=1000.0,
                            notes="aggregate only; no payloads, no identifiers")

    def poll(self, now: datetime):
        self._check_outage(now)
        events = []
        for t in self._due_times(now, float(self.config.get("period_s", 60))):
            hour = t.hour + t.minute / 60
            diurnal = 0.5 + 0.5 * math.sin((hour - 9) / 24 * 2 * math.pi)  # busier mid-afternoon
            for band, spec in BANDS.items():
                occ = min(1.0, max(0.0, spec["base_occ"] * (0.5 + diurnal) + self.rng.gauss(0, 0.02)))
                floor = -95 + self.rng.gauss(0, 0.5)
                events.append(self.mk(
                    "rf.band_power", t, zone=None, stage="aggregate", retention_category="standard",
                    privacy_class="public", timestamp_uncertainty_ms=1000.0,
                    metadata={"band": band, "center_hz": spec["center_hz"],
                              "bandwidth_hz": spec["bandwidth_hz"],
                              "noise_floor_dbm": round(floor, 2),
                              "power_dbm": round(floor + 30 * occ + self.rng.gauss(0, 0.5), 2),
                              "occupancy": round(occ, 3)},
                ))
            every = float(self.config.get("spectrum_period_s", 900))
            if t.timestamp() % every < float(self.config.get("period_s", 60)):
                events.extend(self._spectrum(t, diurnal))
            if self.config.get("emit_synthetic_identifiers"):
                mac = "02:00:00:%02x:%02x:%02x" % tuple(self.rng.randrange(256) for _ in range(3))
                events.append(self.mk(
                    "wireless.identifier_observed", t, zone=None, stage="raw",
                    retention_category="ephemeral", privacy_class="identifier",
                    metadata={"kind": "wifi_mac", "mac": mac, "rssi_dbm": -70},
                ))
        self.health.events_emitted += len(events)
        return events

    def _spectrum(self, t: datetime, diurnal: float) -> list:
        """A coarse 64-bin row per band for the waterfall: a few carriers over a noise floor."""
        rng = random.Random(f"{self.sensor_id}:{t.isoformat()}")  # independent of the band_power draws
        rows = []
        for band, spec in BANDS.items():
            carriers = (12, 32, 52) if band == "wifi_2g4" else (30,)
            level = 40 * spec["base_occ"] * (0.5 + diurnal) + 8
            bins = [round(-95 + rng.gauss(0, 1) + max(max(0.0, level - 2.5 * abs(i - c)) for c in carriers), 1)
                    for i in range(64)]
            rows.append(self.mk(
                "rf.spectrum", t, zone=None, stage="aggregate", retention_category="short",
                privacy_class="public", timestamp_uncertainty_ms=1000.0,
                metadata={"band": band, "center_hz": spec["center_hz"], "span_hz": spec["bandwidth_hz"],
                          "bins_dbm": bins}))
        return rows
