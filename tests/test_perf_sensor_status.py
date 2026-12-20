"""`sensor_status` must not read every event of a node (perf-1): its cost does not grow with the retained events,
an existing database gets the indexes when core starts, and first-run asks once. What it answers is pinned by
tests/test_perf_golden_sensor_status.py."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_events import make_event

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def fill(core, n, *, sensors=4):
    for i in range(n):
        at = T0 + timedelta(seconds=i)
        e = make_event(sensor_id=f"s{i % sensors}", node_id="n", event_type="gps.fix", when=at, adapter="a",
                       metadata={"fix": "3d"}, synthetic=True)
        assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"
    for k in range(sensors):  # each sensor's latest health report is its newest event, as in a running system
        at = T0 + timedelta(seconds=n + k)
        e = make_event(sensor_id=f"s{k}", node_id="n", event_type="sensor.health", when=at, adapter="a",
                       metadata={"state": "ok", "poll_ms": 1.5}, synthetic=True)
        assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"


def steps(core, now) -> int:
    """SQLite virtual-machine steps of one call: a count of the work, not of the seconds."""
    n = [0]

    def tick():
        n[0] += 1
        return 0
    core.db.set_progress_handler(tick, 1)
    try:
        core.sensor_status(now)
    finally:
        core.db.set_progress_handler(None, 1)
    return n[0]


@pytest.mark.sqlite_only("counts SQLite virtual-machine steps")
def test_cost_does_not_grow_with_the_events():
    small, large = CoreService(), CoreService()
    fill(small, 400)
    fill(large, 8000)
    now = T0 + timedelta(days=1)
    a, b = steps(small, now), steps(large, now)
    assert b < a * 1.5, (a, b)  # 20 times the events: the old queries read all of them, several times


@pytest.mark.sqlite_only("an older SQLite file")
def test_an_existing_database_gets_the_indexes_when_core_starts(tmp_path):
    path = str(tmp_path / "old.db")
    core = CoreService(path)
    fill(core, 50)
    core.db.execute("DROP INDEX ix_events_sensor")
    core.db.execute("DROP INDEX ix_events_sensor_ts")
    core.db.commit()
    core.close()
    api = CoreService(path, backfill=False)  # the API never builds one: it must not hold the write lock
    names = {r[0] for r in api.db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "ix_events_sensor" not in names and api.sensor_status(T0 + timedelta(hours=1))
    api.close()
    core = CoreService(path)
    names = {r[0] for r in core.db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"ix_events_sensor", "ix_events_sensor_ts"} <= names


def test_first_run_asks_once(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    db = str(tmp_path / "core.db")
    CoreService(db).close()
    AuthStore(str(tmp_path / "auth.db")).set_user("viewer", "correct horse battery", "viewer")
    c = TestClient(create_app(db, str(tmp_path / "auth.db"), secure_cookie=False), base_url="http://localhost")
    assert c.post("/api/login", json={"username": "viewer", "password": "correct horse battery"},
                  headers={"x-signalweave": "1"}).status_code == 200
    calls = []
    real = CoreService.sensor_status
    monkeypatch.setattr(CoreService, "sensor_status", lambda self, *a, **k: calls.append(1) or real(self, *a, **k))
    assert c.get("/api/first-run").json()["state"] == "empty"
    assert len(calls) == 1


def test_a_description_only_pair_does_not_make_a_shared_name_ambiguous():
    """A sensor id that another node uses only for descriptions or supervisor reports is not a sensor there, so it
    must not turn the real one's key into `node/sensor` (the output is the same as before perf-1)."""
    core = CoreService()
    desc = {"adapter": "gps", "version": "0.0.1", "synthetic": True, "requires_hardware": False}
    for node, kind, meta in (("A", "gps.fix", {"fix": "3d"}), ("B", "sensor.adapter", desc)):
        e = make_event(sensor_id="x", node_id=node, event_type=kind, when=T0, adapter="a", metadata=meta,
                       synthetic=True)
        assert core.ingest(json.dumps(e.to_dict()), T0) == "accepted"
    assert list(core.sensor_status(T0)) == ["x"]
