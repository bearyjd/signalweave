"""The daily and weekly reports: the visits of each day or week, with what was watched of it. They agree with the
dashboard, an unknown count is an empty cell and never 0, and a viewer learns nothing that is for operators (ADR-0029).
Everything here is made up."""
import csv
import io
import json
import random
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from coverage_site import T0, WIDER, D, H, M, Site, at, stamp
from signalweave_adapter_vision.sim import SimVision
from signalweave_analytics import arrivals_by_day, counted_again, visits_by_day, weekly, zone_counts
from signalweave_analytics.metrics import week_of
from signalweave_core import CoreService
from signalweave_core import arrivals as arrivals_module
from signalweave_core.arrivals import COUNTS, arrivals, coverage_json, periods, totals
from signalweave_core.attention import Attention
from signalweave_events import format_ts, parse_ts
from test_coverage_viewer import BOTH, ONE, shown, store

UTC = timezone.utc
DAY = 24
TIMES = ("state", "length_s", "watched_s", "not_watched_s", "unknown_s", "some_s")
ROW_KEYS = {"period", "starts", "ends", "timezone", "ended", "area", "zone", "data", *COUNTS, *TIMES, "reasons",
            "setup_changes", "may_change", "figures", "view_notes", "node_losses"}


@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


def day(n):
    return (T0 + n * D).date()


def ask(site, since, until, now, by="day", tz=UTC, synthetic=False, zones=None):
    """The rows from one date to another; numbers are days after T0. `now`: hours after T0."""
    since, until = (d if isinstance(d, date) else day(d) for d in (since, until))
    rows = totals(site.core, periods(since, until, by, at(now), tz), at(now), tz, synthetic, zones)
    assert all(row.keys() == ROW_KEYS for row in rows)
    return rows


def of(rows, zone=None):
    return {r["period"]: r for r in rows if r["zone"] == zone}


def counted(rows, column="vehicles", zone=None):
    return [r[column] for r in of(rows, zone).values()]


def see(site, kind, when, track, zone=None, **kw):
    site.put(f"vision.{kind}", when, {"track_id": track}, zone=zone, **kw)


# -- counting -----------------------------------------------------------------------------------------------------
def test_a_visit_counts_once_for_the_site_and_once_in_each_zone_on_each_day(site):
    site.running(2 * DAY, "Drive", "Porch")
    for when, zone in ((9, "Drive"), (9.1, "Porch"), (9.2, "Drive"), (30, "Drive")):  # one track, two zones, two days
        see(site, "vehicle.entered", when, "t1", zone)
    see(site, "vehicle.exited", 9.5, "t1", "Drive")
    see(site, "vehicle.entered", 10, "t2")  # in no zone
    see(site, "person.detected", 11, "p1", "Porch")
    see(site, "person.entered", 11.1, "p1", "Porch")
    see(site, "person.exited", 11.2, "p2", "Porch")
    see(site, "animal.entered", 12, "a1", "Porch")
    see(site, "package.entered", 12, "k1", "Porch")
    see(site, "package.entered", 12, "k1", "Porch", node="n2")  # another node's tracks have the same names
    rows = ask(site, 0, 2, 2 * DAY)
    assert [(r["period"], r["area"], r["zone"]) for r in rows] == [
        (str(day(n)), "zone" if zone else "site", zone) for n in (0, 1) for zone in (None, "Drive", "Porch")]
    assert [[r[c] for c in COUNTS] for r in rows] == [
        [2, 1, 1, 2], [1, 0, 0, 0], [1, 1, 1, 2], [1, 0, 0, 0], [1, 0, 0, 0], [0, 0, 0, 0]]
    week = ask(site, 0, 2, 2 * DAY, "week")
    assert [[r[c] for c in COUNTS] for r in week] == [[2, 1, 1, 2], [1, 0, 0, 0], [1, 1, 1, 2]]


def test_a_visit_without_a_track_is_known_by_its_event_and_motion_is_no_visit():
    events = [{"node_id": "n1", "event_id": f"e{i}", "event_type": kind, "timestamp": stamp(1), "metadata": {}}
              for i, kind in enumerate(["vision.vehicle.entered", "vision.vehicle.entered", "vision.vehicle.detected",
                                        "vision.motion.detected", "vision.motion.entered", "weather.observation"])]
    assert visits_by_day(events) == {(str(day(0)), None, "vehicle"): 2}


def crowd(site, first, days, rng):
    """A camera with outages and a changed zone, and visits by tracks that come again and move between zones."""
    for start in range(0, days, 5):
        site.beats(first + start * D + rng.randrange(20) * H, first + (start + 5) * D - rng.randrange(1, 30) * H)
    site.beats(first, first + days * D, sensor="yard", node="n2", every=14 * M)
    site.describe(first, "Drive", "Porch")
    site.describe(first + 9 * D, "Drive", "Porch", version="1.1", shapes={"Drive": WIDER})
    site.describe(first, "Drive", sensor="yard", node="n2")
    for _ in range(300):
        node, sensor = rng.choice((("n1", "porch"), ("n2", "yard")))
        kind = rng.choice(("vehicle.entered", "vehicle.entered", "person.entered", "person.detected"))
        see(site, kind, first + rng.random() * days * D, f"{kind[0]}{rng.randrange(60)}",
            rng.choice((None, "Drive", "Porch")), node=node, sensor=sensor)
    site.look(first + days * D)


@pytest.mark.parametrize("zone", ["UTC", "Europe/Berlin", "America/New_York", "Asia/Kathmandu"])
def test_the_report_says_what_the_dashboard_says(site, zone):
    """Over the days on which the clocks change, and in the middle of a day."""
    tz, rng = ZoneInfo(zone), random.Random(zone)
    first = datetime(2026, 10, 19, tzinfo=tz).astimezone(UTC)
    crowd(site, first, 21, rng)
    now = first + 20 * D + 13 * H
    seen = arrivals(site.core, first, now, tz, False)
    said, since = coverage_json(seen, tz), date(2026, 10, 19)
    until = date.fromisoformat(seen.today) + D
    days = ask(site, since, until, now, tz=tz)
    weeks = ask(site, since, until, now, "week", tz)
    assert {k: r["vehicles"] or 0 for k, r in of(days).items()} == seen.daily and sum(seen.daily.values()) > 50
    assert {k: r["vehicles"] or 0 for k, r in of(weeks).items()} == weekly(
        seen.daily, counted_again(seen.events, seen.daily, tz))
    for rows, told in ((days, said["days"]), (weeks, said["weeks"])):
        assert {k: {t: r[t] for t in TIMES} | {"over": r["ended"]} for k, r in of(rows).items()} == told
    assert {r["zone"] for r in days} == {None, *said["zones"]} == {None, "Drive", "Porch"}
    for name, times in said["zones"].items():
        assert {t: sum(r[t] for r in of(days, name).values()) for t in TIMES[1:]} == {t: times[t] for t in TIMES[1:]}
    for name in seen.daily:
        there = [e for e in seen.events if parse_ts(e["timestamp"]).astimezone(tz).date().isoformat() == name]
        got = {z: sum(of(days, z)[name][c] or 0 for c in COUNTS) for z in said["zones"]}
        assert {z: n for z, n in got.items() if n} == zone_counts(there), name


# -- what is not known ----------------------------------------------------------------------------------------------
def test_a_count_of_nothing_is_empty_unless_some_camera_was_watching(site):
    site.beats(0, DAY + 6)
    site.beats(3 * DAY, 5 * DAY)
    site.describe(0, "Drive")
    for when in (9, 2 * DAY + 9):  # the second in the outage: the camera counted, but its health was not reported
        site.car(when, "Drive")
    site.look(5 * DAY)
    rows = ask(site, 0, 4, 5 * DAY)
    for zone in (None, "Drive"):
        got = of(rows, zone).values()
        assert [r["vehicles"] for r in got] == [1, 0, 1, 0]
        assert [r["people"] for r in got] == [0, 0, None, 0]
        assert [r["state"] for r in got] == ["watched", "partly", "not_watched", "watched"]
        assert [r["reasons"] for r in got] == [[], ["silent"], ["silent"], []]
        assert [r["some_s"] for r in got] == [86400, 6 * 3600, 0, 86400]


def test_another_camera_that_watched_makes_a_zero_a_count(site):
    site.beats(0, 1)
    site.beats(0, DAY, sensor="yard")
    for sensor in ("porch", "yard"):
        site.describe(0, sensor=sensor)
    site.look(DAY)
    [row] = ask(site, 0, 1, DAY)
    assert (row["state"], row["watched_s"], row["some_s"], row["vehicles"]) == ("partly", 3600, 86400, 0)


def test_a_camera_that_sees_only_motion_counts_nothing(site):
    site.beats(0, DAY)
    site.describe(0, "Drive", vehicles=False)
    site.look(DAY)
    for row in ask(site, 0, 1, DAY + 1):
        assert [row[c] for c in COUNTS] == [None] * 4 and "motion_only" in row["reasons"]


@pytest.mark.parametrize("viewer", [False, True])
def test_a_camera_that_tells_people_but_no_vehicles_watches_for_people(site, viewer):
    """Its first day has a person and its second is quiet: no person then, and nothing is known of vehicles."""
    site.beats(0, 2 * DAY)
    for hour in (0, 2 * DAY):
        site.describe(hour, "Porch", vehicles=False)
    site.put("vision.person.entered", 12, {"track_id": "p1"}, zone="Porch")
    site.look(2 * DAY)
    zones = (("n1", "porch", "Porch"),) if viewer else None
    rows = ask(site, 0, 2, 2 * DAY + 1, zones=zones)
    assert [(r["area"], r["people"], r["vehicles"], r["state"], r["reasons"]) for r in rows] == [
        (area, people, None, "watched", []) for people in (1, 0) for area in ("site", "zone")]
    if viewer:  # nor does the answer tell of a person in a zone that is not shown
        site.put("vision.person.entered", 13, {"track_id": "p2"}, zone="Bath")
        only = ask(site, 0, 2, 2 * DAY + 1, zones=(("n1", "porch", "Bath2"),))
        assert {r["state"] for r in only} == {"not_watched"}


@pytest.mark.parametrize("back", [False, True])
def test_a_person_from_before_the_detector_was_changed_says_nothing_of_the_days_after(site, back):
    """On the first day it told people. Then it was set to motion, and, with `back`, to people but no vehicles."""
    site.beats(0, 3 * DAY)
    site.describe(0, "Porch")
    site.describe(DAY - 1, "Porch")
    site.put("vision.person.entered", 12, {"track_id": "p1"}, zone="Porch")
    site.describe(DAY, "Porch", vehicles=False)
    site.describe(2 * DAY - 1, "Porch", vehicles=False)
    site.look(2 * DAY)
    if back:
        site.describe(2 * DAY, "Porch", vehicles=False, version="2")
        site.put("vision.person.entered", 2 * DAY + 5, {"track_id": "p2"}, zone="Porch")
    site.look(3 * DAY)
    first, second = (r for r in ask(site, 0, 2, 3 * DAY) if r["area"] == "site")
    assert (first["people"], first["vehicles"], first["watched_s"], first["unknown_s"]) == (1, 0, 82800, 3600)
    assert [second[c] for c in COUNTS] == [None] * 4 and second["reasons"] == ["motion_only"]


@pytest.mark.parametrize("viewer", [False, True])
def test_a_person_from_a_node_that_said_nothing_of_vehicles_proves_nothing_for_later(site, viewer):
    """An older node leaves the flag out. After its update the same camera says that it tells only motion."""
    site.beats(0, 3 * DAY)
    for hour in (0, DAY - 1):
        site.put("sensor.adapter", hour, {"adapter": "vision", "version": "1.0", "synthetic": False,
                                          "vision_events": True})
        site.put("sensor.zones", hour, {"polygon": [0.1, 0.1, 0.9, 0.1, 0.9, 0.9]}, zone="Porch")
    site.put("vision.person.entered", 12, {"track_id": "p1"}, zone="Porch")
    site.look(DAY - 0.5)
    for hour in (DAY, 2 * DAY):
        site.describe(hour, "Porch", vehicles=False)
    site.look(3 * DAY)
    rows = ask(site, 1, 3, 3 * DAY + 1, zones=(("n1", "porch", "Porch"),) if viewer else None)
    assert len(rows) == 4
    for row in rows:
        assert [row[c] for c in COUNTS] == [None] * 4 and "motion_only" in row["reasons"]


def test_a_zero_for_vehicles_needs_a_camera_that_can_tell_them(site):
    site.beats(0, DAY)
    site.beats(0, 12, sensor="yard")
    site.describe(0, vehicles=False)
    site.describe(0, sensor="yard")
    site.put("vision.person.entered", 3, {"track_id": "p1"})
    site.look(DAY)
    first, second = ask(site, 0, 2, 2 * DAY)
    assert (first["people"], first["vehicles"], first["some_s"]) == (1, 0, 86400)
    assert (second["people"], second["vehicles"]) == (None, None)


def test_a_long_report_does_not_hold_all_events_at_once(site, monkeypatch):
    site.running(40 * DAY)
    for d in range(40):
        for n in range(5):
            site.car(d * DAY + 8 + n)
    held, real = [], site.core.events
    monkeypatch.setattr(site.core, "events", lambda *a, **kw: held.append(len(rows := real(*a, **kw))) or rows)
    rows = of(ask(site, 0, 40, 40 * DAY))
    assert [r["vehicles"] for r in rows.values()] == [5] * 40 and max(held) == 5


def test_days_that_expired_or_were_before_the_first_camera_stay_in_the_file(site):
    site.running(100 * DAY)
    for d in range(0, 100, 5):  # the first are still there, but others of that time may not be
        site.car(d * DAY + 12)
    rows = of(ask(site, -2, 12, 100 * DAY + 6))
    assert list(rows) == [str(day(n)) for n in range(-2, 12)]
    assert [r["vehicles"] for r in rows.values()] == [None] * 12 + [1, 0]
    assert all(r["reasons"] == ["expired"] and r["unknown_s"] == 86400 for r in list(rows.values())[:12])
    half = rows[str(day(10))]
    assert half["state"] == "partly" and half["unknown_s"] == 6 * 3600 and half["reasons"] == ["expired"]


def test_before_the_first_camera_nothing_is_known(site):
    site.beats(5 * DAY, 6 * DAY)
    site.describe(5 * DAY, "Drive")
    site.look(6 * DAY)
    for row in ask(site, 3, 5, 6 * DAY):
        assert row["vehicles"] is None and row["reasons"] == ["no_camera"] and row["state"] == "unknown"


def test_a_day_that_was_deleted_is_empty_and_no_quiet_day(site):
    site.running(4 * DAY, "Drive")
    site.car(DAY + 12, "Drive")
    site.car(2 * DAY + 12, "Drive")
    site.core.delete_events(at(4 * DAY), "ann", since=stamp(DAY), until=stamp(2 * DAY), prefix="vision.")
    rows = ask(site, 0, 4, 4 * DAY + 1)
    for zone in (None, "Drive"):
        assert counted(rows, zone=zone) == [0, None, 1, 0]
        assert of(rows, zone)[str(day(1))]["reasons"] == ["deleted"]


def test_what_cannot_be_counted_any_more_is_not_counted_in_part(site):
    """Events of the first hours are still there, but others of that time are gone."""
    site.running(91 * DAY)
    site.car(6)
    site.car(18)
    rows = ask(site, 0, 1, 90 * DAY + 12)
    assert counted(rows) == [1]


def test_the_vehicles_of_a_camera_that_named_no_zone_are_only_in_the_site_row(site):
    site.running(DAY)
    site.car(2)
    assert [(r["area"], r["vehicles"]) for r in ask(site, 0, 1, DAY)] == [("site", 1)]
    site.car(3, "Shed")  # a zone that no camera names is listed because of its count
    assert [(r["zone"], r["vehicles"]) for r in ask(site, 0, 1, DAY)] == [(None, 2), ("Shed", 1)]


# -- periods ----------------------------------------------------------------------------------------------------------
def test_a_day_of_23_and_one_of_25_hours_say_so_also_in_the_week():
    site, tz = Site(), ZoneInfo("Europe/Berlin")
    first = datetime(2026, 3, 22, tzinfo=UTC)
    core = site.core
    site.beats(first, first + 15 * D)
    site.describe(first)
    site.look(first + 15 * D)
    [spring] = ask(site, date(2026, 3, 29), date(2026, 3, 30), first + 15 * D, tz=tz)
    assert (spring["starts"], spring["ends"]) == ("2026-03-29 00:00:00+01:00", "2026-03-30 00:00:00+02:00")
    assert spring["length_s"] == spring["watched_s"] == 23 * 3600 and spring["timezone"] == "Europe/Berlin"
    [week] = ask(site, date(2026, 3, 29), date(2026, 3, 30), first + 15 * D, "week", tz)
    assert week["period"] == "2026-W13" and week["length_s"] == 7 * 86400 - 3600
    core.close()
    site, first = Site(), datetime(2026, 10, 18, tzinfo=UTC)
    site.beats(first, first + 15 * D)
    site.describe(first)
    site.look(first + 15 * D)
    for when in (6.5, 7.5):  # 01:30 and 02:30 UTC would be one hour on the clock: both in the day
        site.car(first + 6 * D + (when + 18) * H)
    [autumn] = ask(site, date(2026, 10, 25), date(2026, 10, 26), first + 15 * D, tz=tz)
    assert autumn["length_s"] == 25 * 3600 and autumn["ends"] == "2026-10-26 00:00:00+01:00" and autumn["vehicles"] == 2
    [week] = ask(site, date(2026, 10, 19), date(2026, 10, 20), first + 15 * D, "week", tz)
    assert week["length_s"] == 7 * 86400 + 3600 and week["vehicles"] == 2
    site.core.close()


def test_where_midnight_comes_twice_the_visits_go_by_their_date_as_on_the_dashboard():
    site, tz = Site(), ZoneInfo("America/St_Johns")
    first = datetime(2010, 11, 5, tzinfo=tz).astimezone(UTC)
    site.beats(first, first + 4 * D)
    site.describe(first)
    midnight = datetime(2010, 11, 7, tzinfo=tz).astimezone(UTC)
    for n in range(-5, 75, 10):  # until 00:01, then 23:01 again, then midnight for the second time
        site.car(midnight + (n / 10) * M + (n > 5) * n * 10 * timedelta(seconds=1))
    site.look(first + 4 * D)
    now = first + 4 * D
    daily = arrivals(site.core, first, now, tz, False).daily
    assert daily["2010-11-07"] and daily["2010-11-06"]
    for name, n in daily.items():
        d = date.fromisoformat(name)
        if d < date(2010, 11, 9):
            assert counted(ask(site, d, d + D, now, tz=tz)) == [n], name
    site.core.close()


def test_a_week_is_whole_and_the_same_from_whatever_range(site):
    site.running(21 * DAY)
    for d in range(21):
        site.car(d * DAY + 12)
    now = 20 * DAY + 12  # T0 is a Tuesday: the weeks begin at -1, 6, 13 and 20
    whole = {r["period"]: r for r in ask(site, -1, 20, now, "week")}
    assert list(whole) == ["2026-W49", "2026-W50", "2026-W51"] and [r["vehicles"] for r in whole.values()] == [6, 7, 7]
    for since, until in ((6, 13), (12, 13), (6, 7), (9, 11)):
        assert ask(site, since, until, now, "week") == [whole["2026-W50"]]
    assert ask(site, 12, 14, now, "week") == [whole["2026-W50"], whole["2026-W51"]]
    assert whole["2026-W50"]["starts"] == "2026-12-07 00:00:00+00:00"
    assert whole["2026-W50"]["ends"] == "2026-12-14 00:00:00+00:00"


def test_the_week_of_new_year_has_the_name_that_the_dashboard_gives_it():
    now = datetime(2027, 2, 1, tzinfo=UTC)
    assert [p.name for p in periods(date(2026, 12, 28), date(2027, 1, 5), "week", now, UTC)] == ["2026-W53", "2027-W01"]


def test_a_period_that_has_not_begun_is_left_out(site):
    site.running(2 * DAY)
    assert list(of(ask(site, 0, 9, 2 * DAY + 0.01))) == [str(day(n)) for n in (0, 1, 2)]
    over = ask(site, 0, 9, 2 * DAY)
    assert list(of(over)) == [str(day(0)), str(day(1))] and all(r["ended"] for r in over)
    assert ask(site, 3, 9, 2 * DAY) == []


def test_today_is_as_long_as_it_has_lasted(site):
    site.running(DAY + 6)
    site.car(DAY + 5)
    yesterday, today = ask(site, 0, 2, DAY + 6)
    assert (yesterday["ended"], yesterday["may_change"]) == (True, False)
    assert (today["ended"], today["may_change"], today["length_s"], today["vehicles"]) == (False, True, 6 * 3600, 1)
    assert today["ends"] == "2026-12-03 00:00:00+00:00"


def test_a_period_may_change_until_its_last_minutes_have_arrived(site):
    site.running(DAY)
    assert [ask(site, 0, 1, DAY + minutes / 60)[0]["may_change"] for minutes in (0, 14, 15)] == [True, True, False]


def test_a_week_counts_no_visit_of_a_day_that_has_not_begun(site):
    """A camera whose clock is a little fast, just before midnight. The dashboard leaves the event out until then."""
    site.running(DAY - 0.02)
    now = DAY - 0.02
    site.car(DAY + 0.01, "Drive", came=now)
    [week] = ask(site, 0, 7, now, "week")
    assert (week["vehicles"], week["zone"]) == (0, None) and counted(ask(site, 0, 7, now)) == [0]
    assert weekly(arrivals(site.core, at(0), at(now), UTC, False).daily) == {week["period"]: 0}
    assert counted(ask(site, 0, 7, DAY + 0.02, "week")) == [1]


@pytest.mark.parametrize("first,want", [(0, [1]), (6, [1, 1])], ids=["within a week", "from Sunday to Monday"])
def test_a_visit_over_midnight_is_one_of_each_day_and_one_of_the_week(site, first, want):
    site.running(9 * DAY, "Drive", "Porch")
    start = (first - at(0).weekday()) % 7 * DAY  # `first`: 0 is a Monday
    see(site, "vehicle.entered", start + DAY - 0.1, "t1", "Drive")
    see(site, "vehicle.entered", start + DAY + 0.1, "t1", "Porch")
    see(site, "vehicle.entered", start + DAY + 0.2, "t1", "Drive")
    see(site, "vehicle.exited", start + DAY + 0.3, "t1", "Drive")
    see(site, "person.detected", start + DAY - 0.1, "p1", "Drive")
    see(site, "person.entered", start + DAY + 0.1, "p1", "Drive")
    now, n = 9 * DAY, start // DAY
    assert counted(ask(site, n, n + 2, now)) == [1, 1]
    weeks = [r for r in ask(site, n, n + 2, now, "week")]
    assert [r["vehicles"] for r in weeks if r["zone"] is None] == want == [r["people"] for r in weeks if not r["zone"]]
    assert [r["vehicles"] for r in weeks if r["zone"] == "Drive"] == want
    assert sum(r["vehicles"] or 0 for r in weeks if r["zone"] == "Porch") == 1
    seen = arrivals(site.core, at(0), at(now), UTC, False)
    told = weekly(seen.daily, counted_again(seen.events, seen.daily, UTC))
    assert [told[r["period"]] for r in weeks if r["zone"] is None] == want


def test_a_visit_is_one_of_its_week_also_if_its_events_come_a_day_late():
    """The events come in the order of time but for about a day: this one is a day and some seconds behind."""
    def car(when, track):
        return {"node_id": "n1", "event_id": track, "event_type": "vision.vehicle.entered", "timestamp": stamp(when),
                "metadata": {"track_id": track}}
    again = Counter()
    second = 1 / 3600
    late = [car(DAY - 0.1, "t1"), car(3 * DAY + second, "t2"), car(2 * DAY - second, "t1")]
    assert visits_by_day(late, UTC, again) == {(str(day(n)), None, "vehicle"): 1 for n in (0, 1, 3)}
    assert again == {(week_of(day(1)), None, "vehicle"): 1}


def test_what_comes_late_around_midnight_and_the_turn_of_the_week_is_not_counted_twice():
    monday = datetime(2026, 12, 7, tzinfo=UTC)

    def count(*seen):
        again = Counter()
        found = visits_by_day([{"node_id": "n1", "event_id": f"{n}", "event_type": "vision.vehicle.entered",
                                "timestamp": format_ts(monday + hours * H), "metadata": {"track_id": track}}
                               for n, (hours, track) in enumerate(seen)], UTC, again)
        return {d[8:]: n for (d, _, _), n in found.items()}, {week: n for (week, _, _), n in again.items()}
    assert count((-1, "a"), (1, "b"), (-2, "a")) == ({"06": 1, "07": 1}, {})  # the same day, and one between
    assert count((-30, "a"), (1, "b"), (-1, "a")) == ({"05": 1, "06": 1, "07": 1}, {"2026-W49": 1})
    assert count((1, "a"), (-1, "b"), (30, "a")) == ({"06": 1, "07": 1, "08": 1}, {"2026-W50": 1})


def test_a_visit_over_midnight_is_one_of_the_week_also_if_the_later_day_is_read_first():
    """Each type is read by itself: a person can be detected before midnight, and what comes first is the entry after
    it."""
    events = [{"node_id": "n1", "event_id": kind, "event_type": f"vision.person.{kind}", "timestamp": stamp(when),
               "metadata": {"track_id": "p1"}} for kind, when in (("entered", DAY + 0.1), ("detected", DAY - 0.1))]
    again = Counter()
    assert visits_by_day(events, UTC, again) == {(str(day(n)), None, "person"): 1 for n in (0, 1)}
    assert again == {(week_of(day(1)), None, "person"): 1}


def test_a_visit_of_many_days_is_one_of_the_week_also_with_days_between(site):
    """A car that is parked for days and moves now and then: on Tuesday, Wednesday and Friday, then on Monday."""
    site.running(20 * DAY, "Drive", "Porch")
    start = (0 - at(0).weekday()) % 7
    for n, zone in ((1, "Drive"), (2, "Porch"), (4, "Drive"), (7, "Drive")):
        see(site, "vehicle.entered", (start + n) * DAY + 9, "t1", zone)
    see(site, "vehicle.entered", (start + 2) * DAY + 10, "t2", "Drive")
    now = 20 * DAY
    weeks = ask(site, start, start + 14, now, "week")
    assert {(r["zone"], n // 3): r["vehicles"] for n, r in enumerate(weeks)} == {
        (None, 0): 2, ("Drive", 0): 2, ("Porch", 0): 1, (None, 1): 1, ("Drive", 1): 1, ("Porch", 1): 0}
    seen = arrivals(site.core, at(0), at(now), UTC, False)
    told = weekly(seen.daily, counted_again(seen.events, seen.daily, UTC))
    assert [told[r["period"]] for r in weeks if r["zone"] is None] == [2, 1]


def test_a_visit_is_not_taken_off_the_week_if_the_day_before_is_not_in_the_figures(site):
    """Where midnight comes twice, a window from the second Sunday 00:00:10 on also holds the end of Saturday."""
    tz = ZoneInfo("America/St_Johns")
    now = datetime(2010, 11, 8, 2, 30, 10, tzinfo=UTC)
    saturday, sunday = datetime(2010, 11, 7, 2, 31, 50, tzinfo=UTC), datetime(2010, 11, 7, 2, 30, 30, tzinfo=UTC)
    assert [t.astimezone(tz).day for t in (sunday, saturday)] == [7, 6]
    see(site, "vehicle.entered", sunday, "t1", "Drive")
    see(site, "vehicle.entered", saturday, "t1", "Porch")
    seen = arrivals(site.core, now - D, now, tz, False)
    assert seen.daily["2010-11-07"] == 1 and "2010-11-06" not in seen.daily
    assert weekly(seen.daily, counted_again(seen.events, seen.daily, tz)) == {"2010-W44": 1}


def test_a_simulator_that_is_restarted_uses_no_number_for_a_visit_at_another_time():
    """Else two visits of one day of UTC are taken for one that goes on past a local midnight."""
    begins, day = {}, datetime(2026, 12, 1, tzinfo=UTC)
    for start, seed in ((day - H, 1), (day + 23 * H, 1), (day, 2), (day, 3)):
        cam = SimVision("cam", "n", {"visits_per_day": 1000, "seed": seed})
        for when in (start, day + 24 * H - timedelta(seconds=1)):
            for e in cam.poll(when):
                if e.event_type == "vision.vehicle.entered":
                    begins.setdefault(e.metadata["track_id"], set()).add(
                        (e.timestamp, e.metadata["category"], e.metadata["color"]))
    assert len(begins) > 4900 and all(len(times) == 1 for times in begins.values())


def test_visits_of_a_simulator_that_was_restarted_do_not_run_together_in_the_week():
    events, monday = [], datetime(2026, 11, 30, tzinfo=UTC)
    for n in (1, 2):  # Tuesday and Wednesday, each with a simulator that has just started
        cam = SimVision("cam", "n", {"seed": n})
        events += [e.to_dict() for e in cam.poll(monday + n * D + timedelta(hours=23, minutes=59))]
    for kind in ("vision.vehicle.entered", "vision.vehicle.exited"):
        daily = arrivals_by_day(events, UTC, kind)
        assert min(daily.values()) > 4 and not any(counted_again(events, daily, UTC, kind).values())
    again = Counter()
    visits_by_day(events, UTC, again)
    assert not again


@pytest.mark.parametrize("zones", [None, ()], ids=["operator", "viewer"])
def test_a_deletion_does_not_hide_that_a_silent_node_may_still_send(site, zones):
    site.beats(0, DAY + 6)
    site.describe(0)
    site.look(DAY + 6)
    for hour in (4, DAY + 5):
        site.car(hour)
    site.core.delete_events(at(DAY + 10), "ann", since=stamp(3), until=stamp(5), prefix="vision.")
    site.core.delete_events(at(2 * DAY + 5), "ann", since=stamp(DAY + 4), until=stamp(2 * DAY), prefix="vision.")
    first, second = ask(site, 0, 2, 3 * DAY, zones=zones)
    why = "deleted" if zones is None else "other"
    assert (first["reasons"], first["may_change"]) == ([why], False), "that day had arrived"
    assert why in second["reasons"] and second["may_change"]
    assert ask(site, 1, 2, 3 * DAY, zones=zones) == [second], "whatever was asked for"
    site.car(DAY + 20, came=3 * DAY)
    assert counted(ask(site, 1, 2, 3 * DAY, zones=zones)) == [1]


def test_a_fault_does_not_hide_that_a_silent_node_may_still_send(site):
    """It recovered while it was offline, and sends the rest of that day later."""
    site.beats(0, 12)
    site.describe(0)
    site.health(12.1, "failed")
    site.look(12.1)
    [before] = ask(site, 0, 1, DAY + 6)
    assert (before["vehicles"], before["ended"], before["may_change"]) == (0, True, True)
    site.beats(12.2, DAY + 6, came=DAY + 6)
    site.car(20, came=DAY + 6)
    [after] = ask(site, 0, 1, DAY + 6)
    assert (after["vehicles"], after["may_change"]) == (1, False)


def test_a_fault_that_is_still_reported_leaves_a_past_day_settled(site):
    site.beats(0, 12)
    site.describe(0)
    for quarter in range(4 * 18):
        site.health(12.1 + quarter / 4, "failed")
    site.look(DAY + 6)
    [day] = ask(site, 0, 1, DAY + 6)
    assert "failed" in day["reasons"] and not day["may_change"]


@pytest.mark.parametrize("viewer", [False, True])
def test_a_silent_camera_leaves_the_rows_of_other_zones_settled(site, viewer):
    site.running(DAY + 6, "Drive", sensor="drive")
    site.describe(DAY + 6, "Drive", sensor="drive")
    site.beats(0, 12)
    site.describe(0, "Porch")
    site.describe(12, "Porch")
    site.health(12.1, "failed")
    site.look(DAY + 6)
    zones = (("n1", "drive", "Drive"), ("n1", "porch", "Porch")) if viewer else None
    rows = {row["zone"]: row for row in ask(site, 0, 1, DAY + 6, zones=zones)}
    assert {zone: row["may_change"] for zone, row in rows.items()} == {None: True, "Drive": False, "Porch": True}
    assert rows["Drive"]["state"] == "watched"


def test_a_late_backlog_changes_the_file(site):
    site.beats(0, 12)
    site.describe(0)
    site.look(12)
    [before] = ask(site, 0, 1, DAY + 6)
    assert (before["vehicles"], before["reasons"], before["may_change"]) == (0, ["not_heard"], True)
    site.beats(12.1, DAY + 6, came=DAY + 6)
    site.car(20, came=DAY + 6)
    [after] = ask(site, 0, 1, DAY + 6)
    assert (after["vehicles"], after["state"], after["reasons"], after["may_change"]) == (1, "watched", [], False)


def test_all_reasons_of_a_period_are_named_and_none_of_another(site):
    site.beats(0, 6)
    site.health(6.05, "failed")
    site.beats(8, DAY)
    site.beats(DAY + 3, 3 * DAY)
    site.describe(0)
    site.look(3 * DAY)
    assert [r["reasons"] for r in ask(site, 0, 3, 3 * DAY)] == [["failed"], ["silent"], []]
    assert ask(site, 0, 3, 3 * DAY + 1, "week")[0]["reasons"] == ["failed", "no_camera", "not_heard", "silent"]


def test_changes_of_the_setup_stand_in_their_period_and_beside_their_zone(site):
    site.beats(0, 3 * DAY)
    site.describe(0, "Drive", "Porch")
    site.describe(DAY + 6, "Drive", "Porch", version="2.0", shapes={"Porch": WIDER})
    site.look(3 * DAY)
    rows = ask(site, 0, 3, 3 * DAY)
    assert [r["setup_changes"] for r in of(rows).values()] == [["first_report"], ["software", "zone_shape"], []]
    assert [r["setup_changes"] for r in of(rows, "Porch").values()] == [[], ["zone_shape"], []]
    assert [r["setup_changes"] for r in of(rows, "Drive").values()] == [[], [], []]


def test_another_camera_under_the_same_name_is_named_and_not_which(site):
    site.beats(0, 3 * DAY)
    site.describe(0, "Drive")
    site.describe(DAY + 6, "Drive")
    site.put("sensor.option", DAY + 6, {"option": "front", "adapter": "camera", "synthetic": False, "chosen": True,
                                        "fallback": False})
    site.look(3 * DAY)
    rows = ask(site, 0, 3, 3 * DAY)
    assert [r["setup_changes"] for r in of(rows).values()] == [["first_report"], ["choice"], []]
    assert "front" not in json.dumps(rows, default=str)


def test_a_change_at_midnight_is_of_the_day_that_begins(site):
    site.beats(0, 2 * DAY)
    site.describe(0, "Drive")
    site.describe(DAY, "Drive", version="2.0")
    site.look(2 * DAY)
    assert [r["setup_changes"] for r in of(ask(site, 0, 2, 2 * DAY)).values()] == [["first_report"], ["software"]]


def test_real_and_simulated_never_share_a_row(site):
    site.running(DAY, "Drive")
    site.running(DAY, "Lawn", sensor="made-up", synthetic=True)
    site.car(2, "Drive")
    for hour in (3, 4):
        site.car(hour, "Lawn", sensor="made-up", synthetic=True)
    for synthetic, says, zone, n in ((False, "real", "Drive", 1), (True, "simulated", "Lawn", 2)):
        rows = ask(site, 0, 1, DAY, synthetic=synthetic)
        assert [(r["data"], r["zone"], r["vehicles"], r["state"]) for r in rows] == [
            (says, None, n, "watched"), (says, zone, n, "watched")]


def test_the_counts_and_the_coverage_are_of_one_state(tmp_path, monkeypatch):
    path = str(tmp_path / "core.db")
    site = Site(core=CoreService(path, node_rate=0))
    site.running(DAY)
    real = arrivals_module.coverage

    def then_a_backlog(*args):
        got = real(*args)
        other = Site(core=CoreService(path, node_rate=0, backfill=False))
        other.n = 100_000
        other.car(4)
        other.core.close()
        return got

    monkeypatch.setattr(arrivals_module, "coverage", then_a_backlog)
    if site.core.storage.name == "sqlite":
        assert counted(ask(site, 0, 1, DAY)) == [0]
        monkeypatch.undo()
        assert counted(ask(site, 0, 1, DAY)) == [1]
    site.core.close()


# -- viewers ----------------------------------------------------------------------------------------------------------
def test_a_viewer_reads_nothing_of_a_masked_zone():
    from signalweave_api.exporting import report_csv
    plan = {0: BOTH, 40: ONE}
    masked = store(plan, cars=[(5, "Porch"), (6, "Porch"), (7, "Drive"), (50, "Drive")])
    never = store({0: ONE}, cars=[(7, "Drive"), (50, "Drive")])
    files = {}
    for name, site in (("masked", masked), ("never", never)):
        assert {z for *_, z in shown(site, 72)} == {"Drive"}
        for by in ("day", "week"):
            files[name, by] = report_csv(ask(site, 0, 3, 72, by, zones=shown(site, 72)), "2026-12-04T00:00:00Z")
    assert files["masked", "day"] == files["never", "day"] and files["masked", "week"] == files["never", "week"]
    assert "Porch" not in files["masked", "day"] and ",Drive," in files["masked", "day"]
    operator = ask(masked, 0, 3, 72)
    assert counted(operator) == [3, 0, 1] and counted(operator, zone="Porch") == [2, 0, None]
    assert counted(ask(masked, 0, 3, 72, zones=shown(masked, 72))) == [1, 0, 1]
    masked.core.close()
    never.core.close()


def test_a_zone_that_was_masked_for_a_day_leaves_no_trace_for_a_viewer():
    from signalweave_api.exporting import report_csv
    sites = store({0: BOTH, 10: ONE, 34: BOTH}), store({0: BOTH})
    files = [report_csv(ask(s, 0, 3, 72, zones=shown(s, 72)), "2026-12-04T00:00:00Z") for s in sites]
    assert files[0] == files[1] and ",Porch," in files[0]
    assert ask(sites[0], 0, 3, 72) != ask(sites[1], 0, 3, 72), "an operator is told"
    for s in sites:
        s.core.close()


def test_every_viewer_reads_that_the_figures_are_limited_and_no_change_of_a_zone(site):
    site.beats(0, 2 * DAY)
    site.describe(0, "Drive")
    site.describe(30, "Drive", version="2.0", shapes={"Drive": WIDER})
    site.look(2 * DAY)
    zones = (("n1", "porch", "Drive"),)
    viewer, operator = ask(site, 0, 2, 2 * DAY, zones=zones), ask(site, 0, 2, 2 * DAY)
    assert {r["figures"] for r in viewer} == {"limited"} and {r["figures"] for r in operator} == {"all"}
    assert [r["setup_changes"] for r in viewer] == [["first_report"], [], [], []]
    assert of(operator)[str(day(1))]["setup_changes"] == ["software", "zone_shape"]


def test_a_viewer_reads_no_reason_for_operators_and_no_forgotten_node(site):
    for node, last in (("n1", 2 * DAY), ("n2", 2 * DAY - 8)):
        site.beats(0, last, node=node, sensor=f"{node}-cam")
        for when in (0, last - 0.1):
            site.describe(when, f"Zone {node}", node=node, sensor=f"{node}-cam")
    site.look(2 * DAY)
    site.car(3, node="n1", sensor="n1-cam")
    site.core.delete_events(at(2 * DAY), "ann", since=stamp(2), until=stamp(4), prefix="vision.")
    assert len(shown(site, 2 * DAY)) == 2
    Attention(site.core).forget("n2", at(2 * DAY), "ann")
    zones = shown(site, 2 * DAY)
    viewer = ask(site, 0, 1, 2 * DAY, zones=zones)
    assert viewer[0]["reasons"] == ["other"] and ask(site, 0, 1, 2 * DAY)[0]["reasons"] == ["deleted"]
    assert [r["zone"] for r in viewer] == [None, "Zone n1"]
    # a zone is listed for its own camera only, also if a caller's list has more
    both = ask(site, 0, 1, 2 * DAY, zones=(*zones, ("n2", "n2-cam", "Zone n2")))
    assert [r["zone"] for r in both] == [None, "Zone n1"]


# -- the file --------------------------------------------------------------------------------------------------------
def parsed(text):
    return list(csv.DictReader(io.StringIO(text)))


def test_the_file_has_words_empty_cells_and_no_formula(site):
    pytest.importorskip("fastapi")
    from signalweave_api.exporting import REPORT_COLUMNS, report_csv
    site.beats(0, 6)
    site.health(6.05, "failed")
    site.beats(8, 9)
    site.describe(0, "Drive")
    site.look(2 * DAY)
    rows = ask(site, 0, 2, 2 * DAY + 1)
    text = report_csv(rows, "2026-12-03T01:00:00Z")
    assert text.splitlines()[0] == ",".join((*REPORT_COLUMNS, "node_losses"))
    first, *_, last = parsed(text)
    assert (first["vehicles"], first["reasons"], first["ended"], first["zone"]) == ("0", "failed;not_heard", "yes", "")
    assert (last["vehicles"], last["people"], last["zone"], last["may_change"]) == ("", "", "Drive", "yes")
    assert first["made_utc"] == "2026-12-03T01:00:00Z"
    assert set(ROW_KEYS) | {"made_utc"} == {*REPORT_COLUMNS, "node_losses"}
    bad = parsed(report_csv([{**rows[0], "zone": "=1+1", "timezone": "@x", "reasons": ["-a", "b"]}], "x"))[0]
    assert (bad["zone"], bad["timezone"], bad["reasons"]) == ("'=1+1", "'@x", "'-a;b")


@pytest.fixture(params=[15, 0.07], ids=["afternoon", "past midnight"])
def served(request, tmp_path, monkeypatch):
    """Three days with an outage, asked at a fixed time of the fourth."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api import app as app_module
    from signalweave_api.auth import AuthStore
    now = at(3 * DAY + request.param)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    site = Site(core=CoreService(db, node_rate=0))
    site.beats(0, 30)
    site.beats(2 * DAY, now)
    site.beats(0, now, sensor="made-up", synthetic=True)
    for zones in (BOTH, ONE):  # Porch is masked now
        site.describe(0 if zones is BOTH else now - 2 * M, *zones)
    site.describe(0, sensor="made-up", synthetic=True)
    site.car(9, "Porch")
    site.car(10, "Drive")
    for hour in (9, 10, 11):
        site.car(hour, sensor="made-up", synthetic=True)
    site.look(now)
    users, app = AuthStore(auth), app_module.create_app(db, auth, secure_cookie=False)
    clients, password = {}, "correct horse battery"
    for role in ("admin", "viewer"):
        users.set_user(role, password, role)
        clients[role] = TestClient(app, base_url="http://localhost", headers={"x-signalweave": "1"})
        clients[role].post("/api/login", json={"username": role, "password": password}).raise_for_status()
    monkeypatch.setattr(app_module, "datetime", Clock)

    def get(role="admin", route="/api/report", **params):
        return clients[role].get(route, params=params)
    get.core, get.now = site.core, now
    yield get
    site.core.close()


RANGE = {"since": str(day(0)), "until": str(day(3))}


def test_the_route_gives_a_file_by_role_and_records_who_took_it(served):
    answer = served(**RANGE)
    assert answer.status_code == 200 and answer.headers["content-type"] == "text/csv; charset=utf-8"
    assert answer.headers["content-disposition"] == \
        f"attachment; filename=signalweave-daily-{day(0)}-to-{day(2)}.csv"
    rows = parsed(answer.text)
    assert [r["vehicles"] for r in rows if r["area"] == "site"] == ["2", "0", "0"]
    assert {r["zone"] for r in rows} == {"", "Drive", "Porch"} and {r["data"] for r in rows} == {"real"}
    assert {r["made_utc"] for r in rows} == {format_ts(served.now)} and {r["figures"] for r in rows} == {"all"}
    viewer = served("viewer", **RANGE, source="real", by="week", tz="Europe/Berlin")
    assert "daily" not in viewer.headers["content-disposition"] and "weekly" in viewer.headers["content-disposition"]
    assert "Porch" not in viewer.text
    [week, drive] = parsed(viewer.text)
    assert (week["vehicles"], week["figures"], week["timezone"], drive["zone"]) == (
        "1", "limited", "Europe/Berlin", "Drive")
    simulated = parsed(served(**RANGE, source="simulated").text)
    assert [(r["data"], r["vehicles"]) for r in simulated] == [("simulated", n) for n in ("3", "0", "0")]
    log = [d for _, kind, d in served.core.audit_log(100) if kind == "data.report"]
    assert [json.loads(d) if isinstance(d, str) else d for d in log] == [
        {"by": who, **RANGE, "timezone": zone, "period": by, "source": source}
        for who, by, source, zone in (("admin", "day", "real", "UTC"), ("viewer", "week", "real", "Europe/Berlin"),
                                      ("admin", "day", "simulated", "UTC"))]


def test_the_name_of_a_file_says_what_is_in_it(served):
    def named(**params):
        return served(**params).headers["content-disposition"].split("=")[1]
    assert named(since=str(day(1)), until=str(day(2)), by="week") == "signalweave-weekly-2026-W49-to-2026-W49.csv"
    assert named(since=str(day(1)), until=str(day(9))) == f"signalweave-daily-{day(1)}-to-{day(3)}.csv"
    assert named(since=str(day(8)), until=str(day(9))) == "signalweave-daily.csv"  # nothing has begun


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_the_route_agrees_with_the_summary(served, role):
    said = served(role, "/api/summary", days=10, source="real", tz="UTC").json()
    today = {"since": str(day(-9)), "until": str(day(4))}
    for by, counts, cover in (("day", "arrivals_by_day", "days"), ("week", "arrivals_by_week", "weeks")):
        rows = {r["period"]: r for r in parsed(served(role, **today, by=by).text) if r["area"] == "site"}
        assert {k: int(rows[k]["vehicles"] or 0) for k in said[counts]} == said[counts]
        for name, told in list(said["coverage"][cover].items())[by == "week":]:  # the first week is cut there
            assert [rows[name][t] for t in TIMES] == [str(told[t]) for t in TIMES], name


def test_a_range_that_cannot_be_is_refused_and_not_recorded(served):
    bad = [{"since": "2026-12-05", "until": "2026-12-05"}, {"since": "2026-12-05", "until": "2026-12-01"},
           {"since": "2026-02-30", "until": "2026-03-05"}, {"since": "2026-01-01", "until": "2027-02-06"},
           {"since": "0001-01-01", "until": "9999-12-31"}, {"since": "0001-01-01", "until": "0001-01-02",
                                                           "tz": "Europe/Berlin"},
           {"since": "2026-12-01"}, {"until": "2026-12-01"}, {}, {"since": "", "until": ""},
           {**RANGE, "source": "all"}, {**RANGE, "by": "hour"}, {**RANGE, "tz": "Nope/Nope"}]
    for params in bad:
        assert served(**params).status_code == 422, params
    assert not [k for _, k, _ in served.core.audit_log(100) if k == "data.report"]
    assert served(since="2026-01-01", until="2027-02-05").status_code == 200  # 400 days
    for by in ("day", "week"):
        later = served(since="9999-12-01", until="9999-12-31", by=by)
        assert later.status_code == 200 and len(later.text.splitlines()) == 1, "nothing has begun yet"
        assert served(since="0001-02-05", until="0001-02-20", by=by, tz="Asia/Tokyo").status_code == 200
    assert "1 to 400 days" in served(since="2026-12-05", until="2026-12-05").json()["detail"]
