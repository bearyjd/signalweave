"""Time GET /api/summary over a synthetic year (ADR-0015).

    python scripts/bench_summary.py --days 365 [--db PATH] [--runs 5]

Builds a temporary database (or the one at --db, which is kept and reused if it exists, so that two
versions of the code can be compared on the same data), calls the summary through the test client and
prints the median and where the time went. Rows are inserted directly: the point is the query side.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ("apps/api", "apps/core", "packages/analytics", "packages/event-schema",
                                        "packages/plugin-sdk")]

from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api import app as api  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402
from signalweave_core import CoreService, cameras  # noqa: E402
from signalweave_core.service import sort_key  # noqa: E402
from signalweave_events import format_ts  # noqa: E402

# whichever of these this version of core has is timed
QUERIES = ("latest_ts", "events", "camera_health_brief", "health_reports", "rain_observations", "rain_by_bucket",
           "vehicles_present")
WEATHER_S, HEARTBEAT_S, VISITS_PER_DAY = 60, 300, 8
SPARE_DAYS = 35  # everything is kept this much longer than the period: what may have expired is not counted


def rows(days: int, end: datetime, seed: int = 1):
    """(timestamp, sensor, type, metadata): weather every minute, four sensors' heartbeats, a few visits a day."""
    rng = random.Random(seed)
    start = end - timedelta(days=days)
    for i in range(days * 86400 // WEATHER_S):
        yield start + timedelta(seconds=i * WEATHER_S), "bench-wx", "weather.observation", {
            "temp_c": round(rng.uniform(-5, 30), 2), "raining": rng.random() < 0.15}
    for i in range(days * 86400 // HEARTBEAT_S):
        t = start + timedelta(seconds=i * HEARTBEAT_S)
        for sensor in ("bench-cam", "bench-gps", "bench-sdr", "bench-wx"):
            yield t, sensor, "sensor.health", {"state": "ok", "consecutive_failures": 0, "poll_ms": 1.5}
    for day in range(days):  # what tells core that these two are no cameras
        yield start + timedelta(days=day), "bench-gps", "gps.fix", {"fix": "3d"}
        yield start + timedelta(days=day), "bench-sdr", "rf.band_power", {"band": "ism_433", "power_dbm": -80}
        for visit in range(VISITS_PER_DAY):
            t = start + timedelta(days=day, seconds=rng.randrange(80_000))
            meta = {"track_id": f"t{day}-{visit}", "category": "suv", "color": "blue"}
            yield t, "bench-cam", "vision.vehicle.entered", meta
            yield t + timedelta(seconds=600), "bench-cam", "vision.vehicle.exited", {**meta, "dwell_s": 600}


def build(path: str, days: int, end: datetime | None = None) -> int:
    core = CoreService(path)
    core.throwaway_data()
    end = end or datetime.now(timezone.utc).replace(microsecond=0)

    def values():
        for n, (t, sensor, kind, metadata) in enumerate(rows(days, end)):
            stamp = format_ts(t)
            event = {"event_id": f"bench-{n:010d}", "schema_version": "1.0", "sensor_id": sensor,
                     "node_id": "bench", "event_type": kind, "timestamp": stamp,
                     "timestamp_uncertainty_ms": 1000.0, "zone": "driveway" if kind.startswith("vision.") else None,
                     "confidence": 1.0, "quality": {"score": 1.0, "flags": []}, "stage": "normalized",
                     "retention_category": "standard", "privacy_class": "public",
                     "provenance": {"adapter": "bench", "adapter_version": "1.0", "synthetic": True, "chain": []},
                     "metadata": metadata}
            yield (event["event_id"], sort_key(stamp), "bench", sensor, kind, "normalized", event["zone"],
                   "standard", "public", 1, stamp, json.dumps(event))

    with core.db:
        core.db.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", values())
    core.set_retention({"standard": days + SPARE_DAYS, "audit": days + SPARE_DAYS}, end, "bench")
    cameras.update(core, end)  # or nothing is known to have been watched
    (count,) = core.db.execute("SELECT COUNT(*) FROM events").fetchone()
    core.close()
    return count


def instrument(spent: dict[str, float]) -> None:
    for name in QUERIES:
        inner = getattr(CoreService, name, None)
        if inner is None:
            continue

        def timed(self, *a, _inner=inner, _name=name, **kw):
            began = time.perf_counter()
            try:
                return _inner(self, *a, **kw)
            finally:
                spent[_name] += time.perf_counter() - began

        setattr(CoreService, name, timed)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--db", help="keep the database here and reuse it if present")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--tz", default="UTC")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        path = a.db or os.path.join(tmp, "core.db")
        if not os.path.exists(path):
            began = time.perf_counter()
            print(f"built {build(path, a.days)} events in {time.perf_counter() - began:.0f} s")
        began = time.perf_counter()
        CoreService(path).close()  # the first open of an older database backfills the rollup
        print(f"open: {time.perf_counter() - began:.2f} s")
        auth, password = os.path.join(tmp, "auth.db"), secrets.token_urlsafe(16)
        AuthStore(auth).set_user("bench", password, "operator")
        client = TestClient(api.create_app(path, auth, secure_cookie=False), base_url="http://localhost")
        client.post("/api/login", json={"username": "bench", "password": password},
                    headers={"x-signalweave": "1"}).raise_for_status()
        spent: dict[str, float] = defaultdict(float)
        instrument(spent)
        runs = []
        for _ in range(a.runs):
            spent.clear()
            began, cpu = time.perf_counter(), time.process_time()
            response = client.get("/api/summary", params={"days": a.days, "tz": a.tz})
            total, cpu = time.perf_counter() - began, time.process_time() - cpu
            response.raise_for_status()
            runs.append((total, dict(spent), cpu))
        totals = [t for t, _, _ in runs]
        print(f"/api/summary?days={a.days}&tz={a.tz}: median of {a.runs} = {median(totals):.3f} s "
              f"(min {min(totals):.3f}, max {max(totals):.3f}), CPU {median(c for _, _, c in runs):.3f} s")
        for name in sorted({n for _, s, _ in runs for n in s}):
            print(f"  {name:20} {median(s.get(name, 0) for _, s, _ in runs):.3f} s")
        print(f"  {'everything else':20} {median(t - sum(s.values()) for t, s, _ in runs):.3f} s")
        if client.get("/api/attention").status_code == 200:  # the needs-attention list (W1), when this version has it
            attn = []
            for _ in range(a.runs):
                began = time.perf_counter()
                client.get("/api/attention").raise_for_status()
                attn.append(time.perf_counter() - began)
            print(f"/api/attention: median of {a.runs} = {median(attn):.3f} s "
                  f"(min {min(attn):.3f}, max {max(attn):.3f})")
        print("weather:", response.json()["weather"], "load:", " ".join(f"{x:.0f}" for x in os.getloadavg()))


if __name__ == "__main__":
    main()
