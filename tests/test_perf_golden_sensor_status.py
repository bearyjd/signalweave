"""Golden output of `CoreService.sensor_status` and the three routes built on it (`/api/sensors`, `/api/adapters`,
`/api/first-run`), recorded from the code before the speed-up (perf-1): the answers must not change by a byte, key
order included. The data is the seeded simulator plus the cases the query has to get right: a sensor id used by two
nodes, a sensor that only sent descriptions or supervisor reports (not listed), a late arrival with an old timestamp
(`heard` goes by arrival, not by timestamp), an audit-stage event, and a sensor that switched from simulated to real.

Record again (only after a deliberate change of the output):
SW_RECORD_GOLDEN=1 pytest tests/test_perf_golden_sensor_status.py
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_events import format_ts, make_event
from signalweave_sim import Scenario, run_scenario

GOLDEN = Path(__file__).parent / "golden" / "perf_sensor_status.json"
START = datetime(2026, 1, 5, tzinfo=timezone.utc)
PW = "correct horse battery"
H = {"x-signalweave": "1"}


def say(core, sensor, node, kind, at, *, received=None, synthetic=True, meta=None, stage=None):
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at, adapter="a",
                   metadata=meta if meta is not None else {"fix": "3d"}, synthetic=synthetic)
    body = e.to_dict()
    if stage:
        body["stage"] = stage
    assert core.ingest(json.dumps(body), received or at) in ("accepted", "duplicate")


def build(db_path: str, monkeypatch) -> tuple[CoreService, datetime]:
    monkeypatch.setattr("time.perf_counter", lambda: 0.0)  # the edge's measured poll time (poll_ms) is not data
    res = run_scenario(Scenario(seed=7, days=2, nodes=("node-a", "node-b"), period_s=300, tick_s=300,
                                db_path=db_path))
    core, end = res.core, res.end
    t = end + timedelta(minutes=1)
    # the same sensor id on two nodes: listed as node/sensor
    say(core, "shared", "node-a", "gps.fix", t)
    say(core, "shared", "node-b", "gps.fix", t + timedelta(minutes=2), synthetic=False)
    # only a description, only a supervisor report: no sensor to list
    say(core, "describer", "node-a", "sensor.adapter", t, meta={"adapter": "gps", "version": "0.0.1", "synthetic": True,
                                                          "requires_hardware": False})
    say(core, "node-b-supervisor-only", "node-b", "node.status", t,
        meta={"remote_settings": False, "commands_refused": 0})
    # arrives late with an old timestamp: the newest by timestamp is not the last heard
    say(core, "late", "node-a", "gps.fix", t + timedelta(minutes=10))
    say(core, "late", "node-a", "gps.fix", t + timedelta(minutes=1), received=t + timedelta(minutes=30))
    say(core, "late", "node-a", "sensor.health", t + timedelta(minutes=5),
        meta={"state": "degraded", "poll_ms": 7.5})
    # a simulated adapter replaced by a real one under the same id, same timestamp
    say(core, "switched", "node-a", "gps.fix", t + timedelta(minutes=3), synthetic=True)
    say(core, "switched", "node-a", "weather.observation", t + timedelta(minutes=3), synthetic=False,
        meta={"temp_c": 4.0, "raining": False})
    # an audit-stage event is neither a last seen nor a heard
    say(core, "audited", "node-a", "gps.fix", t + timedelta(minutes=4), stage="audit")
    say(core, "audited", "node-a", "gps.fix", t, synthetic=False)
    return core, end


def snapshot(core: CoreService, end: datetime) -> dict:
    out = {}
    for name, now in (("end", end), ("plus_14m", end + timedelta(minutes=14)),
                      ("plus_1h", end + timedelta(hours=1)), ("plus_3d", end + timedelta(days=3)),
                      ("before_start", START - timedelta(days=1))):
        out[name] = list(core.sensor_status(now).items())  # a list: the order of the keys is part of the output
    out["stale_after_1m"] = list(core.sensor_status(end + timedelta(minutes=14), timedelta(minutes=1)).items())
    return out


def check(name: str, value) -> None:
    value = json.loads(json.dumps(value))
    golden = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
    if os.environ.get("SW_RECORD_GOLDEN"):
        golden[name] = value
        GOLDEN.write_text(json.dumps(golden, indent=1, sort_keys=False) + "\n")
        return
    # not ==: the order of the keys is part of the output
    assert json.dumps(golden[name]) == json.dumps(value)


def test_sensor_status_golden(tmp_path, monkeypatch):
    core, end = build(str(tmp_path / "core.db"), monkeypatch)
    snap = snapshot(core, end)
    listed = [k for k, _ in snap["end"]]
    assert "describer" not in listed and "node-b-supervisor-only" not in listed
    assert "node-a/shared" in listed and "node-b/shared" in listed and len(listed) >= 8
    late = dict(snap["end"])["late"]
    assert late["reported_state"] == "degraded"
    assert late["last_seen"].startswith(format_ts(end + timedelta(minutes=11))[:16])
    check("sensor_status", snap)


def test_routes_golden(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    db = str(tmp_path / "core.db")
    build(db, monkeypatch)[0].close()
    AuthStore(str(tmp_path / "auth.db")).set_user("operator", PW, "operator")
    c = TestClient(create_app(db, str(tmp_path / "auth.db"), secure_cookie=False), base_url="http://localhost")
    assert c.post("/api/login", json={"username": "operator", "password": PW}, headers=H).status_code == 200
    # the data is from January 2026: every sensor is silent by the wall clock, whenever this runs
    got = {}
    for route in ("/api/sensors", "/api/adapters", "/api/first-run"):
        r = c.get(route)
        assert r.status_code == 200
        got[route] = r.text  # the raw body: key order and formatting included
    assert json.loads(got["/api/first-run"])["state"] == "silent"
    check("routes", got)
