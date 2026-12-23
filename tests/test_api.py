import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_sim import Scenario, run_scenario

PW = "correct horse battery"
H = {"x-signalweave": "1"}
START = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=3)
DAY0 = f"since={START:%Y-%m-%d}T00:00:00Z&until={START + timedelta(days=1):%Y-%m-%d}T00:00:00Z"
DAY1 = f"since={START + timedelta(days=1):%Y-%m-%d}T00:00:00Z&until={START + timedelta(days=2):%Y-%m-%d}T00:00:00Z"


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    path = tmp_path_factory.mktemp("api")
    db = str(path / "core.db")
    run_scenario(Scenario(days=3, start=START, tick_s=600, period_s=600, db_path=db)).core.close()
    return db, str(path / "auth.db")


@pytest.fixture
def app(data):
    db, auth = data
    store = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    return create_app(db, auth, secure_cookie=False, metrics_token="m-token")


def client(app, role=None):
    c = TestClient(app, base_url="http://localhost")
    if role:
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


@pytest.mark.parametrize("path", ["/api/events", "/api/summary", "/api/sensors", "/api/rf", "/api/storage",
                                  "/api/audit", "/api/retention", "/api/preview", "/api/preview/detections",
                                  "/api/zones/suggestions", "/api/me",
                                  "/api/export?since=2026-01-01T00:00:00Z&until=2026-02-01T00:00:00Z"])
def test_data_routes_require_a_session(app, path):
    assert client(app).get(path).status_code == 401


def test_roles_are_enforced(app):
    v, o = client(app, "viewer"), client(app, "operator")
    assert v.get("/api/storage").status_code == 403
    assert o.get("/api/storage").status_code == 200
    assert o.get("/api/audit").status_code == 403
    assert o.put("/api/retention", json={"standard": 5}, headers=H).status_code == 403


def test_dashboard_queries(app):
    c = client(app, "viewer")
    s = c.get("/api/summary").json()
    assert sum(s["arrivals_by_day"].values()) > 0 and len(s["heatmap"]) == 7
    # what each field was before the coverage was added (ADR-0029), it still is
    assert {k: type(v) for k, v in s.items()} == {
        "timezone": str, "source": str, "limited": bool, "provenance": dict, "arrivals_by_day": dict,
        "departures_by_day": dict, "arrivals_by_week": dict, "departures_by_week": dict, "weather": dict, "zones": dict,
        "heatmap": list, "dwell_median_s": float, "vehicles_present": int, "visits": int, "occupancy": dict,
        "busiest_hours": list, "baseline_hour_of_week": dict, "needs_detector": bool, "outage_rule": str,
        "anomalies": list, "incomplete_days": list, "coverage": dict}
    assert all(type(n) is int for by in ("arrivals_by_day", "arrivals_by_week") for n in s[by].values())
    assert s["coverage"]["zones"] is None and s["coverage"]["days"].keys() == s["arrivals_by_day"].keys()
    assert c.get("/api/summary?tz=America/New_York").json()["timezone"] == "America/New_York"
    assert c.get("/api/summary?tz=Nope/Nope").status_code == 422
    assert c.get("/api/sensors").json()["node-a-gps"]["node_id"] == "node-a"
    assert set(c.get("/api/rf?hours=168").json()["band_power"]) == {"wifi_2g4", "ism_433"}


def test_viewers_do_not_see_the_property_location(app):
    q = "/api/events?type=gps.fix&limit=1"
    assert "lat" not in client(app, "viewer").get(q).json()[0]["metadata"]
    assert "lat" in client(app, "operator").get(q).json()[0]["metadata"]


def test_mutation_needs_the_anti_forgery_header_and_is_audited(app):
    a = client(app, "admin")
    assert a.put("/api/retention", json={"standard": 120}).status_code == 403
    assert a.put("/api/retention", json={"standard": 120}, headers=H).json()["standard"] == 120
    assert a.put("/api/retention", json={"standard": 0}, headers=H).status_code == 422
    log = a.get("/api/audit").json()
    assert log["chain_intact"] and any(r[1] == "retention.changed" for r in log["records"])


def test_export_then_delete(data, app):
    a = client(app, "admin")
    lines = a.get(f"/api/export?{DAY0}").text.splitlines()
    assert lines and all(json.loads(x)["timestamp"].startswith(f"{START:%Y-%m-%d}") for x in lines)
    body = dict(part.split("=") for part in DAY0.split("&"))
    assert a.post("/api/delete", json=body, headers=H).status_code == 422  # unconfirmed
    assert a.post("/api/delete", json={**body, "confirm": "delete"}, headers=H).json()["removed"] == len(lines)
    assert a.get(f"/api/export?{DAY0}").text == ""
    assert CoreService(data[0]).verify_audit()


def test_a_delete_of_simulated_events_only_keeps_the_real_ones(data, app):
    a = client(app, "admin")
    body = {**dict(part.split("=") for part in DAY1.split("&")), "confirm": "delete"}
    core = CoreService(data[0])
    with core.db:  # one of the day's events stands for a real one
        core.db.execute("UPDATE events SET synthetic=0 WHERE event_id=(SELECT MIN(event_id) FROM events "
                        "WHERE ts>=? AND ts<?)", (body["since"], body["until"]))
    core.close()

    def deleted():  # the newest record of a deletion
        return next(d for _, kind, d in a.get("/api/audit").json()["records"] if kind == "data.deleted")
    before = len(a.get(f"/api/export?{DAY1}").text.splitlines())
    for guess in ("true", 1, None, [True]):
        r = a.post("/api/delete", json={**body, "simulated_only": guess}, headers=H)
        assert r.status_code == 422 and "simulated_only" in r.text
    assert len(a.get(f"/api/export?{DAY1}").text.splitlines()) == before
    out = a.post("/api/delete", json={**body, "simulated_only": True}, headers=H).json()
    assert before > 2 and out == {"removed": before - 1}
    assert len(a.get(f"/api/export?{DAY1}").text.splitlines()) == 1
    assert deleted()["simulated_only"] is True
    assert a.post("/api/delete", json={**body, "simulated_only": False}, headers=H).json() == {"removed": 1}
    assert "simulated_only" not in deleted()


def test_login_is_throttled_and_failures_do_not_log_the_typed_name(app):
    c = client(app)
    bad = {"username": "hunter2-typed-in-wrong-box", "password": "x"}
    codes = [c.post("/api/login", json=bad, headers=H).status_code for _ in range(7)]
    assert codes[:5] == [401] * 5 and codes[5:] == [429] * 2
    assert "hunter2" not in client(app, "admin").get("/api/audit").text


def test_logout_and_password_change_end_sessions(data, app):
    c = client(app, "viewer")
    assert c.post("/api/logout", headers=H).status_code == 200 and c.get("/api/me").status_code == 401
    c = client(app, "viewer")
    AuthStore(data[1]).set_user("viewer", PW + "!", "viewer")
    assert c.get("/api/me").status_code == 401


def test_browser_hardening(app):
    r = client(app).get("/")
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
    assert TestClient(app, base_url="http://evil.example").get("/api/health").status_code == 400
    for path in ("/docs", "/openapi.json"):
        assert client(app).get(path).status_code == 404


def test_metrics_need_the_token(app):
    assert client(app).get("/metrics").status_code == 404
    r = client(app).get("/metrics", headers={"authorization": "Bearer m-token"})
    assert "signalweave_events{" in r.text


def test_weak_passwords_are_refused(tmp_path):
    with pytest.raises(ValueError):
        AuthStore(str(tmp_path / "a.db")).set_user("x", "short", "admin")


def test_a_silent_sensor_is_stale_even_though_it_is_the_newest_data(tmp_path):
    from signalweave_events import make_event
    core, then = CoreService(), datetime.now(timezone.utc) - timedelta(hours=2)
    e = make_event(sensor_id="s", node_id="n", event_type="weather.observation", when=then, adapter="t",
                   metadata={"temp_c": 1})
    core.ingest(json.dumps(e.to_dict()), then)
    assert core.sensor_status(datetime.now(timezone.utc))["s"]["stale"] is True
    assert core.sensor_status(then)["s"]["stale"] is False


def node_reports(tmp_path, *, remote, age=timedelta()):
    """A database holding one node "n" that last reported `age` ago, and one, "quiet", that never did."""
    from signalweave_adapter_env import SimWeather
    from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
    from signalweave_edge.remote import RemoteControl
    from signalweave_events import make_event

    db, auth = str(tmp_path / "nodes.db"), str(tmp_path / "nodes-auth.db")
    now = datetime.now(timezone.utc) - age
    transport = MemoryTransport()
    node = EdgeNode("n", [SimWeather("n-wx", "n", {"seed": 1})],
                    PrivacyFilter(PrivacyPolicy("production", frozenset()), "n"), Spool(), transport,
                    remote=RemoteControl(b"k" * 40) if remote else None, status_s=300)
    node.start()
    node.tick(now)
    core = CoreService(db)
    for _, payload in transport.log:
        assert core.ingest(payload, now) == "accepted"
    other = make_event(sensor_id="quiet-gps", node_id="quiet", event_type="gps.fix", when=now, adapter="sim-gps",
                       synthetic=True, metadata={"fix": "none"})
    assert core.ingest(json.dumps(other.to_dict()), now) == "accepted"
    core.close()
    store = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    return create_app(db, auth, secure_cookie=False)


def test_operators_see_what_each_node_reports_and_viewers_do_not(tmp_path):
    app = node_reports(tmp_path, remote=True)
    nodes = {n["node_id"]: n for n in client(app, "operator").get("/api/nodes").json()}
    assert nodes["n"]["remote_settings"] is True and nodes["n"]["stale"] is False and nodes["n"]["reported"]
    assert nodes["n"]["commands_refused"] == 0 and nodes["n"]["spool_backlog"] == 0
    assert nodes["quiet"]["remote_settings"] is None and nodes["quiet"]["reported"] is None
    assert nodes["quiet"]["stale"] is None and nodes["quiet"]["commands_refused"] is None
    viewer = client(app, "viewer")
    assert viewer.get("/api/nodes").status_code == 403
    for query in ("", "?type=node.status", "?prefix=node."):
        assert not [e for e in viewer.get(f"/api/events{query}").json() if e["event_type"] == "node.status"]
    assert client(app, "operator").get("/api/events?type=node.status").json()
    assert "n-supervisor" not in viewer.get("/api/sensors").json()


@pytest.mark.parametrize("remote,age,said", [(False, timedelta(), "off"), (True, timedelta(), None),
                                             (False, timedelta(minutes=20), None)])
def test_a_push_says_when_the_node_reports_pushes_off_and_is_queued_anyway(tmp_path, remote, age, said):
    app = node_reports(tmp_path, remote=remote, age=age)
    answer = client(app, "admin").post("/api/nodes/n/settings", json={"adapters": {"n-wx": {"enabled": False}}},
                                       headers=H)
    assert answer.status_code == 200 and answer.json()["state"] == "pending"
    assert answer.json().get("pushes") == said


def test_hidden_events_do_not_use_up_a_viewers_limit(tmp_path):
    from signalweave_events import make_event

    app = node_reports(tmp_path, remote=True)
    core = CoreService(str(tmp_path / "nodes.db"))
    later = datetime.now(timezone.utc) + timedelta(seconds=30)
    for i in range(3):  # newer than everything a viewer may see
        hidden = make_event(sensor_id="n-supervisor", node_id="n", event_type="node.status",
                            when=later + timedelta(seconds=i), adapter="edge-supervisor", synthetic=True,
                            metadata={"remote_settings": True, "commands_refused": 0})
        assert core.ingest(json.dumps(hidden.to_dict()), later) == "accepted"
    core.close()
    seen = client(app, "viewer").get("/api/events?limit=2").json()
    assert len(seen) == 2 and all(e["event_type"] != "node.status" for e in seen)
