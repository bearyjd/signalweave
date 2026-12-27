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
from signalweave_events import format_ts, make_event

UTC = timezone.utc
NOW = datetime(2026, 3, 11, 12, 0, tzinfo=UTC)
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9]
HIDDEN = ("presence.", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option", "sensor.view", "node.command",
          "node.status", "node.software", "rf.sweep")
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


@pytest.mark.parametrize("minutes", [31, 91, 119])
def test_a_mask_holds_when_a_report_from_a_clock_that_was_ahead_comes_after_it(core, minutes):
    """Before or after the time that it is stamped with (03:30)."""
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    for hours in (1, 2):
        report(core, at(hours=hours, minutes=30))  # masked, and the clock is right
    report(core, at(hours=3, minutes=30), "Porch", arrived=at(hours=2, minutes=minutes))
    assert seen(core, at(hours=2, minutes=minutes + 1)) == (0, 0, 0)


@pytest.mark.parametrize("times,rules", [
    ((0, 60, 120), 1), ((0, 60, 119), 0),  # two hours of them
    ((0, 120), 0), ((0, 120, 180), 1),  # a pause counts for one hour
    ((0, 60, 181, 241), 0), ((0, 60, 181, 241, 301), 1),  # and after a longer one it starts again
    ((0, 60, 30, 90), 1), ((0, 60, 10, 60), 0)])  # core's clock was set back
def test_a_zone_that_is_no_longer_masked_is_shown_after_two_hours_of_reports(core, times, rules):
    report(core, at(minutes=-20), "Porch")
    rule(core, zone="Porch")
    report(core, at(minutes=-10))
    for n, minutes in enumerate(times):
        report(core, at(minutes=minutes, seconds=n), "Porch", arrived=at(minutes=minutes))
    assert seen(core, at(minutes=times[-1]))[0] == rules


def test_a_new_zone_waits_and_the_others_stay(core):
    report(core, NOW, "Porch")
    report(core, at(minutes=5), "Porch", "Drive")
    assert AlertRules(core).zones_shown(at(minutes=6)) == {("pi", "a-cam", "Porch")}
    for minutes in (65, 125):
        report(core, at(minutes=minutes), "Porch", "Drive")
    assert {z for *_, z in AlertRules(core).zones_shown(at(minutes=126))} == {"Porch", "Drive"}


@pytest.mark.parametrize("minutes,rules", [(120, 1), (121, 0)])
def test_the_first_report_of_a_new_camera_counts_at_once_but_not_that_of_one_that_core_knew(core, minutes, rules):
    """The reports of a camera that was off for a week have expired, and with them that a zone was masked."""
    ok(core, NOW)
    report(core, at(minutes=minutes), "Porch")
    rule(core, zone="Porch")
    assert seen(core, at(minutes=minutes))[0] == rules


@pytest.mark.parametrize("since,until", [(-1, 200), (4, 6)])
def test_a_late_report_is_no_first_one_after_the_others_were_deleted(core, since, until):
    """Porch, a visit, then masked. The reports go, all or that of the mask; then one from before comes."""
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    report(core, at(minutes=5))
    span = {"since": format_ts(at(minutes=since)), "until": format_ts(at(minutes=until))}
    core.delete_events(at(minutes=6), "admin", prefix="sensor.", **span)
    report(core, at(seconds=30), "Porch", arrived=at(minutes=30))
    assert seen(core, at(minutes=31)) == (0, 0, 0) and seen(core, at(minutes=31), viewer=False) == (1, 1, 1)
    for hours, rules in ((1, 0), (2, 0), (3, 1)):  # the edge does watch it: two hours of reports say so
        report(core, at(hours=hours), "Porch")
        assert seen(core, at(hours=hours))[0] == rules, hours


def test_a_late_report_is_no_first_one_after_the_others_expired(core):
    """Also when nothing but the visit is left of the camera, and however long ago that was."""
    report(core, NOW, "Porch")
    rule(core, zone="Porch")
    entered(core, at(minutes=1))
    report(core, at(minutes=5))
    core.apply_retention(at(days=8))
    report(core, at(seconds=30), "Porch", arrived=at(days=8, hours=1))
    assert seen(core, at(days=8, hours=1))[0] == 0


def test_a_late_report_is_no_first_one_after_the_node_was_forgotten_and_restored(core):
    report(core, NOW, "Porch")
    entered(core, at(minutes=1))
    report(core, at(minutes=5))
    Attention(core).forget("pi", at(minutes=30), "admin")
    core.apply_retention(at(days=8))
    Attention(core).restore("pi", at(days=8), "admin")
    report(core, at(seconds=30), "Porch", arrived=at(days=8, hours=1))
    assert AlertRules(core).zones_shown(at(days=8, hours=1)) == set()


def test_the_reports_of_one_camera_that_were_deleted_say_nothing_of_another(core):
    report(core, NOW, "Porch")
    report(core, at(minutes=2), "Gate", sensor="b-cam")
    core.delete_events(at(minutes=3), "admin", since="2026-03-11T12:01:00Z", until="2026-03-11T12:03:00Z")
    assert described(core, at(minutes=4)) == (["Porch"], True)
    assert AlertRules(core).zones_shown(at(minutes=4)) == {("pi", "a-cam", "Porch")}
    assert "b-cam" not in json.dumps(core.audit_log())


def test_a_sensors_missing_reports_do_not_outlive_their_arrival_numbers(core):
    """SQLite gives the numbers above the last event left again: what is new then is not what was deleted."""
    for minutes in range(9):
        report(core, at(minutes=minutes), "Porch")
    for since in ("2026-03-11T12:08:00Z", "2026-03-11T11:00:00Z"):
        core.delete_events(at(minutes=9), "admin", since=since, until="2026-03-11T13:00:00Z")
    report(core, at(minutes=10), "Porch")
    assert described(core, at(minutes=11)) == (["Porch"], True)


def test_very_many_sensors_with_missing_reports_are_kept_as_one_entry_for_all(core, monkeypatch):
    monkeypatch.setattr("signalweave_core.service.MAX_GONE", 2)
    for n in range(3):
        report(core, at(minutes=n), "Porch", sensor=f"{n}-cam")
    core.delete_events(at(minutes=4), "admin", since="2026-03-11T11:00:00Z", until="2026-03-11T13:00:00Z")
    (value,) = core.db.execute("SELECT value FROM settings WHERE key='zone_reports_gone'").fetchone()
    assert json.loads(value) == {"every": 0 if core.storage.name == "sqlite" else 6, "sensors": []}
    report(core, at(minutes=5), "Porch")
    assert AlertRules(core).zones_shown(at(minutes=6)) == set()


@pytest.mark.parametrize("read", ["zones_shown", "zones_described"])
def test_a_deletion_while_the_reports_are_read_does_not_bring_a_masked_zone_back(tmp_path, monkeypatch, read):
    """The API reads while another connection deletes: what is read is the state before or after, never of both."""
    core, api = CoreService(str(tmp_path / "core.db")), CoreService(str(tmp_path / "core.db"), backfill=False)
    try:
        entered(core, at(minutes=-1))
        for m in range(0, 126, 25):
            report(core, at(minutes=m), "Porch")
        now, real = at(minutes=131), AlertRules._reports

        def reports(self, *args, **kw):
            out = real(self, *args, **kw)
            if self.core is api:
                report(core, at(minutes=130))  # Porch is masked
                core.delete_events(now, "admin", since=format_ts(NOW), until=format_ts(now), prefix="sensor.")
            return out
        before = getattr(AlertRules(api), read)(now)
        monkeypatch.setattr(AlertRules, "_reports", reports)
        during = getattr(AlertRules(api), read)(now)
        monkeypatch.setattr(AlertRules, "_reports", real)
        after = getattr(AlertRules(api), read)(now)
        assert before != after and during in (before, after)
        assert not api.db.in_transaction
    finally:
        api.close()
        core.close()


@pytest.mark.parametrize("kind", ["vision.vehicle.entered", "presence.enrolled_device"])
@pytest.mark.parametrize("before", [False, True])
def test_no_event_that_a_viewer_is_not_told_of_hides_another_zone(core, kind, before):
    """Neither one that comes hours after the last report nor one from days before the first."""
    more = {"track_id": "t9"} if kind.startswith("vision") else {"enrollment_ref": "tablet", "present": True}
    if before:
        store(core, kind, at(days=-3), zone="Porch", **more)
    report(core, NOW, "Drive")
    rule(core, zone="Drive")
    entered(core, at(minutes=1), zone="Drive")
    if not before:
        store(core, kind, at(minutes=-5), arrived=at(hours=5), zone="Porch", **more)
        store(core, kind, at(hours=5), zone="Porch", **more)
    assert seen(core, at(hours=5)) [0::2] == (1, 1)


def test_no_presence_event_shows_a_viewer_the_name_of_a_zone(core):
    store(core, "presence.enrolled_device", NOW, sensor="ble", zone="Hall", enrollment_ref="tablet", present=True)
    rule(core, zone="Hall")
    assert seen(core, at(minutes=1))[0] == 0 and seen(core, at(minutes=1), viewer=False)[0] == 1
    assert AlertRules(core).zones_in_use(at(minutes=1)) == {("pi", "Hall")}


def test_a_mask_reported_with_a_clock_that_is_wrong_by_years_outlives_the_sweep(core):
    report(core, NOW, "Porch")
    entered(core, at(minutes=1))
    for minutes in (2, 3):  # a node without a clock starts in 1970
        report(core, datetime(1970, 1, 1, 0, minutes, tzinfo=UTC), arrived=at(minutes=minutes))
    core.apply_retention(at(minutes=30))
    report(core, NOW + timedelta(seconds=1), "Porch", arrived=at(minutes=31))
    assert AlertRules(core).zones_shown(at(minutes=32)) == set()
    assert core.retention_preview({"short": 7}, at(days=6)) == {"short": 0}
    core.apply_retention(at(days=8))
    assert core.db.execute("SELECT COUNT(*) FROM events WHERE event_type LIKE 'sensor.%'").fetchone() == (0,)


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


@pytest.mark.parametrize("seed", range(20))
def test_no_masked_zone_is_shown_once_a_report_from_after_the_mask_has_come(seed, tmp_path):
    """A camera with random masks, starts and clock steps, behind a connection that fails, delays and reorders, and a
    server on which reports are deleted (a range, all, of one type, with those of another camera), expire after a day or
    a week, and which starts again. What is delivered keeps to one thing: while the edge is connected, its current
    report comes within 55 minutes of when one was due, whatever else comes. Checked after every arrival."""
    pick, path, minute = random.Random(seed), str(tmp_path / "core.db"), 0
    core = CoreService(path)
    core.throwaway_data()
    core.set_retention({"short": pick.choice([1, 7])}, NOW, "admin")
    waiting, masked_at, told, shown = [], {}, {}, 0  # told: zone -> core has a report from after its latest masking
    masks, clock, due, down_until, checks, latest = set(), 0, 0, 0, 0, -1  # latest: when the newest that came was made
    try:
        while minute < 5 * 1440:
            now = at(minutes=minute)
            if pick.random() < 0.002:
                zone = pick.choice(["Porch", "Drive"])
                if zone in masks:
                    masks.discard(zone)
                    masked_at.pop(zone)
                else:
                    masks.add(zone)
                    masked_at[zone] = minute
                    told[zone] = False
                due = minute  # it takes a start of the edge
            if pick.random() < 0.001:
                due = minute  # a start of the edge
            late_ones = any(told[z] and w[0] < since for z, since in masked_at.items() for w in waiting)
            if pick.random() < (0.02 if late_ones else 0.0008):  # more often while it matters most
                since, until = sorted(pick.randrange(-200, minute + 200) for _ in range(2))
                if pick.random() < 0.4:
                    since, until = -10 * 1440, minute + 1440
                core.delete_events(now, "admin", since=format_ts(at(minutes=since)), until=format_ts(at(minutes=until)),
                                   prefix=pick.choice(["", "sensor.", "sensor.zones", "sensor.adapter"]))
            if minute % 60 == 30:
                core.apply_retention(now)
                report(core, now, "Gate", sensor="b-cam", retention="short")
            if pick.random() < 0.0005:
                core.close()
                core = CoreService(path)
                core.throwaway_data()
            if pick.random() < 0.002:
                clock = pick.choice([0, 0, -7000, -300, -30, 4, 40, 50, 300, 900])
            if pick.random() < 0.001 and minute > down_until + 240 and not any(w[0] > latest for w in waiting):
                down_until = minute + pick.randrange(10, 1500)
            if minute >= due:
                due = minute + 60
                late = pick.choice([0, 0, 1, 20, 55]) if pick.random() < 0.8 else None
                waiting.append((minute, clock, sorted({"Porch", "Drive"} - masks), late))
            if minute >= down_until:
                newest = max((w[0] for w in waiting), default=None)
                owed = min((w[0] for w in waiting if w[0] > latest), default=0)  # a start does not begin the wait anew
                pick.shuffle(waiting)
                for made in list(waiting):
                    at_, step, zones, late = made
                    waited = minute - max(owed, down_until)
                    current = at_ == newest and waited >= (55 if late is None else late)
                    if not (current or pick.random() < 0.02):
                        continue
                    stamp = at(minutes=at_ + step, microseconds=at_)  # no two are the same
                    if stamp > now + timedelta(hours=1):
                        # core puts it off. The edge's clock is ahead now or was: what it reports by a right one comes
                        if step == clock and current:
                            clock, due = 0, minute + 1
                        continue
                    waiting.remove(made)
                    latest = max(latest, at_)
                    report(core, stamp, *zones, arrived=now)
                    if pick.random() < 0.1:
                        entered(core, stamp, arrived=now)
                    for zone, since in masked_at.items():
                        told[zone] = told[zone] or at_ >= since
                    visible = {z for _, sensor, z in AlertRules(core).zones_shown(now) if sensor == "a-cam"}
                    wrong = {z for z in visible & masks if told[z]}
                    assert not wrong, (seed, minute, wrong)
                    shown += len(visible)
                    checks += 1
            minute += 1
        assert checks > 50 and shown, "not by hiding everything"
    finally:
        core.close()


# -- what an operator may start an edit from ------------------------------------------------------------------------
def described(core, now, node="pi"):
    """(names of the zones on the map, whether that is what the camera has)"""
    zones, certain = AlertRules(core).zones_described(now)[node, "a-cam"]
    return sorted(z["zone"] for z in zones), certain


@pytest.mark.parametrize("ahead,certain", [(300, True), (301, False)])
def test_a_clock_that_was_ahead_makes_the_next_change_wait_for_two_hours(core, ahead, certain):
    report(core, at(seconds=ahead), "Porch", arrived=NOW)
    report(core, at(minutes=10), "Drive")
    assert described(core, at(minutes=11)) == (["Drive"] if certain else ["Drive", "Porch"], certain)
    for minutes in (70, 130):
        assert described(core, at(minutes=minutes - 1))[1] is certain
        report(core, at(minutes=minutes), "Drive")
    assert described(core, at(minutes=131)) == (["Drive"], True)


@pytest.mark.parametrize("node", ["pi", "n" * 70])
def test_so_does_an_event_that_core_put_off(core, node):
    e = make_event(event_type="sensor.health", when=at(hours=2), sensor_id="a-cam", node_id=node, adapter="test",
                   synthetic=False, retention_category="standard", metadata={"state": "ok"})
    report(core, at(minutes=-20), "Porch", node=node)
    assert core.ingest(json.dumps(e.to_dict()), NOW) == "deferred"
    report(core, at(minutes=1), "Drive", node=node)
    assert described(core, at(minutes=2), node) == (["Drive", "Porch"], False)


@pytest.mark.parametrize("late,certain", [(300, True), (301, False)])
def test_a_report_settles_it_only_if_it_came_when_it_was_made(core, late, certain):
    report(core, at(hours=-1), "Porch")
    report(core, NOW, "Drive", arrived=at(seconds=late))
    assert described(core, at(minutes=10))[1] is certain


@pytest.mark.parametrize("seconds,names", [(0, ["Porch"]), (1, [])])
def test_the_map_forgets_a_camera_after_two_hours(core, seconds, names):
    report(core, NOW, "Porch")
    assert described(core, at(hours=2, seconds=seconds)) == (names, True)


@pytest.mark.parametrize("before,names", [(0, ["Drive", "Gate"]), (1, ["Gate"])])
def test_an_uncertain_map_shows_the_last_two_hours_of_reports_and_the_one_with_the_latest_stamp(core, before, names):
    report(core, at(minutes=1), "Hall")
    report(core, at(hours=-6), "Drive", arrived=at(hours=1, seconds=-before))
    report(core, at(hours=-5), "Gate", arrived=at(hours=3))
    assert described(core, at(hours=3)) == (sorted([*names, "Hall"]), False)


def test_what_was_stored_last_does_not_settle_it_if_the_report_after_it_was_deleted(core):
    report(core, NOW)
    report(core, at(minutes=5), "Porch")
    core.delete_events(at(minutes=6), "admin", since="2026-03-11T12:05:00Z", until="2026-03-11T12:06:00Z")
    assert described(core, at(minutes=7)) == ([], False)


def test_a_sensor_without_a_health_report_does_not_make_a_viewers_alert_real(core):
    for m in range(-60, -29, 5):
        store(core, "sensor.health", at(minutes=m), sensor="b-cam", state="ok")
    core.db.execute("UPDATE events SET synthetic=1")
    core.db.commit()
    entered(core, at(minutes=-30), None)
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    for viewer, simulated in ((True, 1), (False, 0)):
        [alert] = AlertRules(core).current(NOW, UTC, viewer=viewer, hidden=HIDDEN if viewer else ())["alerts"]
        assert (alert["count"], alert["simulated"]) == (1, simulated)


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
