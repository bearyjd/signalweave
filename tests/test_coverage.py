"""Was anybody watching? `coverage()` of ADR-0029, from the store to the answer. Everything here is made up; events are
marked real where the rule differs for simulated ones."""
import json
import random
import sqlite3
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from coverage_site import BEAT, SENT, T0, VEHICLES, WIDER, D, H, M, Site, adds_up, at, stamp, told
from signalweave_analytics.spans import HOUR, hours_of_week, local_midnight
from signalweave_core import cameras, privacy_surface
from signalweave_core.attention import Attention
from signalweave_core.coverage import Scope, coverage
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport
from signalweave_events import format_ts
from signalweave_events.privacy import EVENT_TYPES
from signalweave_sdk import Capabilities, SensorAdapter

DAY = 24


@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


# -- the rows of the ADR's table ----------------------------------------------------------------------------------
def test_watched_not_watched_and_not_heard(site):
    site.beats(0, 5)
    site.health(5 + 1 / 12, "failed")
    site.health(6, "recovered")
    site.beats(6 + 1 / 12, 8)
    site.health(8 + 1 / 12, "disabled")
    site.health(9, started=True)
    site.beats(9 + 1 / 12, 10)
    site.beats(10.05, 11, started=True)
    site.beats(13, 14)
    site.describe(0)
    site.look(20)
    got = site.ask(0, 20)
    assert told(got.site) == [
        (0, 5.083, "watched"), (5.083, 6, "failed"), (6, 8.083, "watched"), (8.083, 9, "off"), (9, 10, "watched"),
        (10, 10.05, "restarted"), (10.05, 10.967, "watched"), (10.967, 13, "silent"), (13, 14, "watched"),
        (14, 20, "not_heard")]
    assert got.state_now == "unknown" and got.may_change
    assert {s.state for s in got.site if s.missing and s.missing[0][2] != "not_heard"} == {"not_watched"}


def test_the_newest_report_counts_for_fifteen_minutes(site):
    site.running(5)
    assert site.told(0, 5.25) == [(0, 5.25, "watched")] and not site.ask(0, 5.25).may_change
    just_over = coverage(site.core, at(0), at(9), at(5.25) + timedelta(seconds=1), Scope(VEHICLES))
    assert told(just_over.site)[-1][2] == "not_heard" and just_over.may_change
    assert just_over.until == at(5.25) + timedelta(seconds=1), "never later than now"


def test_a_gap_of_exactly_fifteen_minutes_is_none(site):
    site.running(5)
    site.health(5.25)
    site.health(at(5.5) + timedelta(seconds=1))
    assert site.told(0, 5.6, 6) == [(0, 5.25, "watched"), (5.25, 5.5, "silent"), (5.5, 5.6, "not_heard")]


def test_a_crash_loop_is_never_watched_and_one_restart_costs_little(site):
    for i in range(12):
        site.health(i / 12, started=True)
    site.describe(0)
    site.look(1)
    assert site.ask(0, 1).times.watched == timedelta(0)
    site.beats(1, 2 * DAY, started=True)
    site.health(at(2 * DAY) + 3 * M, started=True)
    site.beats(2 * DAY + 0.1, 3 * DAY)
    days = [(d, at(d * DAY), at(d * DAY + DAY)) for d in range(1, 3)]
    got = site.ask(DAY, 3 * DAY)
    assert got.times.not_watched == 3 * M and got.left_out(days, days=True) == set()
    hours = [(h, at(h), at(h + 1)) for h in range(DAY, 3 * DAY)]
    assert got.left_out(hours) == {2 * DAY}


def test_a_restart_after_which_the_camera_fails_first_is_not_watched(site):
    """With the real edge: it marks only the first healthy report as the start of a run."""
    class Camera(SensorAdapter):
        adapter_name, adapter_version, synthetic = "camera", "1.0", False

        def __init__(self, failures):
            super().__init__("porch", "n1")
            self.failures = failures

        def capabilities(self):
            return Capabilities(event_types=list(VEHICLES), requires_hardware=False, timestamp_precision_ms=1)

        def poll(self, now):
            self.failures -= 1
            if self.failures >= 0:
                raise ConnectionError("no source")
            return []

    def run(first, last, failures):
        transport = MemoryTransport()
        node = EdgeNode("n1", [Camera(failures)], PrivacyFilter(PrivacyPolicy(), "n1"), Spool(), transport,
                        require_ack=False)
        node.start()
        t = at(first)
        while t <= at(last):
            sent = len(transport.log)
            node.tick(t)
            for message in transport.log[sent:]:
                site.core.ingest(message[1], t + SENT)
            t += timedelta(seconds=10)

    run(0, 1, 0)
    run(1.2, 2, 3)  # the process was down for 12 minutes
    site.look(2)
    whole = site.told(0, 2)
    assert whole == [(0, 1, "watched"), (1, 1.2, "restarted"), (1.2, 1.239, "failed"), (1.239, 2, "watched")]
    # also if the period ends before the report that tells
    assert site.told(0, 1.1, 2) == [(0, 1, "watched"), (1, 1.1, "restarted")]


def test_the_example_of_the_adr(site):
    """A camera that was silent for a night, and of which one stretch was deleted; its zone was redrawn."""
    site.running(75, "Porch")
    site.beats(78.5, 160)
    site.describe(80, "Porch")
    site.describe(81, "Porch", shapes={"Porch": WIDER})
    site.look(82)
    site.car(130)
    site.core.delete_events(at(155), "ann", since=stamp(129), until=stamp(131), prefix="vision.")
    got = site.ask(0, 160).as_json()
    adds_up(got)
    gone = {"node_id": "n1", "sensor_id": "porch"}
    assert got["gaps"] == [
        {"from": stamp(129), "to": stamp(131), "state": "unknown", "reason": "deleted", "sensors": [gone]},
        {"from": stamp(75), "to": stamp(78.5), "state": "not_watched", "reason": "silent", "sensors": [gone]}]
    assert (got["state"], got["now"], got["may_change"], got["gaps_more"]) == ("partly", "watched", False, 0)
    assert got["length_s"] == 160 * 3600 and got["not_watched_s"] == 3.5 * 3600 and got["unknown_s"] == 2 * 3600
    assert got["some_s"] == got["watched_s"]
    assert got["sensors"] == [{**gone, **{k: got[k] for k in (
        "state", "length_s", "watched_s", "not_watched_s", "unknown_s")}}]
    assert got["changes"] == [
        {"at": stamp(81), "after": stamp(80), **gone, "what": "zone_shape", "zone": "Porch"},
        {"at": stamp(0), "after": None, **gone, "what": "first_report", "zone": None}]
    assert got["known_from"] is None and got["changes_from"] is None and got["losses"] == []
    json.dumps(got)


# -- what used to be a false zero ---------------------------------------------------------------------------------
@pytest.mark.parametrize("dead", [50, 91 * DAY])
def test_a_camera_silent_for_the_whole_window_is_not_a_quiet_one(site, dead):
    site.running(5)
    site.core.apply_retention(at(5 + dead))
    got = site.ask(5 + dead - 30, 5 + dead)
    assert got.times.watched == got.times.some == timedelta(0) and got.times.state == "unknown"
    assert got.gaps[0].sensors == (("n1", "porch"),) and got.may_change


def test_a_camera_that_was_dead_and_reports_again_was_silent(site):
    site.running(5)
    site.core.apply_retention(at(100 * DAY))
    site.beats(100 * DAY, 100 * DAY + 5)
    assert site.told(95 * DAY, 100 * DAY + 5) == [
        (95 * DAY, 100 * DAY, "silent"), (100 * DAY, 100 * DAY + 5, "watched")]


def test_before_the_retention_nothing_is_known(site):
    site.beats(0, 121 * DAY, every=15 * M)
    site.describe(0)
    site.look(1)
    site.core.apply_retention(at(121 * DAY))
    got = site.ask(0, 121 * DAY)
    assert told(got.site) == [(0, 31 * DAY, "expired"), (31 * DAY, 121 * DAY, "watched")]
    assert got.known_from == at(31 * DAY) and not got.may_change
    assert site.ask(40 * DAY, 121 * DAY).known_from is None


def test_the_cut_first_day_has_no_gap_that_was_not_there(site):
    """The report just before the limit expired a moment ago; the next one comes a little later."""
    site.beats(0.02, 91 * DAY, every=15 * M)
    site.describe(0.02)
    site.look(1)
    site.core.apply_retention(at(91 * DAY))
    assert site.told(DAY, 91 * DAY)[0] == (DAY, DAY + 0.02, "expired")


@pytest.mark.parametrize("types,kept", [
    (("rf.spectrum",), 7), (("rf.band_power",), 90), (("rf.",), 7), (("vision.",), 90),
    (("vision.", "wireless.identifier_observed"), 1)])
def test_what_is_kept_for_less_time_expires_sooner(site, types, kept):
    site.beats(0, 100 * DAY, sensor="radio", every=15 * M)
    got = site.ask(5 * DAY, 100 * DAY, types=types, sensors=(("n1", "radio"),))
    assert told(got.site) == [(5 * DAY, (100 - kept) * DAY, "expired"), ((100 - kept) * DAY, 100 * DAY, "watched")]


def test_a_shorter_retention_that_was_in_force_is_remembered(site):
    site.running(40 * DAY)
    site.core.set_retention({"standard": 10}, at(40 * DAY), "ann")
    site.core.apply_retention(at(40 * DAY))
    site.core.set_retention({"standard": 90}, at(40 * DAY + 1), "ann")
    site.beats(40 * DAY, 41 * DAY)
    site.core.apply_retention(at(41 * DAY))
    assert site.told(DAY, 41 * DAY) == [
        (DAY, 720, "expired"), (720, 41 * DAY, "watched")]  # the sweep took all from before that


def test_a_shorter_retention_of_the_faults_is_remembered(site):
    """The ordinary reports stay, so nothing but the setting tells that a fault may be missing between them."""
    site.running(10 * DAY)
    site.health(5 * DAY + 0.02, "failed")
    site.health(5 * DAY + 0.05, "recovered")
    assert site.told(0, 10 * DAY)[1][2] == "failed"
    site.core.set_retention({"long": 1}, at(10 * DAY - 1), "ann")
    site.core.set_retention({"long": 730}, at(10 * DAY - 0.5), "ann")
    assert "failed" in [why for *_, why in site.told(0, 10 * DAY)], "nothing was swept in between"
    site.core.set_retention({"long": 1}, at(10 * DAY), "ann")
    assert site.core.apply_retention(at(10 * DAY)) == 3  # and the description
    site.core.set_retention({"long": 730}, at(10 * DAY), "ann")
    assert site.told(0, 10 * DAY) == [(0, 9 * DAY, "expired"), (9 * DAY, 10 * DAY, "watched")]


# -- deletions -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("prefix,known", [
    ("", False), ("vision.", False), ("vision.vehicle.entered", False), ("weather.observation", True),
    ("vision.motion.detected", True), ("node.status", True), ("vis", False)])
def test_a_deletion_counts_if_it_could_reach_the_counted_events(site, prefix, known):
    site.running(20)
    site.car(10)
    for kind, meta in (("weather.observation", {"temp_c": 1.0}), ("vision.motion.detected", {"area_fraction": 0.1}),
                       ("node.status", {"remote_settings": True, "commands_refused": 0})):
        site.put(kind, 10, meta)
    assert site.core.delete_events(at(20), "ann", since=stamp(9), until=stamp(12), prefix=prefix)
    assert ([why for *_, why in site.told(0, 20)] == ["watched"]) is known
    if not known:
        # reports went with the rest: what was seen from the last one before to the first one after is not known either
        edge = 1 / 12 if prefix == "" else 0
        assert site.told(0, 20)[1] == (round(9 - edge, 3), 12, "deleted")


@pytest.mark.parametrize("prefix,known", [("weather.", True), ("sensor.z", True), ("vision.motion", True),
                                          ("vision.vehicle.", False), ("vision.vehicle.ent", False), ("s", False)])
def test_a_deletion_by_the_first_letters_of_a_type_counts_only_if_it_could_reach_them(site, prefix, known):
    site.running(20, "Porch")
    site.car(10)
    site.put("weather.observation", 10, {"temp_c": 1.0})
    site.put("vision.motion.detected", 10, {"area_fraction": 0.1})
    site.describe(10, "Porch")
    assert site.core.delete_events(at(20), "ann", since=stamp(9), until=stamp(12), prefix=prefix)
    assert (site.told(0, 20) == [(0, 20, "watched")]) is known
    d = site.core.audit_log()[-1][2]
    assert d["prefix"] is True and all(t in EVENT_TYPES and t.startswith(prefix) for t in d["types"])
    # a record of an older version does not say it, so it may have been any
    del d["types"]
    with site.core.db:
        site.core.db.execute("UPDATE audit SET detail=? WHERE kind='data.deleted'", (json.dumps(d),))
    assert site.told(0, 20)[1][2] == "deleted"


def test_a_deletion_of_the_health_reports_is_no_silence(site):
    site.running(20)
    site.core.delete_events(at(20), "ann", since=stamp(9.01), until=stamp(12.01), prefix="sensor.health")
    assert site.told(0, 20) == [(0, 9, "watched"), (9, 12.083, "deleted"), (12.083, 20, "watched")]
    # a silence that began long before the deleted time is still one
    site.beats(25, 30)
    site.core.delete_events(at(30), "ann", since=stamp(26), until=stamp(27), prefix="sensor.health")
    assert site.told(19, 26) == [(19, 20, "watched"), (20, 25, "silent"), (25, 25.917, "watched"),
                                 (25.917, 26, "deleted")]


def test_a_deletion_that_begins_in_a_silence_leaves_the_silence(site):
    site.running(5)
    site.beats(20, 30)
    site.core.delete_events(at(30), "ann", since=stamp(15), until=stamp(22), prefix="")
    assert site.told(0, 30) == [(0, 5, "watched"), (5, 15, "silent"), (15, 22, "deleted"), (22, 30, "watched")]


def test_deleting_simulated_events_that_are_ahead_of_the_clock_reaches_to_the_next_one(site):
    """A simulated clock may run ahead of core's, so a deletion takes events that are stamped after it."""
    for i in range(12):
        site.health(1 + i / 12, came=1 + i / 720, synthetic=True, sensor="demo")
    site.describe(1, sensor="demo", synthetic=True, came=1)
    site.car(1.5, sensor="demo", synthetic=True, came=1.05)
    site.look(1.1)
    site.core.delete_events(at(1) + 10 * SENT, "ann", since=stamp(1.25), until=stamp(9), prefix="vision.")
    assert site.told(1, 1.9, 2) == [(1, 1.25, "watched"), (1.25, 1.333, "deleted"), (1.333, 1.9, "watched")]


def test_a_deletion_that_removed_nothing_changes_nothing(site):
    site.running(20)
    assert not site.core.delete_events(at(20), "ann", since=stamp(9), until=stamp(12), prefix="vision.")
    assert privacy_surface.forget(site.core, at(20), "ann", expect=0, since=stamp(1), until=stamp(2)) == 0
    assert site.told(0, 20) == [(0, 20, "watched")]


def test_what_came_after_a_deletion_is_not_deleted(site):
    site.running(20)
    site.car(10)
    site.core.delete_events(at(20), "ann", since=stamp(9), until="2030-01-01T00:00:00Z", prefix="vision.")
    site.car(20.5)
    privacy_surface.forget(site.core, at(21), "ann", expect=1, sensor="porch")
    site.beats(20 + 1 / 12, 30)
    got = site.told(0, 30)
    assert got[-1] == (21, 30, "watched") and {why for *_, why in got[:-1]} == {"deleted"}


def test_a_backlog_that_came_after_a_deletion_is_not_deleted(site):
    site.running(5)
    site.car(14, came=14)
    privacy_surface.forget(site.core, at(15), "ann", expect=1, since=stamp(12), until="2030-01-01T00:00:00Z")
    site.beats(5 + 1 / 12, 20, came=20)
    assert site.told(0, 20) == [(0, 12, "watched"), (12, 15, "deleted"), (15, 20, "watched")]


def test_a_deletion_that_begins_between_a_report_and_its_receipt_starts_at_the_report(site):
    site.running(20)
    site.car(10)
    since = format_ts(at(9) + SENT / 2)
    privacy_surface.forget(site.core, at(20), "ann", expect=1, since=since, until=stamp(11))
    assert site.told(0, 20)[1] == (9, 11, "deleted")


@pytest.mark.parametrize("source", [None, False])
def test_deleting_simulated_events_never_changes_a_real_camera(site, source):
    site.running(20)
    site.running(20, sensor="demo", synthetic=True)
    site.car(10, sensor="demo", synthetic=True)
    site.core.delete_events(at(20), "ann", since=stamp(9), until=stamp(12), prefix="vision.", simulated_only=True)
    assert site.told(0, 20, synthetic=source) == [(0, 20, "watched")]
    assert site.told(0, 20, synthetic=True)[1] == (9, 12, "deleted")


def test_forgetting_one_sensor_or_zone_is_about_that_one(site):
    site.running(20, "Porch")
    site.running(20, "Drive", sensor="yard")
    site.car(10, "Porch")
    site.car(15, "Drive", sensor="yard")
    privacy_surface.forget(site.core, at(20), "ann", expect=1, since=stamp(9), until=stamp(11), sensor="porch")
    privacy_surface.forget(site.core, at(20), "ann", expect=1, since=stamp(14), until=stamp(16), zone="Drive")
    got = site.ask(0, 20)
    assert told(got.site) == [(0, 9, "watched"), (9, 11, "deleted"), (11, 14, "watched"), (14, 16, "deleted"),
                              (16, 20, "watched")]
    assert [g.sensors for g in got.gaps] == [(("n1", "yard"),), (("n1", "porch"),)]
    assert [why for *_, why in told(got.zones["Porch"])] == ["watched", "deleted", "watched"]
    assert told(got.zones["Drive"])[1] == (14, 16, "deleted")


def test_forgetting_also_takes_what_arrived_in_that_time(site):
    site.running(5)
    site.beats(5 + 1 / 12, 9, came=10)
    site.beats(10 + 1 / 12, 20)
    site.car(7, came=10)
    privacy_surface.forget(site.core, at(20), "ann", expect=1, since=stamp(9.9), until=stamp(12))
    assert site.told(0, 20) == [(0, 5, "watched"), (5, 12, "deleted"), (12, 20, "watched")]


def test_forgetting_between_two_reports_of_a_slow_backlog(site):
    """No health report came in that time, but the ones around it tell of when the events were."""
    site.running(10)
    for i in range(1, 13):
        site.health(10 + i / 12, came=20 + i / 180)  # one every 20 seconds
    site.beats(20.1, 30)
    site.car(10.13, came=20 + 1.5 / 180)
    privacy_surface.forget(site.core, at(30), "ann", expect=1, since=stamp(20 + 1.2 / 180), until=stamp(20 + 1.8 / 180))
    assert site.told(10, 11, 30) == [(10, 10.083, "watched"), (10.083, 10.167, "deleted"), (10.167, 11, "watched")]


def test_forgetting_the_first_event_of_a_backlog(site):
    """The report before it came live, before the outage; the one after it came just after the forgotten time."""
    site.running(1)
    site.car(1 + 2 / 60, came=at(5) + SENT)
    site.beats(1 + 1 / 12, 5, came=at(5) + 5 * SENT / 2)
    site.beats(5 + 1 / 12, 8)
    privacy_surface.forget(site.core, at(8), "ann", expect=1, since=format_ts(at(5) + SENT / 2),
                           until=format_ts(at(5) + 2 * SENT))
    assert site.told(0, 8) == [(0, 1, "watched"), (1, 1.083, "deleted"), (1.083, 5, "watched"),
                               (5, 5.001, "deleted"), (5.001, 8, "watched")]


@pytest.mark.parametrize("forget", [True, False])
def test_a_deletion_up_to_now_takes_what_a_slightly_fast_camera_stamped_after_it(site, forget):
    site.running(1)
    site.car(1 + 2 / 60, came=1 + 1 / 60)
    now, span = at(1 + 1 / 60) + SENT, {"since": stamp(0.5), "until": stamp(DAY)}
    if forget:
        privacy_surface.forget(site.core, now, "ann", expect=1, **span)
    else:
        assert site.core.delete_events(now, "ann", prefix="vision.", **span) == 1
    assert site.told(0, 1.05)[-1] == (0.5, 1.05, "deleted")
    site.beats(1 + 1 / 12, 3)
    assert site.told(0, 3) == [(0, 0.5, "watched"), (0.5, 1.083, "deleted"), (1.083, 3, "watched")]


def test_a_zone_that_was_deleted_before_the_zones_were_recorded_may_have_been_of_any_camera(site):
    site.beats(0, 20)
    site.car(5, "Old")
    site.describe(10, "Porch")
    site.look(20)
    privacy_surface.forget(site.core, at(20), "ann", expect=1, zone="Old")
    assert site.told(0, 20, types=("vision.",)) == [(0, 10, "deleted"), (10, 20, "watched")]


# -- refused --------------------------------------------------------------------------------------------------------
def test_an_event_refused_at_the_edge_makes_its_day_unknown_for_that_camera(site):
    for sensor in ("porch", "yard"):
        site.running(3 * DAY, sensor=sensor)
    drop = {"reason": "unregistered_event_type", "dropped_event_id": "ab" * 16}
    site.put("audit.privacy_drop", 30, {**drop, "dropped_event_type": "vision.vehicle.entered"}, sensor="yard")
    site.put("audit.privacy_drop", 60, {**drop, "dropped_event_type": "weather.observation"})
    got = site.ask(0, 3 * DAY)
    assert told(got.site) == [(0, 24, "watched"), (24, 48, "refused"), (48, 72, "watched")]
    assert got.gaps[0].sensors == (("n1", "yard"),) and got.times.some == 72 * H
    assert site.told(0, 3 * DAY, types=("rf.",)) == [(0, 72, "watched")]


def test_an_event_refused_by_core_does_the_same_and_a_masked_one_nothing(site):
    site.running(3 * DAY)
    site.put("vision.vehicle.entered", 30, {"track_id": "a", "plate": "x"}, wants="rejected")
    assert site.told(0, 3 * DAY)[1] == (24, 48, "refused")


def test_while_a_consent_has_ended_nothing_is_known_and_the_refusals_do_not_matter(site):
    c = site.core
    site.beats(0, 32 * DAY)
    site.describe(0)
    site.look(32 * DAY)
    for hours in (0, 0.1):  # the consent clock wants a second reading
        privacy_surface.clock(c, at(hours), advance=True)
    privacy_surface.set_consent(c, "n1", "porch", 30, at(0.2), "ann")
    for day in (6, 12, 18, 24, 30):
        privacy_surface.clock(c, at(day * DAY), advance=True)
    privacy_surface.consent_sweep(c, at(30 * DAY + 1))
    before = site.told(0, 32 * DAY)
    assert before == [(0, 30 * DAY + 0.2, "watched"), (30 * DAY + 0.2, 32 * DAY, "refused")]
    site.car(31 * DAY, came=32 * DAY, wants="rejected")
    assert site.told(0, 32 * DAY) == before, "the time of a refusal would tell when something happened"
    privacy_surface.set_consent(c, "n1", "porch", 30, at(31 * DAY), "ann")
    assert site.told(0, 32 * DAY)[1:] == [(30 * DAY + 0.2, 31 * DAY, "refused"), (31 * DAY, 32 * DAY, "watched")]


def test_a_consent_that_ended_long_ago_also_refuses_what_was_held_back(site):
    c = site.core
    site.running(5)
    site.beats(5 + 1 / 12, 20, came=20)
    ended = json.dumps({"n1/porch": {"deadline": stamp(12), "state": "expired"}})  # its audit record was pruned
    with c.db:
        c.db.execute(c.storage.upsert_setting_sql, ("consents", ended))
    assert site.told(0, 20) == [(0, 5, "watched"), (5, 20, "refused")]


# -- clocks and backlogs --------------------------------------------------------------------------------------------
def test_a_boot_with_an_old_clock_and_an_ordinary_restart_in_an_outage(site):
    site.running(13)
    site.beats(23, 25, off=-9.98, came=25.01, started=True)
    site.beats(25 + 1 / 12, 30)
    assert site.told(0, 30) == [(0, 13, "watched"), (13, 25.083, "clock"), (25.083, 30, "watched")]
    site.beats(30.05, 32, came=32.03, started=True)
    site.beats(32 + 1 / 12, 40)
    assert site.told(30, 40) == [(30, 30.05, "restarted"), (30.05, 40, "watched")]


@pytest.mark.parametrize("off,ok", [(0.05, True), (0.17, False), (-3, False)])
def test_a_clock_that_is_wrong_from_the_start(site, off, ok):
    site.running(1)
    site.beats(1 + 1 / 12, 20, off=off, started=True)
    got = site.told(0, 20)
    assert ({why for *_, why in got} <= {"watched", "restarted"}) is ok
    if not ok:
        assert got[-1][1:] == (20, "clock")


def test_a_clock_that_seems_right_for_a_moment_is_no_proof_however_the_period_is_cut(site):
    """A backlog from a clock that is ahead: its middle has the time of its receipt, and a minute later one is ahead."""
    site.beats(0, 3)
    site.describe(0)
    site.beats(3 + 5 / 6, 4 + 1 / 12, came=4, started=True)
    site.health(4 + 1 / 6, came=4 + 1 / 60)
    site.beats(6, 8)
    site.look(8)
    whole = site.told(0, 8)
    assert whole == [(0, 3, "watched"), (3, 6, "clock"), (6, 8, "watched")]
    for since, until in ((3.84, 4), (3.9, 4.05), (3.84, 4.5), (4, 4.1), (4.2, 5)):
        assert site.told(since, until, 8) == [(round(since, 3), round(until, 3), "clock")]


def test_the_answer_does_not_depend_on_the_period_with_any_clock():
    for seed in range(60):  # 14, 19 and 55 found something
        rng, site, t = random.Random(seed), Site(), 0.0
        while t < 40:
            end, off = min(40, t + rng.uniform(0.2, 5)), rng.choice([0, 0, 0, 0.1, 0.2, 0.9, -0.2, -3])
            came = rng.choice([None, None, end + rng.uniform(0, 1)])
            if came is None:
                k = t
                while k <= end:
                    site.health(k + off, came=at(k) + SENT, started=k == t)
                    k += 1 / 12
            else:
                site.beats(t, end, off=off, came=came, started=True)
                end = came
            t = end + rng.choice([0.02, 0.1, 1])
        site.describe(0)
        site.look(45)
        whole = site.ask(0, 45).site
        for _ in range(25):
            a = rng.uniform(0, 44)
            b = a + rng.choice([0.05, 0.3, 2, 10])
            b = min(b, 45)
            cut = [s._replace(start=max(s.start, at(a)), end=min(s.end, at(b))) for s in whole
                   if s.end > at(a) and s.start < at(b)]
            assert site.ask(a, b, 45).site == cut, (seed, a, b)
        site.core.close()


def test_a_simulated_clock_is_not_judged(site):
    for i in range(200):
        site.health(at(i / 12), came=17 + i / 720, synthetic=True, sensor="demo", started=i == 0)
    site.look(18)
    assert {why for *_, why in site.told(0, 3, types=("vision.",))} == {"not_recorded"}, "its kind is not known"
    site.describe(3, sensor="demo", synthetic=True, came=18)
    site.look(19)
    assert site.told(0, 10, 20, types=("vision.",)) == [(0, 10, "watched")]


def test_a_backlog_turns_unknown_into_watched(site):
    site.running(5)
    assert site.told(0, 9)[1] == (5, 9, "not_heard") and site.ask(0, 9).may_change
    site.beats(5 + 1 / 12, 9, came=9)
    assert site.told(0, 9) == [(0, 9, "watched")] and not site.ask(0, 9).may_change


def test_the_answer_does_not_depend_on_the_period_asked_for(site):
    """The same instants, asked alone and in a longer period, with every kind of trouble in the store."""
    rng = random.Random(7)
    site.beats(0, 30, started=True)
    site.describe(0, "Porch", vehicles=False)
    site.look(1)
    site.describe(20, "Porch")
    site.look(21)
    site.beats(40, 44, off=-9, came=45, started=True)
    site.beats(45, 70)
    site.beats(71, 80, came=81)
    site.beats(82, 120)
    site.health(100.01, "failed")
    site.describe(90, "Drive")
    site.look(120)
    site.car(75, came=81)
    site.running(120, "Porch", sensor="yard")
    privacy_surface.forget(site.core, at(120), "ann", expect=1, since=stamp(80.5), until=stamp(81.5))
    site.core.delete_events(at(120), "ann", since=stamp(50), until=stamp(52), prefix="sensor.health")
    for zone in (None, "Porch", "Drive"):
        whole = site.ask(0, 120, zone=zone).site
        assert len({why for s in whole for *_, why in s.missing}) >= (2 if zone == "Porch" else 4)
        for _ in range(40):
            a, b = sorted(rng.uniform(0, 120) for _ in range(2))
            cut = [s._replace(start=max(s.start, at(a)), end=min(s.end, at(b))) for s in whole
                   if s.end > at(a) and s.start < at(b)]
            assert site.ask(a, b, 120, zone=zone).site == cut, (zone, a, b)


# -- which cameras --------------------------------------------------------------------------------------------------
def test_a_total_needs_every_camera(site):
    site.running(20)
    site.beats(0, 10, sensor="yard")
    site.describe(0, sensor="yard")
    site.look(20)
    got = site.ask(0, 20)
    assert told(got.site) == [(0, 10, "watched"), (10, 20, "not_heard")]
    assert got.times.some == 20 * H and got.times.watched == 10 * H
    assert [r["watched_s"] for r in got.as_json()["sensors"]] == [72000, 36000]
    assert told(site.ask(0, 20, sensors=(("n1", "porch"),)).site) == [(0, 20, "watched")]


def test_a_camera_added_yesterday_does_not_spoil_last_week_and_a_removed_one_not_today(site):
    site.running(72)
    site.beats(48, 72, sensor="new")
    site.describe(48, sensor="new")
    site.look(72)
    assert site.told(0, 72) == [(0, 72, "watched")]
    assert [(c["what"], c["sensor_id"], c["at"]) for c in site.ask(10, 72).as_json()["changes"]] == [
        ("first_report", "new", stamp(48))]
    site.beats(72 + 1 / 12, 90, sensor="new")
    assert site.told(0, 90)[-1][2] == "not_heard"
    cameras.remove(site.core, "n1", "porch", None, at(90), "ann")
    got = site.ask(0, 90)
    assert told(got.site) == [(0, 90, "watched")] and got.changes[0]["what"] == "removed"


@pytest.mark.parametrize("viewer", [None, ()])
def test_a_camera_that_comes_back_does_not_report_for_the_first_time(site, viewer):
    site.running(24)
    cameras.remove(site.core, "n1", "porch", None, at(48), "ann")
    site.beats(96, 97)
    site.describe(96)
    site.look(97)
    for since, what in ((0, ["returned", "removed", "first_report"]), (90, ["returned"])):
        assert [c["what"] for c in site.ask(since, 97, viewer_zones=viewer).changes] == what


def test_without_a_list_or_a_camera_nothing_is_known(site):
    assert site.told(0, 5) == [(0, 5, "not_recorded")]
    site.look(5)
    assert site.told(0, 5) == [(0, 5, "no_camera")] and site.ask(0, 5).gaps[0].sensors == ()
    assert site.told(0, 120 * DAY) == [(0, 30 * DAY, "expired"), (30 * DAY, 120 * DAY, "no_camera")]
    site.running(9)
    assert site.told(-3, 9) == [(-3, 0, "no_camera"), (0, 9, "watched")]


def test_a_full_list_makes_every_total_unknown(site, monkeypatch):
    monkeypatch.setattr(cameras, "MAX_CAMERAS", 1)
    site.beats(0, 5, sensor="yard")
    site.describe(0, sensor="yard")
    site.running(5)
    got = site.ask(0, 5)
    assert told(got.site) == [(0, 5, "not_recorded")] and got.times.some == 5 * H


def test_a_sensor_of_unknown_kind_may_be_a_camera(site):
    site.running(5)
    site.beats(2, 5, sensor="thing")
    site.look(5)
    assert site.told(0, 5) == [(0, 2, "watched"), (2, 5, "not_recorded")]


def test_simulated_cameras_count_only_for_simulated_data_or_while_there_is_no_real_one(site):
    site.running(20, sensor="demo", synthetic=True)
    assert site.told(0, 20) == site.told(0, 20, synthetic=True) == [(0, 20, "watched")]
    assert site.told(0, 20, synthetic=False) == [(0, 20, "no_camera")]
    site.beats(10, 12)
    site.describe(10)
    site.look(20)
    assert site.told(0, 20) == [(0, 12, "watched"), (12, 20, "not_heard")]
    assert site.told(0, 20, synthetic=True) == [(0, 20, "watched")]


def test_a_clock_that_is_wrong_for_months_does_not_have_everything_read(site):
    """Eleven minutes fast, and sent every quarter of an hour: one report in each batch seems to come live."""
    for quarter in range(30 * 96):
        for k in range(3):
            made = T0 + quarter * 15 * M + k * BEAT
            site.put("sensor.health", made + 11 * M, {"state": "ok"}, came=T0 + quarter * 15 * M + 13 * M)
    reports = site.core.health_reports("n1", "porch", at(15 * 24), at(15 * 24 + 1), synthetic=False)
    assert 12 < len(reports) < 8 * 288
    cov = site.ask(15 * 24, 15 * 24 + 1, 30 * 24, sensors=(("n1", "porch"),))
    assert cov.times.state == "unknown"


def test_a_dead_camera_stays_missing_when_a_simulator_takes_its_name(site):
    site.running(20, sensor="a")
    site.beats(0, 10, sensor="b")
    site.describe(0, sensor="b")
    site.look(20)
    site.beats(12, 20, sensor="b", synthetic=True)
    site.look(20)
    for source in (None, False):
        assert site.told(0, 20, synthetic=source)[-1] == (10, 20, "not_heard")


def test_a_forgotten_node_is_not_expected_afterwards(site):
    site.running(20)
    site.beats(0, 5, node="n2")
    site.describe(0, node="n2")
    site.look(20)
    Attention(site.core).forget("n2", at(20), "ann")
    site.beats(20 + 1 / 12, 30)
    assert site.told(0, 30) == [(0, 5, "watched"), (5, 20, "not_heard"), (20, 30, "watched")]


def test_a_radio_is_on_no_list_and_counts_from_its_first_report(site):
    site.running(48)
    site.beats(30, 40, sensor="radio")
    site.put("rf.band_power", 30, {"band": "ism433", "power_dbm": -50.0, "noise_floor_dbm": -90.0, "occupancy": 0.1},
             sensor="radio")
    site.look(48)
    radio = {"types": ("rf.band_power",), "sensors": (("n1", "radio"),)}
    assert site.told(0, 48, **radio) == [(0, 30, "no_camera"), (30, 40, "watched"), (40, 48, "not_heard")]
    assert site.told(0, 48, types=("rf.",), sensors=(("n1", "never"),)) == [(0, 48, "not_heard")]


def test_a_radio_that_is_older_than_what_is_kept_was_there_before(site):
    site.beats(0.02, 95 * DAY, sensor="radio", every=15 * M)
    site.core.apply_retention(at(95 * DAY))
    got = site.told(4 * DAY, 95 * DAY, types=("rf.band_power",), sensors=(("n1", "radio"),))
    assert got == [(4 * DAY, 5 * DAY + 0.02, "expired"), (5 * DAY + 0.02, 95 * DAY, "watched")]


# -- what they could see --------------------------------------------------------------------------------------------
def test_a_motion_detector_does_not_count_vehicles(site):
    site.beats(0, 40)
    site.describe(0, vehicles=False)
    site.look(1)
    for h in (19, 20):
        site.describe(h, vehicles=h == 20)
    site.look(40)
    assert site.told(0, 40) == [(0, 19, "motion_only"), (19, 20, "not_recorded"), (20, 40, "watched")]
    assert site.told(0, 40, types=("vision.",)) == [(0, 40, "watched")]
    assert [c["what"] for c in site.ask(0, 40).changes] == ["detector", "first_report"]


def test_a_silent_motion_detector_has_no_count_that_may_still_arrive(site):
    site.beats(0, 5)
    site.describe(0, vehicles=False)
    site.look(5)
    assert site.told(0, 9) == [(0, 9, "motion_only")]


def test_the_first_description_speaks_for_the_hour_before_it(site):
    site.beats(0, 9)
    site.describe(0.5, "Porch")
    site.look(9)
    got = site.ask(0, 9)
    assert told(got.site) == told(got.zones["Porch"]) == [(0, 9, "watched")] and got.changes_from is None


def test_what_was_recorded_in_a_pruned_record_is_no_longer_known(site):
    site.core.set_retention({"audit": 30, "standard": 90}, at(0), "ann")
    site.beats(0, 50 * DAY)
    site.describe(0, "Porch")
    site.look(1)
    site.describe(10 * DAY, "Drive")
    site.look(10 * DAY + 1)
    site.core.audit(at(30 * DAY), "login.ok", {})
    site.core.apply_retention(at(50 * DAY))
    got = site.ask(0, 50 * DAY)
    # known from the cutoff of the prune on, however quiet the audit log was after it
    assert got.changes_from == at(20 * DAY) and set(got.zones) == {"Drive"}
    assert told(got.zones["Drive"])[-1] == (20 * DAY, 50 * DAY, "watched")
    # an older version prunes without a note of the cutoff: then the oldest record that is left decides
    with site.core.db:
        site.core.db.execute("UPDATE settings SET value='other' WHERE key='audit_from'")
    assert site.ask(0, 50 * DAY).changes_from == at(30 * DAY)


def test_before_the_first_description_the_stored_vehicles_speak(site):
    """An upgrade: 30 days of events, and descriptions only of the last days."""
    site.beats(0, 30 * DAY)
    site.car(10 * DAY + 5)
    site.car(20 * DAY + 5)
    site.describe(28 * DAY, "Porch")
    site.look(30 * DAY)
    got = site.ask(0, 30 * DAY)
    assert told(got.site) == [(0, 10 * DAY, "not_recorded"), (10 * DAY, 30 * DAY, "watched")]
    assert got.changes_from == at(28 * DAY)
    assert told(got.zones["Porch"]) == [(0, 28 * DAY, "not_recorded"), (28 * DAY, 30 * DAY, "watched")]


def test_if_the_first_description_names_no_vehicles_the_last_one_seen_ends_it(site):
    site.beats(0, 30 * DAY)
    site.car(10 * DAY + 5)
    site.car(20 * DAY + 5)
    site.describe(28 * DAY, vehicles=False)
    site.look(30 * DAY)
    assert site.told(0, 30 * DAY)[1:] == [
        (10 * DAY, 21 * DAY, "watched"), (21 * DAY, 28 * DAY, "not_recorded"), (28 * DAY, 30 * DAY, "motion_only")]


def test_a_zone_is_covered_by_the_cameras_that_name_it_while_they_do(site):
    site.running(30, "Porch", "Drive")
    for h, zones in ((9, ("Porch", "Drive")), (10, ("Drive",)), (19, ("Drive",)), (20, ("Porch", "Drive"))):
        site.describe(h, *zones)
    site.look(30)
    got = site.ask(0, 30)
    assert told(got.site) == told(got.zones["Drive"]) == [(0, 30, "watched")]
    gone = [(0, 9, "watched"), (9, 20, "zone_not_reported"), (20, 30, "watched")]
    assert told(got.zones["Porch"]) == site.told(0, 30, zone="Porch") == gone
    assert site.told(0, 30, zone="Nowhere") == [(0, 30, "no_camera")]
    assert [(c["what"], c["zone"]) for c in site.ask(1, 30, zone="Porch").changes] == [
        ("zone_added", "Porch"), ("zone_not_reported", "Porch")]
    # another camera takes the zone over
    site.beats(5, 25, sensor="yard")
    site.describe(5, "Porch", sensor="yard")
    site.look(30)
    assert site.told(0, 30, zone="Porch") == [(0, 25, "watched"), (25, 30, "not_heard")]


def test_a_change_of_the_setup_is_told_with_what_changed(site):
    site.running(30, "Porch")
    site.describe(10, "Porch", "Drive", version="1.1", shapes={"Porch": WIDER})
    site.look(30)
    assert {(c["what"], c["zone"], c["at"], c["after"]) for c in site.ask(1, 30).changes} == {
        (what, zone, stamp(10), stamp(0)) for what, zone in (
            ("software", None), ("zone_added", "Drive"), ("zone_shape", "Porch"))}
    assert site.ask(11, 30).changes == []


def test_losses_are_told_beside_the_answer_and_change_nothing(site):
    site.running(20)
    before = site.ask(0, 20)
    site.put("node.status", 19, {"remote_settings": False, "commands_refused": 0, "events_lost": 40, "instance": 5},
             sensor="n1-supervisor")
    after = site.ask(0, 20)
    assert after.site == before.site
    assert after.losses == [{"node_id": "n1", "lost": 40, "damaged": 0}]
    assert site.ask(0, 20, sensors=(("n2", "x"),), types=("rf.",)).losses == []


# -- periods --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("zone,first,lengths", [
    ("Europe/Vienna", date(2026, 3, 28), [24, 23, 24]), ("Europe/Vienna", date(2026, 10, 24), [24, 25, 24]),
    ("Atlantic/Azores", date(2026, 10, 24), [24, 25, 24])])  # there midnight itself comes twice
def test_the_days_and_the_hours_of_the_week_add_up_when_the_clocks_change(site, zone, first, lengths):
    tz = ZoneInfo(zone)
    days = [(d, local_midnight(d, tz), local_midnight(d + timedelta(days=1), tz))
            for d in (first + timedelta(days=i) for i in range(3))]
    since, until = days[0][1], days[-1][2]
    hours = [(t - T0) / H for t in (since, until)]
    site.beats(*hours)
    site.describe(hours[0])
    site.look(hours[1])
    got = coverage(site.core, since, until, until, Scope(VEHICLES))
    assert [t.length / HOUR for t in got.over(days).values()] == lengths
    cells = [t for row in hours_of_week(got.site, tz) for t in row]
    assert sum((t.length for t in cells), timedelta(0)) == until - since == got.times.length
    assert (max(t.seconds()["length_s"] for t in cells) == 7200) is (25 in lengths)
    assert got.times.state == "watched"


def test_the_times_add_up_for_random_stores():
    for seed in range(12):
        rng, site = random.Random(seed), Site()
        for sensor in ("a", "b"):
            t = 0.0
            while t < 60:
                end = t + rng.uniform(0.1, 20)
                site.beats(t, min(end, 60), sensor=sensor, started=rng.random() < 0.5)
                t = end + rng.choice([0.02, 0.1, 3, 9])
                if rng.random() < 0.3 and t < 60:
                    site.health(t, "failed", sensor=sensor)
                    t += 0.3
            site.describe(0, "Porch", sensor=sensor)
        site.look(60)
        got = site.ask(0, 60)
        adds_up(got.as_json())
        parts = got.over([(d, at(d * 24), at(d * 24 + 24)) for d in range(3)]).values()
        for what in ("length", "watched", "not_watched", "unknown", "some"):
            assert sum((getattr(p, what) for p in parts), timedelta(0)) == getattr(got.times, what)
        for key, stretches in got.sensors.items():
            assert sum((g.end - g.start for g in got.gaps if key in g.sensors), timedelta(0)) == sum(
                (s.end - s.start for s in stretches if s.reason), timedelta(0))
        # reports that say nothing of a fault or a start can only be missed, never miss
        with site.core.db:
            site.core.db.execute("DELETE FROM events WHERE event_type='sensor.health' AND rowid % 7 = 0 AND "
                                 "body NOT LIKE '%failed%' AND body NOT LIKE '%started%'")
        assert site.ask(0, 60).times.watched <= got.times.watched
        site.core.close()


def test_an_empty_period_and_one_that_has_not_begun(site):
    site.running(5)
    for since, until in ((3, 3), (8, 9)):
        got = site.ask(since, until, 5)
        adds_up(got.as_json())
        assert got.site == [] and got.as_json()["length_s"] == 0 and got.as_json()["state"] == "unknown"


def test_a_past_period_has_no_now_and_the_gaps_are_cut_at_the_limit(site):
    site.running(1)
    for h in range(1, 10):
        site.beats(h + 0.5, h + 0.9)
    site.look(10)
    got = site.ask(0, 9.6, 30)
    assert got.state_now is None and got.as_json()["now"] is None and not got.may_change
    short = got.as_json(limit=2)
    assert len(short["gaps"]) == 2 and short["gaps_more"] == len(got.gaps) - 2 > 0
    assert short["gaps"][0]["from"] > short["gaps"][1]["from"] and got.as_json(limit=None)["gaps_more"] == 0
    assert got.spans().hits(at(1), at(2)) and not got.spans().hits(at(0), at(1))


# -- how it is read ------------------------------------------------------------------------------------------------
def test_health_reports_reach_to_the_nearest_live_ones_and_hold_what_came_with_them(site):
    site.beats(0, 2, started=True)
    site.beats(3, 4, came=6, off=0)
    site.beats(6, 8)
    site.beats(0, 8, sensor="yard")
    site.beats(0, 8, synthetic=True)
    got = site.core.health_reports("n1", "porch", at(3.4), at(3.6), synthetic=False)
    assert [got[0].stamp, got[-1].stamp, len(got)] == [at(2), at(6), 1 + 13 + 1]
    assert [r.received for r in got] == sorted(r.received for r in got)
    assert not got[0].started and got[0].state == "ok" and got[0].received == at(2) + SENT
    assert site.core.health_reports("n1", "nobody", at(0), at(9), synthetic=False) == []


@pytest.mark.sqlite_only(reason="SQLite query plan")
def test_health_reports_are_read_from_their_index(site):
    site.running(5)
    seen = []
    site.core.db.set_trace_callback(seen.append)
    site.core.health_reports("n1", "porch", at(1), at(3), synthetic=False)
    site.core.db.set_trace_callback(None)
    reads = [q for q in seen if "sensor.health" in q]
    assert len(reads) == 4
    for q in reads:
        plan = " ".join(r[3] for r in site.core.db.execute(f"EXPLAIN QUERY PLAN {q}"))
        # SQLite 3.46 (Ubuntu) opens the rows as well, which costs half as much again; 3.54 (the image) does not
        covering = "COVERING " if sqlite3.sqlite_version_info >= (3, 54) else ""
        assert f"{covering}INDEX ix_health_reports" in plan, plan


def test_a_deletion_between_two_reads_is_not_half_seen(tmp_path, monkeypatch):
    """The counts and the coverage come from one state of the store."""
    from signalweave_core import CoreService
    path = str(tmp_path / "core.db")
    site = Site(db_path=path)
    site.running(20)
    site.car(10)
    other = CoreService(path, backfill=False)
    with other.snapshot():
        n = len(other.events(prefix="vision."))
        site.core.delete_events(at(20), "ann", since=stamp(9), until=stamp(12), prefix="")
        got = coverage(other, at(0), at(20), at(20), Scope(VEHICLES))
        assert (n, told(got.site)) == (1, [(0, 20, "watched")])
    assert len(told(coverage(other, at(0), at(20), at(20), Scope(VEHICLES)).site)) == 3
    other.close()
    site.core.close()


def test_a_name_with_an_identifier_in_it_is_told_as_the_log_tells_it():
    lab = Site(profile="lab")
    lab.running(5, sensor="aa:bb:cc:dd:ee:ff-cam", synthetic=True)
    got = lab.ask(0, 5)
    assert told(got.site) == [(0, 5, "watched")] and "aa:bb" not in json.dumps(got.as_json())
    lab.core.close()


def test_the_beat_of_the_edge_is_well_under_the_gap():
    assert 2 * BEAT < 15 * M and D == 24 * H and format_ts(datetime(2026, 12, 1, tzinfo=timezone.utc)) == stamp(0)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("gps_collision", [False, True])
def test_shared_radio_names_keep_separate_settings_and_peaks(site, first, gps_collision):
    from signalweave_core.timeline import timeline

    for source, begin, changed, level in [(first, 1, 5, -30), (not first, 2, 7, -65)]:
        site.health(begin, sensor="radio", synthetic=source)
        for t, settings in ((begin, "set-ghijklmnopqr"), (changed, "set-vutsrqponmlk")):
            site.put("sensor.adapter", t, dict(adapter="spectrum", version="1.0", settings=settings,
                                               synthetic=source, vision_events=False, vehicle_events=False),
                     sensor="radio", synthetic=source)
        site.put("rf.band_power", 8, dict(band="example", center_hz=915e6, bandwidth_hz=2e6, power_dbm=level,
                                          noise_floor_dbm=-90, occupancy=0.1), sensor="radio", synthetic=source)
    if gps_collision:
        site.put("gps.fix", 9, dict(moving=True, fix="3d"), sensor="radio", synthetic=first)
    result = timeline(site.core, at(24), 24)
    rows = {r["simulated"]: r for r in result["bands"]}
    assert rows[first]["cells"][32] == -30
    assert rows[not first]["cells"][32] == -65
    assert rows[first]["changed"] == ([] if gps_collision else [20])
    assert rows[not first]["changed"] == [28]
    changes = [c for c in result["coverage"]["changes"] if c["what"] == "radio_settings"]
    assert [c["simulated"] for c in changes] == ([not first] if gps_collision else [not first, first])
