"""The privacy routes: roles, anti-forgery header, dry run, audit. Synthetic events only."""
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_core import privacy_surface as ps
from signalweave_events import make_event

PW = "correct horse battery"
H = {"x-signalweave": "1"}
_n = [0]


def put(core, node, sensor, kind, when, meta, zone=None):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"pa-{_n[0]:08d}", metadata=meta, zone=zone)
    assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"


@pytest.fixture
def setup(tmp_path):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    now = datetime.now(timezone.utc)
    core = CoreService(db, profile="production")
    put(core, "n1", "gps1", "sensor.adapter", now - timedelta(hours=5),
        {"adapter": "gps", "version": "1", "synthetic": True, "requires_hardware": False})
    for i in range(5):
        put(core, "n1", "cam1", "weather.observation", now - timedelta(hours=4 - i),
            {"temp_c": 1.0, "raining": False}, zone="yard")
    core.close()
    store = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    return db, auth


def client(setup, role=None):
    db, auth = setup
    c = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    if role:
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def n_events(setup):
    core = CoreService(setup[0])
    try:
        return core.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        core.close()


def test_statement_needs_a_session_and_any_role_reads_it(setup):
    assert client(setup).get("/api/privacy").status_code == 401
    out = client(setup, "viewer").get("/api/privacy").json()
    assert out["level"] == "standard" and out["levels"] == ["minimal", "standard", "extended"]
    assert any("90 days" in i["text"] for i in out["items"])


def test_statement_names_the_preview_only_when_one_is_configured(setup, tmp_path):
    db, auth = setup
    off = " ".join(i["text"] for i in client(setup, "viewer").get("/api/privacy").json()["items"])
    assert "preview" not in off and "faces are not stored" in off
    c = TestClient(create_app(db, auth, secure_cookie=False, preview_path=str(tmp_path / "p.jpg")),
                   base_url="http://localhost")
    assert c.post("/api/login", json={"username": "viewer", "password": PW}, headers=H).status_code == 200
    on = " ".join(i["text"] for i in c.get("/api/privacy").json()["items"])
    assert "faces are not stored" not in on and "preview frame" in on


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_changes_are_admin_only(setup, role):
    c = client(setup, role)
    before = n_events(setup)
    for method, path, body in [
            ("put", "/api/privacy/level", {"level": "minimal"}),
            ("post", "/api/privacy/consent", {"node_id": "n1", "sensor_id": "gps1", "days": 30}),
            ("post", "/api/privacy/consent/clear", {"node_id": "n1", "sensor_id": "gps1"}),
            ("post", "/api/privacy/forget", {"sensor": "cam1"}),
            ("post", "/api/privacy/forget", {"sensor": "cam1", "confirm": "forget", "expect": 5})]:
        assert getattr(c, method)(path, json=body, headers=H).status_code == 403, path
    assert n_events(setup) == before
    assert client(setup, "admin").get("/api/retention").json()["standard"] == 90


def test_header_is_required_for_writes(setup):
    c = client(setup, "admin")
    assert c.post("/api/privacy/forget", json={"sensor": "cam1"}).status_code == 403


def test_level_change_is_audited_and_visible(setup):
    c = client(setup, "admin")
    assert c.put("/api/privacy/level", json={"level": "extended"}, headers=H).json()["applies"] == "next sweep"
    assert c.put("/api/privacy/level", json={"level": "bogus"}, headers=H).status_code == 422
    assert c.get("/api/privacy").json()["level"] == "extended"
    audit = c.get("/api/audit").json()
    assert audit["chain_intact"] and any(r[1] == "retention.level" and r[2]["by"] == "admin" for r in audit["records"])


def test_lowering_the_level_is_counted_first_and_needs_the_confirmation(setup):
    c = client(setup, "admin")
    url = "/api/privacy/level"
    dry = c.put(url, json={"level": "minimal", "dry_run": True}, headers=H).json()
    assert dry["dry_run"] and dry["lowers"] is True and isinstance(dry["count"], int)
    assert c.get("/api/privacy").json()["level"] == "standard"  # the dry run changed nothing
    refused = c.put(url, json={"level": "minimal"}, headers=H)
    assert refused.status_code == 409 and "confirm" in refused.json()["detail"]
    assert c.get("/api/privacy").json()["level"] == "standard"
    stale = c.put(url, json={"level": "minimal", "confirm": "level", "expect": dry["count"] + 1,
                             "as_of": dry["as_of"]}, headers=H)
    assert stale.status_code == 409 and c.get("/api/privacy").json()["level"] == "standard"
    wrong = c.put(url, json={"level": "minimal", "confirm": "yes", "expect": dry["count"],
                             "as_of": dry["as_of"]}, headers=H)
    assert wrong.status_code == 409
    given = {"level": "minimal", "confirm": "level", "expect": dry["count"]}
    untimed = c.put(url, json=given, headers=H)
    assert untimed.status_code == 409 and "as_of" in untimed.json()["detail"]
    ok = c.put(url, json={**given, "as_of": dry["as_of"]}, headers=H).json()
    assert ok["lowers"] is True and ok["to_delete"] == dry["count"]
    assert c.get("/api/privacy").json()["level"] == "minimal"
    up = c.put(url, json={"level": "standard", "dry_run": True}, headers=H).json()
    assert up["lowers"] is False and up["count"] == 0
    assert c.put(url, json={"level": "standard"}, headers=H).status_code == 200  # raising: no confirmation


def test_the_level_dry_run_is_admin_only(setup):
    for role in ("viewer", "operator"):
        c = client(setup, role)
        assert c.put("/api/privacy/level", json={"level": "minimal", "dry_run": True}, headers=H).status_code == 403


CATEGORIES = {"ephemeral": 2, "short": 3, "standard": 5, "long": 100, "audit": 60}


@pytest.fixture
def aged(setup):
    """Weather readings of 20 days ago, and every category kept for longer than the days asked for in the tests."""
    core = CoreService(setup[0], profile="production")
    now = datetime.now(timezone.utc)
    core.set_retention({"ephemeral": 10}, now, "seed")
    for i in range(3):
        put(core, "n1", "cam1", "weather.observation", now - timedelta(days=20, hours=i), {"temp_c": 1.0})
    core.close()
    return setup


@pytest.mark.parametrize("category", CATEGORIES)
def test_shortening_any_category_needs_the_previewed_count(aged, category):
    c, url = client(aged, "admin"), "/api/retention"
    before = c.get(url).json()
    want = {category: CATEGORIES[category]}
    refused = c.put(url, json=want, headers=H)
    assert refused.status_code == 409 and "confirm" in refused.json()["detail"]
    dry = c.put(url, json={**want, "dry_run": True}, headers=H).json()
    assert dry["dry_run"] and dry["shorter"] == [category]
    assert dry["count"] == (3 if category == "standard" else 0)
    given = {"confirm": "retention", "expect": dry["count"], "as_of": dry["as_of"]}
    for wrong in ({"expect": dry["count"] + 1}, {"expect": None}, {"expect": bool(dry["count"])}, {"confirm": "level"},
                  {"confirm": True}, {"as_of": None}, {"as_of": "2026-01-01T00:00:00Z"}):
        assert c.put(url, json={**want, **given, **wrong}, headers=H).status_code == 409, wrong
    assert c.put(url, json={**want, **given, "as_of": "soon"}, headers=H).status_code == 422
    assert c.get(url).json() == before
    assert c.put(url, json={**want, **given}, headers=H).json() == {**before, **want}
    assert c.get(url).json() == {**before, **want}


def test_a_count_that_changed_since_the_preview_is_refused(aged):
    c, url = client(aged, "admin"), "/api/retention"
    dry = c.put(url, json={"standard": 5, "dry_run": True}, headers=H).json()
    core = CoreService(aged[0], profile="production")
    now = datetime.now(timezone.utc)
    put(core, "n1", "cam1", "weather.observation", now - timedelta(days=21), {"temp_c": 1.0})
    core.close()
    r = c.put(url, json={"standard": 5, "confirm": "retention", "expect": dry["count"], "as_of": dry["as_of"]},
              headers=H)
    assert r.status_code == 409 and "now 4" in r.json()["detail"] and c.get(url).json()["standard"] == 90


def test_lengthening_needs_no_confirmation_but_one_shorter_category_among_longer_ones_does(aged):
    c, url = client(aged, "admin"), "/api/retention"
    dry = c.put(url, json={"standard": 91, "dry_run": True}, headers=H).json()
    assert dry["lowers"] is False and dry["count"] == 0 and c.get(url).json()["standard"] == 90
    assert c.put(url, json={"standard": 91, "long": 800}, headers=H).json()["standard"] == 91
    assert c.put(url, json={"standard": 120, "short": 6}, headers=H).status_code == 409
    assert c.get(url).json()["standard"] == 91
    for bad in ({"standard": 0}, {"standard": True}, {"standard": "5"}, {"other": 5}, {"audit": 5}):
        for dry_run in (True, False):  # a preview of a setting that cannot be made is refused as well
            assert c.put(url, json={**bad, "dry_run": dry_run}, headers=H).status_code == 422, bad


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_the_retention_dry_run_is_admin_only(setup, role):
    r = client(setup, role).put("/api/retention", json={"standard": 5, "dry_run": True}, headers=H)
    assert r.status_code == 403


def test_forget_dry_run_then_confirm(setup):
    c = client(setup, "admin")
    before = n_events(setup)
    dry = c.post("/api/privacy/forget", json={"sensor": "cam1", "zone": "yard"}, headers=H).json()
    assert {k: dry[k] for k in ("dry_run", "count", "by_type")} == {"dry_run": True, "count": 5,
                                                                    "by_type": {"weather.observation": 5}}
    assert dry["not_removed"] == [*ps.NOT_REMOVED, ps.VIEWS_KEPT] and any("preview" in t for t in dry["not_removed"])
    assert any("Backups" in t for t in dry["not_removed"])
    assert n_events(setup) == before
    assert c.post("/api/privacy/forget", json={"sensor": "cam1", "confirm": "yes", "expect": 5},
                  headers=H).status_code == 422
    assert c.post("/api/privacy/forget", json={"sensor": "cam1", "confirm": "forget"}, headers=H).status_code == 422
    assert c.post("/api/privacy/forget", json={"sensor": "cam1", "confirm": "forget", "expect": 4},
                  headers=H).status_code == 409
    assert n_events(setup) == before
    done = c.post("/api/privacy/forget", json={"sensor": "cam1", "zone": "yard", "confirm": "forget", "expect": 5},
                  headers=H).json()
    assert done == {"dry_run": False, "removed": 5, "not_removed": dry["not_removed"]} and n_events(setup) == before - 5
    audit = c.get("/api/audit").json()
    assert audit["chain_intact"]
    rec = [r for r in audit["records"] if r[1] == "privacy.forgotten"]
    assert len(rec) == 1 and rec[0][2]["removed"] == 5 and rec[0][2]["sensor"] == "cam1"


def test_forget_needs_a_criterion_and_valid_values(setup):
    c = client(setup, "admin")
    for body in ({}, {"sensor": "no good!"}, {"since": "yesterday"}, {"sensor": 5}, {"zone": "z" * 99}):
        assert c.post("/api/privacy/forget", json=body, headers=H).status_code == 422, body
    assert n_events(setup) == 6


def test_forget_by_time_range(setup):
    c = client(setup, "admin")
    now = datetime.now(timezone.utc)
    body = {"since": (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "until": (now - timedelta(hours=3, minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    dry = c.post("/api/privacy/forget", json=body, headers=H).json()
    assert dry["count"] == 1  # the first reading (4 h ago); the adapter description is never deleted
    out = c.post("/api/privacy/forget", json={**body, "confirm": "forget", "expect": 1}, headers=H).json()
    assert out["removed"] == 1


def test_consent_routes(setup):
    c = client(setup, "admin")
    body = {"node_id": "n1", "sensor_id": "gps1", "days": 30}
    assert c.post("/api/privacy/consent", json=body, headers=H).status_code == 422  # a new install: one reading only
    c.get("/api/privacy/consents")  # the Admin tab loading is a second reading
    assert c.post("/api/privacy/consent", json={"node_id": "n1", "sensor_id": "gps1", "days": 30},
                  headers=H).status_code == 200
    for body in ({"node_id": "n1", "sensor_id": "gps1", "days": 45}, {"node_id": "n1", "sensor_id": "x", "days": 30},
                 {"node_id": "n1", "sensor_id": "gps1", "days": True}, {"node_id": 1, "sensor_id": "g", "days": 30}):
        assert c.post("/api/privacy/consent", json=body, headers=H).status_code == 422, body
    view = c.get("/api/privacy/consents").json()
    assert view["consents"][0]["state"] == "active" and view["days"] == [30, 90, 365]
    text = " ".join(i["text"] for i in client(setup, "viewer").get("/api/privacy").json()["items"])
    assert "Consent for n1/gps1 ends" in text
    assert client(setup, "viewer").get("/api/privacy/consents").status_code == 403
    assert c.post("/api/privacy/consent/clear", json={"node_id": "n1", "sensor_id": "gps1"}, headers=H).json() == \
        {"cleared": True}
    assert c.post("/api/privacy/consent/clear", json={"node_id": "n1", "sensor_id": "gps1"},
                  headers=H).status_code == 422
