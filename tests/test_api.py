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
                                  "/api/audit", "/api/retention", "/api/preview", "/api/me",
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
    assert c.get("/api/summary?tz=America/New_York").json()["timezone"] == "America/New_York"
    assert c.get("/api/summary?tz=Nope/Nope").status_code == 422
    assert c.get("/api/sensors").json()["node-a-gps"]["node_id"] == "node-a"
    assert set(c.get("/api/rf").json()["band_power"]) == {"wifi_2g4", "ism_433"}


def test_viewers_do_not_see_the_property_location(app):
    q = "/api/events?type=gps.fix&limit=1"
    assert "lat" not in client(app, "viewer").get(q).json()[0]["metadata"]
    assert "lat" in client(app, "operator").get(q).json()[0]["metadata"]


def test_mutation_needs_the_anti_forgery_header_and_is_audited(app):
    a = client(app, "admin")
    assert a.put("/api/retention", json={"standard": 60}).status_code == 403
    assert a.put("/api/retention", json={"standard": 60}, headers=H).json()["standard"] == 60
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
