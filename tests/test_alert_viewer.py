"""What a viewer may learn from the saved alerts (ADR-0027): nothing of what a camera saw in a zone it masks now, and
nothing that only the operator-only status reports tell. And what reading the problems back costs."""
import json
import random
import sys
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService, problems
from signalweave_core.alertrules import AlertRules
from signalweave_core.attention import Attention
from signalweave_core.problems import past_problems
from signalweave_events import make_event

UTC = timezone.utc
NOW = datetime(2026, 3, 11, 12, 0, tzinfo=UTC)
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9]
HIDDEN = ("presence.", "sensor.zones", "sensor.adapter", "node.command", "node.status")
RULE = {"kind": "activity", "type": "vision.vehicle.entered", "zone": None, "days": [0, 1, 2, 3, 4, 5, 6],
        "start": 0, "end": 0, "source": "all", "cooldown": 30, "enabled": True}
SYSTEM = {"kind": "system", "level": "all", "cooldown": 30, "enabled": True}


@pytest.fixture
def core():
    c = CoreService()
    yield c
    c.close()


def at(**kw):
    """A time after NOW (before it, if negative)."""
    return NOW + timedelta(**kw)


def store(core, kind, when, *, arrived=None, node="pi", sensor="a-cam", zone=None, retention="standard", **metadata):
    e = make_event(event_type=kind, when=when, sensor_id=sensor, node_id=node, adapter="test", zone=zone,
                   synthetic=False, retention_category=retention, metadata=metadata)
    assert core.ingest(json.dumps(e.to_dict()), arrived or when) == "accepted"
    return e.event_id


def report(core, when, *names, **kw):
    """What the edge says of a camera at every start and once an hour: the camera, and each zone that is not masked."""
    store(core, "sensor.adapter", when, adapter="motion", synthetic=False, **kw)
    for name in names:
        store(core, "sensor.zones", when, zone=name, polygon=SQUARE, **kw)


def entered(core, when, zone="Porch", **kw):
    return store(core, "vision.vehicle.entered", when, zone=zone, track_id="t1", **kw)


def ok(core, when, **kw):
    store(core, "sensor.health", when, state="ok", **kw)


def rule(core, **changes):
    return AlertRules(core).save({**RULE, **changes}, NOW, NOW, "op")["id"]


def seen(core, now, viewer=True):
    """(rules shown, events counted now, events counted in the history)"""
    view = {"viewer": viewer, "hidden": HIDDEN if viewer else ()}
    rules = AlertRules(core)
    out, history = rules.current(now, UTC, **view), rules.past(now - timedelta(days=7), now, UTC, **view)
    assert [r["id"] for r in out["rules"]] == [r["id"] for r in history["rules"]]
    return len(out["rules"]), sum(a["count"] for a in out["alerts"]), sum(e["count"] for e in history["entries"])


# -- masked zones --------------------------------------------------------------------------------------------------
def test_one_cameras_zone_does_not_show_what_another_saw_where_it_masks_it_now(core):
    report(core, NOW, "Porch")
    report(core, NOW, "Porch", sensor="b-cam")
    rule(core)
    entered(core, at(minutes=1))
    kept = entered(core, at(minutes=2), sensor="b-cam")
    assert seen(core, at(minutes=3)) == (1, 2, 2)
    report(core, at(minutes=4))  # a-cam masks it
    assert seen(core, at(minutes=5)) == (1, 1, 1) and seen(core, at(minutes=5), viewer=False) == (1, 2, 2)
    [alert] = AlertRules(core).current(at(minutes=5), UTC, viewer=True, hidden=HIDDEN)["alerts"]
    assert alert["keys"] == [kept]


def test_a_door_contact_in_the_zone_does_not_show_what_the_camera_saw_there(core):
    report(core, NOW, "Porch")
    store(core, "contact.state", NOW, sensor="door", zone="Porch", name="front", open=True)
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    report(core, at(minutes=4))
    assert seen(core, at(minutes=5)) == (1, 0, 0), "the name is still known from the door"


@pytest.mark.parametrize("back", [timedelta(minutes=5), timedelta(hours=5), timedelta(days=3)])
def test_a_mask_holds_when_the_edge_clock_is_set_back_with_it(core, back):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    report(core, at(minutes=2) - back, arrived=at(minutes=2))
    assert seen(core, at(minutes=3)) == (0, 0, 0)
    assert AlertRules(core).zones_in_use(at(minutes=3)) == {("pi", "Porch")}, "operators: as before"


def test_a_mask_holds_when_the_edge_clock_was_set_back_so_far_that_the_new_report_counts_no_more(core):
    """What the camera sent last is older than any report that is kept, so the one before may not be its newest."""
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    for minutes in (2, 3):
        report(core, at(days=-5, minutes=minutes), arrived=at(minutes=minutes))
        ok(core, at(days=-5, minutes=minutes), arrived=at(minutes=minutes))
    for days in (1, 2, 3, 6):
        core.apply_retention(at(days=days))
        assert seen(core, at(days=days)) == (0, 0, 0), days


def test_a_camera_that_sends_no_report_after_its_clock_was_set_back_has_no_zone_after_two_hours(core):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    ok(core, at(hours=-3), arrived=at(hours=2))
    assert seen(core, at(hours=2))[0] == 1
    ok(core, at(hours=-2), arrived=at(hours=2, seconds=1))
    assert seen(core, at(hours=2, seconds=1)) == (0, 0, 0)


def test_a_mask_holds_when_older_reports_arrive_after_it(core):
    """The edge was cut off, and the report of its last start was stored before what it had kept."""
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    report(core, at(hours=5))
    for hours in (1, 2, 3, 4):
        report(core, at(hours=hours), "Porch", arrived=at(hours=5, minutes=hours))
        entered(core, at(hours=hours), arrived=at(hours=5, minutes=hours))
    assert seen(core, at(hours=5, minutes=10)) == (0, 0, 0)


def test_a_mask_holds_when_part_of_an_older_report_arrives_after_it_and_its_clock_was_set_back(core):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    report(core, at(minutes=-10), arrived=at(minutes=2))
    store(core, "sensor.zones", NOW, arrived=at(minutes=3), zone="Drive", polygon=SQUARE)
    assert seen(core, at(minutes=4)) == (0, 0, 0)


def test_a_mask_holds_when_a_report_from_a_clock_that_was_ahead_is_let_in_after_it(core):
    """Core puts off what is stamped more than an hour ahead, and takes it when that time comes."""
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    for hours in (1, 2):
        report(core, at(hours=hours, minutes=30))  # masked, and the clock is right
    report(core, at(hours=3, minutes=30), "Porch", arrived=at(hours=2, minutes=31))
    assert seen(core, at(hours=2, minutes=32)) == (0, 0, 0)
    report(core, at(hours=3, minutes=40), "Porch")
    assert seen(core, at(hours=3, minutes=41))[0] == 1, "a report by the right clock settles it"


@pytest.mark.parametrize("ahead,rules", [(300, 1), (301, 0)])
def test_a_report_settles_what_came_before_if_it_is_no_more_than_five_minutes_ahead(core, ahead, rules):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    report(core, at(minutes=5))
    report(core, at(minutes=10, seconds=ahead), "Porch", arrived=at(minutes=10))
    assert seen(core, at(minutes=11))[0] == rules


@pytest.mark.parametrize("late,rules", [(0, 1), (1, 0)])
def test_a_report_that_is_due_by_the_edge_clock_alone_hides_the_zones_too(core, late, rules):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    ok(core, at(hours=2, seconds=late), arrived=at(hours=1, minutes=30))
    assert seen(core, at(hours=1, minutes=31))[0] == rules


def test_a_camera_whose_clock_was_set_back_shows_the_zones_that_it_still_reports(core):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    for hours in (1, 2, 3):
        report(core, at(hours=hours - 5), "Porch", arrived=at(hours=hours))
    assert seen(core, at(hours=3, minutes=1))[0] == 1


@pytest.mark.parametrize("before,rules", [(0, 1), (1, 0)])
def test_what_came_last_counts_where_a_report_from_two_hours_before_it_is_still_stored(core, before, rules):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    ok(core, at(days=-6, hours=2, seconds=-before), arrived=at(minutes=2))
    assert seen(core, at(days=1))[0] == rules


def test_a_zone_that_is_no_longer_masked_is_shown_again(core):
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    report(core, at(minutes=5))
    report(core, at(minutes=10), "Porch")
    entered(core, at(minutes=11))
    assert seen(core, at(minutes=12)) == (1, 1, 1)


def test_a_camera_that_is_off_keeps_the_zones_it_had_also_after_a_backlog(core):
    for hours in (0, 1, 2, 3):
        report(core, at(hours=hours), "Porch", arrived=at(hours=6))
        ok(core, at(hours=hours, minutes=30), arrived=at(hours=6))
    rule(core, zone="Porch")
    assert seen(core, at(days=5))[0] == 1


def test_a_forgotten_node_shows_a_viewer_no_zone(core):
    report(core, NOW, "Porch")
    store(core, "contact.state", NOW, sensor="door", zone="Hall", name="front", open=True)
    rule(core)
    entered(core, at(minutes=1))
    Attention(core).forget("pi", at(minutes=20), "admin")
    assert seen(core, at(minutes=21)) == (1, 0, 0) and seen(core, at(minutes=21), viewer=False) == (1, 1, 1)
    assert AlertRules(core).zones_shown(at(minutes=21)) == set()


def test_the_zones_are_read_through_indexes(core):
    if core.storage.name != "sqlite":
        pytest.skip("reads SQLite's query plan")
    report(core, NOW, "Porch")
    ok(core, at(minutes=1))
    said = []
    core.db.set_trace_callback(said.append)
    AlertRules(core).zones_shown(at(minutes=2))
    core.db.set_trace_callback(None)
    for sql in [s for s in said if "FROM events" in s]:
        plan = " ".join(r[3] for r in core.db.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SEARCH events USING" in plan and "SCAN events" not in plan and "ORDER BY" not in plan, (sql, plan)


# -- what only status reports tell ---------------------------------------------------------------------------------
def status(core, when, node="pi", **kw):
    store(core, "node.status", when, node=node, sensor=f"{node}-supervisor", retention="short", remote_settings=False,
          commands_refused=0, **kw)


def entries(core, viewer=True, now=NOW):
    out = AlertRules(core).past(now - timedelta(days=2), now, UTC, viewer=viewer, hidden=HIDDEN if viewer else ())
    return [(e["node"], e["sensor"], e["first"] and e["first"][11:19], e["last"] and e["last"][11:19], e["text"])
            for e in out["entries"]]


def steady(core, node="po", start=-600, stop=0, step=5):
    for m in range(start, stop + 1, step):
        ok(core, at(minutes=m), node=node, sensor=f"{node}-cam")


def test_a_viewer_is_not_told_when_a_status_report_came(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    steady(core)
    for minutes in (-300, -240, -235):
        status(core, at(minutes=minutes, seconds=17))
    assert [e[:4] for e in entries(core, viewer=False)][-1] == ("pi", None, "07:15:17", "08:00:17")
    assert not [e for e in entries(core) if "08:00:17" in e or "07:15:17" in e]


def test_status_reports_change_nothing_in_a_viewers_list_of_past_problems():
    """Whatever they say and whenever they come, also when all others are silent."""
    def listed(with_status, viewer):
        core = CoreService()
        try:
            AlertRules(core).save(SYSTEM, NOW, NOW, "op")
            pick, rows = random.Random(7), []
            for node in ("pi", "po"):
                rows += [(m, node, None) for m in pick.sample(range(-600, 0), 60)]
                for m in range(-600, 1, 5):
                    if not -400 < m < -330 and not (node == "pi" and -250 < m < -180):
                        rows.append((m, node, "failed" if -120 < m < -100 else "ok"))
            for m, node, state in sorted(rows, key=lambda r: r[0]):
                if state:
                    store(core, "sensor.health", at(minutes=m), node=node, sensor=f"{node}-cam", state=state)
                elif with_status:
                    status(core, at(minutes=m), node=node)
            return past_problems(core, at(days=-2), NOW, [], viewer=viewer)
        finally:
            core.close()
    assert listed(True, True) == listed(False, True)
    assert {p["cause"] for p in listed(True, True)} == {"ingest_silent", "node_offline", "failed"}
    assert listed(True, False) != listed(False, False), "they do for an operator"


def test_a_viewer_is_told_what_was_silent_and_not_that_the_node_was_off(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    steady(core)
    ok(core, at(minutes=-100), sensor="pi-cam")
    steady(core, "pi", -50)
    assert entries(core) == [("pi", None, "10:35:00", "11:10:00", problems.NODE_QUIET)]


def test_a_viewer_is_told_when_no_sensor_at_all_was_reporting(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    steady(core, stop=-100)
    steady(core, start=-50)
    assert entries(core) == [(None, None, "10:35:00", "11:10:00", problems.ALL_QUIET)]
    assert entries(core, viewer=False) == [(None, None, "10:35:00", "11:10:00", problems.NOTHING_CAME)]


@pytest.mark.parametrize("state", ["disabled", "failed"])
@pytest.mark.parametrize("days,viewer", [(15, True), (15, False), (3, True)])
def test_a_sensor_that_is_off_or_failed_is_no_silent_node(core, state, days, viewer):
    """It says so once. For an operator the status reports show the node, until they expire."""
    steady(core, start=-20 * 1440, step=15)
    store(core, "sensor.health", at(days=-days), sensor="pi-cam", state=state)
    steady(core, "pi", start=(1 - days) * 1440, step=15)
    found = past_problems(core, at(days=-20), NOW, [], viewer=viewer)
    assert [p["cause"] for p in found] == (["failed"] if state == "failed" else [])


# -- the cost of reading back --------------------------------------------------------------------------------------
def test_total_overlap_is_that_of_every_span_added_up():
    pick = random.Random(3)
    for _ in range(300):
        spans = [(at(seconds=a), at(seconds=a + pick.randrange(-5, 40))) for a in pick.choices(range(100), k=8)]
        a = pick.randrange(-10, 120)
        span = at(seconds=a), at(seconds=a + pick.randrange(-5, 60))
        assert problems._Spans(spans).overlap(span) == sum(
            (max(timedelta(0), min(span[1], e) - max(span[0], s)) for s, e in spans), timedelta(0))
    huge = [(problems.FIRST, problems.LAST)] * 1000
    assert problems._Spans(huge).overlap((NOW, at(seconds=1))) == timedelta(seconds=1000)


def test_the_work_grows_with_the_gaps_and_not_with_their_square():
    """Every sensor is silent in every gap of its node, and that in every gap of the server."""
    def lines(gaps):
        core, count = CoreService(), 0
        try:
            for i in range(gaps + 1):
                for sensor in ("a-cam", "b-cam"):
                    ok(core, at(hours=i), sensor=sensor)

            def trace(frame, event, _arg):
                nonlocal count
                if frame.f_code.co_filename != problems.__file__:
                    return None
                count += event == "line"
                return trace
            before = sys.gettrace()
            sys.settrace(trace)
            try:
                found = past_problems(core, NOW, at(hours=gaps), [])
            finally:
                sys.settrace(before)
            assert len(found) == gaps
            return count
        finally:
            core.close()
    assert lines(160) < 2.3 * lines(80)
