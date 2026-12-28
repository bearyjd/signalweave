"""Zone presets and the guided walk test (camera-setup-4, -1). Synthetic events only; experimental setup aid."""
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_core.attention import TEXT
from signalweave_core.walktest import KEEP_SECONDS, MAYBE_PARTLY, WALK_SECONDS, ZONE_EMPTY, WalkTests
from signalweave_events import make_event
from signalweave_events.commands import _zone_ok, validate_settings
from signalweave_events.zone_presets import ZONE_PRESETS

PW = "correct horse battery"
H = {"x-signalweave": "1"}
_n = [0]
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9, 0.1, 0.9]


def put(core, node, sensor, kind, when, meta, zone=None, at=None):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"wt-{_n[0]:08d}", metadata=meta, zone=zone)
    assert core.ingest(json.dumps(e.to_dict()), at or when) == "accepted"


def seen(core, node, sensor, zone, when, at=None):
    put(core, node, sensor, "vision.person.entered", when, {"track_id": f"t{_n[0]}", "direction": "inbound"}, zone, at)


def camera(core, now, zones=("Driveway", "Porch"), node="edge-a", sensor="edge-a-cam"):
    for z in zones:
        put(core, node, sensor, "sensor.zones", now, {"polygon": SQUARE}, z)


def test_presets_are_a_closed_list_that_the_node_would_accept():
    assert set(ZONE_PRESETS) == {"Driveway", "Porch", "Yard", "Street edge", "Gate"}
    for name, poly in ZONE_PRESETS.items():
        assert _zone_ok({"name": name, "polygon": poly}), name
        assert all(0 <= v <= 1 for p in poly for v in p)
    assert validate_settings({"zones": {"cam": [{"name": n, "polygon": p} for n, p in ZONE_PRESETS.items()]}}) is None


def test_zone_seen_only_when_the_camera_reports_an_event_in_it_during_the_test():
    core, now = CoreService(), datetime.now(timezone.utc)
    camera(core, now)
    seen(core, "edge-a", "edge-a-cam", "Driveway", now - timedelta(seconds=30), now - timedelta(seconds=30))  # before
    w = WalkTests(core)
    w.start("edge-a", "edge-a-cam", ["Driveway", "Porch"], now, "admin")
    rep = {("edge-a", "edge-a-cam"): ["Driveway", "Porch"]}
    r = w.results(now, rep)[0]
    assert r["state"] == "running" and [(z["zone"], z["seen"], z["count"]) for z in r["zones"]] == \
        [("Driveway", False, 0), ("Porch", False, 0)]
    seen(core, "edge-a", "edge-a-cam", "Porch", now, now + timedelta(seconds=5))
    seen(core, "edge-a", "edge-a-cam", "Porch", now, now + timedelta(seconds=6))
    seen(core, "edge-b", "edge-a-cam", "Driveway", now, now + timedelta(seconds=7))  # another node's camera
    r = w.results(now + timedelta(seconds=10), rep)[0]
    assert {z["zone"]: (z["seen"], z["count"], z["text"]) for z in r["zones"]} == {
        # this camera sends no health reports: its events show that it ran, not that it watched all the time
        "Driveway": (False, 0, f"Not seen yet. {MAYBE_PARTLY}"), "Porch": (True, 2, "Seen")}
    assert r["simulated"] is True and r["experimental"] is True and "does not measure" in r["note"]
    assert set(r) == {"node_id", "sensor_id", "state", "started", "by", "seconds_left", "zones", "simulated", "view",
                      "note", "experimental"}


def test_a_finished_test_uses_the_needs_attention_wording_for_a_silent_zone_and_ignores_late_events():
    core, now = CoreService(), datetime.now(timezone.utc)
    w = WalkTests(core)
    w.start("n", "c", ["A", "B"], now, "admin")
    rep = {("n", "c"): ["A", "B"]}
    seen(core, "n", "c", "A", now, now + timedelta(seconds=20))
    seen(core, "n", "c", "B", now, now + timedelta(seconds=WALK_SECONDS + 5))  # after the window
    r = w.results(now + timedelta(seconds=WALK_SECONDS + 10), rep)[0]
    assert r["state"] == "finished" and r["seconds_left"] == 0
    a, b = r["zones"]
    assert a["seen"] and "what" not in a
    # the camera is alive (zone A saw something): the cause is the zone or the walk, never "gone quiet"
    assert not b["seen"] and (b["what"], b["fix"]) == ZONE_EMPTY
    assert "gone quiet" not in json.dumps(r) and "edge service" not in json.dumps(r)


def test_when_every_zone_stays_empty_the_camera_may_be_quiet_and_says_so_with_the_needs_attention_wording():
    core, now = CoreService(), datetime.now(timezone.utc)
    put(core, "n", "c", "sensor.health", now - timedelta(minutes=1), {"state": "ok"})  # it reports, and sees nothing
    w = WalkTests(core)
    w.start("n", "c", ["A", "B"], now, "admin")
    r = w.results(now + timedelta(seconds=WALK_SECONDS + 10), {("n", "c"): ["A", "B"]})[0]
    assert [(z["what"], z["fix"]) for z in r["zones"]] == [(TEXT["no_data"][1], TEXT["no_data"][2])] * 2


def test_replayed_old_events_arriving_during_the_test_do_not_mark_a_zone_seen():
    core, now = CoreService(), datetime.now(timezone.utc)
    w = WalkTests(core)
    w.start("n", "c", ["A", "B"], now, "admin")
    seen(core, "n", "c", "A", now - timedelta(days=1), now + timedelta(seconds=5))  # a spool flush after a reconnect
    seen(core, "n", "c", "B", now - timedelta(seconds=30), now + timedelta(seconds=6))  # a little delivery lag: fine
    a, b = w.results(now + timedelta(seconds=10), {("n", "c"): ["A", "B"]})[0]["zones"]
    assert (a["seen"], a["count"]) == (False, 0) and (b["seen"], b["count"]) == (True, 1)


def test_masked_or_removed_zone_is_never_shown_and_unknown_zone_events_are_not_counted():
    core, now = CoreService(), datetime.now(timezone.utc)
    w = WalkTests(core)
    w.start("n", "c", ["A", "B"], now, "admin")
    seen(core, "n", "c", "B", now, now + timedelta(seconds=3))
    seen(core, "n", "c", "Masked", now, now + timedelta(seconds=3))
    r = w.results(now, {("n", "c"): ["A"]})[0]  # B was masked or removed after the start
    assert [z["zone"] for z in r["zones"]] == ["A"]
    assert "Masked" not in json.dumps(r) and "B" not in json.dumps(r["zones"])
    assert w.results(now, {})[0]["zones"] == []


def test_stop_ends_it_and_later_events_do_not_count_and_a_second_stop_is_false():
    core, now = CoreService(), datetime.now(timezone.utc)
    w = WalkTests(core)
    w.start("n", "c", ["A"], now, "admin")
    seen(core, "n", "c", "A", now, now + timedelta(seconds=1))
    assert w.stop("n", "c", now + timedelta(seconds=2), "admin") is True
    seen(core, "n", "c", "A", now, now + timedelta(seconds=3))
    r = w.results(now + timedelta(seconds=4), {("n", "c"): ["A"]})[0]
    assert r["state"] == "finished" and r["zones"][0]["count"] == 1
    assert w.stop("n", "c", now + timedelta(seconds=5), "admin") is False
    assert w.stop("n", "nothing", now, "admin") is False
    kinds = [k for _, k, _ in core.audit_log()]
    assert kinds.count("walktest.started") == 1 and kinds.count("walktest.stopped") == 1


def test_clock_steps_a_node_clock_never_decides_and_core_clock_back_step_ends_it_safely():
    core, now = CoreService(), datetime.now(timezone.utc)
    w = WalkTests(core)
    w.start("n", "c", ["A"], now, "admin")
    # a node clock hours ahead is still this walk (core defers only the far future); one hours behind is a replay
    seen(core, "n", "c", "A", now - timedelta(hours=9), now + timedelta(seconds=9))
    assert w.results(now + timedelta(seconds=10), {("n", "c"): ["A"]})[0]["zones"][0]["seen"] is False
    seen(core, "n", "c", "A", now + timedelta(minutes=30), now + timedelta(seconds=10))
    assert w.results(now + timedelta(seconds=11), {("n", "c"): ["A"]})[0]["zones"][0]["seen"] is True
    # core's clock stepped back an hour: the test is over (unknown age), never running for another hour
    r = w.results(now - timedelta(hours=1), {("n", "c"): ["A"]})
    assert r == [] or r[0]["state"] == "finished"
    # a long downtime of core (a gap forward): over; a day later the result is dropped
    assert w.results(now + timedelta(hours=2), {("n", "c"): ["A"]})[0]["state"] == "finished"
    assert w.results(now + timedelta(seconds=KEEP_SECONDS + 1), {("n", "c"): ["A"]}) == []


def test_state_survives_a_new_core_on_the_same_database(tmp_path):
    db, now = str(tmp_path / "c.db"), datetime.now(timezone.utc)
    core = CoreService(db)
    WalkTests(core).start("n", "c", ["A"], now, "admin")
    seen(core, "n", "c", "A", now, now + timedelta(seconds=2))
    core.close()
    core = CoreService(db)
    r = WalkTests(core).results(now + timedelta(seconds=5), {("n", "c"): ["A"]})[0]
    assert r["state"] == "running" and r["zones"][0]["count"] == 1
    with pytest.raises(ValueError):
        WalkTests(core).start("n", "c", [], now, "admin")


@pytest.fixture
def setup(tmp_path):
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    core = CoreService(db, profile="production")
    camera(core, datetime.now(timezone.utc))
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


def test_routes_need_a_session_viewers_are_refused_and_only_admin_starts_or_stops(setup):
    cam = {"node": "edge-a", "sensor": "edge-a-cam"}
    for path in ("/api/walktests", "/api/zones/presets"):
        assert client(setup).get(path).status_code == 401
        assert client(setup, "viewer").get(path).status_code == 403
        assert client(setup, "operator").get(path).status_code == 200
    for role in ("viewer", "operator"):
        c = client(setup, role)
        assert c.post("/api/walktests", json=cam, headers=H).status_code == 403
        assert c.post("/api/walktests/stop", json=cam, headers=H).status_code == 403
    a = client(setup, "admin")
    assert a.post("/api/walktests", json=cam).status_code == 403  # no anti-forgery header
    assert a.post("/api/walktests", json={"node": "edge-a"}, headers=H).status_code == 422
    assert a.post("/api/walktests", json={"node": "edge-a", "sensor": "nope"}, headers=H).status_code == 404
    out = a.post("/api/walktests", json=cam, headers=H).json()
    assert out["tests"][0]["state"] == "running" and [z["zone"] for z in out["tests"][0]["zones"]] == \
        ["Driveway", "Porch"]
    assert client(setup, "operator").get("/api/walktests").json()["tests"][0]["by"] == "admin"
    assert a.post("/api/walktests/stop", json=cam, headers=H).json() == {"stopped": True}
    assert a.get("/api/walktests").json()["tests"][0]["state"] == "finished"
    presets = a.get("/api/zones/presets").json()
    assert [p["name"] for p in presets] == list(ZONE_PRESETS)


def test_the_response_carries_nothing_but_fixed_text_counts_and_zone_names(setup):
    a = client(setup, "admin")
    a.post("/api/walktests", json={"node": "edge-a", "sensor": "edge-a-cam"}, headers=H)
    text = json.dumps(a.get("/api/walktests").json())
    for banned in ("image", "face", "track", "plate", "mac", "bssid"):
        assert banned not in text.lower(), banned


def test_every_write_lock_name_is_registered_for_postgresql():
    """PgStorage.begin_write looks the name up in LOCKS: a name missing there is a KeyError (500) on PostgreSQL only.
    Read as text: psycopg is an optional extra."""
    import re
    from pathlib import Path

    import signalweave_core
    root = Path(signalweave_core.__file__).parent
    used = {m for p in root.glob("*.py") for m in re.findall(r"begin_write\(\"(\w+)\"\)", p.read_text())}
    locks = re.search(r"LOCKS = \{(.*?)\}", (root / "storage_pg.py").read_text(), re.S).group(1)
    registered = set(re.findall(r"\"(\w+)\":", locks))
    assert used and used <= registered, sorted(used - registered)
