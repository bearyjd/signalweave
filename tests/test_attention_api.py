"""GET /api/attention and the ignore routes: roles, anti-forgery header, audit, restart. Synthetic events only."""
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_events import make_event

PW = "correct horse battery"
H = {"x-signalweave": "1"}
_n = [0]


def put(core, node, sensor, kind, when, meta):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"api-{_n[0]:08d}", metadata=meta)
    assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"


@pytest.fixture
def setup(tmp_path):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    now = datetime.now(timezone.utc)
    core = CoreService(db, profile="production")
    t = now - timedelta(minutes=120)  # edge-b went quiet two hours ago, with three sensors; events arrive in time order
    put(core, "edge-b", "edge-b-supervisor", "node.status", t, {"remote_settings": True, "commands_refused": 0})
    for s in ("cam", "gps", "sdr"):
        put(core, "edge-b", s, "sensor.health", t, {"state": "ok"})
    put(core, "edge-a", "cam", "sensor.health", now - timedelta(minutes=40), {"state": "ok"})
    put(core, "edge-a", "cam", "sensor.health", now - timedelta(minutes=30),
        {"state": "failed", "error": "PermissionError"})
    t = now - timedelta(minutes=1)
    put(core, "edge-a", "edge-a-supervisor", "node.status", t, {"remote_settings": True, "commands_refused": 0})
    for s in ("gps", "sdr"):
        put(core, "edge-a", s, "sensor.health", t, {"state": "ok"})
    core.close()
    store = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    return db, auth


def client(setup, role=None, app=None):
    db, auth = setup
    c = TestClient(app or create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    if role:
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def find(out, iid):
    return next(i for g in out["nodes"] for i in g["issues"] if i["id"] == iid)


def test_needs_a_session(setup):
    assert client(setup).get("/api/attention").status_code == 401
    assert client(setup).post("/api/attention/ignore", json={"id": "x"}, headers=H).status_code == 401


def test_a_viewer_reads_the_list_grouped_by_node(setup):
    out = client(setup, "viewer").get("/api/attention").json()
    assert out["status"] == "attention" and [g["node"] for g in out["nodes"]] == ["edge-a", "edge-b"]
    a, b = out["nodes"]
    perm = a["issues"][0]
    assert (perm["cause"], perm["severity"], perm["sensor"]) == ("permission_denied", "error", "cam")
    assert set(perm) == {"id", "node", "sensor", "cause", "severity", "first_seen", "text", "fix", "ignored",
                         "ignored_until"}
    assert [i["cause"] for i in b["issues"]] == ["node_offline"] and b["suppressed"] == 3
    assert out["counts"] == {"error": 2, "warning": 0, "ignored": 0, "suppressed": 3,
                             "maintenance": 0}
    assert "PermissionError" not in json.dumps(out)


def test_only_an_admin_may_ignore_and_it_is_audited(setup):
    iid = client(setup, "viewer").get("/api/attention").json()["nodes"][0]["issues"][0]["id"]
    for role in ("viewer", "operator"):
        assert client(setup, role).post("/api/attention/ignore", json={"id": iid}, headers=H).status_code == 403
        assert client(setup, role).post("/api/attention/unignore", json={"id": iid}, headers=H).status_code == 403
    a = client(setup, "admin")
    assert a.post("/api/attention/ignore", json={"id": iid}).status_code == 403  # no anti-forgery header
    assert a.post("/api/attention/ignore", json={"id": "f" * 16}, headers=H).status_code == 404
    assert a.post("/api/attention/ignore", json={"id": iid, "hours": 5}, headers=H).status_code == 422
    assert a.post("/api/attention/ignore", json={"id": iid, "hours": "24"}, headers=H).status_code == 422
    assert a.post("/api/attention/ignore", json={"id": iid, "hours": 1}, headers=H).status_code == 200
    log = a.get("/api/audit").json()
    rec = [r for r in log["records"] if r[1] == "attention.ignored"]
    assert rec and rec[0][2]["by"] == "admin" and rec[0][2]["cause"] == "permission_denied" and log["chain_intact"]
    seen = client(setup, "viewer").get("/api/attention").json()
    assert seen["counts"]["ignored"] == 1 and find(seen, iid)["ignored"] is True
    assert a.post("/api/attention/unignore", json={"id": iid}, headers=H).json() == {"removed": True}
    assert client(setup, "viewer").get("/api/attention").json()["counts"]["ignored"] == 0


def test_an_ignore_survives_a_new_app_on_the_same_database(setup):
    iid = client(setup, "viewer").get("/api/attention").json()["nodes"][0]["issues"][0]["id"]
    assert client(setup, "admin").post("/api/attention/ignore", json={"id": iid}, headers=H).status_code == 200
    out = client(setup, "viewer").get("/api/attention").json()  # a fresh app, as after a restart
    assert find(out, iid)["ignored"] is True


def test_an_ignore_holds_when_the_data_runs_ahead_of_the_wall_clock(tmp_path):
    """A lab core whose events are stamped six months ahead: the API's reference clock is that future."""
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    future = datetime.now(timezone.utc) + timedelta(days=180)
    core = CoreService(db, profile="lab")
    put(core, "edge-a", "edge-a-supervisor", "node.status", future, {"remote_settings": True, "commands_refused": 0})
    put(core, "edge-a", "cam", "sensor.health", future - timedelta(minutes=30),
        {"state": "failed", "error": "PermissionError"})
    put(core, "edge-a", "cam", "sensor.health", future, {"state": "failed", "error": "PermissionError"})
    core.close()
    store = AuthStore(auth)
    for role in ("viewer", "admin"):
        store.set_user(role, PW, role)
    app = create_app(db, auth, profile="lab", secure_cookie=False)
    viewer, admin = client((db, auth), "viewer", app), client((db, auth), "admin", app)
    out = viewer.get("/api/attention").json()
    iid = find_first(out)
    until = admin.post("/api/attention/ignore", json={"id": iid, "hours": 24}, headers=H).json()["ignored_until"]
    assert until > out["generated"]  # the ignore ends 24 h after the report's own time, not after the wall clock
    for _ in range(2):
        seen = viewer.get("/api/attention").json()
        assert find(seen, iid)["ignored"] is True and seen["counts"]["ignored"] == 1
    log = admin.get("/api/audit").json()["records"]
    assert [r for r in log if r[1] == "attention.ignored"]


def find_first(out):
    return next(i["id"] for g in out["nodes"] for i in g["issues"])


def test_several_nodes_silent_together_are_one_server_item_in_the_api(tmp_path):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    now = datetime.now(timezone.utc)
    core = CoreService(db, profile="production")
    for n in ("edge-a", "edge-b", "edge-c"):
        t = now - timedelta(minutes=120)
        put(core, n, f"{n}-supervisor", "node.status", t, {"remote_settings": True, "commands_refused": 0})
        put(core, n, "cam", "sensor.health", t, {"state": "ok"})
    core.close()
    AuthStore(auth).set_user("viewer", PW, "viewer")
    out = client((db, auth), "viewer").get("/api/attention").json()
    assert out["status"] == "attention" and out["checking"] is None
    assert [g["node"] for g in out["nodes"]] == [None]  # one group, for the server
    item = out["nodes"][0]["issues"][0]
    assert item["cause"] == "ingest_silent" and item["node"] is None and "powered" not in item["fix"]
    assert out["nodes"][0]["suppressed"] == 6 and out["counts"]["error"] == 1


def test_the_api_says_checking_after_core_was_away_and_never_clear(tmp_path):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    now = datetime.now(timezone.utc)
    core = CoreService(db, profile="production")
    t = now - timedelta(minutes=5)
    put(core, "edge-a", "edge-a-supervisor", "node.status", t, {"remote_settings": True, "commands_refused": 0})
    core.close()
    AuthStore(auth).set_user("viewer", PW, "viewer")
    from signalweave_core.attention import Attention
    core = CoreService(db, profile="production")
    Attention(core).note_alive(now - timedelta(days=2))  # the list last ran two days ago: core was away
    core.close()
    out = client((db, auth), "viewer").get("/api/attention").json()
    assert out["status"] == "checking" and out["nodes"] == []
    assert out["checking"]["nodes"] == 1 and "cannot yet say" in out["checking"]["text"]


def test_maintenance_routes_roles_bounds_audit_and_the_list(setup):
    base = "/api/attention/maintenance"
    assert client(setup).get(base).status_code == 401
    for role in ("viewer", "operator"):
        c = client(setup, role)
        assert c.get(base).status_code == 200  # a viewer can see
        assert c.post(base, json={"node": "edge-a"}, headers=H).status_code == 403
        assert c.post(base + "/end", json={"node": "edge-a"}, headers=H).status_code == 403
    a = client(setup, "admin")
    assert a.post(base, json={"node": "edge-a"}).status_code == 403  # no anti-forgery header
    for bad in ({}, {"node": 5}, {"node": "x" * 65}, {"node": "edge-a", "sensor": 3}):
        assert a.post(base, json=bad, headers=H).status_code in (404, 422), bad
    for minutes in (14, 1441, "60", True, 1.5):
        assert a.post(base, json={"node": "edge-a", "minutes": minutes}, headers=H).status_code == 422
    assert a.post(base, json={"node": "nope"}, headers=H).status_code == 404
    assert a.post(base, json={"node": "edge-a", "sensor": "nope"}, headers=H).status_code == 404
    got = a.get(base).json()
    assert (got["min_minutes"], got["max_minutes"], got["default_minutes"], got["items"]) == (15, 1440, 240, [])
    until = a.post(base, json={"node": "edge-a", "sensor": "cam", "minutes": 60}, headers=H).json()["until"]
    seen = client(setup, "viewer").get("/api/attention").json()
    assert [i for g in seen["nodes"] for i in g["issues"] if i["node"] == "edge-a"] == []  # held back
    assert seen["maintenance"] == [{"node": "edge-a", "sensor": "cam", "until": until, "by": "admin", "held": 1,
                                    "text": "In maintenance until " + until[:16] + "Z."}]
    assert client(setup, "viewer").get(base).json()["items"][0]["until"] == until
    # ending it brings the failure back, with its own time
    assert a.post(base + "/end", json={"node": "edge-a", "sensor": "cam"}, headers=H).json() == {"removed": True}
    assert a.post(base + "/end", json={"node": "edge-a", "sensor": "cam"}, headers=H).json() == {"removed": False}
    out = client(setup, "viewer").get("/api/attention").json()
    assert out["maintenance"] == [] and [i["cause"] for i in out["nodes"][0]["issues"]] == ["permission_denied"]
    log = a.get("/api/audit").json()
    kinds = [r[1] for r in log["records"] if r[1].startswith("attention.maintenance")]
    assert sorted(kinds) == ["attention.maintenance_ended", "attention.maintenance_started"] and log["chain_intact"]


def test_forgetting_a_node_is_for_admins_and_refused_while_it_reports(setup):
    head = {"X-SignalWeave": "1"}
    assert client(setup, "operator").post("/api/nodes/forget", json={"node": "n1"}, headers=head).status_code == 403
    admin = client(setup, "admin")
    assert admin.post("/api/nodes/forget", json={"node": "nobody"}, headers=head).status_code == 404
    assert admin.post("/api/nodes/forget", json={"node": 7}, headers=head).status_code == 422
    assert admin.get("/api/nodes/forgotten").json() == []
