"""Golden output of the Activity analytics routes (hotspot H3): the speed-ups must not change one byte of the answers.

The expected JSON in tests/golden/perf_activity.json was recorded from the code before the change (main at 52d220e).
To record it again after an intended change of output, run with SW_RECORD_GOLDEN=1 and review the diff.
The data is a seeded simulation plus real events, a camera that described itself twice (one description with an
earlier time but a later event id: a core clock step), and a second camera, so that "the latest description" is
decided by time and id and not by the order of insertion.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api import app as api_mod
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import cameras
from signalweave_events import make_event
from signalweave_sim.scenario import Scenario, run_scenario

GOLDEN = Path(__file__).parent / "golden" / "perf_activity.json"
START = datetime(2026, 3, 2, tzinfo=timezone.utc)  # a Monday
NOW = datetime(2026, 3, 16, 12, 30, tzinfo=timezone.utc)
PW = "correct horse battery"
H = {"x-signalweave": "1"}

ROUTES = [
    "/api/summary?days=35&tz=UTC", "/api/summary?days=1&tz=UTC", "/api/summary?days=14&tz=America/Chicago",
    "/api/summary?days=35&source=real", "/api/summary?days=35&source=simulated",
    "/api/progress?days=35&tz=UTC", "/api/progress?days=14&source=real", "/api/progress?days=14&source=simulated",
    "/api/digest?tz=UTC", "/api/digest?tz=Europe/Berlin&hours=48&source=simulated", "/api/digest?source=real",
    "/api/adapters", "/api/privacy", "/api/privacy/consents", "/api/first-run",
]


def adapter_event(core, sensor, at, meta, *, node="node-a", synthetic=False, event_id=None):
    e = make_event(sensor_id=sensor, node_id=node, event_type="sensor.adapter", when=at, adapter="a",
                   metadata={"adapter": "cam-adapter", "version": "1.0.0", "synthetic": synthetic,
                             "requires_hardware": False, "timestamp_precision_ms": 10, **meta},
                   synthetic=synthetic)
    d = e.to_dict()
    if event_id:
        d["event_id"] = event_id
    assert core.ingest(json.dumps(d), at) == "accepted"


def seed(tmp_path):
    db = str(tmp_path / "core.db")
    r = run_scenario(Scenario(seed=7, days=14, start=START, period_s=600, db_path=db))
    core = r.core
    t = NOW - timedelta(days=3)
    for i in range(40):  # real vehicles and weather beside the simulated ones: the window is mixed
        at = t + timedelta(hours=i)
        for kind, extra in (("vision.vehicle.entered", {}), ("vision.vehicle.exited", {"dwell_s": 300})):
            e = make_event(sensor_id="real-cam", node_id="node-r", event_type=kind,
                           when=at + (timedelta(minutes=5) if extra else timedelta()), adapter="a",
                           metadata={"track_id": f"r{i}", "category": "suv", "color": "blue", **extra})
            assert core.ingest(json.dumps(e.to_dict()), NOW) == "accepted"
        w = make_event(sensor_id="real-wx", node_id="node-r", event_type="weather.observation", when=at,
                       adapter="a", metadata={"temp_c": 4.5, "raining": i % 3 == 0})
        assert core.ingest(json.dumps(w.to_dict()), NOW) == "accepted"
        h = make_event(sensor_id="real-cam", node_id="node-r", event_type="sensor.health", when=at, adapter="a",
                       metadata={"state": "ok", "consecutive_failures": 0, "poll_ms": 2.0})
        assert core.ingest(json.dumps(h.to_dict()), NOW) == "accepted"
    # descriptions: the later one by time wins even when it arrived first; the one with the later id wins a tie
    adapter_event(core, "real-cam", NOW - timedelta(days=2), {"vision_events": True, "vehicle_events": True},
                  node="node-r", event_id="00000001")
    adapter_event(core, "real-cam", NOW - timedelta(days=5), {"vision_events": True, "vehicle_events": False},
                  node="node-r", event_id="zzzzzzzz")
    adapter_event(core, "real-cam", NOW - timedelta(days=2), {"vision_events": True, "vehicle_events": False},
                  node="node-r", event_id="00000002")
    adapter_event(core, "real-gps", NOW - timedelta(days=1), {"vision_events": False}, node="node-r")
    adapter_event(core, "sim-cam", NOW - timedelta(days=1), {"vision_events": True, "vehicle_events": False},
                  node="node-s", synthetic=True)
    adapter_event(core, "sim-cam", NOW - timedelta(days=6), {"vision_events": True, "vehicle_events": True},
                  node="node-s", synthetic=True)
    cameras.update(core, NOW)
    core.close()
    store = AuthStore(str(tmp_path / "auth.db"))
    store.set_user("op", PW, "admin")  # the record has the detector command, which only an admin is given
    return db, str(tmp_path / "auth.db")


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("golden")
    db, auth = seed(tmp)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    mp = pytest.MonkeyPatch()
    mp.setattr(api_mod, "datetime", Fixed)
    try:
        c = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
        assert c.post("/api/login", json={"username": "op", "password": PW}, headers=H).status_code == 200
        out = {}
        for route in ROUTES:
            r = c.get(route)
            assert r.status_code == 200, (route, r.text)
            out[route] = r.json()
        out["adapters again"] = c.get("/api/adapters").json()
        yield out
    finally:
        mp.undo()


def test_routes_match_the_recorded_output(results):
    if os.environ.get("SW_RECORD_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(results, sort_keys=True, separators=(",", ":")) + "\n")
    expected = json.loads(GOLDEN.read_text())
    got = json.loads(json.dumps(results))
    for route in expected:
        assert got[route] == expected[route], route
    assert set(got) == set(expected)


def test_the_data_exercises_the_cases(results):
    s = results["/api/summary?days=35&tz=UTC"]
    assert s["provenance"]["mixed"] is True and sum(s["arrivals_by_day"].values()) > 50
    assert s["needs_detector"] is False
    assert results["/api/summary?days=35&source=real"]["needs_detector"] is True  # the latest real-cam says no
    by = {(a["node_id"], a["sensor_id"]): a for a in results["/api/adapters"]}
    assert by["node-r", "real-cam"]["vehicle_events"] is False and ("node-s", "sim-cam") in by
