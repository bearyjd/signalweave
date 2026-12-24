"""Was it watching? The pure part of ADR-0029: health reports in, the state of every instant out."""
import random
from datetime import date, datetime, timedelta, timezone
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest
from signalweave_analytics.spans import (
    GAP,
    HOUR,
    Report,
    SiteStretch,
    Spans,
    Stretch,
    combine,
    hours_of_week,
    lay_over,
    left_out,
    local_midnight,
    over,
    reasons_in,
    replay,
    unconfirmed,
)

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
M, S, D = timedelta(minutes=1), timedelta(seconds=1), timedelta(days=1)
BEAT = 5 * M
ZERO = timedelta(0)


def at(hours):
    return T0 + hours * HOUR


def report(stamp, state="ok", started=False, received=None):
    return Report(stamp, state, started, received or stamp + 2 * S)


def beats(first, last, *, started=False, received=None, off=ZERO):
    """A report every 5 minutes from `first` to `last`, by a clock that is `off`; `received` late, or as it is made."""
    out, t = [], first
    while t <= last:
        out.append(report(t + off, started=started and t == first, received=received or t + 2 * S))
        t += BEAT
    return out


def told(stretches):
    """(hours from, hours to, reason or "watched"), to compare at a glance."""
    return [(round((s.start - T0) / HOUR, 3), round((s.end - T0) / HOUR, 3), s.reason or s.state) for s in stretches]


def tiles(stretches, since, until):
    """Every instant has one state, and neighbours differ."""
    assert stretches[0].start == since and stretches[-1].end == until
    for a, b in pairwise(stretches):
        assert a.end == b.start and a[2:] != b[2:]
    assert all(s.start < s.end for s in stretches)


def watched(stretches):
    return sum((s.end - s.start for s in stretches if s.some), ZERO)


# -- one sensor, one state each ------------------------------------------------------------------------------------

def test_reports_five_minutes_apart_are_watched_to_now():
    got = replay(beats(at(0), at(4)), at(1), at(9), at(4) + 3 * M)
    assert got == [Stretch(at(1), at(4) + 3 * M, "watched", None)]  # `until` is never later than now


@pytest.mark.parametrize("apart, state, reason", [
    (GAP, "watched", None), (GAP + S, "not_watched", "silent")])
def test_fifteen_minutes_between_two_reports_is_no_gap_and_a_second_more_is(apart, state, reason):
    got = replay([report(at(0)), report(at(0) + apart), report(at(0) + apart + BEAT)], at(0), at(0) + apart, at(9))
    assert got == [Stretch(at(0), at(0) + apart, state, reason)]


@pytest.mark.parametrize("age, state, reason", [(GAP, "watched", None), (GAP + S, "unknown", "not_heard")])
def test_the_newest_report_holds_for_fifteen_minutes_and_then_nothing_is_known_since_it(age, state, reason):
    now = at(1) + age
    assert replay(beats(at(0), at(1)), at(1), now, now) == [Stretch(at(1), now, state, reason)]


@pytest.mark.parametrize("fault", ["failed", "degraded", "a_state_from_a_newer_node"])
def test_a_fault_lasts_to_the_next_healthy_report_and_not_to_the_next_report(fault):
    reports = beats(at(0), at(1)) + [report(at(1) + M, fault), report(at(1) + 3 * M, "failed")] \
        + [report(at(3), "recovered"), *beats(at(3) + BEAT, at(4))]
    assert told(replay(reports, at(0), at(4), at(4))) == [
        (0, 1.017, "watched"), (1.017, 3, "failed"), (3, 4, "watched")]


def test_a_fault_that_never_ended_lasts_to_now():
    reports = beats(at(0), at(1)) + [report(at(1), "failed")]
    assert told(replay(reports, at(0), at(50), at(50))) == [(0, 1, "watched"), (1, 50, "failed")]


def test_switched_off_is_off_and_not_a_fault_or_silence():
    reports = beats(at(0), at(1)) + [report(at(1) + i * BEAT, "disabled") for i in range(1, 12)] \
        + beats(at(2), at(3), started=True)
    assert told(replay(reports, at(0), at(3), at(3))) == [
        (0, 1.083, "watched"), (1.083, 2, "off"), (2, 3, "watched")]


def test_a_fault_that_ends_with_the_camera_switched_off():
    reports = [report(at(0)), report(at(0) + M, "failed"), report(at(1), "disabled"), report(at(2), "disabled")]
    assert told(replay(reports, at(0), at(2), at(2))) == [(0, 0.017, "watched"), (0.017, 1, "failed"), (1, 2, "off")]


@pytest.mark.parametrize("down, reason", [(3 * M, "restarted"), (GAP, "restarted"), (GAP + S, "silent"),
                                          (3 * HOUR, "silent")])
def test_a_restart_is_not_watched_from_the_last_report_to_the_first_of_the_new_run(down, reason):
    back = at(1) + down
    reports = beats(at(0), at(1), started=True) + beats(back, back + HOUR, started=True)
    assert replay(reports, at(0), back + HOUR, back + HOUR) == [
        Stretch(at(0), at(1), "watched"), Stretch(at(1), back, "not_watched", reason),
        Stretch(back, back + HOUR, "watched")]


def test_a_restart_that_begins_with_a_fault_is_told_by_the_report_that_ends_it():
    old = beats(at(0), at(2))
    new = [report(at(2.2), "degraded"), report(at(2.21), "failed"), report(at(2.3), "recovered")]
    back = [report(at(2.3), "ok", started=True), *beats(at(2.3) + BEAT, at(3))]
    assert told(replay(old + new + back, at(0), at(3), at(3))) == [
        (0, 2, "watched"), (2, 2.2, "restarted"), (2.2, 2.3, "failed"), (2.3, 3, "watched")]
    # the same process: the healthy report after the fault is not its first
    assert told(replay(old + new + beats(at(2.3), at(3)), at(0), at(3), at(3)))[0] == (0, 2.2, "watched")


def test_a_node_that_restarts_every_five_minutes_watched_nothing():
    reports = [report(at(0) + i * BEAT, started=True) for i in range(13)]
    assert told(replay(reports, at(0), at(1), at(1))) == [(0, 1, "restarted")]


def test_the_first_report_of_a_run_proves_nothing_until_a_second_one_comes():
    first = [report(at(1), started=True)]
    assert told(replay(first, at(1), at(1) + M, at(1) + M)) == [(1, 1.017, "not_heard")]
    assert told(replay([*first, report(at(1) + BEAT)], at(1), at(1) + 6 * M, at(1) + 6 * M)) == [(1, 1.1, "watched")]
    for state, reason in (("degraded", "failed"), ("disabled", "off")):  # it never saw a picture that we know of
        assert told(replay([*first, report(at(1) + 6 * M, state)], at(1), at(2), at(2))) == [(1, 2, reason)]


def test_reports_of_one_instant_give_the_same_answer_in_any_order():
    now = at(1) + M
    back = [report(at(1), "recovered"), report(at(1), started=True)]  # the edge makes both in one pass
    started = [report(at(1), started=True), report(at(1), "degraded")]  # switched on, and the first poll fails
    for pair, reason in ((back, "not_heard"), (started, "failed")):
        for order in (pair, pair[::-1]):
            assert told(replay(order, at(1), now, now)) == [(1, 1.017, reason)]


def test_no_report_at_all_and_the_time_before_the_first_are_not_heard():
    assert told(replay([], at(0), at(24), at(24))) == [(0, 24, "not_heard")]
    assert told(replay(beats(at(3), at(5), started=True), at(0), at(5), at(5))) == [
        (0, 3, "not_heard"), (3, 5, "watched")]


def test_a_period_that_has_not_begun_or_has_no_length_has_no_stretches():
    assert replay(beats(at(0), at(1)), at(3), at(4), at(2)) == []
    assert replay(beats(at(0), at(1)), at(1), at(1), at(2)) == []


# -- the edges of the period ---------------------------------------------------------------------------------------

def test_a_camera_silent_for_the_whole_period_is_not_a_quiet_day():
    before, after = beats(at(0), at(1)), beats(at(60), at(61))
    assert told(replay(before + after, at(24), at(48), at(61))) == [(24, 48, "silent")]
    assert told(replay(before, at(24), at(48), at(61))) == [(24, 48, "not_heard")]
    dead = beats(T0 - 91 * D, T0 - 90 * D)
    assert told(replay(dead, at(0), at(24), at(24))) == [(0, 24, "not_heard")]


def test_a_gap_across_either_end_is_cut_there():
    reports = beats(at(0), at(2)) + beats(at(5), at(8)) + beats(at(12), at(13))
    assert told(replay(reports, at(4), at(10), at(13))) == [(4, 5, "silent"), (5, 8, "watched"), (8, 10, "silent")]


def test_a_past_period_uses_the_report_after_it_and_not_the_time_that_passed_since():
    reports = beats(at(0), at(2)) + [report(at(2) + 10 * M)]
    assert told(replay(reports, at(1), at(2) + 2 * M, at(90))) == [(1, 2.033, "watched")]


def test_a_backlog_turns_not_heard_into_watched_by_itself():
    before = beats(at(0), at(2))
    assert told(replay(before, at(0), at(6), at(6))) == [(0, 2, "watched"), (2, 6, "not_heard")]
    late = beats(at(2) + BEAT, at(6), received=at(6))
    assert told(replay(before + late, at(0), at(6), at(6))) == [(0, 6, "watched")]
    half = [r for r in late if r.stamp <= at(4)]  # still being delivered
    assert told(replay(before + half, at(0), at(6), at(6))) == [(0, 4, "watched"), (4, 6, "not_heard")]


# -- clocks --------------------------------------------------------------------------------------------------------

def test_after_a_power_cut_a_boot_with_the_old_clock_is_not_believed():
    """Off from 13:00 to 23:00, then two hours without network, by a clock that went on from 13:01."""
    old = beats(at(13) + M, at(15) + M, started=True, received=at(25))
    reports = beats(at(0), at(13), started=True) + old + beats(at(25), at(30))
    got = replay(reports, at(12), at(30), at(30))
    assert told(got) == [(12, 13, "watched"), (13, 25, "clock"), (25, 30, "watched")]
    assert {s.state for s in got} == {"watched", "unknown"}


def test_a_restart_during_an_outage_with_a_right_clock_is_believed_once_a_live_report_follows():
    before = beats(at(0), at(5), started=True)
    late = beats(at(5) + 2 * M, at(9), started=True, received=at(9) + M)
    assert late[-1].stamp == at(8) + 57 * M  # it was received 4 minutes after its stamp: live
    assert told(replay(before + late, at(0), at(9), at(9))) == [
        (0, 5, "watched"), (5, 5.033, "restarted"), (5.033, 9, "watched")]
    assert told(replay(before + late[:-1], at(0), at(9), at(9))) == [(0, 5, "watched"), (5, 9, "clock")]


@pytest.mark.parametrize("jump, believed", [(GAP, True), (GAP + S, False)])
def test_a_jump_of_the_stamps_before_the_live_report_means_that_the_clock_was_set(jump, believed):
    late = beats(at(1), at(3), started=True, received=at(3) + 6 * M)
    live = beats(late[-1].stamp + jump, late[-1].stamp + jump + HOUR)
    got = replay(late + live, at(1), live[-1].stamp, live[-1].stamp)
    assert told(got)[0][2] == ("watched" if believed else "clock")


@pytest.mark.parametrize("late, believed", [(5 * M, True), (5 * M + S, False)])
def test_a_report_is_live_up_to_five_minutes_after_its_stamp(late, believed):
    one = [report(at(1), started=True, received=at(9)), report(at(1) + BEAT, received=at(9)),
           report(at(9), started=True, received=at(9) + late), report(at(9) + BEAT, received=at(9) + BEAT + late)]
    assert told(replay(one, at(9), at(9) + BEAT, at(9) + BEAT))[0][2] == ("watched" if believed else "clock")


@pytest.mark.parametrize("after, believed", [(5 * M, False), (5 * M + S, True)])
def test_a_live_report_proves_nothing_if_one_that_is_ahead_came_with_it_or_just_after(after, believed):
    run = [report(at(1), started=True, received=at(1) + 6 * M), report(at(1) + BEAT, received=at(1) + 6 * M),
           report(at(9), received=at(1) + 6 * M + after)]
    assert (unconfirmed(run)[0] == run[:2]) is believed


def test_two_reports_of_one_instant_are_no_jump():
    run = [report(at(1), started=True, received=at(2)), report(at(1), "degraded", received=at(2)),
           report(at(1) + 10 * M, "recovered", received=at(2))]
    run += [report(at(1) + 10 * M + i * BEAT, received=max(at(2), at(1) + 10 * M + i * BEAT)) for i in range(1, 13)]
    assert unconfirmed(run)[0] == run


def test_stamps_of_a_wrong_clock_that_are_far_apart_do_not_spoil_the_time_between():
    before, after = beats(at(0), at(40), started=True), beats(at(48), at(49))
    for apart, reason in ((GAP, "clock"), (GAP + S, "watched")):
        old = [report(at(3), started=True, received=at(48)), report(at(3) + apart, received=at(48))]
        got = replay(before + old + after, at(3), at(3) + 10 * M, at(49))
        assert told(got) == [(3, 3.167, reason)]


def test_a_fault_before_the_first_picture_after_a_boot_long_ago_does_not_spoil_the_days_between():
    """The node says `started` only once the camera works; a fault before that is stamped by the wrong clock too."""
    before, epoch = beats(at(0), at(48), started=True), T0 - 60 * D
    old = [report(epoch, "degraded", received=at(52)), report(epoch + M, "recovered", received=at(52)),
           report(epoch + M, started=True, received=at(52)), report(epoch + 6 * M, received=at(52))]
    got = replay(before + old + beats(at(52), at(53)), at(0), at(53), at(53))
    assert told(got) == [(0, 48, "watched"), (48, 52, "clock"), (52, 53, "watched")]


def test_a_clock_hours_ahead_is_not_believed_because_one_late_report_seems_to_be_on_time():
    """Four hours offline, by a clock two hours ahead: of the stamps that arrive together, some are the present."""
    ahead = beats(at(2), at(6), started=True, off=2 * HOUR, received=at(6))
    assert any(r.stamp == r.received for r in ahead)
    reports = beats(at(0), at(1), started=True) + ahead + beats(at(6) + BEAT, at(9))
    assert told(replay(reports, at(0), at(9), at(9))) == [
        (0, 1, "watched"), (1, 8, "clock"), (8, 9, "watched")]


def test_a_clock_that_is_set_before_the_network_is_back_leaves_the_time_to_the_first_live_report_uncertain():
    old = beats(at(1), at(2), started=True, received=at(9)) + beats(at(6), at(9) - 10 * M, received=at(9))
    assert told(replay(old + beats(at(9), at(10)), at(0), at(10), at(10))) == [
        (0, 1, "not_heard"), (1, 9, "clock"), (9, 10, "watched")]


def test_only_the_run_that_no_live_report_reaches_is_doubted_when_two_followed_each_other_offline():
    before = beats(at(0), at(2), started=True)
    first = beats(at(2) + M, at(4), started=True, received=at(8))
    second = beats(at(4), at(8) + BEAT, started=True, received=at(8))
    assert told(replay(before + first + second, at(0), at(8), at(8) + BEAT)) == [
        (0, 2, "watched"), (2, 4, "clock"), (4, 8, "watched")]


@pytest.mark.parametrize("epoch", [datetime(1970, 1, 1, tzinfo=timezone.utc), T0 - 60 * D])
def test_a_boot_long_ago_by_its_clock_leaves_the_days_between_alone(epoch):
    before = beats(at(0), at(48), started=True)
    old = [report(epoch + i * BEAT, started=i == 0, received=at(52)) for i in range(12)]
    after = beats(at(52), at(53))
    assert told(replay(before + old + after, at(0), at(53), at(53))) == [
        (0, 48, "watched"), (48, 52, "clock"), (52, 53, "watched")]
    # and the time those stamps name holds events that belong elsewhere
    assert told(replay(before + old + after, epoch, epoch + 55 * M, at(53))) == [
        tuple(round((t - T0) / HOUR, 3) for t in (epoch, epoch + 55 * M)) + ("clock",)]


def test_a_clock_three_hours_behind_spoils_the_time_it_names_and_the_time_it_ran():
    before = beats(at(0), at(10), started=True)
    behind = beats(at(10) + 30 * M, at(11) + 30 * M, started=True, off=-3 * HOUR)
    got = replay(before + behind + beats(at(12), at(13)), at(0), at(13), at(13))
    assert told(got) == [(0, 7.5, "watched"), (7.5, 8.5, "clock"), (8.5, 10, "watched"), (10, 12, "clock"),
                         (12, 13, "watched")]


@pytest.mark.parametrize("off", [-3 * HOUR, 10 * M, -10 * M])
def test_a_clock_that_was_never_right_makes_everything_uncertain(off):
    reports = beats(at(4), at(28), started=True, off=off)
    assert told(replay(reports, at(5), at(28), at(28))) == [(5, 28, "clock")]


def test_a_clock_three_minutes_ahead_for_thirty_days_changes_nothing():
    reports = beats(at(0), at(720), started=True, off=3 * M)
    assert told(replay(reports, at(1), at(720), at(720))) == [(1, 720, "watched")]


@pytest.mark.parametrize("ahead, reason", [(5 * M, "watched"), (5 * M + S, "clock")])
def test_a_stamp_over_five_minutes_after_its_receipt_is_not_believed(ahead, reason):
    odd = report(at(1) + 6 * M, received=at(1) + 6 * M - ahead)
    reports = sorted(beats(at(0), at(3)) + [odd], key=lambda r: r.received)
    got = replay(reports, at(0), at(3), at(3))
    assert {r for *_, r in told(got)} == {"watched", reason}
    assert watched(got) >= 3 * HOUR - 10 * M


def test_a_clock_that_ran_ahead_in_a_running_node_and_was_put_right():
    ahead = beats(at(2), at(3), off=5 * HOUR)
    reports = beats(at(0), at(2) - BEAT, started=True) + ahead + beats(at(3) + BEAT, at(9))
    assert told(replay(reports, at(0), at(9), at(9))) == [
        (0, 1.917, "watched"), (1.917, 3.083, "clock"), (3.083, 7, "watched"), (7, 8, "clock"), (8, 9, "watched")]
    # while it still runs ahead, nothing after the last right stamp is certain
    assert told(replay(reports[:24 + 6], at(0), at(2.5), at(2.5))) == [(0, 1.917, "watched"), (1.917, 2.5, "clock")]


def test_a_fault_reported_by_a_wrong_clock_is_uncertain_too():
    reports = beats(at(0), at(1), started=True) + [report(at(1) + M, started=True, received=at(9)),
                                                   report(at(1) + 2 * M, "failed", received=at(9))]
    assert told(replay(reports, at(0), at(9), at(9))) == [(0, 1, "watched"), (1, 9, "clock")]


def test_the_clock_of_a_simulated_sensor_is_not_judged():
    fast = [report(at(0) + i * BEAT, started=i == 0, received=at(0) + i * BEAT / 60) for i in range(200)]
    assert told(replay(fast, at(0), at(2), at(2), judge_clock=False)) == [(0, 2, "watched")]
    assert told(replay(fast, at(0), at(2), at(2))) == [(0, 2, "clock")]


def test_unconfirmed_names_the_reports_that_can_be_believed():
    before, after = beats(at(0), at(1), started=True), beats(at(9), at(10))
    old = beats(at(1) + M, at(2), started=True, received=at(9))
    believed, doubt = unconfirmed(after + old + before)  # judged in order of receipt, not in the order given
    assert believed == before + after
    assert doubt.spans == [(at(1), at(9))]
    assert unconfirmed([])[0] == [] and unconfirmed([])[1].spans == []


# -- laying a reason over the rest ---------------------------------------------------------------------------------

def test_a_reason_laid_over_the_rest_hides_it_and_keeps_every_instant():
    base = replay(beats(at(0), at(2)) + beats(at(4), at(6)), at(0), at(6), at(6))
    got = lay_over(base, Spans([(at(-5), at(1)), (at(3), at(5)), (at(5.5), at(5.5)), (at(8), at(9))]), "deleted")
    tiles(got, at(0), at(6))
    assert told(got) == [(0, 1, "deleted"), (1, 2, "watched"), (2, 3, "silent"), (3, 5, "deleted"), (5, 6, "watched")]
    assert lay_over(base, Spans(), "deleted") == base
    assert lay_over([], Spans([(at(0), at(1))]), "deleted") == []
    # time in which the camera was not expected is not covered, and stays so
    hole = [Stretch(at(0), at(1), "watched"), Stretch(at(2), at(3), "watched")]
    assert lay_over(hole, Spans([(at(0.5), at(0.75))]), "deleted")[-1] == hole[1]
    assert told(lay_over(hole, Spans([(at(0.5), at(2.5))]), "deleted")) == [
        (0, 0.5, "watched"), (0.5, 1, "deleted"), (2, 2.5, "deleted"), (2.5, 3, "watched")]
    assert lay_over(hole, Spans([(at(1), at(2))]), "deleted") == hole
    assert lay_over(base, Spans([(at(0), at(6))]), "motion_only", "not_watched") == [
        Stretch(at(0), at(6), "not_watched", "motion_only")]


# -- several sensors -----------------------------------------------------------------------------------------------

def test_a_total_is_watched_only_while_all_are_and_missing_beats_unknown():
    up = Stretch(at(0), at(6), "watched")
    porch = [Stretch(at(0), at(1), "watched"), Stretch(at(1), at(3), "not_watched", "silent"),
             Stretch(at(3), at(6), "watched")]
    gate = [Stretch(at(0), at(2), "watched"), Stretch(at(2), at(5), "unknown", "not_heard"),
            Stretch(at(5), at(6), "watched")]
    silent, unheard = ("porch", "not_watched", "silent"), ("gate", "unknown", "not_heard")
    assert combine({"porch": porch, "gate": gate}, at(0), at(6)) == [
        SiteStretch(at(0), at(1), "watched", True),
        SiteStretch(at(1), at(2), "not_watched", True, (silent,)),
        SiteStretch(at(2), at(3), "not_watched", False, (silent, unheard)),
        SiteStretch(at(3), at(5), "unknown", True, (unheard,)),
        SiteStretch(at(5), at(6), "watched", True)]
    times = over(combine({"porch": porch, "gate": gate, "yard": [up]}, at(0), at(6)), [("all", at(0), at(6))])["all"]
    assert times.seconds() == {"length_s": 21600, "watched_s": 7200, "not_watched_s": 7200, "unknown_s": 7200,
                               "some_s": 21600}


def test_a_camera_counts_only_while_it_is_expected_and_no_camera_is_an_answer():
    nobody = ((None, "unknown", "no_camera"),)
    assert combine({}, at(0), at(5)) == [SiteStretch(at(0), at(5), "unknown", False, nobody)]
    late = {"a": [Stretch(at(1), at(5), "watched")], "b": [Stretch(at(3), at(4), "watched")], "c": []}
    assert combine(late, at(0), at(5)) == [
        SiteStretch(at(0), at(1), "unknown", False, nobody), SiteStretch(at(1), at(5), "watched", True)]
    # an expected stretch with a hole in it
    twice = {"a": [Stretch(at(0), at(1), "watched"), Stretch(at(2), at(3), "watched")]}
    assert [s.state for s in combine(twice, at(0), at(3))] == ["watched", "unknown", "watched"]
    assert combine(late, at(5), at(5)) == []


# -- days, weeks, hours --------------------------------------------------------------------------------------------

def test_the_state_of_a_period_is_the_one_state_it_had_or_partly():
    day = [Stretch(at(0), at(2), "watched"), Stretch(at(2), at(4), "not_watched", "failed"),
           Stretch(at(4), at(6), "unknown", "clock")]
    got = over(day, [("w", at(0), at(2)), ("n", at(2), at(4)), ("u", at(4), at(6)), ("p", at(1), at(3)),
                     ("late", at(5), at(8)), ("none", at(7), at(8)), ("inside", at(2.5), at(3))])
    assert {k: t.state for k, t in got.items()} == {
        "w": "watched", "n": "not_watched", "u": "unknown", "p": "partly", "late": "unknown", "none": "unknown",
        "inside": "not_watched"}
    assert (got["p"].watched, got["p"].not_watched, got["p"].length) == (HOUR, HOUR, 2 * HOUR)
    assert got["late"].length == HOUR and got["none"].length == ZERO  # only what was asked about
    assert got["inside"].length == HOUR / 2
    assert over([], [("x", at(0), at(1))])["x"].state == "unknown"


def test_the_whole_seconds_still_add_up():
    third = timedelta(microseconds=700_000)
    parts = [Stretch(at(0), at(0) + third, "watched"), Stretch(at(0) + third, at(0) + 2 * third, "not_watched", "off"),
             Stretch(at(0) + 2 * third, at(0) + 3 * third, "unknown", "clock")]
    s = over(parts, [("x", at(0), at(1))])["x"].seconds()
    assert s["watched_s"] + s["not_watched_s"] + s["unknown_s"] == s["length_s"] == 2
    assert s["some_s"] == s["watched_s"]


def local_days(first, count, tz):
    return [(d, local_midnight(d, tz), local_midnight(d + D, tz, until=True))
            for d in (first + i * D for i in range(count))]


@pytest.mark.parametrize("change, hours", [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
def test_a_day_is_as_long_as_it_was_when_the_clocks_change(change, hours):
    tz = ZoneInfo("Europe/Berlin")
    days = local_days(change - D, 3, tz)
    start, end = days[0][1], days[-1][2]
    got = replay(beats(start, end), start, end, end)
    assert [over(got, days)[d].seconds()["length_s"] for d, *_ in days] == [86400, hours * 3600, 86400]
    assert left_out(got, days, days=True) == set()  # a day of 23 hours is not one with an hour missing


def test_the_hour_that_comes_twice_has_two_hours_and_the_one_that_is_skipped_has_none():
    tz = ZoneInfo("Europe/Berlin")
    for change, lengths in ((date(2026, 10, 25), {2: 2}), (date(2026, 3, 29), {2: 0})):
        (_, start, end), = local_days(change, 1, tz)
        cells = hours_of_week([Stretch(start, end, "watched")], tz)
        assert [c.length / HOUR for c in cells[6]] == [lengths.get(h, 1) for h in range(24)]
        assert not any(c.length for row in cells[:6] for c in row)
    # only the second pass of the hour was watched
    (_, start, end), = local_days(date(2026, 10, 25), 1, tz)
    cell = hours_of_week([Stretch(start, start + 3 * HOUR, "not_watched", "off"),
                          Stretch(start + 3 * HOUR, end, "watched")], tz)[6][2]
    assert cell.seconds() == {"length_s": 7200, "watched_s": 3600, "not_watched_s": 3600, "unknown_s": 0,
                              "some_s": 3600}


@pytest.mark.parametrize("zone, change", [
    ("Europe/Berlin", date(2026, 10, 25)), ("Asia/Kolkata", date(2026, 10, 25)),
    ("Australia/Lord_Howe", date(2026, 4, 5)), ("Australia/Lord_Howe", date(2026, 10, 4)),  # by half an hour
    ("America/St_Johns", date(2010, 11, 7)), ("America/St_Johns", date(2010, 3, 14)),  # at 00:01
    ("Atlantic/Azores", date(2026, 10, 25)), ("America/Santiago", date(2026, 9, 6))])  # over midnight
def test_every_minute_is_in_the_cell_its_local_time_names(zone, change):
    tz = ZoneInfo(zone)
    start = datetime(change.year, change.month, change.day, tzinfo=timezone.utc) - 30 * HOUR + 7 * M
    minutes = [start + i * M for i in range(72 * 60)]
    want = {}
    for t in minutes:
        local = t.astimezone(tz)
        want[local.weekday(), local.hour] = want.get((local.weekday(), local.hour), 0) + 1
    cells = hours_of_week([Stretch(start, start + 20 * HOUR, "watched"),
                           Stretch(start + 20 * HOUR, start + 72 * HOUR, "unknown", "expired")], tz)
    assert {(d, h): c.length / M for d, row in enumerate(cells) for h, c in enumerate(row) if c.length} == want
    assert sum((c.watched for row in cells for c in row), ZERO) == 20 * HOUR


def test_an_hour_is_left_out_for_any_part_and_a_day_for_more_than_fifteen_minutes():
    def day(gap):
        return [Stretch(at(0), at(5), "watched"), Stretch(at(5), at(5) + gap, "not_watched", "restarted"),
                Stretch(at(5) + gap, at(24), "watched")]
    hours = [(h, at(h), at(h + 1)) for h in range(24)]
    whole = [("day", at(0), at(24))]
    assert left_out(day(S), hours) == {5} and left_out(day(GAP), whole, days=True) == set()
    assert left_out(day(GAP + S), whole, days=True) == {"day"}
    assert left_out(day(HOUR), hours) == {5}  # the hour in which it is back at the first instant counts
    # unknown is not watched, one camera of two is not enough, and neither is a period that was not asked about
    unknown = [Stretch(at(0), at(23), "watched"), Stretch(at(23), at(24), "unknown", "not_heard")]
    assert left_out(unknown, whole, days=True) == {"day"}
    site = combine({"a": [Stretch(at(0), at(24), "watched")], "b": day(HOUR)}, at(0), at(24))
    assert left_out(site, hours) == {5} and left_out(site, whole, days=True) == {"day"}
    running = [Stretch(at(0), at(6.5), "watched")]
    assert left_out(running, hours) == set(range(6, 24)) and left_out(running, whole, days=True) == {"day"}


# -- made-up histories ---------------------------------------------------------------------------------------------

def random_history(rng, *, old_clock=False, ahead=ZERO):
    """The reports of a node that is switched off, crashes, fails, and loses the network, with the stretches in which
    it really ran. With `old_clock` it boots without a battery clock: the clock goes on from where it stopped until the
    network is back. (An error under 15 minutes cannot be seen, ADR-0029, so a power cut is longer.) Or it boots with a
    clock that is `ahead`."""
    end = at(48)
    cuts = sorted(T0 + rng.random() * 48 * HOUR for _ in range(4))
    offline = [(cuts[0], cuts[1]), (cuts[2], cuts[3])]

    def received(t):
        return next((b for a, b in offline if a <= t < b), t) + 2 * S

    reports, ran, t, error = [], [], T0, ahead
    while t < end:
        stop = t + rng.choice([3 * M, 20 * M, 2 * HOUR, 9 * HOUR]) * (0.5 + rng.random())
        begun, state, fresh = t, "degraded" if rng.random() < 0.3 else "ok", True
        while t < min(stop, end):
            if received(t) - t <= 3 * S:
                error = ZERO  # with the network comes the time
            if state == "ok" and not fresh and rng.random() < 0.03:
                state = rng.choice(["degraded", "failed", "disabled"])
            elif state != "ok" and rng.random() < 0.3:
                state = "ok"
            reports.append(Report(t + error, state, fresh and state == "ok", received(t)))
            if state == "ok":
                fresh = False
            t += BEAT
        ran.append((begun, t))
        off = rng.choice([M, 5 * M]) if not old_clock else 20 * M + rng.random() * 3 * HOUR
        t += off
        error = error - off if old_clock else ahead
    return [r for r in reports if r.received <= end], ran, end


@pytest.mark.parametrize("clock", [{}, {"old_clock": True}, {"ahead": HOUR / 2}, {"ahead": 5 * HOUR}])
def test_nothing_is_called_watched_while_the_node_did_not_run(clock):
    seen = ZERO
    for seed in range(150):
        reports, ran, end = random_history(random.Random(seed), **clock)
        got = replay(reports, T0, end, end)
        tiles(got, T0, end)
        for s in got:
            # the newest report is believed for 15 minutes, whatever comes, and so is the one before a fault that is
            # not over: only the report that ends it tells whether the node had been down
            if s.some and s.end < end and not all(r.fault for r in reports if r.stamp >= s.end):
                assert any(a <= s.start and s.end <= b for a, b in ran), (seed, s)
        seen += watched(got)
    assert seen > 150 * 12 * HOUR  # and it is not right by never saying "watched"


def test_the_times_add_up_for_any_history():
    tz = ZoneInfo("America/New_York")
    for seed in range(60):
        rng = random.Random(seed)
        cameras = {name: replay(random_history(rng, old_clock=rng.random() < 0.5)[0], T0, at(48), at(48))
                   for name in "abc"}
        site = combine(cameras, T0, at(48))
        tiles(site, T0, at(48))
        whole = over(site, [("all", T0, at(48))])["all"]
        assert whole.length == 48 * HOUR and whole.watched <= whole.some <= whole.length
        assert whole.watched <= min(watched(s) for s in cameras.values())
        assert whole.some >= max(watched(s) for s in cameras.values())
        days = over(site, local_days(T0.astimezone(tz).date(), 4, tz)).values()
        cells = [c for row in hours_of_week(site, tz) for c in row]
        for parts in (days, cells):
            for name in ("length", "watched", "not_watched", "unknown", "some"):
                assert sum((getattr(p, name) for p in parts), ZERO) == getattr(whole, name)
        for t in (whole, *days, *cells):
            s = t.seconds()
            assert s["watched_s"] + s["not_watched_s"] + s["unknown_s"] == s["length_s"]
            assert min(s.values()) >= 0


def test_losing_healthy_reports_never_adds_watched_time():
    """Not so for a report of a fault or a start, which say themselves that nobody was watching."""
    for seed in range(80):
        rng = random.Random(seed)
        reports, _, end = random_history(rng)
        full = watched(replay(reports, T0, end, end))
        fewer = [r for r in reports if r.started or r.state != "ok" or rng.random() < 0.8]
        assert watched(replay(fewer, T0, end, end)) <= full, seed


def needed(reports, since, until):
    """What `replay` asks for: back to the newest report that came live or began a run, on to the first live one
    that is no fault, and what else was stamped or received in that time."""
    def live(r):
        return abs(r.received - r.stamp) <= 5 * M
    reports = sorted(reports, key=lambda r: r.stamp)
    before = [r.stamp for r in reports if r.stamp <= since and (live(r) or r.started)]
    after = [r.stamp for r in reports if r.stamp >= until and live(r) and not r.fault]
    low, high = max(before, default=T0), min(after, default=at(99))
    times = [t for r in reports if low <= r.stamp <= high for t in (r.stamp, r.received)]
    return [r for r in reports if times and any(min(times) <= t <= max(times) for t in (r.stamp, r.received))]


@pytest.mark.parametrize("clock", [{}, {"old_clock": True}, {"ahead": 5 * HOUR}])
def test_the_answer_does_not_depend_on_where_the_period_is_cut(clock):
    for seed in range(60):
        rng = random.Random(seed)
        reports, _, end = random_history(rng, **clock)
        whole = replay(reports, T0, end, end)
        for _ in range(5):
            a, b = sorted(T0 + rng.random() * 48 * HOUR for _ in range(2))
            cut = replay(needed(reports, a, b), a, b, end)
            assert cut == [s._replace(start=max(s.start, a), end=min(s.end, b))
                           for s in whole if s.end > a and s.start < b], (seed, a, b)


def test_the_reasons_of_a_period_are_those_of_its_own_time():
    def part(a, b, *why):
        return SiteStretch(T0 + a * HOUR, T0 + b * HOUR, "not_watched" if why else "watched", not why,
                           tuple(("cam", "not_watched", w) for w in why))
    said = [part(0, 1, "off"), part(2, 3, "silent", "failed"), part(3, 4)]  # nothing is known from 1 to 2
    periods = [(n, T0 + a * HOUR, T0 + b * HOUR) for n, (a, b) in enumerate([(0, 1), (1, 2), (0, 4), (2.5, 9), (3, 4)])]
    assert reasons_in(said, periods) == {0: {"off"}, 1: set(), 2: {"off", "silent", "failed"},
                                         3: {"silent", "failed"}, 4: set()}


def test_the_order_the_reports_are_given_in_does_not_matter_when_receipts_differ():
    for seed in range(20):
        rng = random.Random(seed)
        reports, _, end = random_history(rng)
        reports = [r._replace(received=r.received + i * timedelta(microseconds=1)) for i, r in enumerate(reports)]
        mixed = rng.sample(reports, len(reports))
        assert replay(mixed, T0, end, end) == replay(reports, T0, end, end)
