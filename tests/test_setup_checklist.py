"""The setup checklist: each step from stored data, the exact next command, no access granted. Synthetic data only;
events marked as real here are made up by the test."""
import json
import shlex
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService
from signalweave_core import checklist as cl
from signalweave_core import privacy_surface as ps
from signalweave_core.walktest import WALK_SECONDS, WalkTests
from signalweave_edge import firstrun
from signalweave_events import make_event
from signalweave_sim import Scenario, run_scenario

NOW = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
UTC = ZoneInfo("UTC")
PW = "correct horse battery"
H = {"x-signalweave": "1"}
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9, 0.1, 0.9]
_n = [0]


@pytest.fixture
def core():
    c = CoreService(":memory:")
    yield c
    c.close()


def put(core, sensor, kind, meta, *, node="porch", at=NOW, synthetic=False, zone=None):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at, adapter="a", synthetic=synthetic,
                   event_id=f"setup-{_n[0]:08d}", metadata=meta, zone=zone)
    assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"


def camera(core, node="porch", at=NOW, synthetic=False, state="ok"):
    put(core, f"{node}-cam", "sensor.adapter", {"adapter": "camera", "version": "1.0", "synthetic": synthetic,
        "requires_hardware": True, "vision_events": True}, node=node, at=at, synthetic=synthetic)
    put(core, f"{node}-cam", "sensor.health", {"state": state}, node=node, at=at, synthetic=synthetic)


def zones(core, node="porch", at=NOW):
    put(core, f"{node}-cam", "sensor.zones", {"polygon": SQUARE}, node=node, at=at, zone="Drive")


def walk(core, node="porch", at=NOW):
    WalkTests(core).start(node, f"{node}-cam", ["Drive"], at, "ann")
    return at + timedelta(seconds=WALK_SECONDS)


def got(core, at=NOW, tz=UTC):
    out = cl.checklist(core, at, tz)
    return {s["id"]: s["done"] for s in out["steps"]}, out["next"], out


def test_an_empty_server_asks_for_a_node(core):
    steps, step, out = got(core)
    assert steps == {"node": False, "real_sensor": False, "zones": False, "walk_test": False, "retention": False,
                     "simulated_data": True}
    assert step["step"] == "node" and not out["complete"] and out["cameras"] == []
    assert step["command"].startswith("python -m signalweave_edge.firstrun init ")


@pytest.fixture(scope="module")
def simulated(tmp_path_factory):
    db = str(tmp_path_factory.mktemp("setup") / "core.db")
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    run_scenario(Scenario(days=1, start=end - timedelta(days=1), end=end, tick_s=600, period_s=600,
                          db_path=db)).core.close()
    return db


def test_a_simulated_server_has_a_node_and_nothing_else(simulated):
    core = CoreService(simulated)
    steps, step, out = got(core, datetime.now(timezone.utc))
    core.close()
    assert steps == {"node": True, "real_sensor": False, "zones": False, "walk_test": False, "retention": False,
                     "simulated_data": False}  # its camera reports zones, but nobody drew them
    assert step["step"] == "real_sensor" and step["command"] == (
        "python -m signalweave_edge.firstrun use cam camera --config ~/sw-edge/edge.toml") and "node-a" in step["text"]
    assert out["cameras"] == []


def test_each_step_of_a_real_install_in_turn_until_it_is_complete(core):
    put(core, "porch-cam", "vision.vehicle.entered", {"track_id": "t1"}, at=NOW - timedelta(days=3), synthetic=True)
    camera(core)
    steps, step, _ = got(core)
    assert steps["real_sensor"] and not steps["zones"] and step["step"] == "zones"
    assert "porch/porch-cam" in step["text"] and step["view"] == "Overview" and step["command"] is None
    zones(core)
    steps, step, _ = got(core)
    assert steps["zones"] and step["step"] == "walk_test"
    done = walk(core)
    assert got(core, done - timedelta(seconds=5))[1]["step"] == "walk_test"  # it is still running
    steps, step, _ = got(core, done)
    assert steps["walk_test"] and step["step"] == "retention" and step["view"] == "Admin"
    ps.set_retention_level(core, "standard", done, "ann")  # the default, but now chosen
    steps, step, _ = got(core, done)
    assert steps["retention"] and step["step"] == "simulated_data"
    assert "1 simulated event " in step["text"] and "from 2026-02-27 until 2026-02-28" in step["text"]
    assert "also deletes" not in step["text"]
    core.delete_events(done, "ann", since="2026-02-27T00:00:00Z", until="2026-02-28T00:00:00Z")
    steps, step, out = got(core, done)
    assert out["complete"] and step is None and all(steps.values())
    # a week later the walk's result is gone and the camera has been silent for hours: still set up
    assert got(core, done + timedelta(days=5))[2]["complete"]


def test_the_days_named_for_the_simulated_data_hold_all_of_it_in_the_time_zone_shown(core):
    zone = ZoneInfo("America/New_York")
    ps.set_retention_level(core, "standard", NOW, "ann")
    put(core, "porch-gps", "gps.fix", {"fix": "3d"})
    for at in (datetime(2026, 2, 27, 3, tzinfo=timezone.utc), datetime(2026, 2, 28, 4, 59, tzinfo=timezone.utc)):
        put(core, "porch-wx", "weather.observation", {"temp_c": 1.0}, at=at, synthetic=True)
    put(core, "porch-gps", "gps.fix", {"fix": "3d"}, at=datetime(2026, 2, 26, 6, tzinfo=timezone.utc))
    put(core, "porch-gps", "gps.fix", {"fix": "3d"}, at=datetime(2026, 2, 28, 6, tzinfo=timezone.utc))  # the day after
    text = got(core, tz=zone)[1]["text"]
    assert "from 2026-02-26 until 2026-02-28" in text and "also deletes the 1 real event of those days" in text


def test_a_live_simulated_sensor_is_switched_or_removed_first(core):
    ps.set_retention_level(core, "standard", NOW, "ann")
    put(core, "porch-gps", "gps.fix", {"fix": "3d"})
    put(core, "porch-wx", "weather.observation", {"temp_c": 1.0}, synthetic=True)
    steps, step, _ = got(core)
    assert "zones" not in steps and "walk_test" not in steps  # a real sensor and no real camera: nothing to draw
    assert step["command"] == "python -m signalweave_edge.firstrun remove wx --config ~/sw-edge/edge.toml"
    put(core, "porch-sdr", "rf.band_power", {"band": "ism_433", "power_dbm": -80, "noise_floor_dbm": -90,
                                             "occupancy": 0.1}, synthetic=True)
    assert got(core)[1]["command"] == "python -m signalweave_edge.firstrun use sdr sdr --config ~/sw-edge/edge.toml"


@pytest.mark.parametrize("state", ["failed", "disabled"])
def test_a_real_sensor_that_never_worked_is_not_done(core, state):
    camera(core, state=state)
    steps, step, _ = got(core)
    assert not steps["real_sensor"] and step["command"] is None and "Needs attention" in step["text"]


def test_every_real_camera_needs_its_zones_and_its_walk(core):
    camera(core)
    camera(core, node="yard")
    zones(core)
    steps, step, out = got(core)
    assert not steps["zones"] and "yard/yard-cam" in step["text"]
    assert [(k["node_id"], k["zones"]) for k in out["cameras"]] == [("porch", True), ("yard", False)]
    zones(core, node="yard")
    at = walk(core)
    steps, step, _ = got(core, at)
    assert not steps["walk_test"] and "yard/yard-cam" in step["text"]


def test_zones_a_camera_no_longer_reports_do_not_count(core):
    camera(core, at=NOW - timedelta(minutes=90))
    zones(core, at=NOW - timedelta(minutes=90))
    assert got(core)[0]["zones"]
    camera(core)  # described again, now without zones
    assert not got(core)[0]["zones"]


def test_a_node_that_takes_no_settings_is_told_where_zones_go(core):
    camera(core)
    put(core, "porch-supervisor", "node.status", {"remote_settings": False, "commands_refused": 0})
    step = got(core)[1]
    assert step["step"] == "zones" and "edge.toml" in step["text"] and step["view"] is None


def test_a_walk_with_a_simulated_camera_does_not_count_for_the_real_one(core):
    camera(core, synthetic=True, at=NOW - timedelta(hours=2))
    walk(core, at=NOW - timedelta(hours=1))
    camera(core)
    zones(core)
    assert got(core)[1]["step"] == "walk_test"


def test_a_forgotten_node_is_not_a_connected_one(core):
    from signalweave_core.attention import Attention
    camera(core, at=NOW - timedelta(days=1))
    Attention(core).forget("porch", NOW, "ann", NOW)
    steps, step, out = got(core)
    assert not steps["node"] and step["step"] == "node" and out["cameras"] == []


def test_the_commands_are_ones_the_edge_accepts(tmp_path, monkeypatch, capsys):
    """Every command the checklist can give is run against a first-run file, by the edge's own parser."""
    assert cl.REAL_TYPE == firstrun.REAL_TYPE
    path = tmp_path / "edge.toml"
    monkeypatch.setattr(cl, "CONFIG", str(path))
    for rest in ("init --node-id node-1", "status", *(f"use {s} {t}" for s, t in cl.REAL_TYPE.items()), "remove wx"):
        words = shlex.split(cl._firstrun(rest))
        assert words[:3] == ["python", "-m", "signalweave_edge.firstrun"]
        assert firstrun.main(words[3:]) == 0, capsys.readouterr().err
    assert not any(s["simulated"] for s in firstrun.sensors(path.read_text()))


def client(tmp_path, role):
    store = AuthStore(str(tmp_path / "auth.db"))
    store.set_user(role, PW, role)
    c = TestClient(create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False),
                   base_url="http://localhost")
    assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def test_the_route_is_for_admins_and_changes_nothing(tmp_path):
    core = CoreService(str(tmp_path / "core.db"))
    now = datetime.now(timezone.utc)
    put(core, "porch-wx", "weather.observation", {"temp_c": 1.0}, at=now, synthetic=True)
    for role in ("viewer", "operator"):
        assert client(tmp_path, role).get("/api/setup").status_code == 403
    admin = client(tmp_path, "admin")

    def dump():
        return list(core.db.execute("SELECT kind, detail FROM audit")), list(core.db.execute("SELECT * FROM settings"))
    before = dump()
    out = admin.get("/api/setup?tz=America/New_York").json()
    assert out["next"]["step"] == "real_sensor" and dump() == before
    assert admin.get("/api/setup?tz=Nope").status_code == 422
    assert admin.post("/api/setup", headers=H).status_code == 405
    core.close()


def test_the_command_to_set_up_a_detector_is_only_told_to_an_admin(tmp_path):
    core = CoreService(str(tmp_path / "core.db"))
    now = datetime.now(timezone.utc)
    put(core, "porch-cam", "sensor.adapter", {"adapter": "camera", "synthetic": False, "vision_events": True,
                                              "vehicle_events": False}, at=now)
    core.close()
    for role in ("viewer", "operator", "admin"):
        c = client(tmp_path, role)
        said = c.get("/api/digest").json()["lines"] + [f["text"] for f in c.get("/api/progress").json()["features"]]
        assert len(said) == 4
        assert all(("firstrun" in t) == (role == "admin") for t in said), role
        assert all("An admin can set up" in t for t in said) == (role != "admin"), role
