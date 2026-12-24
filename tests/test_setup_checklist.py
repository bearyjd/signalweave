"""The setup checklist: each step from stored data, the exact next command, no access granted. Synthetic data only;
events marked as real here are made up by the test."""
import json
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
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


def describe(core, sensor, adapter, *, at=NOW, synthetic=False, **more):
    put(core, f"porch-{sensor}", "sensor.adapter", {"adapter": adapter, "synthetic": synthetic, **more}, at=at,
        synthetic=synthetic)


READINGS = {"sim-vision": ("vision.motion.detected", {"area_fraction": 0.1}), "sim-gps": ("gps.fix", {"fix": "3d"}),
            "sim-sdr": ("rf.band_power", {"band": "ism_433", "power_dbm": -80, "noise_floor_dbm": -90,
                                          "occupancy": 0.1}),
            "sim-weather": ("weather.observation", {"temp_c": 1.0})}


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
    assert step["command"].startswith("python3 scripts/pi_deploy.py --node ")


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
        "python3 scripts/pi_deploy.py sensor use cam camera --node node-a --host user@pi") and "node-a" in step["text"]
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
    assert "Still stored: 1 simulated event." in step["text"] and "from 2026-02-27 until 2026-02-28" in step["text"]
    assert "Delete simulated events only" in step["text"]
    core.delete_events(done, "ann", since="2026-02-27T00:00:00Z", until="2026-02-28T00:00:00Z")
    steps, step, out = got(core, done)
    assert out["complete"] and step is None and all(steps.values())
    # a week later the walk's result is gone and the camera has been silent for hours: still set up
    assert got(core, done + timedelta(days=5))[2]["complete"]


def test_following_the_last_step_on_the_day_of_the_set_up_undoes_no_other_step(core):
    """The days named end after today, so they hold what the real sensors have said about themselves too."""
    morning = NOW - timedelta(hours=3)
    camera(core, at=morning, synthetic=True)
    put(core, "porch-cam", "vision.vehicle.entered", {"track_id": "t1"}, at=morning, synthetic=True)
    camera(core)
    zones(core)
    put(core, "porch-supervisor", "node.status", {"remote_settings": True, "commands_refused": 0})
    now = walk(core)
    ps.set_retention_level(core, "standard", now, "ann")
    before, step, _ = got(core, now)
    assert step["step"] == "simulated_data" and "from 2026-03-02 until 2026-03-03" in step["text"]
    assert [s for s, done in before.items() if not done] == ["simulated_data"]
    adapters = core.latest_sensor_adapters()
    assert adapters
    assert core.delete_events(now, "ann", since="2026-03-02T00:00:00Z", until="2026-03-03T00:00:00Z",
                              simulated_only=True) == 3
    steps, _, out = got(core, now)
    assert out["complete"] and all(steps.values()), steps
    assert core.latest_sensor_adapters() == adapters and core.node_status(now)
    assert out["cameras"] == [{"node_id": "porch", "sensor_id": "porch-cam", "zones": True}]
    assert core.audit_log()[-1][1:] == ("data.deleted", {
        "by": "ann", "since": "2026-03-02T00:00:00Z", "until": "2026-03-03T00:00:00Z", "prefix": False, "removed": 3,
        "simulated_only": True}) and core.verify_audit()


def test_the_days_named_for_the_simulated_data_hold_all_of_it_in_the_time_zone_shown(core):
    zone = ZoneInfo("America/New_York")
    ps.set_retention_level(core, "standard", NOW, "ann")
    put(core, "porch-gps", "gps.fix", {"fix": "3d"})
    for at in (datetime(2026, 2, 27, 3, tzinfo=timezone.utc), datetime(2026, 2, 28, 4, 59, tzinfo=timezone.utc)):
        put(core, "porch-wx", "weather.observation", {"temp_c": 1.0}, at=at, synthetic=True)
    put(core, "porch-gps", "gps.fix", {"fix": "3d"}, at=datetime(2026, 2, 26, 6, tzinfo=timezone.utc))
    put(core, "porch-gps", "gps.fix", {"fix": "3d"}, at=datetime(2026, 2, 28, 6, tzinfo=timezone.utc))  # the day after
    text = got(core, tz=zone)[1]["text"]
    assert "from 2026-02-26 until 2026-02-28" in text


def test_a_live_simulated_sensor_is_switched_or_removed_first(core):
    ps.set_retention_level(core, "standard", NOW, "ann")
    put(core, "porch-gps", "gps.fix", {"fix": "3d"})
    put(core, "porch-wx", "weather.observation", {"temp_c": 1.0}, synthetic=True)
    steps, step, _ = got(core)
    assert "zones" not in steps and "walk_test" not in steps  # a real sensor and no real camera: nothing to draw
    assert step["command"] == "python3 scripts/pi_deploy.py sensor remove wx --node porch --host user@pi"
    put(core, "porch-sdr", "rf.band_power", {"band": "ism_433", "power_dbm": -80, "noise_floor_dbm": -90,
                                             "occupancy": 0.1}, synthetic=True)
    assert got(core)[1]["command"] == "python3 scripts/pi_deploy.py sensor use sdr sdr --node porch --host user@pi"


def health(core, state, at=NOW, **more):
    put(core, "porch-cam", "sensor.health", {"state": state, **more}, at=at)


@pytest.mark.parametrize("state, said, view", [
    ("degraded", "see Needs attention", None), ("failed", "see Needs attention", None),
    ("disabled", "is switched off and has not delivered anything yet", "Admin")])
def test_a_real_sensor_that_never_worked_is_not_done(core, state, said, view):
    """`ok` with `started` is what a camera sends on its first poll, before it has a picture. `degraded` is what a node
    sends after one failed poll."""
    camera(core, at=NOW - timedelta(minutes=20), synthetic=True)  # what the simulated one before it sent proves nothing
    put(core, "porch-cam", "vision.motion.detected", {"area_fraction": 0.1}, at=NOW - timedelta(minutes=19),
        synthetic=True)
    describe(core, "cam", "camera", vision_events=True)
    health(core, "ok", at=NOW - timedelta(minutes=10), started=True)
    health(core, state)
    zones(core)  # reported from its settings, also by a camera that is dead
    steps, step, _ = got(core)
    assert not steps["real_sensor"] and step["step"] == "real_sensor" and step["command"] is None
    assert "The real sensor cam on porch" in step["text"] and said in step["text"] and step["view"] == view


def test_a_privacy_drop_is_no_reading(core):
    camera(core, state="failed")
    e = make_event(sensor_id="porch-cam", node_id="porch", event_type="audit.privacy_drop", when=NOW, stage="audit",
                   adapter="a", synthetic=False, event_id="setup-drop-0001", metadata={"reason": "invalid_label"})
    assert core.ingest(json.dumps(e.to_dict()), NOW) == "accepted"
    assert not got(core)[0]["real_sensor"]


@pytest.mark.parametrize("before", ["reading", "ok", "recovered"])
@pytest.mark.parametrize("state", ["degraded", "failed", "disabled"])
def test_an_outage_or_switching_it_off_does_not_reopen_a_finished_checklist(core, before, state):
    then = NOW - timedelta(days=30)
    put(core, "porch-cam", "sensor.adapter", {"adapter": "camera", "synthetic": False, "vision_events": True}, at=then)
    health(core, "ok", at=then, started=True)
    if before == "reading":
        put(core, "porch-cam", "vision.motion.detected", {"area_fraction": 0.1}, at=then)
    else:
        health(core, before, at=then + timedelta(minutes=5))
    zones(core, at=then)
    done = walk(core, at=then)
    ps.set_retention_level(core, "standard", done, "ann")
    assert got(core, done)[2]["complete"]
    describe(core, "cam", "camera", vision_events=True)  # it still describes itself, with its zones
    zones(core)
    health(core, state)
    steps, step, out = got(core)
    assert out["complete"] and step is None and steps["real_sensor"]


@pytest.mark.parametrize("started", [False, True])
def test_a_real_sensor_that_was_just_switched_on_is_given_time(core, started):
    """The newest description decides what is real: the readings stored so far are still the simulated ones."""
    put(core, "porch-gps", "gps.fix", {"fix": "3d"}, at=NOW - timedelta(minutes=2), synthetic=True)
    describe(core, "gps", "gpsd")
    if started:
        put(core, "porch-gps", "sensor.health", {"state": "ok", "started": True})
    step = got(core)[1]
    assert step["step"] == "real_sensor" and step["command"] is None and "several minutes" in step["text"]
    assert "gps on porch" in step["text"]
    # nothing more came: its silence is now something the attention list explains
    if started:
        assert "see Needs attention" in got(core, NOW + timedelta(minutes=16))[1]["text"]
    put(core, "porch-gps", "gps.fix", {"fix": "none"}, at=NOW + timedelta(minutes=1))
    assert got(core, NOW + timedelta(minutes=1))[0]["real_sensor"]


def test_a_real_sensor_that_has_only_described_itself_has_not_reported(core):
    describe(core, "gps", "gpsd")
    steps, step, _ = got(core)
    assert steps["node"] and not steps["real_sensor"] and "The real sensor gps on porch" in step["text"]


@pytest.mark.parametrize("sensor, adapter, more, command", [
    ("back-cam", "sim-vision", {"vision_events": True}, "use back-cam camera"),
    ("antenna", "sim-sdr", {}, "use antenna sdr"), ("position", "sim-gps", {}, "use position gpsd"),
    ("gps", "sim-weather", {}, "remove gps")])
def test_a_simulated_sensor_is_judged_by_what_it_is_and_not_by_its_id(core, sensor, adapter, more, command):
    kind, reading = READINGS[adapter]
    describe(core, sensor, adapter, synthetic=True, **more)
    put(core, f"porch-{sensor}", kind, reading, synthetic=True)
    wanted = f"python3 scripts/pi_deploy.py sensor {command} --node porch --host user@pi"
    if command.startswith("use"):  # as the first real sensor
        assert got(core)[1]["command"] == wanted
    else:
        assert got(core)[1]["command"].startswith("python3 scripts/pi_deploy.py sensor list ")
    ps.set_retention_level(core, "standard", NOW, "ann")
    put(core, "porch-contact", "contact.state", {"name": "gate", "open": True})
    step = got(core)[1]
    assert step["step"] == "simulated_data" and step["command"] == wanted and "--set" not in step["text"]


def test_a_second_camera_is_told_to_use_its_own_device(core):
    camera(core)
    zones(core)
    at = walk(core)
    ps.set_retention_level(core, "standard", at, "ann")
    describe(core, "back-cam", "sim-vision", synthetic=True, vision_events=True)
    put(core, "porch-back-cam", "vision.motion.detected", {"area_fraction": 0.1}, synthetic=True)
    step = got(core, at)[1]
    assert step["step"] == "simulated_data" and "add --set source=1" in step["text"]
    assert " use back-cam camera " in step["command"]


def test_a_sensor_that_was_switched_is_no_longer_called_simulated(core):
    ps.set_retention_level(core, "standard", NOW, "ann")
    put(core, "porch-sdr", "contact.state", {"name": "gate", "open": True}, at=NOW - timedelta(hours=1))
    put(core, "porch-gps", "gps.fix", {"fix": "3d"}, at=NOW - timedelta(minutes=2), synthetic=True)
    assert " use gps gpsd " in got(core)[1]["command"]
    describe(core, "gps", "gpsd")
    assert "Still stored: 1 simulated event." in got(core)[1]["text"]


def test_the_simulated_adapters_have_the_names_the_checklist_knows():
    from signalweave_edge.config import _registry
    names = {kind: _registry()[kind](sid, "n", dict(more)).adapter_name for kind, sid, more in firstrun.SIMULATED}
    assert set(names.values()) == {*cl.REAL_FOR, names["sim-weather"]}
    assert set(cl.REAL_FOR.values()) == set(cl.REAL_TYPE.values())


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
    put(core, "porch-cam", "vision.motion.detected", {"area_fraction": 0.1}, at=NOW - timedelta(days=1))
    Attention(core).forget("porch", NOW, "ann", NOW)
    steps, step, out = got(core)
    assert not steps["node"] and step["step"] == "node" and out["cameras"] == []
    put(core, "yard-gps", "gps.fix", {"fix": "3d"}, node="yard", synthetic=True)
    steps, step, _ = got(core)
    assert not steps["real_sensor"]  # what the forgotten node delivered does not count for another one
    assert "Every sensor is simulated" in step["text"] and "yard" in step["text"]


def test_the_commands_are_ones_that_work(tmp_path, monkeypatch, capsys):
    """Every command the checklist can give is read by the deploy script, its sensor part by the edge's own."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import pi_deploy
    assert cl.REAL_TYPE == firstrun.REAL_TYPE
    path = tmp_path / "edge.toml"
    assert firstrun.main(["init", "--node-id", "porch", "--config", str(path)]) == 0
    for rest in ("list", *(f"use {s} {t}" for s, t in cl.REAL_TYPE.items()), "remove wx"):
        words = shlex.split(cl._sensor("porch", rest))
        assert words[:2] == ["python3", "scripts/pi_deploy.py"]
        args = pi_deploy.parser().parse_intermixed_args(words[2:])
        assert (args.action, args.node, args.host) == ("sensor", "porch", cl.PI) and pi_deploy.HOST.fullmatch(args.host)
        given = ["status"] if args.words == ["list"] else args.words
        assert firstrun.main([*given, "--config", str(path)]) == 0, capsys.readouterr().err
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
        assert all(("pi_deploy.py sensor use" in t) == (role == "admin") for t in said), role
        assert all("An admin can set up" in t for t in said) == (role != "admin"), role


def test_a_node_that_described_no_sensor(core):
    put(core, "porch-supervisor", "node.status", {"remote_settings": False, "commands_refused": 0})
    core.db.execute("DELETE FROM events WHERE event_type LIKE 'sensor.%'")
    step = got(core)[1]
    assert step["step"] == "real_sensor"
    assert step["command"] == "python3 scripts/pi_deploy.py sensor list --host user@pi"


def test_the_last_simulated_sensor_of_a_node_is_not_removed_alone(core):
    now = datetime.now(timezone.utc)
    put(core, "shed-gps", "gps.fix", {"fix": "3d"}, node="shed")
    put(core, "porch-wx", "sensor.adapter", {"adapter": "sim-weather", "synthetic": True}, at=now, synthetic=True)
    put(core, "porch-wx", "weather.observation", {"temp_c": 1.0}, at=now, synthetic=True)
    core.set_retention({"standard": 30}, now, "ann")
    step = got(core)[1]
    assert step["step"] == "simulated_data"
    assert step["command"] == "python3 scripts/pi_deploy.py sensor list --node porch --host user@pi"


# -- choices that a node offers (ADR-0031) -------------------------------------------------------------
def offer(core, sensor, *choices, at=NOW, synthetic=True, fallback=None):
    for name, adapter in choices:
        put(core, f"porch-{sensor}", "sensor.option", {"option": name, "adapter": adapter,
            "synthetic": adapter is None or adapter.startswith("sim-"), "chosen": name == choices[0][0],
            "fallback": name == fallback}, at=at, synthetic=synthetic)


def simulated_node(core):
    for sensor, adapter in (("gps", "sim-gps"), ("cam", "sim-vision"), ("wx", "sim-weather")):
        describe(core, sensor, adapter, synthetic=True, vision_events=sensor == "cam")
        put(core, f"porch-{sensor}", "sensor.health", {"state": "ok"}, synthetic=True)


def test_the_button_is_there_only_where_the_node_offers_the_choice(core):
    simulated_node(core)
    _, step, _ = got(core)
    assert step["choose"] is None and step["command"].startswith("python3 scripts/pi_deploy.py sensor use cam camera")
    offer(core, "wx", ("installed", "sim-weather"), ("absent", None))
    assert got(core)[1]["command"] == step["command"]  # that there is no weather sensor makes no sensor real
    offer(core, "gps", ("installed", "sim-gps"), ("roof", "gpsd"), ("other", "sim-gps"))
    _, step, _ = got(core)
    assert step["step"] == "real_sensor" and step["command"] is None and "gps" in step["text"]
    assert step["choose"] == {"node_id": "porch", "sensor_id": "porch-gps", "options": ["roof"]}
    core.queue_command("porch", {"options": {"porch-gps": "roof"}}, NOW, "ann")
    _, step, _ = got(core)
    assert step["choose"] is None and step["command"] is None and "waits for porch" in step["text"]


def test_a_choice_that_was_given_up_is_offered_with_a_word_of_warning(core):
    simulated_node(core)
    offer(core, "cam", ("installed", "sim-vision"), ("front", "camera"), fallback="front")
    _, step, _ = got(core)
    assert step["choose"]["options"] == ["front"] and "kept crashing" in step["text"]


def test_the_last_step_ends_the_simulated_sensors_by_name_too(core):
    simulated_node(core)
    later = NOW + timedelta(minutes=1)
    camera(core, at=later)
    zones(core, at=later)
    now = walk(core, at=later)
    ps.set_retention_level(core, "standard", now, "ann")
    offer(core, "wx", ("installed", "sim-weather"), ("absent", None))
    _, step, _ = got(core, now)
    assert step["step"] == "simulated_data" and step["choose"]["options"] == ["absent"]
    offer(core, "wx", ("absent", None), ("installed", "sim-weather"), at=later)
    _, step, _ = got(core, now)  # done with that one; the GPS offers nothing, so the terminal it is
    assert step["choose"] is None and "sensor use gps gpsd" in step["command"]
