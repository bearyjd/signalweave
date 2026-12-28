"""The count check (ADR-0030, signalweave_core/countcheck.py and its routes): a person's taps against a camera's counts.
Everything here is made up. The site's times are fixed; only the routes use the real clock, and only for ages."""
import json
import re
import signal
from datetime import datetime, timedelta, timezone

import pytest
from coverage_site import SQUARE, WIDER, D, H, M, Site, at
from signalweave_analytics import zone_counts
from signalweave_core import CoreService, attention, cameras, countcheck, privacy_surface
from signalweave_core.attention import Attention
from signalweave_core.countcheck import KINDS, Busy, CountChecks, NotYours
from signalweave_events import format_ts, parse_ts

S = timedelta(seconds=1)
START = at(5) + 7 * S
WALK = ("n1", "porch", "Walkway")
SHOWN = {("n1", "porch"): ["Drive", "Walkway"]}
TAPS = [30 + 60 * i for i in range(20)]  # one a minute


@pytest.fixture
def site():
    s = Site()
    s.running(5, "Walkway", "Drive")
    yield s
    s.core.close()


def person(site, second, *, start=START, kind="person", zone="Walkway", track=None, what="entered", **kw):
    site.put(f"vision.{kind}.{what}", start + second * S, {"track_id": track or f"t{site.n}"}, zone=zone, **kw)


def ms(second):
    return round(second * 1000)


def said(second, taps=(), undo=(), first=1, **kw):
    """What the page sends `second` seconds after the start. The taps are numbered from `first` on."""
    return {"elapsed_ms": ms(second), "taps": [{"n": n, "at_ms": ms(t)} for n, t in enumerate(taps, first)],
            "undo": list(undo), **kw}


def tally(site, taps=(), length=1200, *, start=START, who=WALK, kind="person", actor="ann"):
    """A check as the page does it, in contact every minute and stopped at the end."""
    checks = CountChecks(site.core)
    check = checks.start(*who, kind, start, actor)["id"]
    for end in range(60, length, 60):
        new = [(n, t) for n, t in enumerate(taps, 1) if end - 60 <= t < end]
        body = {**said(end), "taps": [{"n": n, "at_ms": ms(t)} for n, t in new]}
        assert checks.contact(check, body, start + end * S, actor)["taken"]
    rest = [(n, t) for n, t in enumerate(taps, 1) if t >= (length - 1) // 60 * 60]
    out = checks.stop(check, {**said(length), "taps": [{"n": n, "at_ms": ms(t)} for n, t in rest]},
                      start + length * S, actor)
    assert out == {"state": "settling", "taken": True, "passes": len(taps)}
    return check


def report(site, until=START + 30 * M, first=None, **kw):
    site.beats(first or at(5) + 5 * M, until, **kw)


def settled(site, now=START + 30 * M):
    CountChecks(site.core).tidy(now)
    return CountChecks(site.core).results(now, SHOWN)


def row(site):
    return site.core.db.execute("SELECT value FROM settings WHERE key='countchecks'").fetchone()[0]


# -- the result --------------------------------------------------------------------------------------------------------
def test_twenty_passes_of_which_the_camera_counted_eighteen_and_one_more(site):
    check = tally(site, TAPS)
    for i, t in enumerate(TAPS):
        if i not in (4, 11):
            person(site, t + 2.5)
    person(site, 900 - 3 + 25)  # nobody tapped within 10 s before to 5 s after it
    report(site)
    [got] = settled(site)
    assert got == {
        "id": check, "node_id": "n1", "sensor_id": "porch", "zone": "Walkway", "kind": "person", "by": "ann",
        "started": format_ts(START), "ended": format_ts(START + 20 * M), "state": "done", "reason": None,
        "passes": 20, "hits": 18, "misses": 2, "false": 1, "not_judged": 0, "close": 0, "range": [69, 98],
        "watched_s": 1200, "redrawn": None, "software": None, "simulated": False, "rule": 1, "experimental": True}


def test_with_the_result_the_single_taps_are_gone(site):
    tally(site, TAPS)
    assert "taps" in row(site)
    report(site)
    settled(site)
    assert set(json.loads(row(site))[0]) == {
        "id", "node", "sensor", "zone", "kind", "by", "simulated", "started", "ended", "reason", "passes", "rule",
        "hits", "misses", "false", "close", "not_judged", "range", "watched_s"}


@pytest.mark.sqlite_only(reason="reads the files of SQLite")
def test_the_taps_are_gone_from_the_file_and_its_journal(tmp_path):
    path = tmp_path / "core.db"
    core = CoreService(str(path), node_rate=0)
    site = Site(core)
    site.running(5, "Walkway")

    def stored():
        return b"".join(p.read_bytes() for p in tmp_path.iterdir()).count(b"654321")
    tally(site, [654.321])
    assert stored()
    report(site)
    [got] = settled(site)
    assert got["state"] == "done" and not stored()
    check = tally(site, [654.321], start=START + 40 * M)
    assert stored()
    CountChecks(core).delete(check, START + 2 * H, "ann")
    assert not stored()
    tally(site, [654.321], start=START + 80 * M)
    assert stored()
    Attention(core).forget("n1", START + 3 * H, "ann")
    assert not stored()
    core.close()


def test_a_check_in_which_nobody_passed_still_finds_false_counts(site):
    tally(site)
    person(site, 300)
    report(site)
    [got] = settled(site)
    assert (got["state"], got["passes"], got["hits"], got["misses"], got["false"], got["range"]) == \
        ("done", 0, 0, 0, 1, None)


def test_a_check_that_was_stopped_at_once_has_an_empty_result(site):
    checks = CountChecks(site.core)
    check = checks.start(*WALK, "person", START, "ann")["id"]
    checks.stop(check, said(0), START, "ann")
    report(site)
    [got] = settled(site)
    assert (got["state"], got["passes"], got["false"], got["watched_s"]) == ("done", 0, 0, 0)


def test_one_who_goes_out_and_straight_back_in_is_one_as_in_the_totals_of_the_site(site):
    tally(site, [100, 500])
    for t, track in ((102, "a"), (130, "a"), (502, "b"), (560, "b"), (700, "c")):
        person(site, t, track=track)
    person(site, 103, track="a", zone="Drive")
    person(site, 104, track="d", kind="vehicle")
    report(site)
    [got] = settled(site)
    assert (got["hits"], got["misses"], got["false"]) == (2, 0, 1)
    people = site.core.events(prefix="vision.person.")
    assert zone_counts(people)["Walkway"] == got["hits"] + got["false"]


@pytest.mark.parametrize("before, false", [(-H, 0), (-20 * H, 0), (-6 * S, 0), (-3 * S, 0), (None, 1)])
def test_whoever_was_counted_before_the_check_is_not_counted_in_it(site, before, false):
    tally(site)
    if before:
        person(site, before / S, track="a")
    person(site, 300, track="a")
    report(site)
    assert settled(site)[0]["false"] == false


def test_a_count_from_just_before_the_start_belongs_to_the_first_tap(site):
    tally(site, [1.0])
    person(site, -3)
    report(site)
    assert settled(site)[0]["hits"] == 1


def test_a_count_from_just_after_the_end_belongs_to_the_last_tap(site):
    tally(site, [1199.0])
    person(site, 1208)
    report(site)
    assert settled(site)[0]["hits"] == 1


@pytest.mark.parametrize("kind, types", [
    ("person", ("vision.person.detected", "vision.person.entered")), ("vehicle", ("vision.vehicle.entered",)),
    ("animal", ("vision.animal.entered",)), ("package", ("vision.package.entered",))])
def test_each_kind_is_compared_with_its_own_counts(site, kind, types):
    assert KINDS[kind] == types
    taps = [100.0 * (i + 1) for i in range(len(types))]
    tally(site, taps, kind=kind)
    for t, name in zip(taps, types, strict=True):
        person(site, t, kind=kind, what=name.split(".")[2])
    person(site, 600, kind=kind, what="exited")
    person(site, 700, kind="vehicle" if kind == "person" else "person")
    site.put("vision.motion.detected", START + 800 * S, {}, zone="Walkway")
    report(site)
    [got] = settled(site)
    assert (got["hits"], got["misses"], got["false"]) == (len(types), 0, 0)


def test_other_cameras_and_simulated_events_are_not_compared(site):
    site.running(5, "Walkway", sensor="yard")
    site.running(5, "Walkway", node="n2")
    tally(site, [100])
    person(site, 101, sensor="yard")
    person(site, 102, node="n2")
    person(site, 103, synthetic=True)
    report(site)
    [got] = settled(site)
    assert (got["hits"], got["misses"], got["false"], got["simulated"]) == (0, 1, 0, False)


def test_a_simulated_camera_says_so(site):
    site.running(5, "Walkway", sensor="sim-cam", synthetic=True)
    tally(site, [100], who=("n1", "sim-cam", "Walkway"))
    person(site, 101, sensor="sim-cam", synthetic=True)
    report(site, sensor="sim-cam", synthetic=True)
    CountChecks(site.core).tidy(START + 30 * M)
    [got] = CountChecks(site.core).results(START + 30 * M, {("n1", "sim-cam"): ["Walkway"]})
    assert (got["state"], got["hits"], got["simulated"]) == ("done", 1, True)


def test_a_real_camera_whose_reports_were_deleted_is_not_taken_for_a_simulated_one(site):
    site.core.delete_events(at(5), "ann", since=format_ts(at(-1)), until=format_ts(at(6)), prefix="sensor.health")
    checks = CountChecks(site.core)
    checks.start(*WALK, "person", START, "ann")
    checks.start("n1", "new", "Walkway", "person", START, "ann")  # nothing real is known of it
    assert [c["simulated"] for c in json.loads(row(site))] == [False, True]


# -- nothing of the camera's count while it runs -----------------------------------------------------------------------
def test_until_the_result_is_there_no_answer_depends_on_what_the_camera_counted():
    def answers(counted):
        s = Site()
        s.running(5, "Walkway")
        checks = CountChecks(s.core)
        out = [checks.start(*WALK, "person", START, "ann")]
        check = out[0].pop("id")
        out[0].pop("started")
        if counted:
            for t in range(10, 600, 20):
                person(s, t)
        for second, body in ((60, said(60, [30])), (120, said(120, [100], first=2))):
            out.append(checks.contact(check, body, START + second * S, "ann"))
            checks.tidy(START + second * S)
            out += checks.results(START + second * S, SHOWN)
        out.append(checks.stop(check, said(130), START + 130 * S, "ann"))
        checks.tidy(START + 5 * M)
        out += checks.results(START + 5 * M, SHOWN)
        s.core.close()
        return [{k: v for k, v in a.items() if k != "id"} for a in out]

    with_, without = answers(True), answers(False)
    assert with_ == without
    running = {"node_id": "n1", "sensor_id": "porch", "zone": "Walkway", "kind": "person", "by": "ann",
               "started": format_ts(START), "ended": None, "state": "running", "passes": 1, "simulated": False,
               "experimental": True}
    assert with_[1:3] == [{"state": "running", "taken": True, "passes": 1}, running]
    assert with_[-1] == {**running, "state": "settling", "passes": 2, "ended": format_ts(START + 130 * S)}


# -- taps --------------------------------------------------------------------------------------------------------------
def begun(site):
    checks = CountChecks(site.core)
    return checks, checks.start(*WALK, "person", START, "ann")["id"]


def test_a_repeated_or_late_request_neither_moves_nor_doubles_a_tap(site):
    checks, check = begun(site)
    first = said(10, [4, 9])
    for _ in range(3):
        assert checks.contact(check, first, START + 10 * S, "ann") == {"state": "running", "taken": True, "passes": 2}
    assert checks.contact(check, said(11, [7]), START + 11 * S, "ann")["passes"] == 2  # number 1 is known already
    assert checks.contact(check, said(12, undo=[2]), START + 12 * S, "ann")["passes"] == 1
    assert checks.contact(check, first, START + 11.5 * S, "ann")["passes"] == 1, "a late one brings an undone tap back"
    assert checks.contact(check, said(13, undo=[3]), START + 13 * S, "ann")["passes"] == 1
    assert checks.contact(check, said(13, [12.5], first=3), START + 13 * S, "ann")["passes"] == 1, \
        "it was undone before it came"
    assert json.loads(row(site))[0]["taps"] == {"1": 4000, "2": None, "3": None}


@pytest.mark.parametrize("off, taken", [(-2, True), (2, True), (-2.001, False), (2.001, False), (3600, False)])
def test_taps_are_taken_only_while_both_clocks_say_the_same(site, off, taken):
    """The phone slept, core's clock was set, or the request was held up."""
    checks, check = begun(site)
    out = checks.contact(check, said(60, [30]), START + (60 + off) * S, "ann") if off < 100 else \
        checks.contact(check, {"elapsed_ms": ms(60 + off), "taps": [{"n": 1, "at_ms": 0}]}, START + 60 * S, "ann")
    assert out == {"state": "running", "taken": taken, "passes": int(taken)}
    assert json.loads(row(site))[0]["contact"] == format_ts(START + (60 + off) * S if taken else START)


def test_the_page_can_send_again_what_was_not_taken(site):
    checks, check = begun(site)
    assert not checks.contact(check, said(20, [5]), START + 31 * S, "ann")["taken"]
    assert checks.contact(check, said(32, [5]), START + 32 * S, "ann") == \
        {"state": "running", "taken": True, "passes": 1}


@pytest.mark.parametrize("body", [
    {}, {"elapsed_ms": -1}, {"elapsed_ms": 1.5}, {"elapsed_ms": True}, {"elapsed_ms": "5"}, {"elapsed_ms": 10**400},
    {"elapsed_ms": float("nan")}, {"elapsed_ms": 9, "note": "a man in a red coat"}, {"elapsed_ms": 9, "taps": {}},
    {"elapsed_ms": 9, "taps": None}, {"elapsed_ms": 9, "undo": {}}, {"elapsed_ms": 9, "undo": [0]},
    {"elapsed_ms": 9, "undo": [1001]}, {"elapsed_ms": 9, "undo": [True]}, {"elapsed_ms": 9, "taps": [5]},
    {"elapsed_ms": 9, "taps": [{"n": 1}]}, {"elapsed_ms": 9, "taps": [{"n": 1, "at_ms": 10}]},
    {"elapsed_ms": 9, "taps": [{"n": 1, "at_ms": -1}]}, {"elapsed_ms": 9, "taps": [{"n": 0, "at_ms": 1}]},
    {"elapsed_ms": 9, "taps": [{"n": 1001, "at_ms": 1}]}, {"elapsed_ms": 9, "end_ms": 10},
    {"elapsed_ms": 9, "taps": [{"n": 1, "at_ms": 1, "note": "x"}]},
    {"elapsed_ms": 3_610_000, "taps": [{"n": 1, "at_ms": 3_600_001}]}])
def test_a_body_that_is_not_proper_is_refused_and_changes_nothing(site, body):
    checks, check = begun(site)
    before = row(site)
    with pytest.raises(ValueError):
        checks.contact(check, body, START, "ann")
    if body:
        with pytest.raises(ValueError):
            checks.stop(check, body, START, "ann")
    assert row(site) == before


def test_the_most_a_check_can_hold(site):
    checks, check = begun(site)
    many = [{"n": n, "at_ms": n} for n in range(1, 501)]
    now = START + 5 * S
    assert checks.contact(check, {"elapsed_ms": 5000, "taps": many}, now, "ann")["passes"] == 500
    before = row(site)
    with pytest.raises(ValueError):
        checks.contact(check, {"elapsed_ms": 5000, "taps": [{"n": 501, "at_ms": 7}]}, now, "ann")
    assert row(site) == before
    assert checks.contact(check, {"elapsed_ms": 5000, "taps": [{"n": 501, "at_ms": 7}], "undo": [1]}, now,
                          "ann")["passes"] == 500


# -- the end -----------------------------------------------------------------------------------------------------------
def test_without_contact_for_two_minutes_it_ended_at_the_last_one(site):
    checks, check = begun(site)
    checks.contact(check, said(60, [30]), START + 60 * S, "ann")
    shown = [checks.results(START + (60 + s) * S, SHOWN)[0] for s in (119, 120)]
    assert [(c["state"], c["ended"]) for c in shown] == \
        [("running", None), ("settling", format_ts(START + 60 * S))]
    late = checks.contact(check, said(181, [150], first=2), START + 181 * S, "ann")
    assert late == {"state": "settling", "taken": False, "passes": 1}
    assert checks.stop(check, said(182, [150], first=2), START + 182 * S, "ann") == late
    report(site)
    assert (settled(site)[0]["passes"], settled(site)[0]["ended"]) == (1, format_ts(START + 60 * S))


def test_a_contact_that_was_not_taken_does_not_keep_it_alive(site):
    """The page of a phone that slept goes on sending, with a clock that stood still."""
    checks, check = begun(site)
    for s in range(5, 121, 5):
        out = checks.contact(check, said(max(0, s - 60) if s < 63 else s - 50), START + s * S, "ann")
    assert out == {"state": "settling", "taken": False, "passes": 0}


def test_an_hour_is_the_most_and_its_last_taps_still_arrive(site):
    checks, check = begun(site)
    for s in range(60, 3600, 60):
        assert checks.contact(check, said(s), START + s * S, "ann")["taken"]
    out = checks.contact(check, said(3601, [3599]), START + 3601 * S, "ann")
    assert out == {"state": "running", "taken": True, "passes": 1}
    assert checks.stop(check, said(3602), START + 3602 * S, "ann")["state"] == "settling"
    assert checks.results(START + 3602 * S, SHOWN)[0]["ended"] == format_ts(START + H)


def test_a_page_that_never_stops_is_stopped_after_an_hour(site):
    checks, check = begun(site)
    for s in range(60, 3661, 30):
        out = checks.contact(check, said(s), START + s * S, "ann")
        assert out["state"] == ("running" if s < 3630 else "settling"), s
    assert checks.results(START + 3660 * S, SHOWN)[0]["ended"] == format_ts(START + H)


def test_a_stop_that_came_late_ends_at_the_time_of_the_button(site):
    checks, check = begun(site)
    checks.contact(check, said(60, [50]), START + 60 * S, "ann")
    assert checks.stop(check, said(75, [61], first=2, end_ms=62_000), START + 75 * S, "ann")["passes"] == 2
    assert checks.results(START + 80 * S, SHOWN)[0]["ended"] == format_ts(START + 62 * S)
    again = checks.stop(check, said(90, [80], first=3), START + 90 * S, "ann")
    assert again == {"state": "settling", "taken": False, "passes": 2}, "a second stop changes nothing"
    assert [k for _, k, _ in site.core.audit_log()].count("countcheck.stopped") == 1


def test_a_stop_never_cuts_off_a_tap(site):
    checks, check = begun(site)
    checks.stop(check, said(75, [70], end_ms=62_000), START + 75 * S, "ann")
    assert checks.results(START + 80 * S, SHOWN)[0]["ended"] == format_ts(START + 70 * S)


def test_a_stop_that_was_not_taken_can_be_sent_again_or_without_a_time(site):
    checks, check = begun(site)
    checks.contact(check, said(60, [50]), START + 60 * S, "ann")
    assert checks.stop(check, said(65), START + 70 * S, "ann") == {"state": "running", "taken": False, "passes": 1}
    assert checks.stop(check, {}, START + 71 * S, "ann") == {"state": "settling", "taken": False, "passes": 1}
    assert checks.results(START + 80 * S, SHOWN)[0]["ended"] == format_ts(START + 60 * S)


def test_another_admin_can_stop_or_delete_it_but_not_tap(site):
    checks, check = begun(site)
    checks.contact(check, said(60, [50]), START + 60 * S, "ann")
    with pytest.raises(NotYours):
        checks.contact(check, said(70, [65], first=2), START + 70 * S, "bob")
    assert checks.stop(check, said(80, [75], first=2), START + 80 * S, "bob")["passes"] == 1
    assert checks.results(START + 80 * S, SHOWN)[0]["ended"] == format_ts(START + 60 * S)
    checks.delete(check, START + 90 * S, "bob")
    assert checks.results(START + 90 * S, SHOWN) == []
    for call in (lambda: checks.delete(check, START, "bob"), lambda: checks.stop(check, {}, START, "ann"),
                 lambda: checks.contact(check, said(95), START + 95 * S, "ann")):
        with pytest.raises(KeyError):
            call()


def test_one_check_at_a_time_in_a_zone_and_not_too_many_at_all(site):
    checks, check = begun(site)
    with pytest.raises(Busy):
        checks.start(*WALK, "vehicle", START + 5 * S, "bob")
    checks.start("n1", "porch", "Drive", "person", START + 5 * S, "bob")
    checks.start("n1", "yard", "Walkway", "person", START + 5 * S, "bob")
    checks.start("n2", "porch", "Walkway", "person", START + 5 * S, "bob")
    checks.start(*WALK, "person", START + 120 * S, "ann")  # contact with the first one was lost
    for i in range(countcheck.MAX_OPEN - 5):
        checks.start("n1", "porch", f"Z{i}", "person", START + 120 * S, "ann")
    with pytest.raises(Busy):
        checks.start("n1", "porch", "One more", "person", START + 120 * S, "ann")
    checks.delete(check, START + 121 * S, "ann")
    checks.start("n1", "porch", "One more", "person", START + 121 * S, "ann")


# -- when the result can be fixed --------------------------------------------------------------------------------------
def test_it_waits_for_a_report_that_the_camera_made_after_all_it_could_have_counted(site):
    tally(site, [100], 1200)
    end = START + 20 * M
    report(site, end - M)
    site.health(end + 10 * S)
    assert settled(site, end + 11 * S)[0]["state"] == "settling"
    came = end + 13 * S
    site.health(end + 10 * S + timedelta(milliseconds=1), came=came)
    assert settled(site, came + 89 * S)[0]["state"] == "settling"
    assert settled(site, came + 90 * S)[0]["state"] == "done"


def test_the_last_report_before_that_is_not_enough(site):
    tally(site, [100], 1200)
    report(site, START + 19 * M)
    site.health(START + 20 * M + 10 * S)
    assert settled(site, START + 25 * M)[0]["state"] == "settling"


def test_a_report_of_another_sensor_or_of_a_simulator_does_not_do(site):
    tally(site, [100])
    report(site, START + 20 * M)
    for kw in ({"sensor": "yard"}, {"node": "n2"}, {"synthetic": True}):
        site.health(START + 25 * M, **kw)
    assert settled(site)[0]["state"] == "settling"


def test_a_backlog_that_comes_later_is_compared_all_the_same(site):
    tally(site, [100, 200])
    report(site, START + M)  # then the node was cut off
    back = START + 24 * M
    person(site, 101, came=back)
    site.beats(START + 6 * M - 7 * S, back - M, came=back)
    assert settled(site, back + 2 * M)[0]["state"] == "settling", "nothing vouches for the node's clock yet"
    site.health(back + 4 * M)
    [got] = settled(site, back + 6 * M)
    assert (got["state"], got["hits"], got["misses"], got["not_judged"]) == ("done", 1, 1, 0)


def test_a_node_that_was_cut_off_for_long_after_the_end_gives_no_result(site):
    """Its clock may have been put right when it was back."""
    tally(site, [100, 200])
    report(site, START + M)
    back = START + 40 * M
    person(site, 101, came=back)
    site.beats(START + 6 * M - 7 * S, back - M, came=back)
    site.health(back + 4 * M)
    [got] = settled(site, back + 6 * M)
    assert (got["state"], got["reason"]) == ("void", "clock")


def test_a_count_that_the_node_had_to_send_again_is_not_a_miss(site):
    """Core could not store it, so it comes 30 s later, after a report that was made after it."""
    tally(site, [100, 1190])
    person(site, 101)
    end = START + 20 * M
    site.beats(at(5) + 5 * M, end)
    site.health(end + 4 * M)
    assert settled(site, end + 4 * M + 10 * S)[0]["state"] == "settling"
    person(site, 1191, came=end + 4 * M + 33 * S)
    [got] = settled(site, end + 6 * M)
    assert (got["state"], got["hits"], got["misses"]) == ("done", 2, 0)


def test_a_redrawn_zone_that_is_reported_late_is_seen_before_the_result(site):
    tally(site, [100, 600])
    person(site, 101)
    person(site, 601)
    back = START + 24 * M
    site.beats(at(5) + 5 * M, START + 4 * M)
    site.describe(START + 5 * M, "Walkway", "Drive", shapes={"Walkway": WIDER}, came=back)
    site.beats(START + 6 * M, back - M, came=back)
    site.health(back + 2 * S)
    assert settled(site, back + 5 * S)[0]["state"] == "settling"
    [got] = settled(site, back + 3 * M)
    assert (got["state"], got["reason"]) == ("void", "redrawn")


@pytest.mark.parametrize("step", [-8, 8])
def test_a_clock_of_the_node_that_is_set_during_the_check_gives_no_result(site, step):
    """The reports from before it was set are quick, so all of them together would look right."""
    tally(site, [100, 700])
    person(site, 101)
    site.put("vision.person.entered", START + (701 + step) * S, {"track_id": "b"}, zone="Walkway", came=START + 703 * S)
    site.beats(at(5) + 5 * M, START + 6 * M)
    for minute in range(12, 31, 5):
        site.health(START + minute * M + step * S, came=START + minute * M + 2 * S)
    [got] = settled(site, START + 40 * M)
    assert (got["state"], got["reason"]) == ("void", "clock")


@pytest.mark.parametrize("off, state", [(3.0, "done"), (3.1, "void"), (-3.0, "done"), (-3.1, "void")])
def test_a_clock_of_the_node_that_is_out_by_more_than_three_seconds_gives_no_result(off, state):
    """`off`: the time of receipt minus the stamp, of the quickest report."""
    s = Site()
    s.running(5, "Walkway")
    tally(s, [100])
    # reports from long before the check do not vouch for the clock
    s.core.db.execute("DELETE FROM events WHERE event_type='sensor.health' AND ts>=? AND ts<=?",
                      (countcheck._ts(START - 10 * M), countcheck._ts(START - S)))
    s.core.db.commit()
    for minute in range(-9, 31, 3):
        stamp = START + minute * M
        s.health(stamp, came=stamp + (off if minute in (-3, 24) else off + 9) * S)
    [got] = settled(s, START + 40 * M)
    assert (got["state"], got["reason"]) == (state, "clock" if state == "void" else None)
    assert ("hits" in got) == (state == "done") and got["passes"] == 1
    s.core.close()


def test_passes_from_a_time_that_nobody_watched_are_not_judged(site):
    tally(site, [100, 200, 650, 700, 1000])
    for t in (101, 651, 1001):
        person(site, t)
    site.beats(at(5) + 5 * M, START + 5 * M)
    site.health(START + 10 * M, "failed")
    site.health(START + 15 * M)
    report(site, first=START + 16 * M)
    [got] = settled(site)
    assert (got["passes"], got["hits"], got["misses"], got["not_judged"]) == (5, 2, 1, 2)
    assert got["false"] == 0 and got["watched_s"] == 15 * 60


def test_without_one_judged_pass_there_is_no_result(site):
    tally(site, [100, 200])
    person(site, 101)
    site.health(START - M, "failed")
    site.health(START + 25 * M)
    [got] = settled(site)
    assert (got["state"], got["reason"], got["passes"]) == ("void", "not_watched", 2)
    assert not {"hits", "misses", "false", "range"} & set(got)


def test_a_false_count_is_said_also_if_no_pass_could_be_judged(site):
    """"No result" would hide what is known, and it is against the camera."""
    tally(site, [900, 1000])
    person(site, 300)
    site.beats(at(5) + 5 * M, START + 10 * M)
    site.health(START + 12 * M, "failed")
    site.health(START + 25 * M)
    [got] = settled(site)
    assert (got["state"], got["passes"], got["not_judged"], got["false"]) == ("done", 2, 2, 1)
    assert (got["hits"], got["misses"], got["range"]) == (0, 0, None) and 0 < got["watched_s"] < 900


def test_nor_with_no_pass_and_nobody_watching(site):
    tally(site)
    site.health(START - M, "failed")
    site.health(START + 25 * M)
    assert (settled(site)[0]["state"], settled(site)[0]["reason"]) == ("void", "not_watched")


def test_nor_if_the_reports_of_that_time_were_deleted(site):
    tally(site, [100])
    report(site, START + 25 * M)
    site.core.delete_events(START + 26 * M, "ann", since=format_ts(START - M), until=format_ts(START + 21 * M),
                            prefix="sensor.")
    site.health(START + 28 * M)
    assert (settled(site)[0]["state"], settled(site)[0]["reason"]) == ("void", "deleted")


# -- the zone ----------------------------------------------------------------------------------------------------------
def test_a_zone_that_was_redrawn_during_the_check_gives_no_result(site):
    tally(site, [100])
    person(site, 101)
    site.describe(START + 5 * M, "Walkway", "Drive", shapes={"Walkway": WIDER})
    report(site)
    [got] = settled(site)
    assert (got["state"], got["reason"]) == ("void", "redrawn")


@pytest.mark.parametrize("before, reason", [("set-ghijklmnopqr", "software"), (None, None)])
def test_other_detector_settings_during_the_check_give_no_result(site, before, reason):
    site.describe(START - 5 * M, "Walkway", "Drive", settings=before)
    site.look(START - 3 * M)
    tally(site, [100])
    person(site, 101)
    site.describe(START + 5 * M, "Walkway", "Drive", settings="set-vutsrqponmlk")
    report(site)
    assert settled(site)[0]["reason"] == reason


def test_a_result_says_that_the_detector_settings_changed_since(site):
    site.describe(START - 5 * M, "Walkway", "Drive", settings="set-ghijklmnopqr")
    site.look(START - 3 * M)
    tally(site, [100])
    person(site, 101)
    site.describe(START + 22 * M, "Walkway", "Drive", settings="set-ghijklmnopqr")  # the same after the check ended
    new = START + 25 * M
    site.describe(new, "Walkway", "Drive", settings="set-vutsrqponmlk")
    report(site)
    [got] = settled(site)
    assert (got["state"], got["software"]) == ("done", format_ts(new))


# -- another camera ----------------------------------------------------------------------------------------------------
def lists(site, when, chosen, synthetic=False, describes=True):
    """What the node says when something is chosen (ADR-0031), and every hour."""
    if describes:
        site.describe(when, "Walkway", "Drive", synthetic=synthetic)
    for name in ("installed", "front", "simulated"):
        site.put("sensor.option", when, {"option": name, "adapter": "camera", "synthetic": name == "simulated",
                                         "chosen": name == chosen, "fallback": False}, synthetic=synthetic)


@pytest.mark.parametrize("synthetic", [False, True])
@pytest.mark.parametrize("back", [False, True])
def test_a_camera_that_was_changed_during_the_check_gives_no_result(site, back, synthetic):
    lists(site, START - 20 * M, "installed")
    tally(site, [100, 1100])
    person(site, 101)
    person(site, 1101)
    lists(site, START + 5 * M, "simulated" if synthetic else "front", synthetic)
    if back:
        lists(site, START + 6 * M, "installed")
    report(site)
    [got] = settled(site)
    assert (got["state"], got["reason"]) == ("void", "other_camera") and "hits" not in got


@pytest.mark.parametrize("when", [-60, 0, 1201])
def test_a_camera_that_was_changed_before_or_after_the_check_does_no_harm(site, when):
    lists(site, START - 20 * M, "installed")
    tally(site, [100])
    person(site, 101)
    lists(site, START + when * S, "front")
    report(site)
    [got] = settled(site)
    assert (got["state"], got["hits"]) == ("done", 1)


def test_a_list_that_says_the_same_again_is_no_change(site):
    lists(site, START - 20 * M, "front")
    tally(site, [100])
    person(site, 101)
    lists(site, START + 5 * M, "front")
    lists(site, START + 6 * M, "front", describes=False)
    report(site)
    assert settled(site)[0]["state"] == "done"


@pytest.mark.parametrize("how", ["the lists are gone", "another kind"])
def test_a_change_that_only_the_description_tells_counts_as_well(site, how):
    tally(site, [100])
    person(site, 101)
    if how == "another kind":
        site.put("sensor.adapter", START + 5 * M, {"adapter": "camera", "version": "1.0", "synthetic": False,
                                                   "vision_events": True, "vehicle_events": True})
        for zone in ("Walkway", "Drive"):
            site.put("sensor.zones", START + 5 * M, {"polygon": SQUARE}, zone=zone)
    else:
        lists(site, START + 5 * M, "front")
    report(site)
    site.look(START + 12 * M)
    with site.core.db:
        site.core.db.execute("DELETE FROM events WHERE event_type='sensor.option'")
    assert settled(site)[0]["reason"] == "other_camera"


def test_another_version_of_the_same_camera_is_no_other_camera(site):
    tally(site, [100])
    person(site, 101)
    site.describe(START + 5 * M, "Walkway", "Drive", version="1.1")
    report(site)
    assert settled(site)[0]["reason"] == "software"  # which counts differently, but is not another camera


def test_a_choice_is_named_among_the_changes_of_the_setup_and_not_which(site):
    lists(site, at(5) - 30 * M, "front")
    site.look(at(5) + M)
    seen = site.ask(0, 5, 6)
    [change] = [c for c in seen.changes if c["what"] == "choice"]
    assert change["zone"] is None and "front" not in json.dumps(change)
    viewer = site.ask(0, 5, 6, viewer_zones=(("n1", "porch", "Drive"),))
    assert [c["what"] for c in viewer.changes] == ["first_report"]


@pytest.mark.parametrize("looks", [True, False])
@pytest.mark.parametrize("shape", [WIDER, SQUARE])
def test_nor_one_that_was_not_reported_for_a_part_of_the_check(site, shape, looks):
    """In between it was not counted in, and it can have come back with another shape."""
    tally(site, [100, 1100])
    person(site, 101)
    person(site, 1101)
    site.describe(START + 5 * M, "Drive")
    if looks:
        site.look(START + 7 * M)
    site.describe(START + 10 * M, "Walkway", "Drive", shapes={"Walkway": shape})
    if looks:
        site.look(START + 12 * M)
    report(site)
    [got] = settled(site)
    assert (got["state"], got["reason"]) == ("void", "redrawn") and "hits" not in got


@pytest.mark.parametrize("zones, last", [(("Drive",), True), (("Walkway", "Drive"), False)])
def test_nor_one_that_only_went_or_only_came(site, zones, last):
    if not last:
        site.describe(START - 5 * M, "Drive")
        site.look(START - 3 * M)
    tally(site, [100, 1100])
    person(site, 1101)
    site.describe(START + 5 * M, *zones)
    report(site)
    CountChecks(site.core).tidy(START + 30 * M)
    [got] = json.loads(row(site))
    assert got["reason"] == "redrawn" and "taps" not in got


def test_a_change_of_another_zone_or_from_before_the_check_does_not_matter(site):
    site.describe(START - 10 * M, "Walkway", "Drive", shapes={"Walkway": WIDER})
    site.look(START - 8 * M)
    tally(site, [100])
    person(site, 101)
    site.describe(START + 5 * M, "Walkway", "Drive", shapes={"Walkway": WIDER, "Drive": WIDER})
    report(site)
    [got] = settled(site)
    assert (got["state"], got["redrawn"]) == ("done", None)


def test_a_result_says_that_the_zone_was_changed_since(site):
    tally(site, [100])
    report(site)
    assert settled(site)[0]["redrawn"] is None
    masked, back = START + H, START + 2 * H
    site.describe(masked, "Drive")  # masked for a time; redrawn when it comes back
    site.describe(back, "Walkway", "Drive", shapes={"Walkway": WIDER})
    site.describe(back + H, "Walkway", "Drive", shapes={"Walkway": SQUARE})
    site.beats(masked, back + 2 * H)
    site.look(masked + 30 * M)
    assert settled(site, masked + 30 * M)[0]["redrawn"] is None
    site.look(back + 90 * M)
    assert settled(site, back + 90 * M)[0]["redrawn"] == format_ts(back)


@pytest.mark.parametrize("change", [{"version": "1.1"}, {"vehicles": False}])
def test_a_camera_whose_software_or_detector_changed_during_the_check_gives_no_result(site, change):
    tally(site, [100, 1100])
    person(site, 101)
    person(site, 1101)
    site.describe(START + 5 * M, "Walkway", "Drive", **change)
    report(site)
    [got] = settled(site)
    assert (got["state"], got["reason"]) == ("void", "software") and "hits" not in got


def test_a_zone_that_was_redrawn_with_the_new_software_is_the_reason_that_is_said(site):
    tally(site, [100])
    site.describe(START + 5 * M, "Walkway", "Drive", version="1.1", shapes={"Walkway": WIDER})
    report(site)
    assert settled(site)[0]["reason"] == "redrawn"


@pytest.mark.parametrize("before", [10 * M, 0 * M])
def test_new_software_before_the_check_does_not_matter(site, before):
    site.describe(START - before, "Walkway", "Drive", version="1.1")
    site.look(START - before + 2 * M)
    tally(site, [100])
    person(site, 101)
    report(site)
    [got] = settled(site)
    assert (got["state"], got["hits"], got["software"]) == ("done", 1, None)


@pytest.mark.parametrize("change", [{"version": "1.1"}, {"vehicles": False}])
def test_a_result_says_that_the_software_or_the_detector_changed_since(site, change):
    tally(site, [100])
    report(site)
    assert settled(site)[0]["software"] is None
    redrawn, new = START + H, START + 2 * H
    site.describe(redrawn, "Walkway", "Drive", shapes={"Drive": WIDER})  # a change, but not of the software
    site.describe(new, "Walkway", "Drive", shapes={"Drive": WIDER}, **change)
    site.describe(new + H, "Walkway", "Drive", version="1.2")
    site.beats(redrawn, new + 2 * H)
    site.look(new + 90 * M)
    [got] = settled(site, new + 90 * M)
    assert (got["state"], got["redrawn"], got["software"]) == ("done", None, format_ts(new))


def test_a_result_of_a_zone_that_may_be_masked_now_is_not_listed(site):
    tally(site, [100])
    report(site)
    settled(site)
    checks = CountChecks(site.core)
    assert checks.results(START + H, {("n1", "porch"): ["Drive"]}) == checks.results(START + H, {}) == []


# -- the taps never stay longer than a day -----------------------------------------------------------------------------
def test_if_nothing_more_is_heard_the_taps_are_deleted_within_a_day(site):
    tally(site, [100])
    checks = CountChecks(site.core)
    checks.tidy(START + 23 * H - S)
    assert "100000" in row(site)
    checks.tidy(START + 23 * H)
    [got] = checks.results(START + 23 * H, SHOWN)
    assert (got["state"], got["reason"], got["passes"], got["ended"]) == \
        ("void", "no_report", 1, format_ts(START + 20 * M))
    assert "taps" not in row(site) and "100000" not in row(site)


def test_also_if_the_page_was_just_closed(site):
    checks, check = begun(site)
    checks.contact(check, said(60, [50]), START + 60 * S, "ann")
    checks.tidy(START + 23 * H)
    [got] = checks.results(START + 23 * H, SHOWN)
    assert (got["reason"], got["ended"]) == ("no_report", format_ts(START + 60 * S)) and "50000" not in row(site)


def test_also_if_something_else_fails(site, monkeypatch):
    tally(site, [100])
    tally(site, [200], start=START + 23 * H - 30 * M)
    site.beats(START + 23 * H - 40 * M, START + 23 * H)

    def broken(*_):
        raise RuntimeError("made up")
    monkeypatch.setattr(cameras, "update", broken)
    with pytest.raises(RuntimeError):
        CountChecks(site.core).tidy(START + 23 * H)
    assert "100000" not in row(site) and "200000" in row(site)


def test_one_check_that_cannot_be_worked_out_does_not_hold_up_the_others(site, monkeypatch, caplog):
    first = tally(site, [100])
    tally(site, [200], who=("n1", "porch", "Drive"))
    report(site)
    real = CountChecks._judged

    def judged(self, check, *a):
        if check["id"] == first:
            raise RuntimeError("made up")
        return real(self, check, *a)
    monkeypatch.setattr(CountChecks, "_judged", judged)
    assert sorted(c["state"] for c in settled(site)) == ["done", "settling"]
    assert "could not be worked out" in caplog.text


def test_also_if_the_clock_of_the_server_was_set_back_while_it_waits(site):
    """How old the taps are is then not known."""
    tally(site, [100])
    checks = CountChecks(site.core)
    for minutes in range(20, 20 * 60, 7):
        checks.tidy(START + minutes * M)
    assert "100000" in row(site)
    checks.tidy(START + 18 * H)
    assert "taps" not in row(site)
    [got] = checks.results(START + 18 * H, SHOWN)
    assert (got["state"], got["reason"]) == ("void", "clock")


def test_a_note_of_the_time_by_another_process_is_not_a_clock_that_was_set_back(site):
    checks, check = begun(site)
    checks.contact(check, said(60), START + 60 * S, "ann")
    checks.tidy(START + 45 * S)  # it waited for the lock
    assert checks.results(START + 60 * S, SHOWN)[0]["state"] == "running"
    checks.tidy(START + 44 * S)
    assert checks.results(START + 60 * S, SHOWN)[0]["reason"] == "clock"


def test_also_if_the_clock_of_the_server_was_set_back(site):
    tally(site, [100])
    checks = CountChecks(site.core)
    checks.tidy(START - H)
    assert "taps" not in row(site)
    [got] = checks.results(START - H, SHOWN)
    assert (got["state"], got["reason"]) == ("void", "clock")


def test_a_check_whose_clock_was_set_back_is_over(site):
    checks, check = begun(site)
    assert checks.contact(check, said(60, [50]), START - 60 * S, "ann")["state"] == "settling"


def test_core_works_the_result_out_after_a_restart(tmp_path):
    path = str(tmp_path / "core.db")
    site = Site(CoreService(path, node_rate=0))
    site.running(5, "Walkway")
    tally(site, [100])
    site.core.close()
    site = Site(CoreService(path, node_rate=0))
    site.n = 10_000
    person(site, 101)
    report(site)
    assert (settled(site)[0]["state"], settled(site)[0]["hits"]) == ("done", 1)
    site.core.close()


def test_the_main_loop_of_core_does_it_at_once(tmp_path, monkeypatch):
    mqtt = pytest.importorskip("paho.mqtt.client")
    from signalweave_core import mqtt_ingest

    path = str(tmp_path / "core.db")
    site = Site(CoreService(path, node_rate=0))
    site.running(5, "Walkway")
    tally(site, [100])
    site.core.close()

    class Client:
        def __init__(self, *a, **kw):
            pass

        def __getattr__(self, name):
            return lambda *a, **kw: None

        def is_connected(self):
            return False

        def loop(self, timeout):
            signal.raise_signal(signal.SIGTERM)
            return mqtt.MQTT_ERR_SUCCESS

    def broken(*_a, **_kw):
        raise RuntimeError("made up")
    monkeypatch.setattr(mqtt, "Client", Client)
    monkeypatch.setattr(mqtt_ingest, "READY_FILE", tmp_path / "ready")
    monkeypatch.setattr(attention.Attention, "evaluate", broken)  # it does not depend on that
    monkeypatch.setenv("SW_DB_PATH", path)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit):
            mqtt_ingest.main()
    finally:
        signal.signal(signal.SIGTERM, previous)
    core = CoreService(path)
    [stored] = json.loads(core.db.execute("SELECT value FROM settings WHERE key='countchecks'").fetchone()[0])
    assert "taps" not in stored and stored["reason"] in ("no_report", "clock")  # those days are long ago, or ahead
    core.close()


def test_a_result_stays_as_long_as_standard_data(site):
    tally(site, [100])
    report(site)
    settled(site)
    checks, end = CountChecks(site.core), START + 20 * M
    checks.tidy(end + 90 * D - S)
    assert len(json.loads(row(site))) == 1
    checks.tidy(end + 90 * D)
    assert row(site) == "[]"


def test_only_the_newest_results_are_kept(site, monkeypatch):
    monkeypatch.setattr(countcheck, "MAX_RESULTS", 2)
    ids = [tally(site, start=START + i * H, length=60) for i in range(4)]
    checks = CountChecks(site.core)
    checks.tidy(START + 25 * H)
    checks.start(*WALK, "person", START + 25 * H, "ann")
    checks.tidy(START + 26 * H)
    checks.tidy(START + 26 * H + H)
    assert [c["id"] for c in checks.results(START + 27 * H, SHOWN)][1:] == ids[:1:-1]


def test_the_newest_results_are_kept_also_when_all_ended_as_they_should(site, monkeypatch):
    monkeypatch.setattr(countcheck, "MAX_RESULTS", 2)
    ids = [tally(site, start=START + i * 10 * M, length=60) for i in range(3)]
    site.beats(at(5) + 5 * M, START + H)
    assert [(c["id"], c["state"]) for c in settled(site, START + H)] == [(ids[2], "done"), (ids[1], "done")]


# -- deletions ---------------------------------------------------------------------------------------------------------
AROUND = {"since": START + 5 * M, "until": START + 6 * M}


@pytest.mark.parametrize("fixed", [True, False])
@pytest.mark.parametrize("what, gone", [
    ({}, True), ({"prefix": "vision."}, True), ({"prefix": "vision.person.entered"}, True),
    ({"prefix": "vision.vehicle."}, False), ({"prefix": "sensor."}, False), ({"simulated_only": True}, False),
    ({"since": START - H, "until": START - 5 * S}, False), ({"since": START - H, "until": START - 4 * S}, True),
    ({"since": START + 20 * M + 11 * S, "until": START + H}, False),
    ({"since": START + 20 * M + 10 * S, "until": START + H}, True)])
def test_deleting_events_of_that_time_deletes_the_check(site, what, gone, fixed):
    tally(site, [100])
    report(site)
    if fixed:
        settled(site)
    span = {k: format_ts(v) for k, v in {**AROUND, **{k: v for k, v in what.items() if k in AROUND}}.items()}
    site.core.delete_events(START + 2 * H, "ann", **span, **{k: v for k, v in what.items() if k not in AROUND})
    assert (json.loads(row(site)) == []) is gone


@pytest.mark.parametrize("what, gone", [
    ({"since": START, "until": START + M}, True), ({"since": START + 19 * M}, True), ({"until": START + M}, True),
    ({"since": START + 21 * M}, False), ({"until": START - M}, False), ({"sensor": "porch"}, True),
    ({"sensor": "yard"}, False), ({"zone": "Walkway"}, True), ({"zone": "Drive"}, False),
    ({"sensor": "porch", "zone": "Walkway", **AROUND}, True), ({"sensor": "porch", "zone": "Drive"}, False)])
def test_forgetting_data_forgets_the_check(site, what, gone):
    tally(site, [100])
    what = {k: v if isinstance(v, str) else format_ts(v) for k, v in what.items()}
    n = privacy_surface.forget_count(site.core, **what)["count"]
    privacy_surface.forget(site.core, START + 2 * H, "ann", expect=n, **what)
    assert (json.loads(row(site)) == []) is gone


def test_a_check_that_runs_is_reached_by_every_range_from_its_start_on(site):
    checks, check = begun(site)
    site.core.delete_events(START + M, "ann", since=format_ts(START + H), until=format_ts(START + 2 * H))
    assert json.loads(row(site)) == []
    with pytest.raises(KeyError):
        checks.contact(check, said(60), START + 60 * S, "ann")


def test_one_whose_page_was_lost_has_an_end_and_is_not_reached_by_a_later_range(site):
    begun(site)
    CountChecks(site.core).tidy(START + 5 * M)
    site.core.delete_events(START + 3 * H, "ann", since=format_ts(START + H), until=format_ts(START + 2 * H))
    assert len(json.loads(row(site))) == 1


def test_a_simulated_check_goes_with_the_simulated_events(site):
    site.running(5, "Walkway", sensor="sim-cam", synthetic=True)
    CountChecks(site.core).start("n1", "sim-cam", "Walkway", "person", START, "ann")
    begun(site)
    site.core.delete_events(START + H, "ann", since=format_ts(START), until=format_ts(START + M), simulated_only=True)
    assert [c["sensor"] for c in json.loads(row(site))] == ["porch"]


def test_a_deletion_that_fails_leaves_the_check(site, monkeypatch):
    begun(site)
    before = row(site)
    monkeypatch.setattr(CoreService, "_audit_row", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        site.core.delete_events(START + M, "ann", since=format_ts(START), until=format_ts(START + H))
    assert row(site) == before


def test_the_taps_go_with_a_forgotten_node_and_results_stay(site):
    done = tally(site, [100])
    report(site)
    settled(site)
    later = START + 2 * H
    other = CountChecks(site.core).start("n2", "porch", "Walkway", "person", later, "ann")["id"]
    CountChecks(site.core).start(*WALK, "person", later, "ann")
    Attention(site.core).forget("n1", later + M, "ann")
    assert [c["id"] for c in json.loads(row(site))] == [done, other]


# -- what is written down ----------------------------------------------------------------------------------------------
def test_the_audit_log_names_the_person_and_the_camera_but_no_zone_and_no_count(site):
    check = tally(site, [100])
    CountChecks(site.core).delete(check, START + H, "bob")
    records = [(k, d) for _, k, d in site.core.audit_log() if k.startswith("countcheck.")]
    who = {"node": "n1", "sensor": "porch"}
    assert records == [("countcheck.started", {"by": "ann", **who}), ("countcheck.stopped", {"by": "ann", **who}),
                       ("countcheck.deleted", {"by": "bob", **who})]


def test_nothing_is_written_while_there_is_nothing_to_do(site):
    CountChecks(site.core).tidy(START)
    assert site.core.db.execute("SELECT 1 FROM settings WHERE key='countchecks'").fetchone() is None
    begun(site)
    before = site.core.db.total_changes if hasattr(site.core.db, "total_changes") else None
    CountChecks(site.core).tidy(START + S)
    assert before is None or site.core.db.total_changes == before
    assert not site.core.db.in_transaction


# -- the routes --------------------------------------------------------------------------------------------------------
PW, OWN = "correct horse battery", {"x-signalweave": "1"}


@pytest.fixture
def server(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth = str(tmp_path / "core.db"), str(tmp_path / "auth.db")
    site, now = Site(CoreService(db, node_rate=0)), datetime.now(timezone.utc)
    site.beats(now - 2 * H, now)
    site.describe(now - 10 * M, "Walkway", "Drive")
    site.describe(now - 10 * M, "Lawn", sensor="motion", vehicles=False)
    store = AuthStore(auth)
    for name, role in (("viewer", "viewer"), ("operator", "operator"), ("ann", "admin"), ("bob", "admin")):
        store.set_user(name, PW, role)
    app = create_app(db, auth, secure_cookie=False)

    def client(name):
        c = TestClient(app, base_url="http://localhost")
        assert c.post("/api/login", json={"username": name, "password": PW}, headers=OWN).status_code == 200
        c.headers.update(OWN)
        return c
    yield site, client
    site.core.close()


ASK = {"node": "n1", "sensor": "porch", "zone": "Walkway", "kind": "person"}


def test_a_check_over_the_routes(server):
    site, client = server
    ann, bob, operator = client("ann"), client("bob"), client("operator")
    out = ann.post("/api/countchecks", json=ASK)
    assert out.status_code == 200 and set(out.json()) == {"id", "started"}
    assert re.fullmatch(r"[0-9a-f]{12}", out.json()["id"])
    url, started = f"/api/countchecks/{out.json()['id']}", parse_ts(out.json()["started"])
    assert ann.post("/api/countchecks", json={**ASK, "kind": "vehicle"}).status_code == 409

    def elapsed():
        return round((datetime.now(timezone.utc) - started) / timedelta(milliseconds=1))
    assert bob.post(f"{url}/taps", json={"elapsed_ms": elapsed()}).status_code == 403
    assert ann.post(f"{url}/taps", json={"elapsed_ms": elapsed(), "taps": [{"n": 1, "at_ms": 0}]}).json() == \
        {"state": "running", "taken": True, "passes": 1}
    assert ann.post(f"{url}/taps", json={"elapsed_ms": elapsed() + 60_000}).json()["taken"] is False
    assert ann.post(f"{url}/taps", json={"elapsed_ms": -1}).status_code == 422
    answer = operator.get("/api/countchecks").json()
    assert [(c["state"], c["passes"], c["by"]) for c in answer["checks"]] == [("running", 1, "ann")]
    assert "5 seconds before to 10 seconds after" in answer["note"]
    assert ann.post(f"{url}/stop", json={"elapsed_ms": elapsed()}).json()["state"] == "settling"
    assert bob.delete(url).json() == {"deleted": True}
    assert bob.delete(url).status_code == ann.post(f"{url}/taps", json={"elapsed_ms": 1}).status_code == \
        ann.post(f"{url}/stop", json={}).status_code == 404
    assert operator.get("/api/countchecks").json()["checks"] == []


@pytest.mark.parametrize("change, code", [
    ({"zone": "Nowhere"}, 404), ({"zone": "Lawn"}, 404), ({"sensor": "nothing"}, 404), ({"node": "n9"}, 404),
    ({"zone": None}, 422), ({"kind": "motion"}, 422), ({"kind": ["person"]}, 422), ({"kind": None}, 422),
    ({"sensor": 5}, 422), ({"sensor": "motion", "zone": "Lawn"}, 409),
    ({"sensor": "motion", "zone": "Lawn", "kind": "vehicle"}, 409)])
def test_a_check_that_cannot_be_made_is_refused(server, change, code):
    site, client = server
    assert client("ann").post("/api/countchecks", json={**ASK, **change}).status_code == code
    assert site.core.db.execute("SELECT 1 FROM settings WHERE key='countchecks'").fetchone() is None


def test_who_may_do_what(server):
    _, client = server
    ann = client("ann")
    check = ann.post("/api/countchecks", json=ASK).json()["id"]
    assert client("viewer").get("/api/countchecks").status_code == 403
    for name in ("viewer", "operator"):
        c = client(name)
        said = [c.post("/api/countchecks", json=ASK), c.delete(f"/api/countchecks/{check}"),
                *(c.post(f"/api/countchecks/{check}/{what}", json={}) for what in ("taps", "stop"))]
        assert [r.status_code for r in said] == [403] * 4
    assert client("operator").get("/api/countchecks").status_code == 200


# -- lines (ADR-0038): one way of one line -----------------------------------------------------------------------------
GATE, TURNED = [0.1, 0.6, 0.9, 0.6], [0.9, 0.6, 0.1, 0.6]
LINES_SHOWN = {("n1", "porch"): ["Gate"]}


def lines(site, when, points=GATE, *, name="Gate"):
    """The camera's whole description, with its zones and one line, or (`points` None) with none."""
    site.describe(when, "Walkway", "Drive")
    site.put("sensor.lines", when, {"count": 1 if points else 0})
    if points:
        site.put("sensor.lines", when, {"points": points}, zone=name)


def at_line(site, second, way="in", kind="person", line="Gate"):
    site.put(f"vision.{kind}.crossed_{way}", START + second * S, {}, zone=line)


def tally_line(site, taps, way="in", kind="person"):
    checks = CountChecks(site.core)
    check = checks.start("n1", "porch", "Gate", kind, START, "ann", way)["id"]
    checks.stop(check, said(100, taps), START + 100 * S, "ann")
    return check


def line_results(site, now=START + 30 * M):
    CountChecks(site.core).tidy(now)
    return CountChecks(site.core).results(now, SHOWN, LINES_SHOWN)


@pytest.fixture
def gate(site):
    lines(site, at(1))
    site.look(5)
    return site


def test_a_line_is_compared_with_its_passages_of_the_chosen_way(gate):
    check = tally_line(gate, [20, 40, 60])
    at_line(gate, 21)
    at_line(gate, 41, "out")  # counted the wrong way round: a miss
    at_line(gate, 61)
    at_line(gate, 80)  # nobody tapped
    at_line(gate, 81, "out")  # the other way is not this check's
    at_line(gate, 82, kind="vehicle")
    at_line(gate, 83, line="Back")
    person(gate, 84)  # a visit to a zone is no passage
    report(gate)
    [got] = line_results(gate)
    assert (got["id"], got["line"], got["way"], got["state"]) == (check, "Gate", "in", "done") and "zone" not in got
    assert (got["passes"], got["hits"], got["misses"], got["false"]) == (3, 2, 1, 1)


def test_the_way_out_is_a_check_of_its_own_and_two_can_run_at_one_line(gate):
    checks = CountChecks(gate.core)
    checks.start("n1", "porch", "Gate", "person", START, "ann", "in")
    checks.start("n1", "porch", "Gate", "person", START, "bob", "out")
    with pytest.raises(Busy, match="at this line"):
        checks.start("n1", "porch", "Gate", "vehicle", START, "cleo", "out")


def test_each_passage_counts_also_of_one_who_comes_again(gate):
    tally_line(gate, [20, 60], "out")
    at_line(gate, 21, "out")
    at_line(gate, 61, "out")
    report(gate)
    [got] = line_results(gate)
    assert (got["hits"], got["misses"], got["false"]) == (2, 0, 0)


@pytest.mark.parametrize("points", [TURNED, [0.1, 0.5, 0.9, 0.5], None])
def test_a_line_that_was_turned_moved_or_taken_away_during_the_check_gives_no_result(gate, points):
    tally_line(gate, [20])
    lines(gate, START + 50 * S, points)
    report(gate)
    CountChecks(gate.core).tidy(START + 30 * M)
    [got] = json.loads(row(gate))
    assert got["reason"] == "redrawn" and "taps" not in got


def test_a_result_says_that_the_line_was_turned_since_and_is_listed_only_while_it_is_reported(gate):
    tally_line(gate, [20])
    at_line(gate, 21)
    report(gate)
    assert line_results(gate)[0]["redrawn"] is None
    lines(gate, START + H, TURNED)
    gate.beats(START + H, START + 2 * H)
    gate.look(START + 90 * M)
    assert line_results(gate, START + 90 * M)[0]["redrawn"] == format_ts(START + H)
    checks = CountChecks(gate.core)
    assert checks.results(START + 90 * M, {("n1", "porch"): ["Gate"]}) == []  # it is no zone
    assert checks.results(START + 90 * M, SHOWN, {}) == []


@pytest.mark.parametrize("what, gone", [
    ({"prefix": "vision.person."}, True), ({"prefix": "vision.person.crossed_in"}, True),
    ({"prefix": "vision.person.crossed_out"}, False), ({"prefix": "vision.person.entered"}, False),
    ({"prefix": "vision.vehicle."}, False)])
def test_deleting_the_passages_deletes_the_check_of_the_line(gate, what, gone):
    tally_line(gate, [20])
    report(gate)
    line_results(gate)
    gate.core.delete_events(START + H, "ann", since=format_ts(START - H), until=format_ts(START + H), **what)
    assert (line_results(gate, START + H) == []) is gone


def test_a_record_of_a_line_has_no_zone_so_that_an_older_server_cannot_take_it_for_one(gate):
    tally_line(gate, [20])
    [stored] = json.loads(row(gate))
    assert stored["line"] == "Gate" and "zone" not in stored  # which a server from before asks of every record


@pytest.mark.parametrize("change", [{"way": "over"}, {"way": None}, {"kind": "package"}, {"line": 7}])
def test_a_record_of_a_line_that_cannot_be_read_goes(gate, change):
    tally_line(gate, [20])
    [stored] = json.loads(row(gate))
    gate.core.db.execute(gate.core.storage.upsert_setting_sql, ("countchecks", json.dumps([{**stored, **change}])))
    CountChecks(gate.core).tidy(START + 101 * S)
    assert json.loads(row(gate)) == []


LINE_ASK = {"node": "n1", "sensor": "porch", "line": "Gate", "way": "in", "kind": "person"}


@pytest.fixture
def server_with_line(server):
    site, client = server
    now = datetime.now(timezone.utc)
    lines(site, now - 5 * M)
    return site, client


def test_a_check_of_a_line_over_the_routes(server_with_line):
    _, client = server_with_line
    ann, operator = client("ann"), client("operator")
    assert operator.post("/api/countchecks", json=LINE_ASK).status_code == 403
    assert client("viewer").get("/api/countchecks").status_code == 403
    out = ann.post("/api/countchecks", json=LINE_ASK)
    assert out.status_code == 200, out.text
    [got] = operator.get("/api/countchecks").json()["checks"]
    assert (got["line"], got["way"], got["state"]) == ("Gate", "in", "running") and "zone" not in got


@pytest.mark.parametrize("change, code", [
    ({"line": "Walkway"}, 404), ({"line": "Nowhere"}, 404), ({"line": None}, 422), ({"way": "both"}, 422),
    ({"way": None}, 422), ({"kind": "package"}, 422), ({"zone": "Walkway"}, 422)])
def test_a_check_of_a_line_that_cannot_be_made_is_refused(server_with_line, change, code):
    site, client = server_with_line
    assert client("ann").post("/api/countchecks", json={**LINE_ASK, **change}).status_code == code
    assert site.core.db.execute("SELECT 1 FROM settings WHERE key='countchecks'").fetchone() is None


def test_a_line_is_no_zone_and_a_zone_has_no_way(server_with_line):
    _, client = server_with_line
    ann = client("ann")
    assert ann.post("/api/countchecks", json={**ASK, "zone": "Gate"}).status_code == 404
    assert ann.post("/api/countchecks", json={**ASK, "way": "in"}).status_code == 422
