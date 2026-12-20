"""Golden output for the Overview feed (perf H2 e): the dashboard used to fetch 300 sensor.health events and drop the
ok/disabled ones in the browser; it now asks the API to do that (`skip_states`, `keep`). The feed it draws must not change.

tests/golden/perf2_overview_feed.json was recorded from the old code path (the 300-row fetch plus the browser's filter,
mirrored in `old_feed`) on a seeded simulated database. Re-record only on purpose: SW_RECORD_GOLDEN=1."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import make_event
from signalweave_sim import Scenario, run_scenario

GOLDEN = Path(__file__).parent / "golden" / "perf2_overview_feed.json"
PW = "correct horse battery"
H = {"x-signalweave": "1"}
START = datetime(2026, 1, 5, tzinfo=timezone.utc)
SKIP = ("ok", "disabled")


def seeded(tmp_path):
    db = str(tmp_path / "core.db")
    run_scenario(Scenario(days=2, start=START, tick_s=600, period_s=600, db_path=db)).core.close()
    core = CoreService(db)
    # health states of every kind, spread over the run, some after the last simulated health event
    base = START + timedelta(days=2, minutes=5)
    for i, state in enumerate(["degraded", "failed", "ok", "disabled", "recovered", "degraded", "ok", "failed"] * 16):
        at = base + timedelta(minutes=i)
        e = make_event(sensor_id=f"gold-{i % 3}", node_id="gold", event_type="sensor.health", when=at, adapter="a",
                       metadata={"state": state, "poll_ms": float(i)}, synthetic=True)
        assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"
    core.close()
    store = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator"):
        store.set_user(role, PW, role)
    return create_app(db, str(tmp_path / "auth.db"), secure_cookie=False)


def client(app, role):
    c = TestClient(app, base_url="http://localhost")
    assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def merge(vision, health, audits):  # the browser's merge: newest first, 50 rows (event ids are random per run: left out)
    rows = sorted(vision + health + audits, key=lambda e: e["timestamp"], reverse=True)[:50]
    return [{k: v for k, v in e.items() if k != "event_id"} for e in rows]


def old_feed(c):
    vision = c.get("/api/events?prefix=vision.&limit=40").json()
    health = c.get("/api/events?type=sensor.health&limit=300").json()
    audits = c.get("/api/events?type=audit.privacy_drop&limit=5").json()
    return merge(vision, [e for e in health if e["metadata"].get("state") not in SKIP], audits)


def new_feed(c):
    vision = c.get("/api/events?prefix=vision.&limit=40").json()
    health = c.get("/api/events?type=sensor.health&limit=300&skip_states=ok,disabled&keep=50").json()
    audits = c.get("/api/events?type=audit.privacy_drop&limit=5").json()
    return merge(vision, health, audits)


def test_overview_feed_is_identical(tmp_path):
    app = seeded(tmp_path)
    got_old = {r: old_feed(client(app, r)) for r in ("viewer", "operator")}
    if os.environ.get("SW_RECORD_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(got_old, indent=1, sort_keys=True))
    golden = json.loads(GOLDEN.read_text())
    assert any(e["event_type"] == "sensor.health" for e in golden["operator"]), "the seed must put health rows in the feed"
    assert got_old == golden  # the seed still produces what was recorded
    for role in ("viewer", "operator"):
        assert new_feed(client(app, role)) == golden[role]


def test_skip_states_filters_after_the_window_and_keeps_the_newest(tmp_path):
    c = client(seeded(tmp_path), "operator")
    window = c.get("/api/events?type=sensor.health&limit=300").json()
    want = [e for e in window if e["metadata"].get("state") not in SKIP]
    assert len(want) > 50
    assert c.get("/api/events?type=sensor.health&limit=300&skip_states=ok,disabled").json() == want
    assert c.get("/api/events?type=sensor.health&limit=300&skip_states=ok,disabled&keep=50").json() == want[-50:]
    assert c.get("/api/events?type=sensor.health&limit=300&keep=7").json() == window[-7:]


@pytest.mark.parametrize("bad", ["OK", "ok;drop", "a,,b", "x" * 40, ",ok", "ok,"])
def test_skip_states_takes_only_labels(tmp_path, bad):
    c = client(seeded(tmp_path), "operator")
    assert c.get("/api/events", params={"type": "sensor.health", "skip_states": bad}).status_code == 422
