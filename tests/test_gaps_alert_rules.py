"""Gaps in tests/test_alert_rules.py that `scripts/mutants_new_modules.py alertrules problems` found: the exact edges of
every limit, and what is left out of the problems read back from the reports."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService, alertrules
from signalweave_core.alertrules import AlertRules, TooManyRules, check
from signalweave_core.attention import Attention, issue_id
from signalweave_core.problems import past_problems
from signalweave_events import format_ts, make_event, parse_ts

UTC = timezone.utc
NOW = datetime(2026, 3, 11, 12, 0, tzinfo=UTC)
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9]
RULE = {"kind": "activity", "type": "vision.vehicle.entered", "zone": None, "days": [0, 1, 2, 3, 4, 5, 6],
        "start": 0, "end": 0, "source": "all", "cooldown": 30, "enabled": True}
SYSTEM = {"kind": "system", "level": "all", "cooldown": 30, "enabled": True}


@pytest.fixture
def core():
    c = CoreService()
    yield c
    c.close()


def ago(**kw):
    return NOW - timedelta(**kw)


def store(core, kind, at, *, arrived=None, node="pi", sensor="pi-cam", zone=None, synthetic=False, **metadata):
    e = make_event(event_type=kind, when=at, sensor_id=sensor, node_id=node, adapter="test", zone=zone,
                   synthetic=synthetic, retention_category="standard", metadata=metadata)
    assert core.ingest(json.dumps(e.to_dict()), arrived or at) == "accepted"


def entered(core, at, **kw):
    store(core, "vision.vehicle.entered", at, track_id="t1", **kw)


def save(core, now=NOW, **changes):
    return AlertRules(core).save({**RULE, **changes}, now, now, "op")


def current(core, now=NOW):
    return AlertRules(core).current(now, UTC, viewer=False, hidden=())


def past(core, now=NOW):
    return AlertRules(core).past(now - timedelta(days=7), now, UTC, viewer=False, hidden=())


# -- limits --------------------------------------------------------------------------------------------------------
def test_the_limits_are_those_of_the_decision_record(core):
    """ADR-0025 and the guides name these."""
    assert (alertrules.LATE_H, alertrules.ENTRIES, alertrules.KEYS) == (24, 200, 20)
    for minutes in (5, 15, 30, 60, 240, 1440):
        check({**SYSTEM, "cooldown": minutes}, ())
    for _ in range(20):
        save(core)
    with pytest.raises(TooManyRules):
        save(core)


def test_one_day_is_enough():
    assert check({**RULE, "days": [6]}, ())["days"] == [6]


def test_the_rules_are_read_under_the_lock_that_writes_them(core, monkeypatch):
    order = []
    real_lock, real_load = core.storage.begin_write, AlertRules.load
    monkeypatch.setattr(core.storage, "begin_write", lambda *a: (order.append("lock"), real_lock(*a))[1])
    monkeypatch.setattr(AlertRules, "load", lambda self: (order.append("read"), real_load(self))[1])
    save(core)
    assert order[:2] == ["lock", "read"]


def test_a_camera_two_hours_past_its_last_zone_report_has_none(core):
    store(core, "sensor.zones", ago(hours=5), zone="Porch", polygon=SQUARE)
    store(core, "sensor.health", ago(hours=3), state="ok")
    assert AlertRules(core).zones_in_use(NOW) == {("pi", "Porch")}
    store(core, "sensor.health", ago(hours=3) + timedelta(seconds=1), state="ok")
    assert AlertRules(core).zones_in_use(NOW) == set()


# -- banners -------------------------------------------------------------------------------------------------------
def test_new_is_exactly_the_cooldown_of_each_rule_and_one_minute_ahead(core):
    short, long = save(core, cooldown=5)["id"], save(core, cooldown=60)["id"]

    def counts():
        return {a["rule"]: a["count"] for a in current(core)["alerts"]}
    entered(core, ago(minutes=60, seconds=1))
    assert counts() == {}
    entered(core, ago(minutes=60))
    assert counts() == {long: 1}
    entered(core, ago(minutes=5))
    assert counts() == {long: 2, short: 1}
    entered(core, ago(minutes=2), arrived=NOW + timedelta(seconds=60))
    assert counts() == {long: 3, short: 2}
    entered(core, ago(minutes=2), arrived=NOW + timedelta(seconds=61))
    assert counts() == {long: 3, short: 2}


def test_quiet_hours_are_told_to_the_minute_even_without_rules(core):
    AlertRules(core).set_quiet({"start": 700, "end": 735}, NOW, "op")
    assert current(core)["quiet"] == {"start": 700, "end": 735}
    assert current(core)["quiet_now"] is True
    assert current(core, NOW + timedelta(minutes=14))["quiet_now"] is True
    assert current(core, NOW + timedelta(minutes=15))["quiet_now"] is False


def test_a_silent_node_is_simulated_when_its_sensors_are_whatever_its_supervisor_and_others_say(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    store(core, "sensor.health", ago(minutes=60), state="ok", synthetic=True)
    store(core, "node.status", ago(minutes=60), sensor="pi-supervisor", remote_settings=False,
          commands_refused=0)
    for m in range(60, -1, -5):
        store(core, "sensor.health", ago(minutes=m), node="po", sensor="po-cam", state="ok")
    [alert] = current(core)["alerts"]
    assert (alert["nodes"], alert["count"], alert["simulated"]) == ([{"node": "pi", "count": 1}], 1, 1)


def test_the_time_of_a_system_alert_is_that_of_its_newest_problem(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    for m in range(40, -1, -2):
        store(core, "sensor.health", ago(minutes=m), state="failed")
        store(core, "sensor.health", ago(minutes=m), sensor="pi-gps", state="failed" if m <= 10 else "ok")
    [alert] = current(core)["alerts"]
    assert (alert["count"], alert["latest"][11:16]) == (2, "11:50")


# -- history -------------------------------------------------------------------------------------------------------
def test_late_is_more_than_fifteen_minutes(core):
    save(core)
    entered(core, ago(hours=5), arrived=ago(hours=5) + timedelta(minutes=15))
    entered(core, ago(hours=3), arrived=ago(hours=3) + timedelta(minutes=15, seconds=1))
    assert [e["late"] for e in past(core)["entries"]] == [True, False]


def test_a_history_that_is_exactly_full_is_whole(core, monkeypatch):
    monkeypatch.setattr(alertrules, "ENTRIES", 3)
    save(core)
    for h in (1, 2, 3):
        entered(core, ago(hours=h))
    assert (len(past(core)["entries"]), past(core)["more"]) == (3, False)
    entered(core, ago(hours=4))
    assert (len(past(core)["entries"]), past(core)["more"]) == (3, True)


# -- problems read back from the reports ---------------------------------------------------------------------------
# A series is the reports of one sensor, (seconds before NOW, state); a scenario stores several in order of arrival.
def series(*rows, sensor="pi-cam", node="pi", synthetic=False):
    return [(s, node, sensor, state, synthetic) for s, state in rows]


def steady(start, node="po", sensor="po-cam", stop=0):
    """A report every 5 minutes, so that the server is seen to receive."""
    return series(*((s, "ok") for s in range(start, stop - 1, -300)), sensor=sensor, node=node)


def found(*several, standing=(), since=86400, also=lambda core: None):
    """(node, sensor, cause, from, until, simulated), with the times in seconds before NOW."""
    core = CoreService()
    try:
        for s, node, sensor, state, synthetic in sorted((r for one in several for r in one), key=lambda r: -r[0]):
            store(core, "sensor.health", ago(seconds=s), node=node, sensor=sensor, state=state, synthetic=synthetic)
        also(core)
        return [(p["node"], p["sensor"], p["cause"], *(int((NOW - parse_ts(p[k])).total_seconds())
                                                       for k in ("first_seen", "until")), p["simulated"])
                for p in past_problems(core, ago(seconds=since), NOW, list(standing))]
    finally:
        core.close()


@pytest.mark.parametrize("extra,listed", [(0, False), (1, True)])
def test_silence_is_more_than_fifteen_minutes(extra, listed):
    """Of every node, of one node beside another, and of one sensor beside another."""
    quiet = series((5000 + 900 + extra, "ok"), (5000, "ok"))
    other, gps = steady(6000), steady(6000, "pi", "pi-gps")
    # each silence is raised after 900 s: `extra` seconds before the next report
    assert found(quiet) == ([(None, None, "ingest_silent", 5000 + extra, 5000, False)] if listed else [])
    assert found(quiet, other) == ([("pi", None, "node_offline", 5000 + extra, 5000, False)] if listed else [])
    assert found(quiet, other, gps) == ([("pi", "pi-cam", "no_data", 5000 + extra, 5000, False)] if listed else [])


@pytest.mark.parametrize("own,listed", [(900, False), (901, True)])
def test_only_the_silence_of_its_own_counts_for_a_node_or_a_sensor(own, listed):
    """Everyone is silent from 8000 to 6000; the node from `own` seconds before. The same for a sensor in its node."""
    node = found(series((8000 + own, "ok"), (6000, "ok")),
                 series((9500, "ok"), (8900, "ok"), (8000, "ok"), (6000, "ok"), node="po", sensor="po-cam"))
    assert [p[2] for p in node] == ["ingest_silent"] + ["node_offline"] * listed
    sensor = found(steady(12000), series((8900, "ok"), (8000, "ok"), (6000, "ok"), sensor="pi-gps"),
                   series((8000 + own, "ok"), (6000, "ok")))
    assert [p[1:3] for p in sensor] == [(None, "node_offline")] + [("pi-cam", "no_data")] * listed


@pytest.mark.parametrize("state,need", [("failed", 60), ("degraded", 300)])
@pytest.mark.parametrize("short,listed", [(1, False), (0, True)])
def test_a_fault_is_raised_after_exactly_as_long_as_the_list_waits(state, need, short, listed):
    """It lasts until the first good report."""
    got = found(steady(6000), series((5000, state), (5000 - need + short, "ok"), (4300, "ok")))
    assert got == ([("pi", "pi-cam", state, 5000, 5000 - need, False)] if listed else [])


@pytest.mark.parametrize("good,faults", [(299, [(5000, 4501)]), (300, [(5000, 4900), (4600, 4500)])])
def test_an_ok_stretch_of_five_minutes_ends_a_fault(good, faults):
    got = found(steady(6000), series((5000, "failed"), (4900, "ok"), (4900 - good, "failed"), (4800 - good, "ok"),
                                     (4000, "ok")))
    assert [p[3:5] for p in got] == faults


def test_the_bad_time_of_a_flapping_sensor_adds_up_without_the_good():
    flaps = [(5000, "failed"), (4970, "ok"), (4900, "failed"), (4871, "ok")]  # 30 and 29 s
    assert found(steady(6000), series(*flaps, (4300, "ok"))) == []
    assert len(found(steady(6000), series(*flaps[:3], (4870, "ok"), (4300, "ok")))) == 1


def test_a_fault_that_ended_a_moment_ago_is_listed_when_the_list_has_nothing():
    assert found(steady(6000), series((400, "failed"), (200, "ok"), (10, "ok"))) \
        == [("pi", "pi-cam", "failed", 400, 200, False)]


def on_list(seconds, sensor="pi-cam"):
    return [{"id": issue_id("pi", sensor, "failed"), "first_seen": format_ts(ago(seconds=seconds))}]


def test_what_the_list_still_holds_is_not_repeated_but_an_earlier_one_is_listed():
    data = steady(6000), steady(6000, "pi", "pi-gps"), series(
        (5000, "failed"), (4800, "ok"), *((s, "ok") for s in range(4500, 600, -300)), (400, "failed"), (200, "ok"))
    first, second = ("pi", "pi-cam", "failed", 5000, 4800, False), ("pi", "pi-cam", "failed", 400, 200, False)
    assert found(*data) == [first, second]
    assert found(*data, standing=on_list(400)) == [first]
    assert found(*data, standing=on_list(200)) == [first], "raised in the last moment of it"
    assert found(*data, standing=on_list(199)) == [first, second]
    assert found(*data, standing=on_list(400, "pi-gps")) == [first, second]


def maintenance(sensor, *several):
    """Each: (seconds before NOW, minutes, ended so many seconds before NOW or None)"""
    def set_up(core):
        att = Attention(core)
        for start, minutes, ended in several:
            att.maintain("pi", sensor, minutes, ago(seconds=start), "admin")
            if ended is not None:
                att.end_maintenance("pi", sensor, ago(seconds=ended), "admin")
    return set_up


SILENT = series((6000, "ok"), (3000, "ok"))  # raised 5100 seconds ago


@pytest.mark.parametrize("spans,left_out", [
    ([(5100, 60, None)], True), ([(5099, 60, None)], False),  # from the moment it is raised
    ([(5400, 40, None)], True), ([(5400, 39, None)], False),  # to its end
    ([(5400, 60, 3000)], True), ([(5400, 60, 3001)], False),  # ended early
    ([(8000, 15, None), (5400, 60, None)], True), ([(8000, 15, None), (5400, 60, 3001)], False),
    ([(5400, 60, None), (4000, 60, None)], False)])  # set again: neither covers it all
@pytest.mark.parametrize("sensor", ["", "pi-cam"])
def test_maintenance_covers_a_silence_from_when_it_is_raised_to_its_end(sensor, spans, left_out):
    others = [steady(9000)] + ([steady(9000, "pi", "pi-gps")] if sensor else [])
    got = found(SILENT, *others, also=maintenance(sensor, *spans))
    assert got == ([] if left_out else [("pi", sensor or None, "no_data" if sensor else "node_offline", 5100, 3000,
                                         False)])


@pytest.mark.parametrize("start,left_out", [(4870, True), (4869, False)])
def test_maintenance_covers_a_fault_from_when_its_bad_time_is_enough(start, left_out):
    """30 s bad, then ok, then bad from 4900 on: 60 s of bad time are full 4870 seconds ago."""
    flapping = series((5000, "failed"), (4970, "ok"), (4900, "failed"), (4600, "ok"), (4200, "ok"))
    got = found(steady(6000), flapping, also=maintenance("pi-cam", (start, 60, None)))
    assert got == ([] if left_out else [("pi", "pi-cam", "failed", 5000, 4600, False)])


def test_the_first_second_of_the_history_is_in_it():
    fault = series((5000, "failed"), (4800, "ok"), (4000, "ok"))
    assert [p[3] for p in found(steady(6000), fault, since=5000)] == [5000]
    assert found(steady(6000), fault, since=4999) == [], "what is left of it was good"


def test_a_past_problem_is_one_entry_that_counts_one(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    for s, state in ((5000, "failed"), (4800, "ok"), (4400, "ok"), (4000, "ok")):
        store(core, "sensor.health", ago(seconds=s), state=state)
    assert [e["count"] for e in past(core)["entries"] if e["sensor"] == "pi-cam"] == [1]


def test_maintenance_of_another_sensor_covers_nothing():
    assert len(found(SILENT, steady(9000), steady(9000, "pi", "pi-gps"),
                     also=maintenance("pi-gps", (5400, 60, None)))) == 1


def test_maintenance_of_a_node_with_a_long_name_is_found():
    """A name may have 128 characters, and the audit log keeps 64."""
    name = "n" * 100

    def maintain(core):
        Attention(core).maintain(name, "", 60, ago(seconds=5400), "admin")
    silent = series((6000, "ok"), (3000, "ok"), node=name)
    assert len(found(silent, steady(9000))) == 1 and found(silent, steady(9000), also=maintain) == []


def test_maintenance_that_began_a_day_before_the_history_counts():
    """A day is the longest there is, so the audit log is read from one day before."""
    begun = maintenance("", (5100 + 80000, 1440, None))
    assert found(SILENT, steady(9000), since=6000, also=begun) == []


@pytest.mark.parametrize("since,until,left_out", [
    (20000, 9601, False), (20000, 9599, True), (-601, -700, False), (-599, -700, True)])
def test_silence_within_an_hour_of_a_deleted_range_is_not_concluded(since, until, left_out):
    """A deleted range is in event time and a gap in receipt time."""
    def delete(core):
        core.delete_events(NOW, "admin", since=format_ts(ago(seconds=since)), until=format_ts(ago(seconds=until)),
                           prefix="vision.")
    assert (found(SILENT, steady(12000), also=delete) == []) is left_out


def test_a_silent_node_is_simulated_by_the_newest_reports_of_its_own_sensors():
    ended = series((3000, "ok"), synthetic=True)
    assert found(series((6000, "ok")), ended, steady(9000))[0][5] is True
    assert found(series((6000, "ok"), synthetic=True), series((3000, "ok")), steady(9000))[0][5] is False
