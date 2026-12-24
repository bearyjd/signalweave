"""The advisories in /api/attention, the new /metrics lines and /api/rf/baseline (real-looking events made here)."""
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from coverage_site import Site
from fastapi.testclient import TestClient
from signalweave_api import app as app_module
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import make_event

PW = "correct horse battery"
H = {"x-signalweave": "1"}
NOW = datetime(2000, 1, 1, tzinfo=timezone.utc)  # placeholder: _fresh_clock sets the real time before each test
_n = [0]


@pytest.fixture(autouse=True)
def _fresh_clock(monkeypatch):
    """The API judges staleness by the real clock; a NOW taken at import is minutes old on a slow full run."""
    monkeypatch.setattr(sys.modules[__name__], "NOW", datetime.now(timezone.utc))


def put(core, node, sensor, kind, when, meta, synthetic=False):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="a", synthetic=synthetic,
                   event_id=f"opsapi-{_n[0]:010d}", metadata=meta)
    assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"


def build(tmp_path, seed):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    core = CoreService(db, profile="production")
    seed(core)
    core.close()
    store = AuthStore(auth)
    for role in ("viewer", "operator"):
        store.set_user(role, PW, role)
    return create_app(db, auth, secure_cookie=False, metrics_token="tok")


def client(app, role="viewer"):
    c = TestClient(app, base_url="http://localhost")
    assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def looping(core, count=3, minutes_ago=1):
    put(core, "n1", "n1-supervisor", "node.status", NOW - timedelta(minutes=minutes_ago),
        {"remote_settings": False, "commands_refused": 0, "restarts_recent": count, "restart_backoff_s": 40.0})


def test_a_restart_loop_is_an_advisory_not_an_issue(tmp_path):
    a = client(build(tmp_path, looping)).get("/api/attention").json()
    (adv,) = a["advisories"]
    assert adv["cause"] == "restart_loop" and adv["node"] == "n1" and "40 seconds" in adv["text"]
    assert a["status"] == "clear" and a["counts"]["warning"] == 0  # it is beside the list, not in it


def test_a_silent_node_does_not_show_a_stale_restart_loop(tmp_path):
    a = client(build(tmp_path, lambda c: looping(c, minutes_ago=120))).get("/api/attention").json()
    assert any(i["cause"] == "node_offline" for g in a["nodes"] for i in g["issues"])
    assert a["advisories"] == []


def test_an_ordinary_node_has_none(tmp_path):
    a = client(build(tmp_path, lambda c: looping(c, count=0))).get("/api/attention").json()
    assert a["advisories"] == []


def drifted(core):
    n = 0
    for back in range(70, 0, -1):
        day = (NOW - timedelta(days=back)).replace(hour=12, minute=0, second=0, microsecond=0)
        for k in range(3 if back > 14 else 12):  # three a day, then twelve a day for the last two weeks
            n += 1
            put(core, "n1", "cam", "vision.vehicle.entered", day + timedelta(minutes=k),
                {"track_id": f"t{n}", "category": "car", "color": "red"})
    site = Site(core=core)  # only days that were watched are compared
    site.beats(NOW - timedelta(days=71), NOW, sensor="cam")
    site.describe(NOW - timedelta(days=71), sensor="cam")
    site.look(NOW)


def test_drift_shows_in_the_list_and_never_breaks_it(tmp_path, monkeypatch):
    app = build(tmp_path, drifted)
    a = client(app).get("/api/attention").json()
    (adv,) = [i for i in a["advisories"] if i["cause"] == "baseline_drift"]
    assert adv["experimental"] is True and adv["node"] is None and adv["direction"] == "higher"
    assert "may be out of date" in adv["text"]


def test_a_failing_check_leaves_the_list_working(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(app_module, "baseline_drift", boom)
    r = client(build(tmp_path, looping)).get("/api/attention")
    assert r.status_code == 200 and [i["cause"] for i in r.json()["advisories"]] == ["restart_loop"]


def test_metrics_carry_the_new_states_and_keep_the_token(tmp_path):
    def seed(core):
        looping(core)
        put(core, "n1", "cam", "sensor.health", NOW - timedelta(minutes=3),
            {"state": "failed", "error": "PermissionError"})
    app = build(tmp_path, seed)
    anon = TestClient(app, base_url="http://localhost")
    assert anon.get("/metrics").status_code == 404
    body = anon.get("/metrics", headers={"authorization": "Bearer tok"}).text
    assert 'signalweave_attention_items{node="n1",cause="permission_denied"} 1' in body
    assert 'signalweave_advisories{node="n1",cause="restart_loop"} 1' in body
    assert 'signalweave_attention_status{state="attention"} 1' in body
    assert "signalweave_learning_anomaly_baseline_ready 0" in body and "signalweave_maintenance_active 0" in body
    assert "PermissionError" not in body and "signalweave_rf_unusual_bands" not in body  # no RF baseline yet


def rf_data(core, loud=True):
    """The newest readings share one instant, and each earlier day has one at the same time of day (UTC), so that they
    fall in the same hour cell wherever in the hour the test runs (it failed in an hour's first 20 minutes)."""
    t0 = NOW - timedelta(seconds=2)
    for d in range(1, 11):
        for _ in range(4):
            put(core, "n1", "rf", "rf.band_power", t0 - timedelta(days=d),
                {"band": "band-a", "power_dbm": -70.0, "noise_floor_dbm": -100.0, "occupancy": 0.1})
    for _ in range(4):
        put(core, "n1", "rf", "rf.band_power", t0,
            {"band": "band-a", "power_dbm": -50.0 if loud else -70.0, "noise_floor_dbm": -100.0, "occupancy": 0.1})


@pytest.mark.parametrize("loud", [True, False])
def test_the_rf_baseline_route_is_experimental_and_for_operators(tmp_path, loud):
    app = build(tmp_path, lambda c: rf_data(c, loud))
    assert client(app, "viewer").get("/api/rf/baseline").status_code == 403
    r = client(app, "operator").get("/api/rf/baseline").json()
    assert r["experimental"] is True
    if loud:
        assert r["status"] == "unusual" and r["items"][0]["direction"] == "louder"
        body = TestClient(app, base_url="http://localhost").get(
            "/metrics", headers={"authorization": "Bearer tok"}).text
        assert 'signalweave_rf_unusual_bands{node="n1"} 1' in body
    else:
        assert r["status"] in ("usual", "not_enough_data") and r["items"] == []


def test_maintenance_on_one_sensor_keeps_the_nodes_restart_loop_advisory(tmp_path):
    from signalweave_core.attention import Attention
    from signalweave_core.attention import reference as attention_reference

    def seed(core):
        looping(core)
        put(core, "n1", "cam", "sensor.health", NOW - timedelta(minutes=2), {"state": "ok"})
        Attention(core).maintain("n1", "cam", 60, attention_reference(core, NOW), "admin", NOW)
    c = client(build(tmp_path, seed))
    assert [a["cause"] for a in c.get("/api/attention").json()["advisories"]] == ["restart_loop"]
