"""Saved alert rules (ADR-0027): what may be saved, what matches, what the history lists and who sees what.

`NOW` is given to core and to the rules; only the API tests at the end use the wall clock, with data of a moment ago."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from signalweave_core import CoreService, privacy_surface
from signalweave_core.alertrules import (
    ACTIVITY_TYPES,
    COOLDOWNS,
    MAX_RULES,
    AlertRules,
    TooManyRules,
    check,
    check_quiet,
    in_hours,
    site_clock,
)
from signalweave_core.attention import Attention
from signalweave_events import format_ts, make_event
from signalweave_events.privacy import EVENT_TYPES

UTC, BERLIN = timezone.utc, ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 3, 11, 12, 0, tzinfo=UTC)  # a Wednesday
SQUARE = [0.1, 0.1, 0.9, 0.1, 0.9, 0.9]
HIDDEN = ("presence.", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option", "sensor.view", "node.command",
          "node.status", "node.software", "rf.sweep")
RULE = {"kind": "activity", "type": "vision.vehicle.entered", "zone": "Porch", "days": [0, 1, 2, 3, 4, 5, 6],
        "start": 0, "end": 0, "source": "all", "cooldown": 30, "enabled": True}
SYSTEM = {"kind": "system", "level": "all", "cooldown": 30, "enabled": True}


@pytest.fixture
def core():
    c = CoreService()
    yield c
    c.close()


def store(core, kind, at, *, arrived=None, node="pi", sensor="pi-cam", zone=None, synthetic=False, **metadata):
    e = make_event(event_type=kind, when=at, sensor_id=sensor, node_id=node, adapter="test", zone=zone,
                   synthetic=synthetic, retention_category="standard", metadata=metadata)
    assert core.ingest(json.dumps(e.to_dict()), arrived or at) == "accepted"
    return e.event_id


def zones(core, at, *names, **kw):
    for name in names:
        store(core, "sensor.zones", at, zone=name, polygon=SQUARE, **kw)


def entered(core, at, zone="Porch", **kw):
    return store(core, "vision.vehicle.entered", at, zone=zone, track_id="t1", **kw)


def save(core, now=NOW, **changes):
    return AlertRules(core).save({**RULE, **changes}, now, now, "op")


def current(core, now=NOW, tz=UTC, viewer=False):
    return AlertRules(core).current(now, tz, viewer=viewer, hidden=HIDDEN if viewer else ())


def past(core, now=NOW, tz=UTC, viewer=False, days=7):
    return AlertRules(core).past(now - timedelta(days=days), now, tz, viewer=viewer, hidden=HIDDEN if viewer else ())


def ago(**kw):
    return NOW - timedelta(**kw)


# -- what may be saved ---------------------------------------------------------------------------------------------
BAD = [
    ({"type": "vision.unicorn.entered"}, "unknown type"), ({"type": "sensor.health"}, "not an activity"),
    ({"type": ["vision.vehicle.entered"]}, "type is a list"), ({"zone": "Nowhere"}, "zone nobody reports"),
    ({"zone": ""}, "empty zone"), ({"zone": 5}, "zone number"), ({"zone": {}}, "zone object"),
    ({"days": []}, "no days"), ({"days": [7]}, "day 7"), ({"days": [-1]}, "day -1"), ({"days": [1, 1]}, "twice"),
    ({"days": [0, 1, 2, 3, 4, 5, 6, 0]}, "eight days"), ({"days": [True]}, "bool day"), ({"days": [1.0]}, "float"),
    ({"days": "12"}, "days text"), ({"days": [[1]]}, "nested"), ({"days": list(range(1000))}, "oversized"),
    ({"start": 1440}, "24:00"), ({"start": -1}, "before midnight"), ({"end": "06:00"}, "text"), ({"end": True}, "bool"),
    ({"start": 10.5}, "half a minute"), ({"source": "both"}, "source"), ({"source": None}, "no source"),
    ({"cooldown": 7}, "cooldown"), ({"cooldown": 0}, "no cooldown"), ({"cooldown": "30"}, "cooldown text"),
    ({"cooldown": 30.0}, "cooldown float"), ({"enabled": 1}, "enabled"), ({"name": "my rule"}, "a name"),
    ({"id": "x"}, "an id"), ({"kind": "other"}, "kind"), ({"kind": ["system"]}, "kind list"),
    ({"level": "all"}, "a field of the other kind")]


@pytest.mark.parametrize("change", [b[0] for b in BAD], ids=[b[1] for b in BAD])
def test_a_bad_rule_is_refused_and_its_text_is_not_repeated(core, change):
    zones(core, ago(minutes=1), "Porch")
    before = core.audit_log()
    with pytest.raises(ValueError) as e:
        save(core, **change)
    assert "unicorn" not in str(e.value) and "Nowhere" not in str(e.value) and "my rule" not in str(e.value)
    assert AlertRules(core).load()["rules"] == [] and core.audit_log() == before


@pytest.mark.parametrize("bad", [None, [], "x", 5, {}, {**SYSTEM, "level": "warning"}, {**SYSTEM, "level": ["all"]},
                                 {k: v for k, v in SYSTEM.items() if k != "enabled"}, {**SYSTEM, "zone": None},
                                 {k: v for k, v in RULE.items() if k != "days"}])
def test_a_rule_has_exactly_its_fields(bad):
    with pytest.raises(ValueError):
        check(bad, {"Porch"})


def test_every_activity_type_is_registered_and_the_periodic_ones_are_not_offered():
    assert set(ACTIVITY_TYPES) < set(EVENT_TYPES) and len(ACTIVITY_TYPES) == 18
    assert not any(t.startswith(("sensor.", "node.", "audit.", "rf.", "gps.", "weather.")) for t in ACTIVITY_TYPES)
    for t in ACTIVITY_TYPES:
        assert check({**RULE, "type": t}, {"Porch"}, {"Porch"})["type"] == t


def test_a_zone_shaped_like_an_address_is_refused_even_if_a_lab_sensor_reports_it():
    with pytest.raises(ValueError):
        check({**RULE, "zone": "AA-BB-CC-DD-EE-FF"}, {"AA-BB-CC-DD-EE-FF"})


@pytest.mark.parametrize("bad", [{}, [], [1, 2], {"start": 1}, {"start": 1, "end": 1}, {"start": 1, "end": 1440},
                                 {"start": 1, "end": 2, "x": 3}, {"start": "1", "end": 2}, True, "off"])
def test_bad_quiet_hours_are_refused(bad):
    with pytest.raises(ValueError):
        check_quiet(bad)


def test_rules_and_quiet_hours_survive_a_restart_and_are_audited_with_the_change(tmp_path):
    path = str(tmp_path / "core.db")
    c = CoreService(path)
    zones(c, ago(minutes=1), "Porch")
    rules = AlertRules(c)
    a = save(c, days=[4, 0])
    b = rules.save(SYSTEM, NOW, NOW, "op")
    rules.set_quiet({"start": 60, "end": 120}, NOW, "op")
    changed = rules.save({**RULE, "enabled": False}, NOW, NOW, "ed", a["id"])
    c.close()
    c = CoreService(path)
    assert AlertRules(c).load() == {"rules": [changed, b], "quiet": [60, 120]}
    assert changed["id"] == a["id"] and a["days"] == [0, 4]
    AlertRules(c).remove(b["id"], NOW, "op")
    log = [(k, d) for _, k, d in c.audit_log() if k.startswith("alert.")]
    assert [k for k, _ in log] == ["alert.rule_added", "alert.rule_added", "alert.quiet_changed", "alert.rule_changed",
                                   "alert.rule_removed"]
    assert log[0][1] == {"by": "op", **a} and log[3][1] == {"by": "ed", **changed}
    assert log[2][1] == {"by": "op", "quiet": [60, 120]} and log[4][1] == {"by": "op", "id": b["id"]}
    assert c.verify_audit()
    c.close()


def test_saving_what_is_there_already_writes_no_record(core):
    zones(core, ago(minutes=1), "Porch")
    rule = save(core)
    n = len(core.audit_log())
    AlertRules(core).save(RULE, NOW, NOW, "op", rule["id"])
    AlertRules(core).set_quiet(None, NOW, "op")
    assert len(core.audit_log()) == n


def test_the_number_of_rules_is_limited_and_a_full_list_can_still_be_changed(core):
    rules = AlertRules(core)
    saved = [rules.save(SYSTEM, NOW, NOW, "op") for _ in range(MAX_RULES)]
    assert len({r["id"] for r in saved}) == MAX_RULES
    with pytest.raises(TooManyRules):
        rules.save(SYSTEM, NOW, NOW, "op")
    rules.save({**SYSTEM, "enabled": False}, NOW, NOW, "op", saved[0]["id"])
    rules.remove(saved[1]["id"], NOW, "op")
    rules.save(SYSTEM, NOW, NOW, "op")
    assert len(rules.load()["rules"]) == MAX_RULES
    for call in (lambda: rules.remove("nope", NOW, "op"), lambda: rules.save(SYSTEM, NOW, NOW, "op", "nope")):
        with pytest.raises(KeyError):
            call()


# -- hours, weekdays and clock changes -----------------------------------------------------------------------------
def matches(at, rule, tz=UTC):
    return in_hours({**RULE, **rule}, *site_clock(tz)(format_ts(at)))


def test_the_start_is_inside_and_the_end_is_not():
    night = {"start": 22 * 60, "end": 6 * 60}
    day = datetime(2026, 3, 10, tzinfo=UTC)
    assert not matches(day + timedelta(hours=21, minutes=59, seconds=59, microseconds=999999), night)
    assert matches(day + timedelta(hours=22), night)
    assert matches(day + timedelta(hours=5, minutes=59, seconds=59, microseconds=999999), night)
    assert not matches(day + timedelta(hours=6), night)


def test_after_midnight_belongs_to_the_day_the_range_began():
    weekdays = {"start": 22 * 60, "end": 6 * 60, "days": [0, 1, 2, 3, 4]}
    sunday, monday, friday, saturday = (datetime(2026, 3, d, tzinfo=UTC) for d in (8, 9, 13, 14))
    assert matches(saturday + timedelta(hours=2), weekdays)       # Friday night
    assert not matches(saturday + timedelta(hours=23), weekdays)
    assert not matches(monday + timedelta(hours=2), weekdays)     # Sunday night
    assert matches(monday + timedelta(hours=22), weekdays) and matches(friday + timedelta(hours=22), weekdays)
    assert not matches(sunday + timedelta(hours=23), weekdays)
    assert matches(monday + timedelta(hours=2), {**weekdays, "days": [6]})  # Monday 02:00 wraps to Sunday


def test_the_same_time_twice_is_a_whole_day_from_that_time():
    monday = datetime(2026, 3, 9, tzinfo=UTC)
    assert all(matches(monday + timedelta(minutes=m), {"days": [0]}) for m in range(1440))
    assert not matches(monday - timedelta(minutes=1), {"days": [0]})
    from_six = {"start": 360, "end": 360, "days": [0]}
    assert matches(monday + timedelta(hours=6), from_six) and matches(monday + timedelta(hours=29), from_six)
    assert not matches(monday + timedelta(hours=5), from_six) and not matches(monday + timedelta(hours=30), from_six)


def test_hours_when_the_clocks_change():
    # Berlin 2026-03-29: 01:59:59 is followed by 03:00 (01:00Z). 2026-10-25: 02:00 to 03:00 comes twice (00:00Z, 01:00Z)
    spring, autumn = datetime(2026, 3, 29, tzinfo=UTC), datetime(2026, 10, 25, tzinfo=UTC)
    skipped = {"start": 120, "end": 180}
    assert not any(matches(spring + timedelta(minutes=m), skipped, BERLIN) for m in range(-120, 1440))
    until_half_past = {"start": 22 * 60, "end": 150, "days": [5]}  # Saturday 22:00 to 02:30
    assert matches(spring + timedelta(minutes=59), until_half_past, BERLIN)
    assert not matches(spring + timedelta(minutes=60), until_half_past, BERLIN)  # the clock reads 03:00
    twice = {"start": 120, "end": 150, "days": [6]}
    assert [m for m in range(-60, 180) if matches(autumn + timedelta(minutes=m), twice, BERLIN)] \
        == [*range(0, 30), *range(60, 90)]
    assert matches(autumn - timedelta(hours=3), {"start": 23 * 60, "end": 0, "days": [5]}, BERLIN)  # 23:00 on Saturday


# -- what matches now ----------------------------------------------------------------------------------------------
def test_matches_are_grouped_by_rule_and_only_what_the_rule_names_counts(core):
    zones(core, ago(minutes=50), "Porch", "Drive")
    rule = save(core)
    other = save(core, zone="Drive", type="vision.vehicle.exited")
    keys = [entered(core, ago(minutes=m)) for m in (20, 10, 1)]
    entered(core, ago(minutes=5), zone="Drive")                                       # another zone
    store(core, "vision.person.entered", ago(minutes=5), zone="Porch", track_id="p")  # another type
    entered(core, ago(minutes=5), zone=None)
    out = current(core)
    assert [a["rule"] for a in out["alerts"]] == [rule["id"]] and other["id"] in {r["id"] for r in out["rules"]}
    [a] = out["alerts"]
    assert (a["count"], a["simulated"], a["zones"], a["keys"]) == (3, 0, ["Porch"], keys[::-1])
    assert a["latest"].startswith("2026-03-11T11:59:00")
    AlertRules(core).save({**RULE, "enabled": False}, NOW, NOW, "op", rule["id"])
    assert current(core)["alerts"] == [] and past(core)["entries"] == []


def test_only_what_arrived_within_the_cooldown_is_new(core):
    zones(core, ago(minutes=59), "Porch")
    save(core, cooldown=30)
    entered(core, ago(minutes=31))
    assert current(core)["alerts"] == []
    entered(core, ago(minutes=30))
    assert current(core)["alerts"][0]["count"] == 1


def test_real_and_simulated(core):
    zones(core, ago(minutes=50), "Porch")
    ids = {s: save(core, source=s)["id"] for s in ("all", "real", "simulated")}
    entered(core, ago(minutes=2), synthetic=True)
    assert {(a["rule"], a["count"], a["simulated"]) for a in current(core)["alerts"]} \
        == {(ids["all"], 1, 1), (ids["simulated"], 1, 1)}
    entered(core, ago(minutes=1))
    assert {(a["rule"], a["count"], a["simulated"]) for a in current(core)["alerts"]} \
        == {(ids["all"], 2, 1), (ids["simulated"], 1, 1), (ids["real"], 1, 0)}
    assert {(e["rule"], e["count"], e["simulated"]) for e in past(core)["entries"]} \
        == {(ids["all"], 2, 1), (ids["simulated"], 1, 1), (ids["real"], 1, 0)}


def test_an_event_that_arrives_late_matches_by_its_own_time(core):
    zones(core, ago(minutes=50), "Porch")
    rule = save(core, start=2 * 60, end=3 * 60)
    entered(core, NOW.replace(hour=2, minute=30), arrived=NOW)            # held by the edge for hours
    entered(core, NOW.replace(hour=11, minute=30), arrived=NOW)           # its own time is outside
    entered(core, NOW.replace(hour=2, minute=30) - timedelta(days=2), arrived=NOW)  # too old for a banner
    [a] = current(core)["alerts"]
    assert (a["rule"], a["count"]) == (rule["id"], 1) and "T02:30" in a["latest"]
    assert [(e["first"][:16], e["late"]) for e in past(core)["entries"]] \
        == [("2026-03-11T02:30", True), ("2026-03-09T02:30", True)]


def test_a_clock_step_back(core):
    """Core's clock was an hour ahead and is put right: what was stored before is not new, what comes after is."""
    zones(core, ago(minutes=50), "Porch")
    rule = save(core)
    entered(core, NOW, arrived=NOW + timedelta(hours=1))
    assert current(core)["alerts"] == []
    key = entered(core, NOW)
    assert [(a["rule"], a["keys"]) for a in current(core)["alerts"]] == [(rule["id"], [key])]
    assert sum(e["count"] for e in past(core)["entries"]) == 2


def test_a_zone_that_was_renamed_or_removed(core):
    zones(core, ago(hours=5), "Porch", "Drive")
    rule = save(core, now=ago(hours=4))
    entered(core, ago(hours=4))
    assert current(core)["rules"][0]["zone_reported"] is True
    zones(core, ago(minutes=5), "Veranda", "Drive")  # Porch became Veranda
    entered(core, ago(minutes=1), zone="Veranda")
    out = current(core)
    assert out["alerts"] == [] and out["rules"][0]["zone_reported"] is False
    assert [e["count"] for e in past(core)["entries"]] == [1]  # what it matched while it was there
    with pytest.raises(ValueError):
        save(core)  # no new rule on it
    AlertRules(core).save({**RULE, "enabled": False}, NOW, NOW, "op", rule["id"])  # but the old one can be changed
    AlertRules(core).save({**RULE, "zone": "Veranda"}, NOW, NOW, "op", rule["id"])
    assert current(core)["alerts"][0]["count"] == 1


def test_zones_in_use(core):
    def names(now=NOW):
        return AlertRules(core).zones_in_use(now)
    assert names() == set()
    zones(core, ago(hours=30), "Porch")
    assert names() == {("pi", "Porch")}, "a camera that is offline keeps its zones"
    store(core, "sensor.health", ago(hours=1), state="ok")
    assert names() == set(), "it reports, and no zone: all were removed or masked"
    zones(core, ago(minutes=30), "Drive")
    store(core, "contact.state", ago(days=2), sensor="door", zone="Hall", name="front", open=True)
    entered(core, ago(minutes=20), zone="Porch")  # not enough: this camera reports its zones
    assert names() == {("pi", "Drive"), ("pi", "Hall")}
    assert names(NOW + timedelta(days=5, hours=2)) == {("pi", "Drive")}


def description(core, at, *names, sensor="pi-cam"):
    """What the edge sends once an hour and at a start: one event for the sensor, one for each zone not masked."""
    e = make_event(event_type="sensor.adapter", when=at, sensor_id=sensor, node_id="pi", adapter="edge-supervisor",
                   synthetic=False, retention_category="standard", metadata={"adapter": "motion", "synthetic": False})
    assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"
    zones(core, at, *names, sensor=sensor)


def seen_by_viewer(core, now):
    out, history = current(core, now=now, viewer=True), past(core, now=now, viewer=True)
    return len(out["rules"]), len(out["alerts"]), len(history["rules"]), len(history["entries"])


@pytest.mark.parametrize("others", [(), ("Drive",)])
@pytest.mark.parametrize("days", [None, {"short": 1}, {"short": 3, "standard": 30}, {"short": 14, "standard": 180}])
def test_a_masked_zone_stays_hidden_from_viewers_when_its_last_report_expires(core, days, others):
    """Also when the camera watches no other zone, so that nothing says that it ever reported any."""
    if days:
        core.set_retention(days, ago(minutes=1), "admin")
    description(core, NOW, "Porch", *others)
    save(core, now=NOW)
    save(core, now=NOW, zone=None)
    entered(core, NOW + timedelta(minutes=30))
    assert seen_by_viewer(core, NOW + timedelta(minutes=31)) == (2, 2, 2, 2)
    for hour in range(1, 24 * 9):  # masked from here on
        now = NOW + timedelta(hours=hour)
        description(core, now, *others)
        if hour % 6 == 1:
            core.apply_retention(now)
            assert seen_by_viewer(core, now) == (1, 0, 1, 0), hour
            assert "Porch" not in {zone for _, zone in AlertRules(core).zones_in_use(now)}
    assert past(core, now=now, days=10)["entries"], "an operator still sees what is stored"


@pytest.mark.parametrize("later", [timedelta(seconds=1), timedelta(hours=24), timedelta(days=5)])
def test_masking_the_only_zone_hides_it_at_the_next_description_even_if_the_node_then_goes_off(core, later):
    description(core, NOW, "Porch")
    save(core, now=NOW)
    entered(core, NOW + timedelta(minutes=1))
    assert seen_by_viewer(core, NOW + timedelta(minutes=5)) == (1, 1, 1, 1)
    description(core, NOW + timedelta(minutes=5))
    assert seen_by_viewer(core, NOW + timedelta(minutes=5) + later) == (0, 0, 0, 0)


def test_what_a_camera_saw_does_not_say_which_zones_it_has(core):
    """Its reports may be gone, by a deletion or because the setting was changed twice."""
    entered(core, ago(hours=1))
    assert AlertRules(core).zones_in_use(NOW) == set()


def test_a_sensor_without_zone_reports_counts_for_as_long_as_its_reports_would_be_stored(core):
    core.set_retention({"short": 3}, ago(days=9), "admin")
    description(core, ago(hours=1), sensor="door")
    store(core, "contact.state", ago(days=2, hours=22), sensor="door", zone="Hall", name="front", open=True)
    store(core, "contact.state", ago(days=2, hours=22, seconds=1), sensor="door", zone="Attic", name="top", open=True)
    assert AlertRules(core).zones_in_use(NOW) == {("pi", "Hall")}


def test_a_sensor_without_zone_reports_counts_for_a_week_less_the_two_hours_a_report_may_be_older(core):
    core.set_retention({"short": 14}, ago(days=9), "admin")
    store(core, "contact.state", ago(days=6, hours=22), sensor="door", zone="Hall", name="front", open=True)
    store(core, "contact.state", ago(days=6, hours=22, seconds=1), sensor="door", zone="Attic", name="top", open=True)
    assert AlertRules(core).zones_in_use(NOW) == {("pi", "Hall")}


def test_a_sensor_that_is_no_camera_but_reports_zones_is_judged_by_its_reports(core):
    description(core, ago(hours=3), "Hall", sensor="door")
    store(core, "contact.state", ago(hours=2), sensor="door", zone="Hall", name="front", open=True)
    assert AlertRules(core).zones_in_use(NOW) == {("pi", "Hall")}
    description(core, ago(hours=1), sensor="door")
    assert AlertRules(core).zones_in_use(NOW) == set()


def test_quiet_hours_are_read_on_the_site_clock(core):
    rules = AlertRules(core)
    rules.save(SYSTEM, NOW, NOW, "op")
    rules.set_quiet({"start": 13 * 60, "end": 7 * 60}, NOW, "op")  # noon UTC is 13:00 in Berlin
    assert current(core, tz=BERLIN)["quiet_now"] is True and current(core)["quiet_now"] is False
    assert current(core, now=NOW - timedelta(seconds=1), tz=BERLIN)["quiet_now"] is False
    zones(core, ago(minutes=10), "Porch")
    save(core)
    entered(core, ago(minutes=1))
    entered(core, ago(hours=2))
    assert [e["quiet"] for e in past(core, tz=ZoneInfo("Etc/GMT-2"))["entries"]] == [True, False]
    assert [e["quiet"] for e in past(core, tz=BERLIN)["entries"]] == [False, False]
    rules.set_quiet(None, NOW, "op")
    assert current(core, tz=BERLIN)["quiet"] is None


# -- the history ---------------------------------------------------------------------------------------------------
def test_history_groups_by_cooldown_newest_first(core):
    zones(core, ago(hours=9), "Porch")
    rule = save(core, now=ago(hours=9), cooldown=60)
    for m in (400, 370, 340, 100):  # 340 is a full cooldown after the first: a new group
        entered(core, ago(minutes=m))
    assert [(e["rule"], e["count"], e["first"][11:16], e["last"][11:16]) for e in past(core)["entries"]] \
        == [(rule["id"], 1, "10:20", "10:20"), (rule["id"], 1, "06:20", "06:20"), (rule["id"], 2, "05:20", "05:50")]


@pytest.mark.parametrize("how", ["deleted", "forgotten", "expired"])
def test_history_and_banner_go_with_the_events(core, how):
    zones(core, ago(minutes=50), "Porch")
    save(core)
    entered(core, ago(minutes=1))
    assert len(past(core)["entries"]) == len(current(core)["alerts"]) == 1
    if how == "deleted":
        core.delete_events(NOW, "admin", since=format_ts(ago(minutes=2)), until=format_ts(NOW), prefix="vision.")
    elif how == "forgotten":
        n = privacy_surface.forget_count(core, since=None, until=None, sensor=None, zone="Porch")["count"]
        privacy_surface.forget(core, NOW, "admin", expect=n, since=None, until=None, sensor=None, zone="Porch")
    else:
        core.apply_retention(NOW + timedelta(days=91))
    assert past(core)["entries"] == [] and current(core)["alerts"] == []
    assert "2026" not in json.dumps(AlertRules(core).load()), "the rules keep no trace of a match"


def test_history_is_cut_at_its_limit_and_says_so(core, monkeypatch):
    monkeypatch.setattr("signalweave_core.alertrules.ENTRIES", 3)
    zones(core, ago(hours=9), "Porch")
    save(core, now=ago(hours=9), cooldown=5)
    for m in range(5):
        entered(core, ago(minutes=10 * m))
    out = past(core)
    assert out["more"] is True and [e["first"][11:16] for e in out["entries"]] == ["12:00", "11:50", "11:40"]


# -- system problems -----------------------------------------------------------------------------------------------
def health(core, minutes, state="ok", sensor="pi-cam", node="pi", **kw):
    """One report `minutes` ago."""
    store(core, "sensor.health", ago(minutes=minutes), node=node, sensor=sensor, state=state, **kw)


def test_system_rules_follow_the_list_with_level_ignore_and_maintenance(core):
    rules = AlertRules(core)
    errors = rules.save({**SYSTEM, "level": "error"}, NOW, NOW, "op")["id"]
    everything = rules.save(SYSTEM, NOW, NOW, "op")["id"]
    for m in range(12, -1, -1):
        health(core, m, "degraded")
        health(core, m, "failed", sensor="pi-gps", synthetic=True)

    def counts():
        return {a["rule"]: (a["count"], a["simulated"], a["nodes"]) for a in current(core)["alerts"]}
    assert counts() == {errors: (1, 1, [{"node": "pi", "count": 1}]), everything: (2, 1, [{"node": "pi", "count": 2}])}
    att = Attention(core)
    failed = next(i["id"] for g in att.report(NOW)["nodes"] for i in g["issues"] if i["sensor"] == "pi-gps")
    att.ignore(failed, 24, NOW, "admin")
    assert counts() == {everything: (1, 0, [{"node": "pi", "count": 1}])}
    assert {(e["sensor"], e["ignored"]) for e in past(core)["entries"] if e["rule"] == everything} \
        == {("pi-cam", False), ("pi-gps", True)}
    att.unignore(failed, NOW, "admin")
    att.maintain("pi", "pi-gps", 60, NOW, "admin")
    assert counts() == {everything: (1, 0, [{"node": "pi", "count": 1}])}
    att.maintain("pi", "", 60, NOW, "admin")
    assert counts() == {} and past(core)["entries"] == []


def test_a_banner_is_raised_even_when_core_does_not_evaluate_the_list(core):
    """With core down only the API is left to notice that nothing arrives; a list evaluated lately is only read."""
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    health(core, 0)
    assert current(core)["alerts"] == []
    writes = core.db.total_changes if core.storage.name == "sqlite" else None
    assert current(core, now=NOW + timedelta(seconds=30))["alerts"] == []
    if writes is not None:
        assert core.db.total_changes == writes, "a poll soon after an evaluation writes nothing"
    for m in range(1, 21):
        out = current(core, now=NOW + timedelta(minutes=m, seconds=30))
    assert out["alerts"][0]["count"] == 1


def problems(core, **kw):
    return [(e["node"], e["sensor"], e["first"][11:16], e["last"] and e["last"][11:16], e["severity"])
            for e in past(core, **kw)["entries"]]


def both(core, start, stop, step=5, skip=(), state=None):
    """Reports of two nodes from `start` to `stop` minutes ago; `skip`: (node, sensor or None, from, to) is silent."""
    for m in range(start, stop - 1, -step):
        for node, sensor in (("pi", "pi-cam"), ("pi", "pi-gps"), ("po", "po-cam")):
            if not any(node == n and s in (None, sensor) and a > m > b for n, s, a, b in skip):
                health(core, m, (state or {}).get((sensor, m), "ok"), sensor=sensor, node=node)


def test_faults_and_silence_that_are_over_are_read_back_from_the_reports(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    bad = {("pi-gps", m): "failed" for m in range(300, 279, -5)} | {("pi-gps", 200): "failed"}
    both(core, 600, 0, skip=[("pi", None, 500, 440), ("po", "po-cam", 400, 370)], state=bad)
    # 500 to 440 minutes ago nothing came from pi (offline after 15); po is one sensor, so its silence is its node's
    assert problems(core) == [("pi", "pi-gps", "08:40", "08:45", "error"), ("pi", "pi-gps", "07:00", "07:25", "error"),
                              ("po", None, "05:35", "05:50", "error"), ("pi", None, "03:55", "04:40", "error")]
    AlertRules(core).save({**SYSTEM, "enabled": False}, NOW, NOW, "op", AlertRules(core).load()["rules"][0]["id"])
    assert problems(core) == []


def test_a_short_blip_is_not_a_problem_and_one_quiet_sensor_is_a_warning(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    store(core, "sensor.health", ago(minutes=100, seconds=30), sensor="pi-gps", state="failed")
    both(core, 600, 0, skip=[("pi", "pi-cam", 500, 440)])
    assert problems(core) == [("pi", "pi-cam", "03:55", "04:40", "warning")]
    rules = AlertRules(core)
    rules.save({**SYSTEM, "level": "error"}, NOW, NOW, "op", rules.load()["rules"][0]["id"])
    assert problems(core) == []


def test_when_nothing_came_from_any_node_no_node_is_blamed(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    both(core, 600, 0, skip=[("pi", None, 500, 440), ("po", None, 500, 440)])
    [e] = past(core)["entries"]
    assert (e["node"], e["sensor"], e["first"][11:16], e["last"][11:16]) == (None, None, "03:55", "04:40")
    assert "server was not receiving" in e["text"]


def test_deleted_reports_are_not_taken_for_silence(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    both(core, 600, 0)
    core.delete_events(NOW, "admin", since=format_ts(ago(minutes=400)), until=format_ts(ago(minutes=300)))
    assert past(core)["entries"] == []


def test_deletes_with_extreme_ranges_do_not_break_the_history(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    core.delete_events(NOW, "admin", since="0001-01-01T00:00:00Z", until="9999-12-31T23:59:59Z")
    assert past(core)["entries"] == []


def test_a_problem_inside_maintenance_is_left_out_and_one_that_outlasts_it_is_not(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    both(core, 600, 0, skip=[("pi", None, 500, 440), ("pi", None, 300, 200)])
    att = Attention(core)
    att.maintain("pi", "", 60, ago(minutes=495), "admin")
    assert problems(core) == [("pi", None, "07:15", "08:40", "error")]
    att.maintain("pi", "", 1440, ago(minutes=295), "admin")
    att.end_maintenance("pi", "", ago(minutes=250), "admin")  # it was still silent then
    assert problems(core) == [("pi", None, "07:15", "08:40", "error")]


def test_a_standing_problem_is_listed_once(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    both(core, 60, 0, state={("pi-gps", m): "failed" for m in range(20, -1, -5)})
    Attention(core).evaluate(NOW)
    assert problems(core) == [("pi", "pi-gps", "11:40", None, "error")]


def test_a_forgotten_node_leaves_the_history_of_problems(core):
    AlertRules(core).save(SYSTEM, NOW, NOW, "op")
    both(core, 600, 0, skip=[("po", None, 500, 440), ("po", None, 100, -1)])
    assert ("po", None, "03:55", "04:40", "error") in problems(core)
    Attention(core).forget("po", NOW, "admin")
    assert [p for p in problems(core) if p[0] == "po"] == []


# -- what a viewer sees --------------------------------------------------------------------------------------------
def test_a_viewer_learns_nothing_of_operator_only_types_or_masked_zones(core):
    zones(core, ago(hours=5), "Porch", "Neighbour")
    shown = save(core)["id"]
    anywhere = save(core, zone=None)["id"]
    save(core, now=ago(hours=5), zone="Neighbour")
    save(core, type="presence.enrolled_device", zone=None)
    zones(core, ago(minutes=20), "Porch")  # Neighbour is masked from now on: the camera stops reporting it
    entered(core, ago(minutes=25), zone="Neighbour")
    entered(core, ago(minutes=2))
    store(core, "presence.enrolled_device", ago(minutes=1), sensor="lan", enrollment_ref="ann-phone", present=True)
    for out in (current(core, viewer=True), past(core, viewer=True)):
        assert [r["id"] for r in out["rules"]] == [shown, anywhere]
        found = out.get("alerts", out.get("entries"))
        assert {(a["rule"], a["count"]) for a in found} == {(shown, 1), (anywhere, 1)}
        text = json.dumps(out)
        assert not any(word in text for word in ("Neighbour", "presence", "ann-phone", "max", "hidden"))
    assert len(current(core)["alerts"]) == 4, "an operator sees all four"


def test_no_rules_costs_no_look_at_the_events(core):
    zones(core, ago(minutes=1), "Porch")
    seen = []
    if core.storage.name == "sqlite":
        core.db.set_trace_callback(seen.append)
    assert current(core)["alerts"] == []
    assert not any("FROM events" in s for s in seen)


# -- the API -------------------------------------------------------------------------------------------------------
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api.app import create_app  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402

PW = "correct horse battery"
H = {"x-signalweave": "1"}


@pytest.fixture
def site(tmp_path):
    """(database, app factory, sign-in). The API reads the wall clock, so its data is recent."""
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    accounts = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        accounts.set_user(role, PW, role)
    c = CoreService(db)
    at = datetime.now(UTC)
    zones(c, at - timedelta(minutes=3), "Porch")
    entered(c, at - timedelta(minutes=2), synthetic=True)
    c.close()

    def sign_in(role):
        client = TestClient(create_app(db, auth, secure_cookie=False, tz_name="Europe/Berlin"), base_url="http://localhost")
        assert client.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
        return client
    return db, sign_in


def test_api_a_rule_outlives_sign_out_and_restart_and_only_operators_change_it(site):
    db, sign_in = site
    o = sign_in("operator")
    r = o.post("/api/alerts/rules", json=RULE, headers=H)
    assert r.status_code == 200, r.text
    rule = r.json()
    o.post("/api/logout", headers=H)
    v = sign_in("viewer")  # another app on the same files: a restart
    got = v.get("/api/alerts").json()
    assert [r["id"] for r in got["rules"]] == [rule["id"]] and got["timezone"] == "Europe/Berlin"
    assert (got["alerts"][0]["count"], got["alerts"][0]["simulated"]) == (1, 1)
    assert v.get("/api/alerts/history").json()["entries"][0]["count"] == 1
    path = f"/api/alerts/rules/{rule['id']}"
    refused = [v.post("/api/alerts/rules", json=RULE, headers=H), v.put(path, json=RULE, headers=H),
               v.delete(path, headers=H), v.put("/api/alerts/quiet", json={"quiet": None}, headers=H),
               v.get("/api/alerts/choices")]
    assert [r.status_code for r in refused] == [403] * 5
    o = sign_in("operator")
    assert o.get("/api/alerts/choices").json()["zones"] == ["Porch"]
    assert o.get("/api/alerts/choices").json()["cooldowns"] == list(COOLDOWNS)
    assert o.put(path, json={**RULE, "enabled": False}, headers=H).json()["enabled"] is False
    assert o.get("/api/alerts").json()["alerts"] == []
    assert o.delete(path, headers=H).status_code == 200 and o.delete(path, headers=H).status_code == 404
    assert o.put(path, json=RULE, headers=H).status_code == 404
    kinds = [k for _, k, _ in sign_in("admin").get("/api/audit").json()["records"] if k.startswith("alert.")]
    assert kinds == ["alert.rule_removed", "alert.rule_changed", "alert.rule_added"]


def test_api_refuses_bad_rules_and_too_many(site):
    db, sign_in = site
    o = sign_in("operator")
    for change, what in BAD:
        r = o.post("/api/alerts/rules", json={**RULE, **change}, headers=H)
        assert r.status_code == 422, (what, r.status_code)
        assert "unicorn" not in r.text and "Nowhere" not in r.text and "my rule" not in r.text
    for body in ([], "x", None, {"quiet": 5}, {}, {"quiet": None, "x": 1}):
        assert o.put("/api/alerts/quiet", json=body, headers=H).status_code == 422, body
    assert o.put("/api/alerts/quiet", json={"quiet": {"start": 1, "end": 2}}, headers=H).status_code == 200
    for days in ("0", "91", "x"):
        assert o.get(f"/api/alerts/history?days={days}").status_code == 422
    codes = [o.post("/api/alerts/rules", json=SYSTEM, headers=H).status_code for _ in range(MAX_RULES + 1)]
    assert codes == [200] * MAX_RULES + [409]


# -- a server that cannot store (ADR-0025) -------------------------------------------------------------------------
@pytest.mark.parametrize("told", [True, False], ids=["core says so", "the write fails"])
def test_a_store_that_fails_ends_neither_the_poll_nor_blames_the_nodes(core, monkeypatch, store_error, told):
    for n in range(0, 20):
        store(core, "sensor.health", ago(minutes=20 - n), state="ok")
    save_system = AlertRules(core).save(dict(SYSTEM), NOW, NOW, "op")
    assert Attention(core).report(NOW)["status"] == "clear"
    if told:
        core.db.execute(core.storage.upsert_setting_sql, ("storage_fault", "unwritable"))
        core.db.commit()
    else:
        def full(self, *_a, **_k):
            raise store_error("full")
        monkeypatch.setattr(Attention, "evaluate", full)
    later = NOW + timedelta(hours=3)  # core stored nothing since, so every node looks silent
    seen = current(core, later)
    assert [r["id"] for r in seen["rules"]] == [save_system["id"]] and seen["alerts"] == []
    assert past(core, later)["entries"] == [] and not core.db.in_transaction
    assert core.db.execute("SELECT COUNT(*) FROM attention_issues").fetchone() == (0,)


def test_a_mistake_in_a_statement_is_not_taken_for_a_store_that_fails(core, monkeypatch):
    AlertRules(core).save(dict(SYSTEM), NOW, NOW, "op")

    def wrong(self, *_a, **_k):
        self.db.execute("SELECT * FROM no_such_table")
    monkeypatch.setattr(Attention, "evaluate", wrong)
    with pytest.raises(sqlite3.OperationalError if core.storage.name == "sqlite" else Exception, match="no_such_table"):
        current(core)
