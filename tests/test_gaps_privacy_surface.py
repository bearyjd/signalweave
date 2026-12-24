"""Tests that kill the mutants of privacy_surface.py that the first tests let live (scripts/mutants_new_modules.py).
Synthetic events only."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core import privacy_surface as ps
from signalweave_events import format_ts
from test_privacy_surface import describe, put

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
S = timedelta(seconds=1)
WEEK = timedelta(days=7)


def d(days=0, hours=0, minutes=0, seconds=0):
    return T0 + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


@pytest.fixture
def core():
    c = CoreService(":memory:", profile="production")
    yield c
    c.close()


@pytest.fixture
def trusted(core):
    ps.clock(core, T0 - timedelta(minutes=1), advance=True)  # a first reading; the next one in step confirms it
    return core


def stored(c):
    return ps._get(c, "consent_seen"), ps._get(c, "consent_cand")


def spy_locks(c):
    calls = []
    real = c.storage.begin_write
    c.storage.begin_write = lambda name: (calls.append(name), real(name))[1]
    return calls


# -- the documented limits -------------------------------------------------------------------------------
def test_the_levels_and_limits_are_the_documented_ones():
    assert ps.LEVELS["minimal"] == {"ephemeral": 1, "short": 3, "standard": 30, "long": 365, "audit": 365}
    assert ps.LEVELS["extended"] == {"ephemeral": 1, "short": 14, "standard": 180, "long": 730, "audit": 365}
    assert ps.LEVELS["standard"] == dict(ps.DEFAULT_RETENTION)
    assert ps.CONSENT_DAYS == (30, 90, 365) and ps.MAX_TRUSTED_STEP == WEEK
    assert (ps.RETRY_S, ps.RETRY_MAX_S, ps.MAX_STOP_ATTEMPTS) == (600.0, 21600.0, 8)


# -- the consent clock -----------------------------------------------------------------------------------
def test_the_first_reading_is_only_a_candidate_and_is_stored_only_when_asked(core):
    eff, ok = ps._clock(core, T0)
    assert (eff, ok) == (T0, False) and stored(core) == (None, None)  # no advance: nothing written
    eff, ok = ps._clock(core, T0, advance=True)
    assert (eff, ok) == (T0, False) and stored(core) == (None, format_ts(T0))
    assert ps.clock(core, T0, advance=True) == T0


def test_a_second_reading_confirms_the_candidate_within_a_week_but_not_at_once_or_later(core):
    ps._clock(core, T0, advance=True)
    eff, ok = ps._clock(core, T0, advance=True)  # the same instant: nothing is confirmed
    assert ok is False and stored(core) == (None, format_ts(T0))
    eff, ok = ps._clock(core, T0 + S, advance=True)
    assert (eff, ok) == (T0 + S, True) and stored(core) == (format_ts(T0 + S), None)
    other = CoreService(":memory:", profile="production")
    ps._clock(other, T0, advance=True)
    assert ps._clock(other, T0 + WEEK, advance=True)[1] is True  # exactly a week is in step
    third = CoreService(":memory:", profile="production")
    ps._clock(third, T0, advance=True)
    eff, ok = ps._clock(third, T0 + WEEK + S, advance=True)
    assert ok is False and stored(third) == (None, format_ts(T0 + WEEK + S))  # a later one is a new candidate
    for c in (other, third):
        c.close()


def test_with_no_stored_time_the_later_of_now_and_the_candidate_is_used(core):
    ps._clock(core, T0, advance=True)
    eff, ok = ps._clock(core, T0 - 5 * S)  # the clock went back before any confirmation
    assert eff == T0 and ok is False
    assert ps._clock(core, T0 + 8 * S)[0] == T0 + 8 * S


@pytest.fixture
def steady(core):
    """A stored time (T0 - 1 minute): two readings in step have been seen."""
    ps.clock(core, T0 - timedelta(minutes=2), advance=True)
    assert ps._clock(core, T0 - timedelta(minutes=1), advance=True)[1] is True
    assert stored(core) == (format_ts(T0 - timedelta(minutes=1)), None)
    return core


def test_a_step_forward_of_up_to_a_week_is_trusted_a_longer_one_waits_for_a_second_reading(steady):
    c = steady
    seen = T0 - timedelta(minutes=1)
    eff, ok = ps._clock(c, seen + WEEK, advance=True)  # exactly a week
    assert (eff, ok) == (seen + WEEK, True) and stored(c) == (format_ts(seen + WEEK), None)
    base = seen + WEEK
    eff, ok = ps._clock(c, base + WEEK + S, advance=True)  # a second more than a week: a long jump
    assert (eff, ok) == (base + WEEK + S, False)
    assert stored(c) == (format_ts(base), format_ts(base + WEEK + S))  # the stored time did not follow
    assert ps._clock(c, base + WEEK + S, advance=True)[1] is False  # the same instant: not confirmed
    eff, ok = ps._clock(c, base + WEEK + 6 * S, advance=True)  # a second reading in step
    assert ok is True and stored(c) == (format_ts(base + WEEK + 6 * S), None)


def test_a_second_reading_confirms_a_long_jump_within_a_week_and_not_after_it(steady):
    c = steady
    far = T0 + timedelta(days=30)
    ps._clock(c, far, advance=True)
    eff, ok = ps._clock(c, far + WEEK + S, advance=True)
    assert ok is False and ps._get(c, "consent_cand") == format_ts(far + WEEK + S)  # too late: a new jump
    eff, ok = ps._clock(c, far + 2 * WEEK + S, advance=True)  # exactly a week after the new candidate
    assert ok is True and stored(c) == (format_ts(far + 2 * WEEK + S), None)
    other = ps._clock  # and one that is not a step forward of the candidate at all
    c2 = CoreService(":memory:", profile="production")
    ps.clock(c2, T0 - timedelta(minutes=2), advance=True)
    ps._clock(c2, T0 - timedelta(minutes=1), advance=True)
    ps._clock(c2, far, advance=True)
    assert other(c2, far - 5 * S, advance=True)[1] is False  # earlier than the candidate, later than the stored time
    c2.close()


def test_a_step_back_or_no_step_is_trusted_and_never_moves_the_stored_time(steady):
    c = steady
    before = stored(c)
    assert ps._clock(c, T0 - timedelta(minutes=1), advance=True) == (T0 - timedelta(minutes=1), True)  # no step
    assert stored(c) == before
    eff, ok = ps._clock(c, T0 - timedelta(minutes=3), advance=True)  # a step back: the later time still rules
    assert (eff, ok) == (T0 - timedelta(minutes=1), True) and stored(c) == before


def test_a_reading_equal_to_the_stored_time_does_not_cancel_a_waiting_candidate(steady):
    c = steady
    far = T0 + timedelta(days=30)
    ps._clock(c, far, advance=True)
    before = stored(c)
    assert before[1] == format_ts(far)
    ps._clock(c, T0 - timedelta(minutes=1), advance=True)  # the clock is back at the stored time
    assert stored(c) == before


def test_advance_false_never_writes_and_advance_true_writes_only_a_change(trusted):
    c = trusted
    before = stored(c)
    ps._clock(c, T0 + 3 * S)
    ps._clock(c, T0 + timedelta(days=30))
    assert stored(c) == before
    writes = []
    real = ps._put
    ps._put = lambda *a: (writes.append(a[1]), real(*a))[1]
    try:
        ps._clock(c, T0 - timedelta(minutes=1), advance=True)  # the same time again: nothing changes
        assert writes == []
        ps._clock(c, T0, advance=True)
        assert writes == ["consent_seen", "consent_cand"]
    finally:
        ps._put = real
    assert stored(c) == (format_ts(T0), None)


# -- granting and clearing --------------------------------------------------------------------------------
def test_grant_checks_and_audit_detail(trusted):
    c = trusted
    describe(c, "n" * 70, "g" * 70)
    calls = spy_locks(c)
    ps.set_consent(c, "n" * 70, "g" * 70, 90, T0, "a" * 70)
    ps.set_consent(c, "n" * 70, "g" * 70, 365, T0 + 5 * S, "bob")
    log = [(k, dd) for _, k, dd in c.audit_log() if k.startswith("consent.")]
    assert log[0] == ("consent.granted", {"by": "a" * 64, "node": "n" * 64, "sensor": "g" * 64, "days": 90,
                                          "ends": format_ts(T0 + timedelta(days=90))})
    assert log[1][0] == "consent.renewed" and log[1][1]["days"] == 365 and log[1][1]["by"] == "bob"
    assert calls.count("audit") == 2
    with pytest.raises(ValueError, match="days must be one of 30, 90, 365"):
        ps.set_consent(c, "n" * 70, "g" * 70, 7, T0, "x")
    with pytest.raises(ValueError, match="unknown sensor"):
        ps.set_consent(c, "n" * 70, "other", 30, T0, "x")


def test_a_clock_far_behind_cannot_set_a_deadline_that_is_already_past(trusted):
    c = trusted
    describe(c, "n1", "gps1")
    ps._put(c, "consent_seen", format_ts(T0 + timedelta(days=30)))
    with pytest.raises(ValueError, match="far behind"):
        ps.set_consent(c, "n1", "gps1", 30, T0, "ann")  # now + 30 days is not after the stored time
    with pytest.raises(ValueError, match="far behind"):
        ps.set_consent(c, "n1", "gps1", 30, T0 - S, "ann")
    assert ps.set_consent(c, "n1", "gps1", 30, T0 + S, "ann")["state"] == "active"
    assert ps._records(c)["n1/gps1"]["deadline"] == format_ts(T0 + S + timedelta(days=30))


def test_an_untrusted_clock_refuses_a_grant_and_says_so(core):
    describe(core, "n1", "gps1")
    with pytest.raises(ValueError, match="try again in a minute"):
        ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert ps._records(core) == {}


def test_renewing_an_expired_consent_closes_its_waiting_stop(trusted):
    c = trusted
    describe(c, "n1", "gps1")
    ps.set_consent(c, "n1", "gps1", 30, T0, "ann")
    assert ps.consent_sweep(c, d(31)) == 1
    assert c.db.execute("SELECT state FROM node_commands").fetchall() == [("pending",)]
    ps.set_consent(c, "n1", "gps1", 30, d(31, minutes=1), "ann")
    assert c.db.execute("SELECT state FROM node_commands").fetchall() == [("expired",)]
    rec = ps._records(c)["n1/gps1"]
    assert rec["state"] == "active" and rec["seq"] is None and rec["stopped"] is False


def test_clearing_audits_with_cut_names_under_the_lock_and_closes_a_waiting_stop(trusted):
    c = trusted
    describe(c, "n" * 70, "g" * 70)
    ps.set_consent(c, "n" * 70, "g" * 70, 30, T0, "ann")
    ps.consent_sweep(c, d(31))
    calls = spy_locks(c)
    ps.clear_consent(c, "n" * 70, "g" * 70, d(31, minutes=2), "z" * 70)
    assert calls == ["audit"]
    assert [dd for _, k, dd in c.audit_log() if k == "consent.cleared"] == [
        {"by": "z" * 64, "node": "n" * 64, "sensor": "g" * 64}]
    assert c.db.execute("SELECT state FROM node_commands").fetchall() == [("expired",)]
    assert ps._records(c) == {}


# -- the sweep -----------------------------------------------------------------------------------------------
def granted(c, node="n1", sensor="gps1", days=30):
    describe(c, node, sensor)
    ps.set_consent(c, node, sensor, days, T0, "ann")


def test_a_consent_expires_at_its_deadline_not_a_second_before(trusted):
    c = trusted
    granted(c)
    deadline = T0 + timedelta(days=30)
    for t in (deadline - 3 * S, deadline - S):  # clock readings in step
        assert ps.consent_sweep(c, t) == 0
    assert ps._records(c)["n1/gps1"]["state"] == "active"
    calls = spy_locks(c)
    assert ps.consent_sweep(c, deadline) == 1
    assert calls.count("audit") == 3  # the expiry, the audit of the queued command, the changed records
    rec = ps._records(c)["n1/gps1"]
    assert rec["state"] == "expired" and rec["attempts"] == 1 and rec["queued_at"] == format_ts(deadline)
    expired = [dd for _, k, dd in c.audit_log() if k == "consent.expired"]
    assert expired == [{"node": "n1", "sensor": "gps1"}]
    view = ps.consents_view(c, deadline)["consents"][0]
    assert view["state"] == "expired" and view["remaining_s"] == 0.0 and view["stop_sent"] is True


def test_the_view_calls_a_consent_ended_exactly_at_its_deadline_and_counts_seconds_left(trusted):
    c = trusted
    granted(c)
    deadline = T0 + timedelta(days=30)
    v = ps.consents_view(c, deadline - 10 * S)["consents"][0]
    assert v["state"] == "active" and v["remaining_s"] == 10.0 and v["stop_sent"] is False
    assert ps.consents_view(c, deadline - S)["consents"][0]["state"] == "active"
    v = ps.consents_view(c, deadline)["consents"][0]
    assert v["state"] == "expired" and v["remaining_s"] == 0.0 and v["ends"] == format_ts(deadline)


def test_a_retry_waits_ten_minutes_then_twenty_and_never_more_than_six_hours(trusted):
    c = trusted
    granted(c)
    t = T0 + timedelta(days=31)
    ps.consent_sweep(c, t)
    waits = []
    for n in range(1, 8):  # attempt n failed: how long until the next
        c.db.execute("UPDATE node_commands SET state='rejected'")
        want = min(600 * 2 ** (n - 1), 21600)
        assert ps.consent_sweep(c, t + timedelta(seconds=want - 1)) == 0, n
        assert ps.consent_sweep(c, t + timedelta(seconds=want)) == 1, n
        t += timedelta(seconds=want)
        waits.append(want)
    assert waits == [600, 1200, 2400, 4800, 9600, 19200, 21600]
    assert ps._records(c)["n1/gps1"]["attempts"] == 8
    c.db.execute("UPDATE node_commands SET state='rejected'")
    assert ps.consent_sweep(c, t + timedelta(days=2)) == 0  # eight is enough: a person must look


def test_a_pending_stop_is_not_queued_again_and_an_applied_one_is_noted(trusted):
    c = trusted
    granted(c)
    ps.consent_sweep(c, d(31))
    assert ps.consent_sweep(c, d(32)) == 0
    assert c.db.execute("SELECT COUNT(*) FROM node_commands").fetchone() == (1,)
    c.db.execute("UPDATE node_commands SET state='applied'")
    calls = spy_locks(c)
    ps.consent_sweep(c, d(33))
    assert calls == ["audit", "audit"]  # the expiry check, then the changed record
    rec = ps._records(c)["n1/gps1"]
    assert rec["stopped"] is True and rec["stopped_at"] == format_ts(d(33))
    assert [dd for _, k, dd in c.audit_log() if k == "consent.stopped"] == [{"node": "n1", "sensor": "gps1"}]
    assert ps.consent_sweep(c, d(34)) == 0


def test_a_sensor_switched_back_on_is_noted_and_stopped_again_at_its_own_pace(trusted):
    c = trusted
    granted(c)
    ps.consent_sweep(c, d(31))
    c.db.execute("UPDATE node_commands SET state='applied'")
    ps.consent_sweep(c, d(31, minutes=1))
    stopped_at = format_ts(d(31, minutes=1))
    put(c, "n1", "gps1", "sensor.health", d(31, minutes=1), {"state": "ok"}, received=d(31, minutes=1))
    assert ps.consent_sweep(c, d(31, minutes=2)) == 0  # reported at the same second as the stop: not after it
    put(c, "n1", "gps1", "sensor.health", d(31, minutes=3), {"state": "ok"}, received=d(31, minutes=3))
    assert ps.consent_sweep(c, d(31, minutes=4)) == 1
    assert [dd for _, k, dd in c.audit_log() if k == "consent.restarted"] == [{"node": "n1", "sensor": "gps1"}]
    rec = ps._records(c)["n1/gps1"]
    assert rec["stopped"] is False and rec["stopped_at"] is None and rec["attempts"] == 1
    assert stopped_at


def test_running_again_looks_at_the_newest_report_after_the_stop(trusted):
    c = trusted
    describe(c, "n1", "gps1")
    assert ps._running_again(c, "n1", "gps1", None) is False  # never reported
    put(c, "n1", "gps1", "sensor.health", d(1), {"state": "disabled"}, received=d(1))
    assert ps._running_again(c, "n1", "gps1", None) is False
    put(c, "n1", "gps1", "sensor.health", d(2), {"state": "degraded"}, received=d(2))
    assert ps._running_again(c, "n1", "gps1", None) is True
    assert ps._running_again(c, "n1", "gps1", format_ts(d(2))) is False  # not after the stop
    assert ps._running_again(c, "n1", "gps1", format_ts(d(2, seconds=-1))) is True
    assert ps._running_again(c, "n1", "gps1", format_ts(d(2, seconds=1))) is False


def test_a_waiting_stop_is_pending_or_applied_and_nothing_else(trusted):
    c = trusted
    granted(c)
    ps.consent_sweep(c, d(31))
    rec = ps._records(c)["n1/gps1"]
    assert ps._stop_pending(c, "n1", "gps1", rec) is True
    for state, want in (("applied", True), ("rejected", False), ("expired", False)):
        c.db.execute("UPDATE node_commands SET state=?", (state,))
        assert ps._stop_pending(c, "n1", "gps1", rec) is want, state
    assert ps._stop_pending(c, "n1", "gps1", {"seq": None}) is False and ps._stop_pending(c, "n1", "gps1", {}) is False
    assert ps._stop_pending(c, "n1", "gps1", {"seq": 999}) is False


def test_a_stop_that_failed_eight_times_is_shown_as_failed_and_a_pending_one_is_not(trusted):
    c = trusted
    granted(c)
    ps.consent_sweep(c, d(31))
    recs = ps._records(c)
    recs["n1/gps1"]["attempts"] = ps.MAX_STOP_ATTEMPTS
    ps._put(c, "consents", recs)
    c.db.execute("UPDATE node_commands SET state='rejected'")
    assert ps.consents_view(c, d(32))["consents"][0]["stop_failed"] is True
    recs["n1/gps1"]["attempts"] = ps.MAX_STOP_ATTEMPTS - 1
    ps._put(c, "consents", recs)
    assert ps.consents_view(c, d(32))["consents"][0]["stop_failed"] is False
    recs["n1/gps1"]["attempts"] = ps.MAX_STOP_ATTEMPTS
    ps._put(c, "consents", recs)
    c.db.execute("UPDATE node_commands SET state='pending'")
    assert ps.consents_view(c, d(32))["consents"][0]["stop_failed"] is False
    ps.set_consent(c, "n1", "gps1", 30, d(32), "ann")
    assert ps.consents_view(c, d(32))["consents"][0]["stop_failed"] is False


# -- the statement -------------------------------------------------------------------------------------------
def test_days_are_said_in_the_singular_once():
    assert [ps.days_text(n) for n in (0, 1, 2, 30)] == ["0 days", "1 day", "2 days", "30 days"]


def test_the_statement_lists_its_items_in_order_for_each_profile(core):
    prod = ps.statement(core, T0, "production")
    assert [i["id"] for i in prod["items"]] == ["keep-ephemeral", "keep-short", "keep-standard", "keep-long",
                                                "keep-audit", "identifiers", "deletion"]
    assert prod["items"][-1]["text"] == "An admin can delete data for a time range, a sensor or a zone."
    assert prod["items"][-2]["text"] == "Device addresses, plates and faces are not stored."
    assert prod["items"][0]["text"] == "Very short-lived data is kept for 1 day."
    lab = ps.statement(core, T0, "lab")
    assert [i["id"] for i in lab["items"]][-2:] == ["identifiers", "deletion"]
    assert "lab profile" in lab["items"][-2]["text"]
    pre = ps.statement(core, T0, "production", preview=True)
    assert [i["id"] for i in pre["items"]][-3:] == ["identifiers", "preview", "deletion"]
    assert pre["items"][-3]["text"] == "Device addresses and plates are not stored in events."
    assert pre["items"][-1]["id"] == "deletion"


def test_the_statement_says_what_became_of_each_consent(trusted):
    c = trusted
    granted(c)
    texts = lambda now: [i["text"] for i in ps.statement(c, now, "production")["items"] if i["id"] == "consent"]  # noqa: E731
    assert texts(T0) == [f"Consent for n1/gps1 ends {format_ts(T0 + timedelta(days=30))}."]
    end = format_ts(T0 + timedelta(days=30))
    assert texts(d(31)) == [f"Consent for n1/gps1 ended {end}; the stop has not been sent yet. Core stores nothing new "
                            "from it."]
    ps.consent_sweep(c, d(31))
    assert texts(d(31)) == [f"Consent for n1/gps1 ended {end}; the stop was sent, waiting for the node. Core stores "
                            "nothing new from it."]
    c.db.execute("UPDATE node_commands SET state='applied'")
    ps.consent_sweep(c, d(31, minutes=1))
    assert texts(d(31, minutes=1)) == [f"Consent for n1/gps1 ended {end}; collection is stopped."]
    recs = ps._records(c)
    recs["n1/gps1"].update(stopped=False, attempts=ps.MAX_STOP_ATTEMPTS, seq=None)
    ps._put(c, "consents", recs)
    assert "the node did not accept the stop" in texts(d(31, minutes=2))[0]


# -- forgetting ----------------------------------------------------------------------------------------------
WX = {"temp_c": 1.0, "raining": False}
OLD = datetime(1970, 1, 2, tzinfo=timezone.utc)


def wx(c, sensor, when, received=None, zone=None, node="n1"):
    put(c, node, sensor, "weather.observation", when, WX, zone=zone, received=received or when)


def n_events(c, sensor):
    return c.db.execute("SELECT COUNT(*) FROM events WHERE sensor_id=?", (sensor,)).fetchone()[0]


def test_a_range_starts_at_its_first_instant_and_ends_before_its_last_by_either_clock(core):
    since, until = format_ts(d(hours=1)), format_ts(d(hours=2))
    wx(core, "a", d(hours=1))  # stamped exactly at the start: in
    wx(core, "b", d(hours=1, seconds=-1))  # a second before: out
    wx(core, "c", d(hours=2))  # exactly at the end: out
    wx(core, "d", d(hours=2, seconds=-1))  # in
    wx(core, "e", OLD, received=d(hours=1))  # a wrong node clock, received at the start: in
    wx(core, "f", OLD, received=d(hours=1, seconds=-1))  # received a second before: out
    wx(core, "g", OLD, received=d(hours=2))  # received at the end: out
    wx(core, "h", OLD, received=d(hours=2, seconds=-1))  # in
    wx(core, "i", d(hours=1, minutes=30), received=d(hours=5))  # stamped inside, received long after: in
    wx(core, "j", d(hours=0), received=d(hours=1, minutes=30))  # stamped before, received inside: in
    wx(core, "k", d(hours=0), received=d(hours=5))  # outside both ways: out (not "before since OR after until")
    got = ps.forget_count(core, since=since, until=until)
    assert got["count"] == 6 and got["by_type"] == {"weather.observation": 6}
    ps.forget(core, d(5), "ann", expect=6, since=since, until=until)
    left = sorted(r[0] for r in core.db.execute("SELECT sensor_id FROM events WHERE event_type='weather.observation'"))
    assert left == ["b", "c", "f", "g", "k"]


def test_a_range_with_only_a_start_or_only_an_end(core):
    wx(core, "a", d(hours=1))
    wx(core, "b", d(hours=3))
    wx(core, "c", OLD, received=OLD)
    assert ps.forget_count(core, since=format_ts(d(hours=1)))["count"] == 2
    assert ps.forget_count(core, since=format_ts(d(hours=1, seconds=1)))["count"] == 1
    assert ps.forget_count(core, until=format_ts(d(hours=1)))["count"] == 1  # only the old one
    assert ps.forget_count(core, until=format_ts(d(hours=1, seconds=1)))["count"] == 2


def test_sensor_and_zone_narrow_each_other_and_the_range(core):
    wx(core, "x", d(hours=1), zone="yard")
    wx(core, "x", d(hours=1, seconds=1), zone="gate")
    wx(core, "y", d(hours=1, seconds=2), zone="yard")
    wx(core, "y", d(hours=9), zone="yard")
    assert ps.forget_count(core, sensor="x")["count"] == 2
    assert ps.forget_count(core, zone="yard")["count"] == 3
    assert ps.forget_count(core, sensor="x", zone="yard")["count"] == 1
    assert ps.forget_count(core, sensor="y", zone="yard", since=format_ts(d(hours=2)))["count"] == 1
    assert ps.forget_count(core, sensor="y", zone="gate")["count"] == 0


def test_forgetting_audits_cut_names_after_taking_the_lock_and_scrubs_after_the_commit(core):
    wx(core, "s" * 70, d(hours=1))
    calls = spy_locks(core)
    seen_at_scrub = []
    real = core._truncate_wal_after_delete
    core._truncate_wal_after_delete = lambda: (
        seen_at_scrub.append((n_events(core, "s" * 70), core.db.in_transaction)), real())[1]
    assert ps.forget(core, d(5), "z" * 70, expect=1, sensor="s" * 70) == 1
    assert calls == ["audit"] and seen_at_scrub == [(0, False)]  # the rows are gone and committed before the scrub
    (detail,) = [dd for _, k, dd in core.audit_log() if k == "privacy.forgotten"]
    assert detail == {"by": "z" * 64, "since": None, "until": None, "sensor": "s" * 64, "zone": None, "removed": 1}
    wx(core, "t", d(hours=1), zone="yard")
    ps.forget(core, d(5), "ann", expect=1, zone="yard", since=format_ts(d(hours=0)))
    detail = [dd for _, k, dd in core.audit_log() if k == "privacy.forgotten"][-1]
    assert detail == {"by": "ann", "since": format_ts(d(hours=0)), "until": None, "sensor": None, "zone": "yard",
                      "removed": 1}


def test_a_wrong_count_deletes_nothing_and_says_what_it_found(core):
    wx(core, "a", d(hours=1))
    with pytest.raises(ps.ForgetChanged, match="now 1"):
        ps.forget(core, d(5), "ann", expect=2, sensor="a")
    assert n_events(core, "a") == 1
    with pytest.raises(ValueError, match="bad sensor id"):
        ps.forget_count(core, sensor="bad sensor")
    with pytest.raises(ValueError, match="bad zone name"):
        ps.forget_count(core, zone="1bad")
    with pytest.raises(ValueError, match="give a time range"):
        ps.forget_count(core)
    with pytest.raises(ValueError, match="give a time range"):
        ps.forget_count(core, sensor="", zone="")  # an empty string is not a filter


# -- the retention levels ------------------------------------------------------------------------------------
def aged_events(c, days, n=4):
    for i in range(n):
        wx(c, "w1", T0 - timedelta(days=days, hours=i), received=T0 - timedelta(days=days))


def test_a_preview_counts_only_what_the_new_level_would_delete_beyond_the_current_one(core):
    aged_events(core, 60)  # between 30 and 90 days: the standard level keeps it, the minimal one drops it
    pre = ps.level_preview(core, "minimal", T0)
    assert pre == {"level": "minimal", "days": ps.LEVELS["minimal"], "lowers": True,
                   "shorter": ["long", "short", "standard"],
                   "count": 4, "by_category": {"standard": 4}, "as_of": "2026-03-02T12:00:00Z"}
    assert ps.level_preview(core, "extended", T0)["count"] == 0
    aged_events(core, 100)  # the current setting deletes these at the next sweep anyway
    assert ps.level_preview(core, "minimal", T0)["count"] == 4 and ps.level_preview(core, "standard", T0)["count"] == 0


def test_a_level_that_is_the_current_one_lowers_nothing_and_a_bad_one_is_refused(core):
    aged_events(core, 60)
    assert ps.level_preview(core, "standard", T0) == {
        "level": "standard", "days": ps.LEVELS["standard"], "lowers": False, "shorter": [], "count": 0,
        "by_category": {}, "as_of": "2026-03-02T12:00:00Z"}
    out = ps.set_retention_level(core, "standard", T0, "ann")  # no confirmation: it deletes nothing
    assert out["lowers"] is False and out["to_delete"] == 0
    with pytest.raises(ValueError, match="unknown retention level"):
        ps.level_preview(core, "forever", T0)
    assert ps.retention_level(core) == "standard"
    core.set_retention(dict(ps.LEVELS["minimal"]), T0, "ann")
    assert ps.retention_level(core) == "minimal"
    assert ps.level_preview(core, "extended", T0)["lowers"] is False
    assert ps.level_preview(core, "minimal", T0)["lowers"] is False


def test_a_forget_that_matches_nothing_does_not_record_what_was_typed(core):
    put(core, "n1", "wx", "weather.observation", T0, {"temp_c": 1.0}, zone="yard")
    ps.forget(core, d(5), "ann", expect=0, sensor="sw-test-1", zone="yard")
    ps.forget(core, d(5), "ann", expect=0, sensor="wx", zone="SW TEST 1", since=format_ts(T0))
    ps.forget(core, d(5), "ann", expect=0, sensor="wx", since=format_ts(d(4)))
    got = [(x["sensor"], x["zone"]) for _, k, x in core.audit_log() if k == "privacy.forgotten"]
    assert got == [(True, "yard"), ("wx", True), ("wx", None)]


def test_a_level_change_records_who_with_a_cut_name_and_what_it_will_delete(core):
    aged_events(core, 60)
    out = ps.set_retention_level(core, "minimal", T0, "a" * 70, confirm=True, expect=4, as_of=format_ts(T0))
    assert out == {"level": "minimal", "days": ps.LEVELS["minimal"], "applies": "next sweep", "lowers": True,
                   "to_delete": 4}
    (detail,) = [dd for _, k, dd in core.audit_log() if k == "retention.level"]
    assert detail == {"by": "a" * 64, "level": "minimal", "lowers": True, "to_delete": 4}
    assert core.audit_log() and json.dumps(detail)


# -- the sweep: names, an older record, a renewal that lands while it runs ------------------------------------------
def test_the_audit_of_each_state_change_cuts_long_names(trusted):
    c = trusted
    node, sensor = "n" * 70, "g" * 70
    granted(c, node, sensor)
    ps.consent_sweep(c, d(31))
    c.db.execute("UPDATE node_commands SET state='applied'")
    ps.consent_sweep(c, d(31, minutes=1))
    put(c, node, sensor, "sensor.health", d(31, minutes=3), {"state": "ok"}, received=d(31, minutes=3))
    ps.consent_sweep(c, d(31, minutes=4))
    cut = {"node": "n" * 64, "sensor": "g" * 64}
    kinds = {k: dd for _, k, dd in c.audit_log() if k.startswith("consent.") and k != "consent.granted"}
    assert kinds == {"consent.expired": cut, "consent.stopped": cut, "consent.restarted": cut}


def test_a_record_from_before_the_attempt_count_is_counted_from_zero(trusted):
    c = trusted
    granted(c)
    recs = ps._records(c)
    recs["n1/gps1"] = {"deadline": format_ts(T0 + timedelta(days=30)), "state": "expired", "stopped": False,
                       "seq": None, "queued_at": None}
    ps._put(c, "consents", recs)
    assert ps.consent_sweep(c, d(31)) == 1
    assert ps._records(c)["n1/gps1"]["attempts"] == 1


def test_a_renewal_that_lands_while_the_sweep_runs_is_not_overwritten(trusted):
    c = trusted
    granted(c)
    real = c.queue_command

    def renew_then_queue(*args, **kw):
        ps.set_consent(c, "n1", "gps1", 90, d(31, seconds=1), "ann")  # the admin renews, in another request
        return real(*args, **kw)
    c.queue_command = renew_then_queue
    ps.consent_sweep(c, d(31))
    rec = ps._records(c)["n1/gps1"]
    assert rec["state"] == "active" and rec["deadline"] == format_ts(d(31, seconds=1) + timedelta(days=90))


def test_a_count_can_be_confirmed_from_the_moment_it_is_made_until_exactly_a_quarter_of_an_hour_later():
    made = "2026-03-02T12:00:00Z"
    at = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
    second = timedelta(seconds=1)
    assert ps.counted_at(made, at) == at == ps.counted_at(made, at + timedelta(minutes=15))
    for now in (at - second, at + timedelta(minutes=15) + second):
        with pytest.raises(ps.ForgetChanged):
            ps.counted_at(made, now)
