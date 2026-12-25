"""The list of cameras and the records of their setup (ADR-0029). Every camera, zone and time here is made up; events
are marked real where the rule differs for simulated ones."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService, cameras
from signalweave_core.attention import Attention
from signalweave_events import format_ts, make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
HOUR, DAY = 3600, 86400
SQUARE, WIDER = [0.0, 0.0, 0.5, 0.0, 0.5, 0.5], [0.0, 0.0, 0.7, 0.0, 0.7, 0.5]
_n = [0]


def at(s):
    return T0 + timedelta(seconds=s)


def stamp(s):
    return format_ts(at(s))


@pytest.fixture
def core():
    c = CoreService(node_rate=0)
    yield c
    c.close()


def put(core, kind, s, meta, *, sensor="porch", node="n1", came=None, zone=None, synthetic=False, wants="accepted"):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at(s), adapter="edge-supervisor",
                   synthetic=synthetic, event_id=f"cam-{_n[0]:08d}", metadata=meta, zone=zone,
                   retention_category="long" if meta.get("state") in ("failed", "degraded") else "standard")
    assert core.ingest(json.dumps(e.to_dict()), at(s if came is None else came)) == wants


def health(core, s, state="ok", **kw):
    put(core, "sensor.health", s, {"state": state}, **kw)


def describe(core, s, zones=None, *, vehicles=True, vision=True, version="1.0", adapter="vision", cut=False,
             **kw):
    """What the edge sends once an hour: the sensor first, then its zones, all with one stamp, and within
    minutes its health. `cut`: the connection drops before that."""
    put(core, "sensor.adapter", s, {"adapter": adapter, "version": version, "synthetic": kw.get("synthetic", False),
                                    "vision_events": vision, "vehicle_events": vehicles}, **kw)
    for name, polygon in (zones or {}).items():
        put(core, "sensor.zones", s, {"polygon": polygon}, zone=name, **kw)
    if not cut:
        health(core, s + 1, **{"came": s + 1, **kw})


def look(core, s):
    cameras.update(core, at(s))
    return {(e["node"], e["sensor"]): e for e in cameras.load(core)["cameras"]}


def camera(core, s, sensor="porch", node="n1"):
    return look(core, s)[node, sensor]


def records(core, kind="sensor.setup"):
    return [d for _, k, d in core.audit_log() if k == kind]


def expected(entry):
    return [tuple(pair) for pair in entry["expected"]]


# -- which sensors are cameras ------------------------------------------------------------------------
def test_a_camera_that_died_91_days_ago_is_still_expected(core):
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    look(core, 300)
    core.apply_retention(at(91 * DAY))
    assert core.events() == []
    entry = camera(core, 91 * DAY)
    assert expected(entry) == [(stamp(0), None)] and entry["kind"] == "camera"
    assert list(entry["setup"]["zones"]) == ["Porch"]


@pytest.mark.parametrize("days", [{"audit": 30}, {"audit": 90, "standard": 30}])
def test_other_retention_settings_do_not_end_a_camera(core, days):
    core.set_retention(days, at(0), "admin")
    health(core, 0)
    look(core, 300)
    core.apply_retention(at(200 * DAY))
    assert expected(camera(core, 200 * DAY)) == [(stamp(0), None)]


@pytest.mark.parametrize("sensor,sends,kind", [
    ("porch", "description", "camera"), ("porch", "vision.motion.detected", "camera"), ("x-cam", None, "camera"),
    ("porch", None, "unknown"), ("wx", "weather.observation", None), ("wx", "other description", None),
    ("wx-cam", "other description", None)])
def test_what_is_taken_for_a_camera(core, sensor, sends, kind):
    health(core, 0, sensor=sensor)
    if sends == "description":
        describe(core, 0, sensor=sensor)
    elif sends == "other description":
        describe(core, 0, vision=False, vehicles=False, sensor=sensor)
    elif sends:
        put(core, sends, 0, {"temp_c": 4.0} if sensor == "wx" else {"area_fraction": 0.1}, sensor=sensor)
    entry = look(core, 20 * DAY).get(("n1", sensor))
    assert (entry and entry["kind"]) == kind


def test_a_sensor_of_unknown_kind_is_settled_by_its_description(core):
    for sensor in ("a", "b"):
        health(core, 0, sensor=sensor)
    assert {e["kind"] for e in look(core, 10).values()} == {"unknown"}
    describe(core, 20, sensor="a")
    describe(core, 20, sensor="b", vision=False, vehicles=False)
    assert {k: e["kind"] for k, e in look(core, 300).items()} == {("n1", "a"): "camera"}


def test_a_supervisor_and_a_sensor_without_health_reports_are_not_listed(core):
    put(core, "node.status", 0, {"remote_settings": True, "commands_refused": 0}, sensor="n1-supervisor")
    describe(core, 0, cut=True)
    assert look(core, 300) == {}


def test_a_camera_that_was_offline_at_the_upgrade_is_listed_from_what_is_left(core):
    """Only the reports of its fault are left, 200 days later, and nothing says what it was."""
    health(core, 0, sensor="old-cam")
    health(core, 600, "failed", sensor="old-cam")
    health(core, 700, "failed", sensor="old")
    core.apply_retention(at(200 * DAY))
    found = look(core, 200 * DAY)
    assert expected(found["n1", "old-cam"]) == [(stamp(600), None)] and found["n1", "old-cam"]["setup"] is None
    assert found["n1", "old"]["kind"] == "unknown"


def test_it_begins_with_the_first_report_that_came_live_else_with_the_hour_of_the_first_receipt(core):
    health(core, -40 * DAY, came=0, sensor="a")  # booted with an old clock
    health(core, 300, came=310, sensor="a")
    health(core, 600, sensor="a")
    health(core, -40 * DAY, came=1234.5, sensor="b")
    health(core, -3000 * DAY, came=30, sensor="s", synthetic=True)  # a simulated clock is not judged
    found = look(core, 1300)
    assert [found["n1", s]["expected"][0][0] for s in "abs"] == [stamp(300), stamp(0), stamp(-3000 * DAY)]


def test_the_stored_vehicle_events_are_kept_as_days_and_only_once(core):
    health(core, 0)
    for s in (HOUR, 3 * DAY):
        put(core, "vision.vehicle.entered", s, {"track_id": "a1"})
    assert camera(core, 4 * DAY)["vehicles_before"] == ["2026-03-02", "2026-03-05"]
    put(core, "vision.vehicle.entered", 9 * DAY, {"track_id": "a2"})
    assert camera(core, 9 * DAY)["vehicles_before"] == ["2026-03-02", "2026-03-05"]
    health(core, 0, sensor="yard")
    assert camera(core, 9 * DAY, "yard")["vehicles_before"] is None


def test_when_the_list_is_full_it_says_so_and_drops_nobody(core, monkeypatch):
    monkeypatch.setattr(cameras, "MAX_CAMERAS", 2)
    for sensor in ("a-cam", "b-cam", "c-cam", "wx"):
        health(core, 0, sensor=sensor)
    put(core, "weather.observation", 0, {"temp_c": 4.0}, sensor="wx")
    assert set(look(core, 10)) == {("n1", "a-cam"), ("n1", "b-cam")} and cameras.load(core)["full"]
    monkeypatch.setattr(cameras, "MAX_CAMERAS", 3)
    look(core, 20)
    assert not cameras.load(core)["full"]  # the weather sensor needs no place


def test_a_sensor_that_goes_from_simulated_to_real_starts_anew(core):
    health(core, 0, synthetic=True)
    put(core, "vision.vehicle.entered", 10, {"track_id": "a1"}, synthetic=True)
    entry = camera(core, 300)
    assert entry["simulated"] and entry["vehicles_before"]
    health(core, 5 * DAY)
    entry = camera(core, 5 * DAY + 300)
    assert not entry["simulated"] and expected(entry) == [(stamp(5 * DAY), None)]
    assert entry["vehicles_before"] is None


def test_what_a_simulator_said_of_itself_is_not_said_by_the_real_camera_after_it(core):
    """Its clock ran ahead, and it saw vehicles; the real one sees motion only."""
    health(core, 0, synthetic=True)
    describe(core, 1200, {"Drive": SQUARE}, came=0, synthetic=True)
    describe(core, HOUR, {"Drive": WIDER}, came=60, synthetic=True)
    health(core, HOUR + 60, came=120, synthetic=True)
    assert camera(core, 300)["taken"] == stamp(HOUR) and len(records(core)) == 1
    health(core, 600)
    assert camera(core, 610)["setup"] is None
    describe(core, 600, {"Porch": SQUARE}, vehicles=False, adapter="motion")
    health(core, 900)
    entry = camera(core, 960)
    assert (entry["described"], entry["taken"]) == (stamp(600), stamp(600))
    assert list(entry["setup"]["zones"]) == ["Porch"] and entry["setup"]["vehicle_events"] is False
    assert len(records(core)) == 1, "another camera is no change of this one"
    assert cameras.setups(core, at(0))["n1", "porch"] == ([], entry["setup"])


def test_a_simulator_under_the_name_of_a_real_camera_changes_nothing(core):
    """Else a dead camera would drop out of the totals without an admin, and its past with it."""
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    before = camera(core, 300)
    for s in range(DAY, DAY + HOUR, 300):
        health(core, s, synthetic=True)
    describe(core, DAY, {"Other": SQUARE}, synthetic=True, version="9")
    assert camera(core, DAY + HOUR) == before and records(core) == []
    # nor does it keep an admin from removing the real one, or bring that back
    assert cameras.remove(core, "n1", "porch", None, at(DAY + HOUR), "ann") == at(1)
    health(core, DAY + HOUR, synthetic=True)
    assert expected(camera(core, DAY + HOUR + 60)) == [(stamp(0), stamp(1))]


def test_a_real_camera_of_unknown_kind_stays_listed_when_only_a_simulator_has_reports_left(core):
    health(core, 0)
    assert camera(core, 300)["kind"] == "unknown"
    core.delete_events(at(400), "ann", since=stamp(-60), until=stamp(60))
    health(core, 500, synthetic=True)
    describe(core, 500, {}, vision=False, vehicles=False, synthetic=True)
    entry = camera(core, 900)
    assert entry and not entry["simulated"]


def test_an_update_without_news_writes_nothing(core):
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    look(core, 300)
    before = core.db.total_changes if core.storage.name == "sqlite" else None
    log = core.audit_log()
    look(core, 600)
    assert core.audit_log() == log
    assert before is None or core.db.total_changes == before


# -- removed --------------------------------------------------------------------------------------------
def test_an_admin_removes_a_silent_camera_and_it_returns_when_it_reports(core):
    health(core, 0)
    health(core, 600, "failed")
    look(core, 700)
    ended = cameras.remove(core, "n1", "porch", None, at(5 * DAY), "ann")
    assert ended == at(600)
    assert expected(camera(core, 5 * DAY + 10)) == [(stamp(0), stamp(600))]
    assert records(core, "camera.removed") == [{"by": "ann", "node": "n1", "sensor": "porch", "at": stamp(600)}]
    health(core, 9 * DAY)
    health(core, 9 * DAY + 300)
    assert expected(camera(core, 9 * DAY + 400)) == [(stamp(0), stamp(600)), (stamp(9 * DAY), None)]
    assert core.verify_audit()


def test_a_renamed_camera_is_the_old_one_removed_and_a_new_one(core):
    health(core, 0)
    look(core, 300)
    health(core, 2 * DAY, sensor="gate")
    look(core, 2 * DAY)
    cameras.remove(core, "n1", "porch", at(DAY), at(2 * DAY), "ann")
    found = look(core, 2 * DAY + 300)
    assert expected(found["n1", "porch"]) == [(stamp(0), stamp(DAY))]
    assert expected(found["n1", "gate"]) == [(stamp(2 * DAY), None)]


def test_a_removal_is_refused_while_it_reports_and_for_a_wrong_date(core):
    with pytest.raises(KeyError):  # core has not made the list yet
        cameras.remove(core, "n1", "porch", None, at(0), "ann")
    health(core, 0)
    look(core, 10)
    with pytest.raises(cameras.StillThere):
        cameras.remove(core, "n1", "porch", None, at(900), "ann")
    for wrong in (at(-1), at(902)):
        with pytest.raises(ValueError, match="between the camera's last report and now"):
            cameras.remove(core, "n1", "porch", wrong, at(901), "ann")
    with pytest.raises(KeyError):
        cameras.remove(core, "n1", "nobody", None, at(901), "ann")
    assert records(core, "camera.removed") == [] and expected(camera(core, 901)) == [(stamp(0), None)]
    cameras.remove(core, "n1", "porch", at(901), at(901), "ann")
    with pytest.raises(KeyError):  # it is not expected any more
        cameras.remove(core, "n1", "porch", None, at(901), "ann")


def test_a_camera_that_was_switched_off_for_good_can_be_removed(core):
    """The node goes on saying that it is off, which must neither block the removal nor bring it back."""
    health(core, 0)
    for s in range(300, 3 * HOUR, 300):
        health(core, s, "disabled")
    look(core, 3 * HOUR)
    assert cameras.remove(core, "n1", "porch", None, at(3 * HOUR), "ann") == at(0)
    health(core, 4 * HOUR, "disabled")
    assert expected(camera(core, 4 * HOUR)) == [(stamp(0), stamp(0))]
    health(core, 5 * HOUR)
    assert expected(camera(core, 5 * HOUR))[1:] == [(stamp(5 * HOUR), None)]


def test_what_a_node_held_back_decides_whether_a_removed_camera_is_back(core):
    health(core, 0)
    look(core, 10)
    cameras.remove(core, "n1", "porch", at(DAY), at(2 * DAY), "ann")
    health(core, HOUR, came=3 * DAY)  # from before the date
    assert len(expected(camera(core, 3 * DAY))) == 1
    health(core, DAY + 60, came=3 * DAY)
    assert expected(camera(core, 3 * DAY))[1:] == [(stamp(DAY + 60), None)]


def test_a_clock_that_ran_ahead_does_not_block_a_removal(core):
    health(core, 1800, came=0)
    look(core, 10)
    assert cameras.remove(core, "n1", "porch", None, at(1000), "ann") == at(0)
    assert len(expected(camera(core, 1100))) == 1


def test_a_forgotten_nodes_cameras_end_and_come_back_with_it(core):
    for node, sensor in (("n1", "porch"), ("n1", "old"), ("n2", "porch")):
        health(core, 0, node=node, sensor=sensor)
    look(core, 10)
    cameras.remove(core, "n1", "old", None, at(HOUR), "ann")
    Attention(core).forget("n1", at(DAY), "ann")
    found = look(core, DAY + 10)
    assert expected(found["n1", "porch"]) == [(stamp(0), stamp(DAY))]
    assert expected(found["n2", "porch"]) == [(stamp(0), None)]
    put(core, "node.status", 3 * DAY, {"remote_settings": True, "commands_refused": 0}, sensor="n1-supervisor")
    found = look(core, 3 * DAY + 10)
    assert expected(found["n1", "porch"]) == [(stamp(0), stamp(DAY)), (stamp(3 * DAY), None)]
    assert expected(found["n1", "old"]) == [(stamp(0), stamp(0))]  # an admin removed it before


def test_restoring_a_forgotten_node_expects_its_cameras_again(core):
    health(core, 0)
    look(core, 10)
    Attention(core).forget("n1", at(DAY), "ann")
    Attention(core).restore("n1", at(2 * DAY), "ann")
    assert expected(camera(core, 2 * DAY)) == [(stamp(0), stamp(DAY)), (stamp(2 * DAY), None)]


def test_a_node_that_was_forgotten_before_the_list_was_made(core):
    health(core, 0)
    Attention(core).forget("n1", at(DAY), "ann")
    assert expected(camera(core, 2 * DAY)) == [(stamp(0), stamp(DAY))]
    health(core, 3 * DAY)
    assert expected(camera(core, 3 * DAY)) == [(stamp(0), stamp(DAY)), (stamp(3 * DAY), None)]


def test_a_sensor_that_became_real_just_before_its_node_was_forgotten(core):
    """The list learns of it only at the next look, and must not take the camera for expected again."""
    health(core, 0, synthetic=True)
    look(core, 10)
    health(core, HOUR)
    Attention(core).forget("n1", at(DAY), "ann")
    entry = camera(core, DAY + 10)
    assert expected(entry) == [(stamp(HOUR), stamp(DAY))] and entry["forgotten"] and not entry["simulated"]
    put(core, "vision.vehicle.entered", 2 * DAY, {"track_id": "a1"})
    assert core.forgotten_nodes() == set()
    assert expected(camera(core, 2 * DAY + 10))[1:] == [(stamp(2 * DAY), None)]


@pytest.mark.parametrize("reports", [True, False])
def test_what_an_older_version_did_about_a_forgotten_node_is_made_up_for(core, reports):
    """It knows the table of forgotten nodes and not the list of cameras."""
    health(core, 0)
    look(core, 10)
    with core.db:
        core.db.execute("INSERT INTO attention_forgotten VALUES ('n1', 'ann', ?)", (stamp(DAY),))
    entry = camera(core, 2 * DAY)
    assert expected(entry) == [(stamp(0), stamp(DAY))] and entry["forgotten"]
    with core.db:
        core.db.execute("DELETE FROM attention_forgotten")
    if reports:
        health(core, 3 * DAY)
    entry = camera(core, 4 * DAY)
    assert expected(entry)[1:] == [(stamp((3 if reports else 4) * DAY), None)] and not entry["forgotten"]
    assert camera(core, 5 * DAY) == entry


# -- its setup ------------------------------------------------------------------------------------------
def test_the_first_description_is_a_starting_point_and_the_same_again_is_no_change(core):
    health(core, 0)
    for s in (0, HOUR, 2 * HOUR):
        describe(core, s, {"Porch": SQUARE, "Drive": SQUARE})
    entry = camera(core, 3 * HOUR)
    assert records(core) == []
    assert (entry["described"], entry["taken"], entry["setup"]["since"]) == (stamp(0), stamp(2 * HOUR), stamp(0))
    assert len(set(entry["setup"]["zones"].values())) == 2  # the same shape under two names


@pytest.mark.parametrize("first,then,zones", [
    ({"Porch": SQUARE}, {"Porch": WIDER}, "Porch"), ({"Porch": SQUARE}, {"Gate": SQUARE}, "Gate"),
    ({"Porch": SQUARE}, {"Porch": SQUARE, "Gate": SQUARE}, "Gate Porch"), ({"Porch": SQUARE}, {}, "")])
def test_a_zone_redrawn_renamed_added_or_gone_is_one_record(core, first, then, zones):
    health(core, 0)
    describe(core, 0, first)
    look(core, 300)
    describe(core, HOUR, first)
    describe(core, 2 * HOUR, then)
    entry = camera(core, 3 * HOUR)
    (d,) = records(core)
    assert (d["node"], d["sensor"], d["at"], d["after"]) == ("n1", "porch", stamp(2 * HOUR), stamp(HOUR))
    assert sorted(d["zones"]) == zones.split() and list(d["was"]["zones"]) == ["Porch"]
    assert d["zones"] != d["was"]["zones"]
    assert entry["setup"] == {**{k: d[k] for k in cameras.SAYS}, "since": stamp(2 * HOUR)}
    text = json.dumps([core.audit_log(), cameras.load(core)]).lower()
    assert "polygon" not in text and "mask" not in text and "0.5" not in text and "0.7" not in text


def test_a_detector_or_another_version_is_a_change(core):
    """Only motion for months, then a vehicle detector."""
    health(core, 0)
    describe(core, 0, vehicles=False, adapter="motion")
    look(core, 300)
    describe(core, 60 * DAY, vehicles=True)
    describe(core, 61 * DAY, vehicles=True, version="1.1")
    look(core, 61 * DAY + 300)
    one, two = records(core)
    assert (one["was"]["vehicle_events"], one["vehicle_events"], one["was"]["adapter"]) == (False, True, "motion")
    assert (two["was"]["version"], two["version"]) == ("1.0", "1.1")


def test_a_change_made_and_undone_within_one_backlog_gives_two_records(core):
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    look(core, 300)
    for s, shape in ((HOUR, SQUARE), (2 * HOUR, WIDER), (3 * HOUR, SQUARE)):
        describe(core, s, {"Porch": shape}, came=9 * HOUR)
    look(core, 9 * HOUR + 300)
    assert [(d["at"], d["after"]) for d in records(core)] == [
        (stamp(2 * HOUR), stamp(HOUR)), (stamp(3 * HOUR), stamp(2 * HOUR))]


def test_a_description_that_has_only_half_arrived_waits(core):
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE, "Gate": SQUARE})
    look(core, 300)
    describe(core, HOUR, {"Porch": SQUARE})
    look(core, HOUR + 59)
    put(core, "sensor.zones", HOUR, {"polygon": SQUARE}, zone="Gate", came=HOUR + 59)
    look(core, HOUR + 100)
    assert camera(core, HOUR + 100)["taken"] == stamp(0)
    assert camera(core, HOUR + 119)["taken"] == stamp(HOUR) and records(core) == []


@pytest.mark.parametrize("first", [True, False])
def test_a_connection_that_drops_within_a_description_is_no_change(core, first):
    """The node sends in order: only what it sent later shows that no more of the description will come."""
    both = {"Porch": SQUARE, "Drive": SQUARE}
    health(core, 0)
    if not first:
        describe(core, 0, both)
        health(core, 300)
        look(core, 400)
    describe(core, HOUR, {"Porch": SQUARE}, cut=True)
    back = 2 * HOUR - 300
    for s in (HOUR + 300, back):
        assert camera(core, s)["taken"] == (None if first else stamp(0))
    put(core, "sensor.zones", HOUR, {"polygon": SQUARE}, zone="Drive", came=back)
    look(core, back + 1)
    for s in range(HOUR + 300, back, 300):
        health(core, s, came=back + 1)
    entry = camera(core, back + 120)
    assert entry["taken"] == stamp(HOUR) and set(entry["setup"]["zones"]) == set(both) and records(core) == []


def test_a_connection_that_drops_within_a_description_for_over_an_hour_is_two_changes(core):
    """The price of not asking other sensors (ADR-0041): core takes what it has, and the next description mends it."""
    both = {"Porch": SQUARE, "Drive": SQUARE}
    health(core, 0)
    describe(core, 0, both)
    health(core, 300)
    describe(core, HOUR, {"Porch": SQUARE}, cut=True)
    assert camera(core, 2 * HOUR - 1)["taken"] == stamp(0)
    assert set(camera(core, 2 * HOUR + 60)["setup"]["zones"]) == {"Porch"}
    put(core, "sensor.zones", HOUR, {"polygon": SQUARE}, zone="Drive", came=3 * HOUR)
    describe(core, 2 * HOUR, both, came=3 * HOUR)
    health(core, 2 * HOUR + 300, came=3 * HOUR)
    assert set(camera(core, 3 * HOUR + 120)["setup"]["zones"]) == set(both) and len(records(core)) == 2


def test_descriptions_with_a_wrong_clock_or_from_before_the_last_are_not_read(core):
    health(core, 0)
    describe(core, 2 * HOUR, {"Porch": SQUARE})
    look(core, 3 * HOUR)
    describe(core, HOUR, {"Porch": WIDER}, came=3 * HOUR)
    describe(core, 3 * HOUR + 301, {"Porch": WIDER}, came=3 * HOUR)
    assert camera(core, 4 * HOUR)["taken"] == stamp(2 * HOUR) and records(core) == []
    describe(core, 4 * HOUR + 300, {"Porch": WIDER}, came=4 * HOUR)
    look(core, 5 * HOUR)
    assert len(records(core)) == 1


def test_a_core_clock_that_was_set_back_does_not_stop_the_records(core):
    health(core, 0)
    describe(core, 90 * DAY, {"Porch": SQUARE})
    look(core, 90 * DAY + 300)
    describe(core, HOUR, {"Porch": WIDER})
    describe(core, 2 * HOUR, {"Porch": WIDER})
    for s in (HOUR - 10, 2 * HOUR + 300, 2 * HOUR + 600):
        look(core, s)
    assert [d["at"] for d in records(core)] == [stamp(HOUR)]


def test_a_deletion_of_zone_reports_is_not_a_change(core):
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    look(core, 300)
    describe(core, HOUR, {"Porch": SQUARE})
    core.delete_events(at(HOUR + 10), "ann", since=stamp(0), until=stamp(DAY), prefix="sensor.zones")
    look(core, HOUR + 300)
    assert records(core) == []
    describe(core, 2 * HOUR, {"Porch": WIDER})
    look(core, 2 * HOUR + 300)
    assert len(records(core)) == 1


def test_a_deletion_of_everything_does_not_hide_the_next_change(core):
    """SQLite then gives the arrival numbers again."""
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    look(core, 300)
    core.delete_events(at(400), "ann", since=stamp(-DAY), until=stamp(DAY))
    health(core, HOUR)
    describe(core, HOUR, {"Porch": WIDER})
    look(core, HOUR + 300)
    assert [(d["at"], d["after"]) for d in records(core)] == [(stamp(HOUR), stamp(0))]


def test_a_restart_of_core_repeats_nothing_and_loses_nothing(tmp_path):
    path = str(tmp_path / "core.db")
    core = CoreService(path)
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    look(core, 300)
    describe(core, HOUR, {"Porch": WIDER})
    core.close()
    core = CoreService(path)
    try:
        for _ in range(2):
            look(core, 2 * HOUR)
        assert [d["at"] for d in records(core)] == [stamp(HOUR)] and core.verify_audit()
    finally:
        core.close()


def test_the_present_setup_outlives_its_pruned_record(core):
    health(core, 0)
    describe(core, 0, {"Porch": SQUARE})
    look(core, 300)
    describe(core, HOUR, {"Porch": WIDER})
    look(core, HOUR + 300)
    ((written, now),) = cameras.setups(core, at(0)).values()
    assert written == records(core) and now["since"] == stamp(HOUR)
    assert cameras.setups(core, at(HOUR + 1)) == {("n1", "porch"): ([], now)}
    core.apply_retention(at(400 * DAY))
    assert records(core) == [] and cameras.setups(core, at(0)) == {("n1", "porch"): ([], now)}


def test_a_name_given_to_another_kind_of_sensor_ends_the_camera_and_back(core):
    """It reports, so no admin could remove it, and it says itself that it is no camera."""
    health(core, 0)
    describe(core, 0)
    look(core, 300)
    describe(core, DAY, vision=False, vehicles=False, adapter="weather")
    health(core, DAY + 300)
    look(core, DAY + 300)
    assert expected(camera(core, DAY + 600)) == [(stamp(0), stamp(DAY))]
    describe(core, 2 * DAY)
    health(core, 2 * DAY + 300)
    assert expected(camera(core, 2 * DAY + 300))[1:] == [(stamp(2 * DAY), None)]
    assert len(records(core)) == 2


def test_names_are_kept_as_the_audit_log_names_them(core):
    long = "porch-" + "x" * 90
    health(core, 0, sensor=long)
    describe(core, 0, sensor=long)
    look(core, 300)
    describe(core, HOUR, sensor=long, version="2.0")
    assert camera(core, HOUR + 300, long[:64])["taken"] == stamp(HOUR)
    assert records(core)[0]["sensor"] == long[:64]
    with pytest.raises(cameras.StillThere):
        cameras.remove(core, "n1", long[:64], None, at(600), "ann")


def test_the_shape_hash_ignores_how_a_number_is_written():
    whole = [0, 0, 1, 0, 1, 1]
    assert cameras.shape_hash("Porch", [whole]) == cameras.shape_hash("Porch", [[float(v) for v in whole]])
    assert len(cameras.shape_hash("Porch", [SQUARE])) == 12


# -- events that core refuses ----------------------------------------------------------------------------
def test_a_refused_event_names_the_sensor_and_the_day_once(core):
    health(core, 0)
    for s in (10, 20, DAY):
        put(core, "vision.vehicle.entered", s, {"track_id": "a1", "wheels": 4}, wants="rejected")
    put(core, "vision.person.entered", 30, {"track_id": "a1", "wheels": 4}, wants="rejected")
    named = [(d["event_type"], d.get("node"), d.get("sensor"), d.get("day"))
             for d in records(core, "reject.unregistered_metadata")]
    assert named == [("vision.vehicle.entered", "n1", "porch", "2026-03-02"),
                     ("vision.vehicle.entered", None, None, None),
                     ("vision.vehicle.entered", "n1", "porch", "2026-03-03"),
                     ("vision.person.entered", "n1", "porch", "2026-03-02")]


def test_a_refusal_that_could_not_be_written_names_the_sensor_when_the_event_comes_again(core, monkeypatch):
    health(core, 0)
    bad = {"track_id": "a1", "wheels": 4}
    with monkeypatch.context() as m:
        m.setattr(core, "_audit_row", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
        with pytest.raises(sqlite3.OperationalError):
            put(core, "vision.vehicle.entered", 10, bad)
    put(core, "vision.vehicle.entered", 10, bad, wants="rejected")
    assert [d.get("day") for d in records(core, "reject.unregistered_metadata")] == ["2026-03-02"]


def test_a_refused_event_of_an_unknown_sensor_leaves_no_name(core):
    put(core, "vision.vehicle.entered", 0, {"track_id": "a1", "wheels": 4}, sensor="KX19-ABC", wants="rejected")
    assert "KX19" not in json.dumps(core.audit_log())
