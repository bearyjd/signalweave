"""Tests that kill the mutants of coverage.py, cameras.py and spans.py that the first tests let live
(scripts/mutants_new_modules.py). A mistake here makes unwatched time read as watched, or tells a viewer too much."""
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from coverage_site import BEAT, SENT, SQUARE, T0, WIDER, D, H, M, Site, at, stamp, told
from signalweave_analytics.spans import (
    Report,
    Spans,
    Stretch,
    day_periods,
    hours_of_week,
    local_midnight,
    over,
    replay,
    unconfirmed,
)
from signalweave_core import cameras, privacy_surface
from signalweave_core.alertrules import AlertRules
from signalweave_core.arrivals import periods, totals
from signalweave_core.attention import Attention
from signalweave_core.coverage import EVERYTHING, Scope, coverage
from signalweave_core.service import DEFAULT_RETENTION, RetentionPolicy
from signalweave_events import format_ts

DAY = 24
BAND = {"band": "ism433", "power_dbm": -50.0, "noise_floor_dbm": -90.0, "occupancy": 0.1}
SPECTRUM = {"band": "ism433", "bins_dbm": [-90.0, -80.0]}
TAG, RAIN = {"enrollment_ref": "tablet", "present": True}, {"temp_c": 4.0, "raining": True}
S, US = timedelta(seconds=1), timedelta(microseconds=1)
LONG = "a" * 70  # a name may have 128 characters, and the audit log keeps 64 of them
TWO_DAYS = {"retention": RetentionPolicy({**DEFAULT_RETENTION, "standard": 2})}


@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


@pytest.fixture
def short():
    """Everything but short-term data is kept for two days."""
    s = Site(**TWO_DAYS)
    yield s
    s.core.close()


def listed(site, sensor="porch", node="n1"):
    return next(e for e in cameras.load(site.core)["cameras"] if (e["node"], e["sensor"]) == (node, sensor))


def minute(m):
    return T0 + m * M


def forget(site, now, **what):
    n = privacy_surface.forget_count(site.core, **what)["count"]
    assert n
    privacy_surface.forget(site.core, now, "ann", expect=n, **what)


def deleted(site, until, **scope):
    """The minutes that are not known because of a deletion."""
    return [(round((s.start - T0) / M, 3), round((s.end - T0) / M, 3)) for s in site.ask(0, until, **scope).site
            if any(why == "deleted" for _, _, why in s.missing)]


# -- what was forgotten by its time of receipt ----------------------------------------------------------------------
@pytest.mark.parametrize("reports,car,since,until,gone", [
    # it fell between two reports of a backlog: what came then is from the time between their stamps
    ([(0, 0), (5, 11), (10, 20), (15, 21), (20, 22), (25, 25)], (7, 12.2), 12, 12.5, [(5, 10), (12, 12.5)]),
    # only the later one was held back: up to five minutes after the time that was forgotten
    ([(0, 0), (5, 5), (10, 20), (15, 21), (20, 22), (25, 25)], (7, 14.7), 14.5, 15, [(5, 10), (14.5, 15)]),
    ([(0, 0), (5, 5), (10, 20), (15, 21), (20, 22), (25, 25)], (14, 14.2), 14, 14.5, [(14, 14.5)]),
    # also if the earlier one is the first of all, and if the later one came just as the time ended
    ([(0, 0), (5, 20), (10, 21), (15, 22), (20, 23), (25, 25)], (3, 16), 15.5, 16.5, [(0, 5), (15.5, 16.5)]),
    ([(0, 0), (5, 20), (10, 21), (15, 22), (20, 23), (25, 25)], (3, 16), 15.5, 20, [(0, 5), (15.5, 20)]),
    # a report that came exactly five minutes late was not held back
    ([(0, 0), (5, 10), (10, 17), (15, 18), (20, 20)], (10.3, 10.4), 10.2, 10.8, [(10.2, 10.8)]),
    ([(0, 0), (5, 5), (10, 15), (15, 15), (20, 20)], (14.3, 14.4), 14.2, 14.8, [(14.2, 14.8)]),
    ([(0, 0), (5, 10), (10, 10), (15, 15)], (7, 11), 10, 12, [(5, 12)]),
    # a report counts if it came at the first instant, and not if it came at the last
    ([(0, 0), (5, 11), (10, 20), (15, 21), (20, 22), (25, 25)], (2, 11.5), 11, 13,
     [(0, 10), (11, 13)]),
    ([(0, 0), (5, 5), (10, 30), (15, 31), (20, 32), (25, 33), (30, 34), (35, 35)], (7, 29), 20, 30,
     [(5, 10), (20, 30)]),
    # a report made within the time: only what came just before one that was held back may be from before
    ([(0, 0), (5, 5), (10, 10), (15, 15)], (11, 11), 10, 12, [(10, 12)]),
    ([(0, 0), (5, 5), (10, 16), (15, 16.5), (20, 20)], (6, 15.9), 7, 17, [(5, 17)]),
    ([(0, 0), (5, 5), (10, 16), (15, 16.5), (20, 20)], (6, 15.9), 10, 17, [(5, 17)]),
    # a clock that is a little fast: what it sent then may be stamped after the time
    ([(0, 0), (5, 5), (10, 9.5), (15, 15)], (10.2, 9.8), 8, 10, [(8, 15)]),
    # nothing came after the backlog: it may be from any time up to then
    ([(0, 0), (5, 5), (10, 30)], (7, 29), 20, 30.5, [(5, 30.5)]),
])
def test_forgetting_what_came_in_some_time_reaches_to_the_reports_around_it(site, reports, car, since, until, gone):
    """The stretch between two reports is not known if what was sent then may have come in the time forgotten."""
    for made, came in reports:
        site.health(minute(made), came=minute(came))
    site.describe(minute(0), came=minute(reports[0][1]))
    site.look(minute(40))
    site.car(minute(car[0]), came=minute(car[1]))
    forget(site, minute(40), since=format_ts(minute(since)), until=format_ts(minute(until)))
    assert deleted(site, minute(38)) == gone


def test_forgetting_from_within_a_second_takes_all_that_came_in_it(site):
    """`forget` compares times of receipt by the second, and a whole backlog can come in one."""
    site.running(1)
    site.beats(1 + 1 / 12, 5, came=5)
    site.beats(5 + 1 / 12, 6)
    site.car(3, came=5)
    forget(site, at(6), since=format_ts(at(5) + S / 2), until=stamp(5.5))
    assert site.told(0, 5) == [(0, 1, "watched"), (1, 5, "deleted")]


@pytest.mark.parametrize("apart,gone", [(15, (9.75, 12.25)), (16, (10, 12))])
def test_deleted_reports_leave_the_time_to_the_nearest_ones_unknown_unless_that_was_a_gap(site, apart, gone):
    first, last = at(10) - apart * M, at(12) + apart * M
    site.beats(first - 5 * H, first)
    site.describe(first - 5 * H)
    site.look(9)
    site.health(10.1)
    site.beats(last, last + H)
    site.core.delete_events(at(14), "ann", since=stamp(10), until=stamp(12), prefix="sensor.health")
    assert [(a, b) for a, b, why in site.told(8, 13) if why == "deleted"] == [gone]


def test_forgetting_one_zone_says_nothing_of_another_zone_of_the_camera(site):
    site.running(20, "Drive", "Porch")
    site.car(10, "Drive")
    forget(site, at(20), since=stamp(9), until=stamp(11), zone="Drive")
    assert site.told(0, 20, zone="Porch") == [(0, 20, "watched")]
    assert site.told(0, 20, zone="Drive")[1] == (9, 11, "deleted")


# -- what only one description said ---------------------------------------------------------------------------------
def test_a_zone_that_only_one_description_named_was_there(site):
    """Drawn and renamed within the hour. When it came and went is not known, so nothing may read as if it never was:
    neither its own time nor what was deleted of it."""
    site.beats(0, 5)
    for h in range(5):
        site.describe(h, "Porch", *(["Old"] if h == 2 else []))
    site.look(5)
    assert site.told(0, 5, zone="Old") == [(0, 5, "zone_not_reported")]
    site.car(2.2, "Old")
    forget(site, at(5), since=stamp(2), until=stamp(3), zone="Old")
    assert site.told(0, 5) == [(0, 2, "watched"), (2, 3, "deleted"), (3, 5, "watched")]


@pytest.mark.parametrize("late,changes_from", [(60, None), (61, at(61 / 60))])
def test_the_first_description_speaks_for_a_full_hour_before_it(site, late, changes_from):
    site.beats(0, 5)
    site.describe(minute(late), "Porch")
    site.look(5)
    assert site.ask(0, 5).changes_from == changes_from


@pytest.mark.parametrize("first", [True, False])
def test_before_the_first_description_it_counts_what_that_one_says_and_no_later_one(site, first):
    """A vehicle was stored on the first day: the camera could tell one until it was described, or for that day."""
    site.beats(0, 80)
    site.car(5)
    for h, vehicles in ((50, first), (60, not first), (70, first)):
        site.describe(h, vehicles=vehicles)
    site.look(80)
    assert site.told(0, 80)[0] == ((0, 50, "watched") if first else (0, DAY, "watched"))


def test_a_change_at_the_very_time_from_which_the_records_are_whole_is_told(site, monkeypatch):
    site.running(20, "Porch")
    site.describe(10, "Porch", "Drive")
    site.look(20)
    monkeypatch.setattr(site.core, "audit_from", lambda: at(10))
    assert [c["zone"] for c in site.ask(5, 20).changes] == ["Drive"]


def test_the_time_of_a_change_is_that_of_the_first_description_with_it(site):
    site.running(20, "Porch")
    site.describe(10, vehicles=False)
    site.look(20)
    assert [(c["what"], c["zone"], c["at"], c["after"]) for c in site.ask(5, 20).changes] == [
        ("zone_not_reported", "Porch", stamp(10), stamp(0)), ("detector", None, stamp(10), stamp(0))]


def test_a_change_at_the_end_of_a_period_belongs_to_the_next_one(site):
    site.running(20, "Porch")
    site.describe(10, "Porch", "Drive")
    site.look(20)
    assert site.ask(5, 10).changes == []
    assert [c["what"] for c in site.ask(10, 15).changes] == ["zone_added"]


def test_the_setup_is_known_from_when_the_last_camera_was_described(site):
    for sensor, h in (("porch", 10), ("yard", 15)):
        site.beats(0, 20, sensor=sensor)
        site.describe(h, sensor=sensor)
    site.look(20)
    assert site.ask(5, 20).changes_from == at(15) and site.ask(12, 20).changes_from == at(15)
    assert site.ask(16, 20).changes_from is None, "it is known for all of this period"


# -- the audit log --------------------------------------------------------------------------------------------------
def test_after_a_restore_the_time_of_the_lost_records_is_not_known(site):
    """The replaced database had records of deletions: an admin has to repeat those, so until then it is uncertain."""
    site.running(14)
    site.core.audit(at(20), "restore.carried", {"events": 3, "refused": 0})
    assert site.told(0, 14) == [(0, 14, "watched")]
    site.core.audit(at(20), "restore.carried", {"events": 3, "refused": 0, "since": stamp(5), "until": stamp(8)})
    assert site.told(0, 14) == [
        (0, 4.917, "watched"), (4.917, 8, "deleted"), (8, 14, "watched")], "from the report before: one may be gone"


def test_a_refused_event_of_another_type_says_nothing_of_the_vehicles(site):
    site.running(40)
    site.put("weather.observation", 30, {"plate": "x"}, wants="rejected")
    assert site.told(0, 40) == [(0, 40, "watched")]
    assert site.told(0, 40, types=("weather.",))[1] == (24, 40, "refused")


@pytest.mark.parametrize("state,told_", [("active", [(0, 20, "watched")]),
                                         ("expired", [(0, 12, "watched"), (12, 20, "refused")])])
def test_a_consent_refuses_only_once_it_has_ended_and_from_its_deadline_on(site, state, told_):
    """Core notes the end late if it was down, and the record of the grant, with the deadline, was pruned."""
    site.running(20)
    if state == "expired":
        site.core.audit(at(14), "consent.expired", {"node": "n1", "sensor": "porch"})
    consents = json.dumps({"n1/porch": {"deadline": stamp(12), "state": state}})
    with site.core.db:
        site.core.db.execute(site.core.storage.upsert_setting_sql, ("consents", consents))
    assert site.told(0, 20) == told_


# -- the limits of what is kept -------------------------------------------------------------------------------------
def test_a_viewers_limit_is_rounded_also_just_after_the_start(short):
    """It may be a time of receipt. Where there is no limit, none is made up."""
    short.running(60)
    now = 48 + 35 / 60  # two days after 00:35
    assert short.ask(0.5, now).known_from == minute(35)
    assert short.ask(0.5, now, viewer_zones=()).known_from == at(1)
    free = short.ask(0.5, 40, viewer_zones=())
    assert free.known_from is None and told(free.site) == [(0.5, 40, "watched")]


def test_a_limit_at_the_very_start_of_the_period_is_none(short):
    short.running(60)
    got = short.ask(0.5, 48.5)
    assert got.known_from is None and got.times.watched == 48 * H


@pytest.mark.parametrize("limit", [10, 14])
def test_without_a_camera_no_stretch_has_no_length(short, limit):
    """The limit of what is kept is the start or the end of the period."""
    short.look(0)
    got = short.ask(10, 14, limit + 48)
    assert told(got.site) == [(10, 14, "no_camera" if limit == 10 else "expired")] and len(got.gaps) == 1


@pytest.mark.parametrize("wait,then", [(15, [(15, 20.25, "expired"), (20.25, 30, "watched")]),
                                       (16, [(15, 20, "expired"), (20, 20.267, "silent"), (20.267, 30, "watched")])])
def test_the_first_report_that_is_kept_ends_what_expired_unless_there_was_a_gap(short, wait, then):
    short.running(10)
    short.beats(at(20) + wait * M, 68)
    short.look(68)
    short.core.apply_retention(at(68))
    assert short.told(15, 30, 68) == then


@pytest.mark.parametrize("wait,then", [(15, [(15, 20.25, "expired"), (20.25, 30, "watched")]),
                                       (16, [(15, 20, "expired"), (20, 20.267, "no_camera"),
                                             (20.267, 30, "watched")])])
def test_a_radio_whose_reports_begin_with_what_is_kept_was_there_before(short, wait, then):
    short.beats(at(20) + wait * M, 68, sensor="radio")
    assert short.told(15, 30, 68, types=("rf.band_power",), sensors=(("n1", "radio"),)) == then


def test_the_days_on_the_list_outlive_the_vehicle_events(short):
    short.beats(0, 110)
    short.car(1)
    short.look(2)
    short.describe(90)
    short.look(110)
    short.core.apply_retention(at(110))
    assert short.told(62, 110) == [(62, 110, "watched")]
    assert short.told(62, 110, viewer_zones=())[1] == (63, 90, "other"), "a viewer's come from the events alone"


def test_a_sweep_under_an_earlier_setting_is_remembered_by_a_core_that_is_given_its_retention(tmp_path):
    """Else the time whose spectra are gone would read as watched, and none as a measurement."""
    path = str(tmp_path / "core.db")
    site = Site(db_path=path)
    site.beats(0, 6 * DAY, sensor="radio")
    for day in range(6):
        site.put("rf.spectrum", day * DAY + 1, SPECTRUM, sensor="radio")
    site.core.set_retention({"short": 1}, at(5 * DAY), "ann")
    assert site.core.apply_retention(at(5 * DAY)) == 4
    site.core.set_retention({"short": 7}, at(5 * DAY + 1), "ann")
    asked = dict(types=("rf.spectrum",), sensors=(("n1", "radio"),))
    want = [(0, 4 * DAY, "expired"), (4 * DAY, 6 * DAY, "watched")]
    assert site.told(0, 6 * DAY, **asked) == want
    site.core.close()
    given = Site(db_path=path, retention=RetentionPolicy(dict(DEFAULT_RETENTION)))
    assert given.told(0, 6 * DAY, **asked) == want
    given.core.close()


def test_what_several_figures_need_is_known_only_from_the_latest_of_their_limits(site):
    """As for alert rules about vehicles, which are kept for 90 days, and about devices, which are kept for 7."""
    now = 100 * DAY
    site.beats(0, now, every=10 * M)
    site.describe(0)
    site.look(now)
    cars, tags = Scope(("vision.vehicle.entered",)), Scope(("presence.enrolled_device",), others=True)

    def ask(since, *scopes):
        return coverage(site.core, at(since), at(now), at(now), *scopes)
    for scopes in ((cars, tags), (tags, cars)):
        got = ask(0, *scopes)
        assert got.known_from == got.counted_from == at(93 * DAY)
        got = ask(50 * DAY, *scopes)  # the vehicles are known for all of it
        assert got.known_from == got.counted_from == at(93 * DAY)
        assert got.as_json()["known_from"] == stamp(93 * DAY)
        assert ask(95 * DAY, *scopes).known_from is None
    assert ask(0, cars).known_from == at(10 * DAY)


def test_a_device_that_now_sends_something_else_still_sent_what_is_kept_for_a_week(site):
    """So a list of everything from before that week is not whole, though the newest thing it sent is kept longer."""
    site.running(10 * DAY)
    site.beats(0, 10 * DAY, sensor="hub")
    site.put("presence.enrolled_device", 9 * DAY, TAG, sensor="hub")
    site.put("weather.observation", 9 * DAY + 1, RAIN, sensor="hub")
    kw = dict(types=EVERYTHING, others=True)
    assert site.told(0, 10 * DAY, **kw) == [(0, 3 * DAY, "expired"), (3 * DAY, 10 * DAY, "watched")]


def test_a_camera_that_was_there_for_a_moment_only_does_not_cut_what_is_known(site):
    """Heard once by mistake and removed, and installed for good within the last week: of the time in which it was
    there everything is still stored, also the devices, which are kept for a week."""
    site.beats(0, 20 * DAY)
    site.describe(0)
    site.health(DAY, sensor="yard")
    site.describe(DAY, sensor="yard")
    site.look(DAY + 1)
    cameras.remove(site.core, "n1", "yard", None, at(DAY + 1), "ann")
    site.beats(15 * DAY, 20 * DAY, sensor="yard")
    site.describe(15 * DAY, sensor="yard")
    site.put("presence.enrolled_device", 16 * DAY, TAG, sensor="yard")
    site.look(20 * DAY)
    assert listed(site, "yard")["expected"] == [[stamp(DAY), stamp(DAY)], [stamp(15 * DAY), None]]
    got = site.ask(0, 20 * DAY, types=EVERYTHING, others=True)
    assert got.known_from is None and told(got.site) == [(0, 20 * DAY, "watched")]


def test_a_period_at_either_end_of_time_is_answered_from_thirty_days_within(site):
    """A year of 1 or 9999 is a typing mistake, not a reason to fail: the answer says from when on it is."""
    first, last = (t.replace(tzinfo=timezone.utc) for t in (datetime.min, datetime.max))
    site.running(5)
    for since, answered in ((first, first + 30 * D), (last, last - 30 * D)):
        assert site.ask(since, last, 5).as_json()["since"] == format_ts(answered)


def test_a_motion_detector_of_which_nothing_is_left_does_not_stop_a_report(short):
    """Its reports have expired and it stays on the list: what it also could tell cannot be looked up any more."""
    short.beats(0, 5)
    short.describe(0, "Porch", vehicles=False)
    short.look(5)
    short.core.apply_retention(at(20 * DAY))
    assert short.core._sensors() == []
    since = T0.date()
    for zones in (None, ()):
        rows = totals(short.core, periods(since, since + 2 * D, "day", at(20 * DAY), timezone.utc), at(20 * DAY),
                      timezone.utc, False, zones)
        assert {(r["vehicles"], r["people"], r["watched_s"]) for r in rows} == {(None, None, 0)}


# -- what a viewer is told ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("described", [None, 3])
def test_a_viewer_can_ask_when_nothing_of_a_camera_is_left(short, described):
    short.beats(0, 5, sensor="front-cam")
    if described:
        short.describe(described, sensor="front-cam")
    short.look(5)
    short.core.apply_retention(at(200))
    assert short.core._sensors() == []
    assert short.told(0, 200, viewer_zones=()) == [(0, 200, "not_shown")]


def test_a_failed_camera_is_not_hidden_from_a_viewer_by_a_simulated_one_of_the_same_zone(site):
    """Real and simulated data together, as in a list without a filter: while the real camera has failed nobody
    watches the zone, so that nothing was seen there is no measurement."""
    site.beats(0, 10)
    site.describe(0, "Drive")
    site.health(10.05, "failed")
    site.describe(19, "Drive")
    site.running(20, "Drive", sensor="demo", synthetic=True)
    site.describe(19, "Drive", sensor="demo", synthetic=True)
    site.look(20)
    both = tuple(("n1", sensor, "Drive") for sensor in ("demo", "porch"))
    assert set(both) == AlertRules(site.core).zones_shown(at(20))
    for zones in (None, both):
        whole = site.ask(0, 20, viewer_zones=zones)
        asked = site.ask(0, 20, zone="Drive", viewer_zones=zones)
        for stretches in (asked.site, whole.of_zone("Drive")):
            assert told(stretches) == [(0, 10.05, "watched"), (10.05, 20, "failed")]
            assert over(stretches, [("all", at(0), at(20))])["all"].some == 10.05 * H
        assert set(asked.sensors) == {("n1", "porch")}


def test_a_simulated_camera_stands_in_for_a_viewer_only_in_a_zone_that_no_real_one_shows_them(site):
    site.running(20, "Drive")
    site.running(12, "Drive", "Garden", sensor="demo", synthetic=True)
    site.look(20)
    zones = (("n1", "porch", "Drive"), ("n1", "demo", "Drive"), ("n1", "demo", "Garden"))
    for shown in (None, zones):
        got = site.ask(0, 20, viewer_zones=shown)
        assert told(got.of_zone("Drive")) == [(0, 20, "watched")], "that the simulated one is silent changes nothing"
        assert told(got.of_zone("Garden")) == [(0, 12, "watched"), (12, 20, "not_heard")]


def test_a_simulated_camera_that_was_there_for_a_moment_does_not_hide_that_a_count_may_still_come(site):
    """No other camera names its zone, so any that is silent now may still send what it counted there."""
    site.running(5, "Drive")
    site.health(3, sensor="demo", synthetic=True)
    site.describe(3, "Garden", sensor="demo", synthetic=True)
    site.look(5)
    cameras.remove(site.core, "n1", "demo", None, at(5), "ann")
    assert listed(site, "demo")["expected"] == [[stamp(3), stamp(3)]]
    assert site.ask(0, 20).pending_in("Garden").spans == [(at(5), at(20))]


def test_a_list_of_presence_is_about_its_devices_for_an_operator_and_about_nothing_for_a_viewer(site):
    site.beats(0, 5, sensor="hub")
    site.beats(6, 20, sensor="hub")
    site.put("presence.enrolled_device", 1, TAG, sensor="hub")
    kw = dict(types=("presence.enrolled_device",), others=True)
    assert site.told(0, 20, **kw) == [(0, 5, "watched"), (5, 6, "silent"), (6, 20, "watched")]
    assert site.told(0, 20, viewer_zones=(), **kw) == [(0, 20, "no_camera")]


def test_a_sensor_that_may_be_a_camera_makes_a_list_of_everything_uncertain(site):
    """It has not said what it is, so that it reports does not show that anything was watched."""
    site.beats(0, 20, sensor="thing")
    site.look(20)
    assert listed(site, "thing")["kind"] == "unknown"
    for zones in (None, ()):
        why = "not_recorded" if zones is None else "other"
        assert site.told(0, 20, types=EVERYTHING, others=True, viewer_zones=zones) == [(0, 20, why)]


def test_which_camera_named_a_zone_earlier_is_not_told_by_its_gaps():
    """Two cameras show the viewer a zone now. The one that did not name it at first was silent then."""
    answers = []
    for early in ((), ("Drive",)):
        site = Site()
        site.beats(0, 20, sensor="porch")
        site.beats(0, 5, sensor="yard")
        site.beats(7, 20, sensor="yard")
        for h in range(20):
            site.describe(h, "Drive")
            if not 5 < h < 7:
                site.describe(h, *(early if h < 10 else ("Drive",)), sensor="yard")
        site.look(20)
        zones = (("n1", "porch", "Drive"), ("n1", "yard", "Drive"))
        answers.append(told(site.ask(0, 20, zone="Drive", viewer_zones=zones).site))
        site.core.close()
    assert answers[0] == answers[1] == [(0, 5, "watched"), (5, 7, "silent"), (7, 20, "watched")]


@pytest.mark.parametrize("kept", [7, 30])
def test_a_camera_is_shown_to_a_viewer_for_exactly_seven_days_after_its_last_report(kept):
    """As its zones are, however long short-term data is kept."""
    site = Site(retention=RetentionPolicy({**DEFAULT_RETENTION, "short": kept}))
    site.running(0, "Drive")
    last = at(0) + SENT + 7 * D
    for now, seen in ((last, True), (last + S, False)):
        assert bool(AlertRules(site.core).zones_shown(now)) is seen
        reasons = {why for *_, why in site.told(0, now, viewer_zones=())}
        assert (reasons != {"not_shown"}) is seen
    site.core.close()


def test_the_time_away_with_a_forgotten_node_is_kept_for_the_viewers(site):
    """An operator sees that the camera was not expected; to a viewer it is as if it had been silent."""
    site.running(5)
    Attention(site.core).forget("n1", at(10), "ann")
    site.health(20)
    site.beats(20 + 1 / 12, 30)
    site.look(30)
    entry = listed(site)
    assert entry["away"] == [[stamp(10), entry["expected"][1][0]]] and entry["expected"][1][1] is None
    assert site.told(0, 30, viewer_zones=()) == [(0, 5, "watched"), (5, 20, "silent"), (20, 30, "watched")]
    assert (10, 20, "no_camera") in [(a, round(b), why) for a, b, why in site.told(0, 30)]


# -- what is in the answer ------------------------------------------------------------------------------------------
def test_a_hundred_gaps_are_told_and_the_others_counted(site):
    for h in range(102):
        site.beats(h, h + 1 / 12)
    site.describe(0)
    site.look(102)
    got = site.ask(0, 101).as_json()
    assert (len(got["gaps"]), got["gaps_more"]) == (100, 1)


def test_a_camera_that_was_expected_for_no_time_has_no_part_in_the_answer(site):
    """It reported once, by mistake, and was removed as of that report."""
    site.running(20, "Porch")
    site.health(5, sensor="yard")
    site.describe(5, "Yard", sensor="yard")
    site.look(6)
    site.look(7)
    cameras.remove(site.core, "n1", "yard", None, at(7), "ann")
    assert listed(site, "yard")["expected"] == [[stamp(5), stamp(5)]]
    got = site.ask(0, 20)
    assert set(got.zones) == {"Porch"} and set(got.sensors) == {("n1", "porch")} and got.gaps == []
    # it came back after the period was half over: the first time still leaves no gap without a length
    site.beats(15, 20, sensor="yard", every=BEAT)
    site.look(20)
    assert all(g.start < g.end for g in site.ask(0, 30).gaps)


def test_a_camera_that_ended_holds_nothing_back(site):
    """What it last sent was deleted, and it was expected for that one instant only."""
    site.running(5)
    cameras.remove(site.core, "n1", "porch", None, at(6), "ann")
    site.health(20)
    site.look(20.1)
    cameras.remove(site.core, "n1", "porch", None, at(21), "ann")
    site.core.delete_events(at(22), "ann", since=stamp(19), until=stamp(21), prefix="sensor.health")
    assert listed(site)["expected"] == [[stamp(0), stamp(5)], [stamp(20), stamp(20)]]
    assert not site.ask(0, 30).may_change


def test_a_camera_whose_only_report_is_of_this_instant_holds_nothing_back(site):
    site.running(4)
    site.health(5, came=5)
    site.core.delete_events(at(5), "ann", since=stamp(-1), until=stamp(4.5), prefix="sensor.health")
    assert not site.ask(4, 5).may_change and site.ask(4, 5.5).may_change


# -- the list of cameras --------------------------------------------------------------------------------------------
def test_the_limits_are_the_documented_ones():
    assert (cameras.MAX_CAMERAS, cameras.LIVE, cameras.SETTLED_S, cameras.HEARD_S, cameras.ZONES_DAYS) == (
        500, 5 * M, 60, 900, 7)


def test_long_names_are_cut_everywhere_as_the_audit_log_cuts_them(site):
    """Else a camera of a node with a long name would be listed and never found again."""
    kw = {"node": LONG, "sensor": LONG}
    site.beats(0, 5, **kw)
    site.describe(0, "Porch", **kw)
    site.look(5)
    entry = listed(site, LONG[:64], LONG[:64])
    assert entry["expected"] == [[stamp(0), None]]
    site.put("node.status", 4, {"remote_settings": False, "commands_refused": 0, "events_lost": 40, "instance": 5},
             sensor=f"{LONG}-supervisor", node=LONG)
    assert [x["lost"] for x in site.ask(0, 5).losses] == [40]
    Attention(site.core).forget(LONG, at(10), "ann")
    ended = [[stamp(0), stamp(10)]]
    assert listed(site, LONG[:64], LONG[:64])["expected"] == ended
    site.look(11)
    assert listed(site, LONG[:64], LONG[:64])["expected"] == ended, "it is still forgotten"
    site.health(20, **kw)
    site.beats(20 + 1 / 12, 25, **kw)
    site.look(25)
    cameras.remove(site.core, LONG[:64], LONG[:64], None, at(26), "b" * 70)
    assert [d["by"] for _, kind, d in site.core.audit_log() if kind == "camera.removed"] == ["b" * 64]


@pytest.mark.parametrize("late,began", [(5 * M, at(0.5)), (5 * M + S, at(0))])
def test_a_camera_begins_with_a_report_that_came_within_five_minutes(site, late, began):
    """Of a later one core knows only the hour in which it came."""
    site.health(0.5, came=at(0.5) + late)
    site.look(0.7)
    assert listed(site)["expected"][0][0] == format_ts(began)


@pytest.mark.parametrize("ahead,came,ended", [
    (5 * M, at(5) + 20 * M, at(5) + 25 * M),  # the stamp is believed
    (5 * M + S, at(5) + 20 * M, at(6)), (H, at(5), at(5)), (H, at(5) + US, at(6))])
def test_a_removal_after_a_fast_clock_is_dated_with_the_end_of_the_hour_of_the_receipt(site, ahead, came, ended):
    site.running(1)
    site.health(came + ahead, came=came)
    assert cameras.remove(site.core, "n1", "porch", None, at(30), "ann") == ended
    site.look(30)
    assert len(listed(site)["expected"]) == 1, "it is not back"


def test_a_camera_cannot_be_removed_as_of_a_time_before_its_last_report(site):
    """Else time in which it was watching, or silent, would count as if it had not been there."""
    site.running(5)
    for wrong in (at(1), at(5) - S, at(6) + S):
        with pytest.raises(ValueError, match="between the camera's last report and now"):
            cameras.remove(site.core, "n1", "porch", wrong, at(6), "ann")
    assert cameras.remove(site.core, "n1", "porch", at(5), at(6), "ann") == at(5)


def test_a_camera_without_a_report_left_can_be_removed(site):
    """Its reports were deleted or have expired, and something else of it is still stored."""
    site.running(5)
    site.core.delete_events(at(10), "ann", since=stamp(-1), until=stamp(9), prefix="sensor.health")
    assert site.core._sensors() == [("n1", "porch")]
    assert cameras.remove(site.core, "n1", "porch", None, at(10), "ann") == at(0)


@pytest.mark.sqlite_only("a second connection is refused the write lock at once; PostgreSQL would wait")
@pytest.mark.parametrize("what", ["update", "remove"])
def test_the_list_is_read_and_written_under_one_lock(tmp_path, monkeypatch, what):
    """Core and the API are two processes: what one wrote between the other's read and write would be lost, so a
    camera that an admin has just removed would be expected again."""
    site = Site(db_path=str(tmp_path / "core.db"))
    site.running(5)
    other, load, reads = sqlite3.connect(tmp_path / "core.db", timeout=0), cameras.load, []

    def watched(core):
        reads.append(core)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
        return load(core)

    monkeypatch.setattr(cameras, "load", watched)
    if what == "update":
        cameras.update(site.core, at(6))
    else:
        cameras.remove(site.core, "n1", "porch", None, at(6), "ann")
    assert reads
    other.close()
    site.core.close()


# -- descriptions ---------------------------------------------------------------------------------------------------
def test_a_description_is_read_once(site):
    """A part of it that comes when it was already taken waits for the next one, which says when the zone was there."""
    site.running(2, "Porch")
    site.put("sensor.zones", 0, {"polygon": SQUARE}, zone="Gate", came=2.1)
    site.beats(2 + 1 / 12, 4)
    site.look(4)
    assert set(listed(site)["setup"]["zones"]) == {"Porch"}
    assert not [kind for _, kind, _ in site.core.audit_log() if kind == "sensor.setup"]


def test_a_description_from_before_one_that_came_with_it_is_not_read(site):
    site.beats(0, 4)
    site.describe(2, "Porch")
    site.describe(1, "Porch", shapes={"Porch": WIDER}, came=2.1)
    site.look(4)
    assert listed(site)["taken"] == stamp(2)
    assert listed(site)["setup"]["zones"]["Porch"] == cameras.shape_hash("Porch", [SQUARE])


def test_two_descriptions_in_one_second_are_both_read(site):
    site.beats(0, 4)
    site.describe(1, "Porch")
    site.look(2)
    site.describe(at(1) + 0.4 * S, "Porch", "Gate", came=2.1)
    site.look(4)
    assert set(listed(site)["setup"]["zones"]) == {"Porch", "Gate"}


def test_the_first_event_that_core_ever_stored_can_be_a_description(site):
    site.describe(0, "Porch")
    site.beats(0, 1)
    site.look(1)
    assert listed(site)["described"] == stamp(0)


def test_a_description_whose_last_part_was_deleted_is_not_read(site):
    """SQLite gives the arrival number of what was deleted again, so all that is left has a number that counts as
    gone. It would name fewer zones than the camera has."""
    site.running(1, "Porch")
    site.describe(2, "Porch")
    site.core.delete_events(at(2.1), "ann", since=stamp(1.9), until=stamp(2.1), prefix="sensor.zones")
    site.beats(2 + 1 / 12, 4)
    site.look(4)
    assert listed(site)["taken"] == stamp(0) and set(listed(site)["setup"]["zones"]) == {"Porch"}


def test_what_the_lab_lets_through_neither_stops_the_list_nor_makes_a_zone():
    """There simulated events are stored unchecked: a zone report without a name or a shape, or with an odd name."""
    site, kw = Site(profile="lab"), {"synthetic": True}
    site.beats(0, 2, **kw)
    site.describe(1, "Porch", LONG, **kw)
    site.put("sensor.zones", 1, {"polygon": SQUARE}, **kw)
    site.put("sensor.zones", 1, {}, zone="Gate", **kw)
    site.look(2)
    assert set(listed(site)["setup"]["zones"]) == {"Porch", LONG[:64]}
    assert site.told(0, 2, zone=LONG) == [(0, 2, "watched")]
    # and a name with a slash, which is what stands between the node and the sensor in the consents
    site.beats(0, 2, sensor="roof/a-cam", **kw)
    site.look(2)
    consents = json.dumps({"n1/roof/a-cam": {"deadline": stamp(1), "state": "expired"}})
    with site.core.db:
        site.core.db.execute(site.core.storage.upsert_setting_sql, ("consents", consents))
    assert {g.sensors for g in site.ask(0, 2).gaps if g.reason == "refused"} == {(("n1", "roof/a-cam"),)}
    site.core.close()


def test_a_camera_with_a_long_name_is_found_by_it_and_no_zone_gets_the_time_of_another():
    """The list keeps 64 characters of a name. Two zones of the lab may have those in common, so the time of one that is
    cut there is not known."""
    site = Site(profile="lab")
    site.running(20, sensor=LONG, node=LONG)
    site.running(20, LONG, sensor="demo", synthetic=True)
    site.look(20)
    got = site.ask(0, 20, node=LONG, sensor=LONG)
    assert told(got.site) == [(0, 20, "watched")] and set(got.sensors) == {(LONG[:64], LONG[:64])}
    for other in (LONG, LONG[:64] + "West"):
        assert not any(kind == "watched" for *_, kind in told(site.ask(0, 20, synthetic=True).of_zone(other)))
    site.core.close()


def test_the_records_of_a_setup_are_asked_for_from_a_time_on(site):
    site.running(20, "Porch")
    site.describe(10, "Gate")
    site.look(20)
    for since, n in ((10, 1), (10.1, 0)):
        assert len(cameras.setups(site.core, at(since))["n1", "porch"][0]) == n


# -- stretches ------------------------------------------------------------------------------------------------------
def test_stretches_that_touch_are_one_and_a_moment_at_the_end_of_one_is_part_of_it():
    assert Spans([(at(1), at(2)), (at(2), at(3))]).spans == [(at(1), at(3))]
    ended = Spans([(at(1), at(2)), (at(2), at(2))])  # a camera that failed again as it came back
    assert ended.spans == [(at(1), at(2))] and not ended.hits(at(2), at(3))


def test_a_moment_is_in_the_hour_that_holds_it_and_in_no_later_one():
    spans = Spans([(at(1.5), at(1.5))])
    assert [spans.hits(at(h), at(h + 1)) for h in range(4)] == [False, True, False, False]


def test_what_only_touches_a_period_is_not_in_it():
    spans = Spans([(at(1), at(2)), (at(3), at(4)), (at(5), at(6))])
    assert spans.clipped(at(2), at(5)) == [(at(3), at(4))]
    assert spans.clipped(at(1.5), at(3.5)) == [(at(1.5), at(2)), (at(3), at(3.5))]
    assert spans.clipped(at(7), at(8)) == []


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


@pytest.mark.parametrize("zone,day,start,end", [
    ("Europe/Berlin", "2026-10-25", utc(2026, 10, 24, 22), utc(2026, 10, 25, 23)),
    ("America/Havana", "2025-11-02", utc(2025, 11, 2, 4), utc(2025, 11, 3, 5)),  # midnight comes twice in the day
    ("America/Sao_Paulo", "2018-11-04", utc(2018, 11, 4, 3), utc(2018, 11, 5, 2)),  # and here never
    # back from 00:01 to 23:01: the mixed hour is in neither day
    ("America/St_Johns", "2010-11-06", utc(2010, 11, 6, 2, 30), utc(2010, 11, 7, 2, 30)),
    ("America/St_Johns", "2010-11-07", utc(2010, 11, 7, 3, 30), utc(2010, 11, 8, 3, 30))])
def test_a_local_day_when_the_clocks_change_at_midnight(zone, day, start, end):
    tz = ZoneInfo(zone)
    assert day_periods([day], tz) == [(day, start, end)]
    assert local_midnight(date.fromisoformat(day), tz) == start


def test_a_first_report_from_before_the_clock_was_set_is_not_believed():
    """A node without a battery clock boots, and has the time only from its second report on, which comes live."""
    first = Report(at(-72), "ok", True, at(10))
    then = [Report(at(10) + i * BEAT, "ok", False, at(10) + i * BEAT) for i in range(1, 12)]
    assert unconfirmed([first, *then])[0] == then
    assert replay([first, *then], at(-10), at(10), at(10.9)) == [Stretch(at(-10), at(10), "unknown", "clock")]


def test_the_hours_of_the_week_are_right_to_the_second_when_the_clocks_change_within_an_hour():
    """St. John's: half a minute after midnight on Sunday, half a minute later it is 23:01 on Saturday."""
    start = utc(2010, 11, 7, 2, 30, 30)
    cells = hours_of_week([Stretch(start, start + 90 * S, "watched")], ZoneInfo("America/St_Johns"))
    assert len(cells) == 7 and {len(row) for row in cells} == {24}
    assert {(d, h): c.watched for d, row in enumerate(cells) for h, c in enumerate(row) if c.length} == {
        (6, 0): 30 * S, (5, 23): 60 * S}


def test_a_period_between_two_stretches_has_no_time():
    stretches = [Stretch(at(0), at(1), "watched"), Stretch(at(3), at(4), "watched")]
    assert over(stretches, [("a", at(1), at(3)), ("b", at(1.5), at(3.5))])["a"].length == timedelta(0)
    assert over(stretches, [("b", at(1.5), at(3.5))])["b"].watched == H / 2
