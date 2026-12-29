"""The timeline (ADR-0049): rows of one period, and nothing unknown shown as quiet, stopped or away. Synthetic only."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import cameras
from signalweave_core.service import CoreService
from signalweave_core.timeline import CELLS, timeline
from signalweave_events import format_ts, make_event

NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)


def put(core, kind, at, sensor="s", zone=None, **metadata):
    e = make_event(sensor_id=sensor, node_id="n", event_type=kind, when=at, adapter="t", zone=zone, metadata=metadata,
                   synthetic=True)
    got = core.ingest(json.dumps(e.to_dict()).encode(), at)
    assert got == "accepted", list(core.db.execute("SELECT kind, detail FROM audit"))


def ago(**kw):
    return NOW - timedelta(**kw)


def at_cell(hours_ago, hours=24):
    return min(CELLS - 1, int((hours - hours_ago) * CELLS / hours))


@pytest.fixture
def core(tmp_path):
    return CoreService(str(tmp_path / "core.db"))


def band(core, at, level, **more):
    put(core, "rf.band_power", at, sensor="rf", band="ism", center_hz=915e6, bandwidth_hz=2e6, power_dbm=level,
        noise_floor_dbm=-90, occupancy=0.1, **more)


def alive(core, sensor, since, until, state="ok"):
    at = since
    while at <= until:
        put(core, "sensor.health", at, sensor=sensor, state=state)
        at += timedelta(minutes=5)


def camera(core, since, until, zones=("Door",)):
    """A camera that runs from `since` to `until` and describes itself every hour, as a node does."""
    alive(core, "cam", since, until)
    at = since
    while at <= until:
        put(core, "sensor.adapter", at, sensor="cam", adapter="vision", version="1.0", synthetic=True,
            vision_events=True, vehicle_events=True)
        for zone in zones:
            put(core, "sensor.zones", at, sensor="cam", zone=zone, polygon=[0, 0, 1, 0, 1, 1])
        at += timedelta(hours=1)
    cameras.update(core, until + timedelta(minutes=5))  # core records the setup from the descriptions


def test_each_row_says_what_is_known_and_nothing_else(core):
    band(core, ago(hours=5), -60)
    band(core, ago(hours=5, seconds=-5), -40)
    alive(core, "gps", ago(hours=2), ago(hours=1))
    for n in range(0, 61):
        put(core, "gps.fix", ago(hours=2, minutes=-n), sensor="gps", fix="3d", moving=False)
    put(core, "gps.fix", ago(minutes=30), sensor="gps", fix="3d", moving=True)
    put(core, "vision.person.entered", ago(hours=1), sensor="cam", zone="Door", track_id="a1")
    out = timeline(core, NOW, 24)
    assert len(out["bands"][0]["cells"]) == CELLS and out["cell_s"] == 900
    cells = out["bands"][0]["cells"]
    assert cells[at_cell(5)] == -40 and sum(v is not None for v in cells) == 1
    moving = out["moving"][0]["cells"]
    assert moving[at_cell(2):at_cell(1)] == [False] * 4 and moving[at_cell(0.5)] is True
    assert moving[0] is None and moving[-1] is None
    camera = out["cameras"][0]
    assert [z["zone"] for z in camera["zones"]] == ["Door"] and sum(camera["zones"][0]["counts"]) == 1
    assert camera["simulated"] is True


def test_a_receiver_without_a_fix_and_a_single_report_do_not_show_standing(core):
    for n in range(0, 61, 5):
        put(core, "gps.fix", ago(hours=3, minutes=-n), sensor="gps", fix="none", moving=False)
    put(core, "gps.fix", ago(hours=1), sensor="gps", fix="3d", moving=False)
    assert timeline(core, NOW, 168)["moving"][0]["cells"] == [None] * CELLS
    assert False not in timeline(core, NOW, 24)["moving"][0]["cells"][:at_cell(1)]


def test_moving_then_silence_and_reports_without_moving_never_show_standing(core):
    alive(core, "gps", ago(hours=5), NOW)
    for n in range(0, 60, 10):
        put(core, "gps.fix", ago(hours=4, minutes=-n), sensor="gps", fix="3d", moving=True)
    put(core, "gps.fix", ago(hours=2), sensor="gps", fix="3d", moving=False)
    for n in range(1, 60):
        put(core, "gps.fix", ago(hours=2, minutes=-n), sensor="gps", fix="none")
    assert False not in timeline(core, NOW, 6)["moving"][0]["cells"]


def test_standing_needs_a_receiver_that_ran(core):
    for n in range(0, 61):
        put(core, "gps.fix", ago(hours=2, minutes=-n), sensor="gps", fix="3d", moving=False)
    assert False not in timeline(core, NOW, 24)["moving"][0]["cells"]


def test_a_short_stay_inside_a_cell_is_there(core):
    alive(core, "lan", ago(hours=23), NOW)
    put(core, "presence.enrolled_device", ago(hours=20), sensor="lan", enrollment_ref="phone", present=False)
    put(core, "presence.enrolled_device", ago(minutes=299), sensor="lan", enrollment_ref="phone", present=True)
    put(core, "presence.enrolled_device", ago(minutes=287), sensor="lan", enrollment_ref="phone", present=False)
    cells = timeline(core, NOW, 168)["devices"][0]["present"]
    assert cells.count(True) == 1 and cells[-1] is False


def test_a_device_state_holds_only_while_its_sensor_runs(core):
    alive(core, "lan", ago(hours=30), ago(hours=10))
    put(core, "presence.enrolled_device", ago(hours=30), sensor="lan", enrollment_ref="phone", present=True)
    cells = timeline(core, NOW, 24)["devices"][0]["present"]
    assert cells[0] is True and cells[at_cell(12)] is True
    assert set(cells[at_cell(9):]) == {None}
    alive(core, "lan", ago(hours=9), NOW)  # running again says nothing of the device until it is reported
    assert set(timeline(core, NOW, 24)["devices"][0]["present"][at_cell(9):]) == {None}
    put(core, "presence.enrolled_device", ago(hours=3), sensor="lan", enrollment_ref="phone", present=False)
    cells = timeline(core, NOW, 24)["devices"][0]["present"]
    assert cells[at_cell(3) + 1] is False and cells[-1] is False and cells[at_cell(5)] is None
    put(core, "presence.enrolled_device", ago(minutes=1), sensor="lan", enrollment_ref="phone", present=False,
        withdrawn=True)
    assert timeline(core, NOW, 24)["devices"] == []


def test_a_camera_that_stopped_or_was_blocked_is_not_shown_as_quiet(core):
    camera(core, ago(hours=20), ago(hours=10), zones=("Door", "Back"))
    for n in range(0, 4):
        put(core, "sensor.view", ago(hours=16, minutes=-60 * n), sensor="cam", view="blocked")
    put(core, "vision.person.entered", ago(hours=19), sensor="cam", zone="Door", track_id="a1")
    seen = timeline(core, NOW, 24)["cameras"][0]
    assert [z["zone"] for z in seen["zones"]] == ["Back", "Door"]  # also the one that counted nothing
    for row in (seen["watched"], *(z["watched"] for z in seen["zones"])):
        assert row[at_cell(18)] == "watched" and row[at_cell(14)] == "noted"
        assert row[-1] != "watched" and row[at_cell(5)] != "watched"


def test_a_crossing_has_a_row_of_its_own(core):
    put(core, "vision.person.crossed_in", ago(hours=1), sensor="cam", zone="Gate")
    [row] = timeline(core, NOW, 24)["cameras"][0]["zones"]
    assert row["line"] is True and row["zone"] == "Gate" and sum(row["counts"]) == 1


def test_only_operators_see_it(tmp_path, core):
    auth = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator"):
        auth.set_user(role, "correct horse battery", role)
    app = create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False)
    for role, status in (("viewer", 403), ("operator", 200)):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": "correct horse battery"},
               headers={"X-SignalWeave": "1"})
        assert c.get("/api/timeline").status_code == status
    assert c.get("/api/timeline?hours=999").status_code == 422


def test_enrollment_recurrence_requires_an_absence(core):
    for h, present in [(20, True), (19, True), (7, True), (6, False), (5, True)]:
        put(core, "presence.enrolled_device", ago(hours=h), sensor="lan", enrollment_ref="kit", present=present)
    device, = timeline(core, NOW, 24)["devices"]
    assert device["episodes"] == 2 and device["simulated"]
    put(core, "presence.enrolled_device", ago(hours=4), sensor="lan", enrollment_ref="kit", present=False,
        withdrawn=True)
    assert timeline(core, NOW, 24)["devices"] == []


def test_presence_coverage_is_scoped_to_synthetic_sensors(core, monkeypatch):
    from signalweave_core import timeline as module

    scopes = []
    original = module.coverage

    def check_scope(core, start, end, now, scope, *args, **kwargs):
        if scope.types == (module.PRESENCE,):
            scopes.append(scope.synthetic)
        return original(core, start, end, now, scope, *args, **kwargs)

    monkeypatch.setattr(module, "coverage", check_scope)
    put(core, "presence.enrolled_device", ago(hours=2), sensor="lan", enrollment_ref="kit", present=True)
    device, = timeline(core, NOW, 24)["devices"]
    assert device["simulated"] and device["present"][-1] is None
    assert scopes == [True]


def test_radio_plugin_simulation_cannot_replace_live_peak(core, monkeypatch):
    """Exercise both source classes in the read model without storing a live fixture."""
    from signalweave_core import timeline as module

    band(core, ago(hours=1), -20)
    band(core, ago(hours=2), -10)
    events = core.events
    original = module.coverage

    def mixed(kind, *args, **kwargs):
        rows = events(kind, *args, **kwargs)
        if kind == "rf.band_power" and rows:
            sample = rows[-1]
            rows.append({**sample, "provenance": {**sample["provenance"], "synthetic": False},
                         "metadata": {**sample["metadata"], "power_dbm": -75}})
        return rows

    def scoped(core, start, end, now, scope, *args, **kwargs):
        data = original(core, start, end, now, scope, *args, **kwargs)
        if scope.types == ("rf.band_power",) and scope.synthetic is True:
            data.changes.append(dict(node_id="n", sensor_id="rf", what="radio_settings", at=format_ts(ago(hours=1))))
        return data

    monkeypatch.setattr(core, "events", mixed)
    monkeypatch.setattr(module, "coverage", scoped)
    result = timeline(core, NOW, 24)
    assert result["coverage"]["changes"][0]["simulated"] is True
    live, demo = result["bands"]
    assert not live["simulated"] and demo["simulated"]
    assert live["cells"][at_cell(1)] == -75 and demo["cells"][at_cell(1)] == -20
    assert live["cells"][at_cell(2)] is None and demo["cells"][at_cell(2)] == -10
    assert live["changed"] == [] and demo["changed"] == [at_cell(1)]
