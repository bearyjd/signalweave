"""What core makes of a camera that says its view is blocked, too dark or moved (ADR-0035): notes beside the counts and
advisories, and never another count, state or time. Everything here is made up."""
import csv
import io
import json
import random
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from coverage_site import T0, VEHICLES, D, H, M, Site, at, stamp
from signalweave_analytics import view_lines
from signalweave_analytics.spans import Spans, ViewReport, noted
from signalweave_core import advisories, cameras, checklist, privacy_surface
from signalweave_core.alertrules import AlertRules
from signalweave_core.arrivals import periods, totals
from signalweave_core.attention import Attention
from signalweave_core.coverage import Scope, coverage
from signalweave_core.nodecare import timeline
from signalweave_core.storagewatch import attention
from signalweave_core.walktest import WalkTests
from signalweave_events import make_event
from signalweave_events import privacy as policy

UTC = timezone.utc
WHOLE = Spans([(T0 - 9 * D, T0 + 99 * D)])


@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


def say(site, when, view, lasted=0, learned=None, **kw):
    """`lasted` in minutes."""
    more = {"learned": learned} if learned else {}
    site.put("sensor.view", when, {"view": view, "for_s": lasted * 60, **more}, **kw)


def hourly(site, first, last, view, since=None, **kw):
    for h in range(first, last):
        say(site, h, view, (h - (first if since is None else since)) * 60, **kw)


def notes(got):
    """Hours after T0."""
    return [((n["from"], n["to"]), n["what"], [s["sensor_id"] for s in n["sensors"]]) for n in got["notes"]]


def span(a, b):
    from signalweave_events import format_ts
    return format_ts(at(a)), format_ts(at(b))


def camera(site, last=24, *, zones=("Drive",), **kw):
    site.beats(0, last, started=True, **kw)
    for h in range(0, int(last)):
        site.describe(h, *zones, **kw)
    site.look(last)


def blocked_day(site, **kw):
    """Blocked from 9:50 to 15:28, as it is told at 10:00 and 15:30."""
    camera(site, **kw)
    hourly(site, 0, 10, "ok")
    say(site, 10, "blocked", 10)
    hourly(site, 11, 16, "blocked", 10 - 1 / 6)
    say(site, 15.5, "ok", 2)
    hourly(site, 16, 24, "ok", 15.5)


# -- the type ---------------------------------------------------------------------------------------------------------
def test_the_event_type_is_closed():
    def refused(meta):
        e = make_event(sensor_id="s", node_id="n", event_type="sensor.view", when=T0, adapter="camera", metadata=meta)
        return policy.violation(e.to_dict())

    for view in ("ok", "learning", "not_checked", "dark", "blocked", "moved", "other_view"):
        assert refused({"view": view, "for_s": 60}) is None
    assert refused({"view": "ok", "learned": "person"}) is None and refused({"view": "ok", "learned": "start"}) is None
    for bad in ({}, {"for_s": 1}, {"view": "covered"}, {"view": "ok", "shift": 3}, {"view": "ok", "learned": "Ann"},
                {"view": "ok", "for_s": "long"}, {"view": True}, {"view": "ok", "score": 0.4}):
        assert refused(bad) == "unregistered_metadata"


# -- the pure part ----------------------------------------------------------------------------------------------------
def run(reports, watched=WHOLE):
    return {what: [((a - T0) / M, (b - T0) / M) for a, b in spans] for what, spans in noted(
        [ViewReport(T0 + m * M, view, lasted * M) for m, view, lasted in reports], watched).items()}


def test_a_report_speaks_until_the_next_but_not_for_long():
    assert run([(100, "blocked", 10)]) == {"blocked": [(90, 175)]}
    assert run([(100, "blocked", 10), (160, "blocked", 70), (170, "ok", 2)]) == {"blocked": [(90, 168)]}
    assert run([(100, "blocked", 10), (300, "blocked", 5)]) == {"blocked": [(90, 175), (295, 375)]}
    assert run([(100, "blocked", 10), (130, "ok", 60)]) == {"blocked": [(90, 100)]}, "never before it was said"
    assert run([(100, "moved", 10), (130, "dark", 10)]) == {"moved": [(90, 120)], "dark": [(120, 205)]}
    assert run([(5, "ok", 1), (9, "learning", 0), (11, "not_checked", 0)]) == {} == run([])


def test_a_report_reaches_back_a_day_and_no_further():
    assert run([(2000, "other_view", 5000)]) == {"other_view": [(560, 2075)]}


def test_only_time_that_was_watched_is_noted():
    watched = Spans([(T0, T0 + 95 * M), (T0 + 120 * M, T0 + 130 * M)])
    assert run([(100, "blocked", 10)], watched) == {"blocked": [(90, 95), (120, 130)]}
    assert run([(100, "blocked", 10)], Spans([(T0, T0 + 90 * M)])) == {}
    assert run([(100, "blocked", 10)], Spans([(T0 + 95 * M, T0 + 95 * M)])) == {}, "a moment is no time"


# -- beside the counts ------------------------------------------------------------------------------------------------
def without(answer):
    return {k: v for k, v in answer.items() if k not in ("notes", "notes_more")}


def test_a_note_changes_nothing_else():
    plain, blocked = Site(), Site()
    camera(plain)
    blocked_day(blocked)
    for s in (plain, blocked):
        s.car(12, "Drive")
        s.look(24)
    a, b = (s.ask(0, 24) for s in (plain, blocked))
    assert notes(b.as_json()) == [(span(10 - 1 / 6, 15.5 - 2 / 60), "blocked", ["porch"])]
    assert without(a.as_json()) == without(b.as_json()) and a.as_json()["notes"] == [] and a.site == b.site
    assert b.as_json()["state"] == "watched"
    hours = [(h, at(h), at(h + 1)) for h in range(24)]
    assert a.left_out(hours) == b.left_out(hours)


def test_the_order_in_which_the_reports_come_does_not_matter(site):
    blocked_day(site)
    want = site.ask(0, 24).as_json()
    rows = [json.loads(b) for b, in site.core.db.execute("SELECT body FROM events WHERE event_type='sensor.view'")]
    site.core.db.execute("DELETE FROM events WHERE event_type='sensor.view'")
    site.core.db.commit()
    random.Random(3).shuffle(rows)
    for e in rows:
        assert site.core.ingest(json.dumps(e), at(24)) == "accepted"
    assert site.ask(0, 24).as_json() == want


def test_the_answer_does_not_depend_on_where_the_period_is_cut(site):
    blocked_day(site)
    for a, b, want in ((0, 10, (10 - 1 / 6, 10)), (9.9, 9.95, (9.9, 9.95)), (12, 13, (12, 13)),
                       (15.3, 24, (15.3, 15.5 - 1 / 30)), (15.47, 24, None), (0, 9, None)):
        got = notes(site.ask(a, b, 24).as_json())
        assert got == ([(span(*want), "blocked", ["porch"])] if want else []), (a, b)


def test_a_view_that_took_a_day_to_tell_is_noted_in_the_day_before(site):
    camera(site, 48)
    hourly(site, 0, 40, "ok")
    say(site, 40, "other_view", 24 * 60)
    assert notes(site.ask(10, 24, 48).as_json()) == [(span(16, 24), "other_view", ["porch"])]


def test_time_that_was_not_watched_has_no_note_and_its_reason_stays(site):
    site.beats(0, 11, started=True)
    site.health(11.05, "failed")
    site.beats(13, 24, started=True)
    for h in range(24):
        site.describe(h, "Drive")
    site.look(24)
    say(site, 10, "blocked", 0)
    say(site, 11, "blocked", 60)
    say(site, 13.1, "blocked", 186)
    got = site.ask(0, 24).as_json()
    assert [n[0] for n in notes(got)] == [span(13, 13.1 + 1.25), span(10, 11)]
    assert "failed" in {g["reason"] for g in got["gaps"]}


def test_a_clock_that_was_wrong_gives_no_note(site):
    site.beats(0, 5, started=True)
    site.describe(0, "Drive")
    site.beats(6, 8, started=True, off=-3.0)
    say(site, 4, "blocked", 0, came=7)
    site.look(8)
    got = site.ask(0, 8).as_json()
    unsure = [(g["from"], g["to"]) for g in got["gaps"] if g["reason"] == "clock"]
    assert unsure and not any(a < n[0][1] and n[0][0] < b for n in notes(got) for a, b in unsure)


def test_two_cameras_share_a_note_and_each_zone_has_those_of_its_own(site):
    camera(site, zones=("Drive",))
    camera(site, zones=("Garden",), sensor="yard")
    for sensor in ("porch", "yard"):
        say(site, 10, "blocked", 0, sensor=sensor)
        say(site, 11, "ok", 0, sensor=sensor)
    say(site, 14, "dark", 0, sensor="yard")
    got = site.ask(0, 24)
    assert notes(got.as_json()) == [(span(14, 15.25), "dark", ["yard"]), (span(10, 11), "blocked", ["porch", "yard"])]
    assert [n.what for n in got.notes_in("Drive")] == ["blocked"] and [n.sensors for n in got.notes_in("Garden")] == [
        (("n1", "yard"),)] * 2
    assert got.notes_in(None) == got.notes
    assert [n["what"] for n in site.ask(0, 24, zone="Drive").as_json()["notes"]] == ["blocked"]
    assert site.ask(0, 24).as_json(limit=1)["notes_more"] == 1


def test_several_questions_together_keep_the_notes(site):
    camera(site, zones=("Drive",))
    camera(site, zones=("Garden",), sensor="yard")
    for sensor in ("porch", "yard"):
        say(site, 10, "blocked", 0, sensor=sensor)
    scopes = [Scope(VEHICLES, zone=z) for z in ("Drive", "Garden", "Drive")]
    got = coverage(site.core, at(0), at(24), at(24), *scopes)
    assert notes(got.as_json()) == [(span(10, 11.25), "blocked", ["porch", "yard"])]


def test_a_removed_camera_keeps_its_notes_up_to_its_removal(site):
    site.beats(0, 12, started=True)
    site.describe(0, "Drive")
    site.look(1)
    say(site, 10, "blocked", 0)
    say(site, 11, "blocked", 60)
    site.look(12)
    cameras.remove(site.core, "n1", "porch", at(12), at(30), "admin")
    assert notes(site.ask(0, 24, 30).as_json()) == [(span(10, 12), "blocked", ["porch"])]


def test_a_simulated_report_says_nothing_of_the_real_camera(site):
    camera(site)
    say(site, 10, "blocked", 0, synthetic=True)
    assert site.ask(0, 24).as_json()["notes"] == []


# -- what counts as somebody's word that the view is right ------------------------------------------------------------
@pytest.mark.parametrize("before,taken", [
    ([(10, "moved")], 10), ([(10, "other_view")], 10), ([(10, "ok")], None), ([], None),
    ([(10, "blocked")], 10),  # maybe still covered: the restart ended note and advisory, so this says it
    ([(9, "blocked"), (10, "ok")], None),
    ([(9, "moved"), (10, "ok")], None),
    ([(10, "moved"), (11, "learning"), (12, "dark"), (14, "not_checked")], 10)])
@pytest.mark.parametrize("learned", ["start", "person"])
def test_a_moved_or_blocked_view_that_was_taken_as_right_is_a_change(site, before, taken, learned):
    camera(site)
    for h, view in before:
        say(site, h, view)
    say(site, 16, "ok", 0, learned)
    say(site, 17, "ok", 60)
    want = [{"at": span(16, 16)[0], "after": span(10, 10)[0], "node_id": "n1", "sensor_id": "porch",
             "what": "view_taken", "zone": None}] if taken else []
    assert [c for c in site.ask(5, 24).as_json()["changes"] if c["what"] == "view_taken"] == want
    assert [c for c in site.ask(17, 24).as_json()["changes"] if c["what"] == "view_taken"] == []
    zones = tuple(AlertRules(site.core).zones_shown(at(24)))
    assert "view_taken" not in json.dumps(site.ask(5, 24, viewer_zones=zones).as_json())


def test_when_a_view_was_taken_as_right_belongs_to_one_period_and_never_to_a_wrong_clock(site):
    camera(site)
    say(site, 10, "moved")
    say(site, 16, "ok", 0, "person")

    def taken(a, b):
        return [c["at"] for c in site.ask(a, b, 24).as_json()["changes"] if c["what"] == "view_taken"]
    assert taken(16, 24) == taken(15, 24) == [stamp(16)] and taken(10, 16) == []


def test_a_camera_that_was_dark_for_days_is_still_known_to_have_been_moved(site):
    camera(site, 9 * 24)
    say(site, 24, "moved")
    say(site, 24 + 7 * 24, "ok", 0, "start")
    say(site, 24 + 7 * 24 + 2, "ok", 0, "error")
    said = [c for c in site.ask(24 + 7 * 24, 9 * 24).as_json()["changes"] if c["what"] == "view_taken"]
    assert [c["at"] for c in said] == [stamp(24 + 7 * 24)], "a week later, and not two hours after that"


def test_the_reports_of_a_camera_are_read_once_however_often_it_was_started(site):
    camera(site, 48)
    for h in range(48):
        say(site, h, "ok", 0, "start")
    reads, sees = [], site.core.view_reports
    site.core.view_reports = lambda *a, **kw: reads.append(a) or sees(*a, **kw)
    site.ask(0, 48)
    assert len(reads) == 1


@pytest.mark.parametrize("edge,taken", [("from", False), ("to", True)])
def test_a_view_taken_as_right_by_a_wrong_clock_is_no_change(site, edge, taken):
    site.beats(0, 5, started=True)
    site.describe(0, "Drive")
    site.beats(6, 8, started=True, off=-3.0)
    site.beats(8.5, 12, started=True)
    site.look(12)
    gap = next(g for g in site.ask(0, 12).as_json()["gaps"] if g["reason"] == "clock")
    say(site, 0.5, "moved")
    say(site, datetime.fromisoformat(gap[edge].replace("Z", "+00:00")), "ok", 0, "person", came=12)
    assert [c["at"] for c in site.ask(0, 12).as_json()["changes"] if c["what"] == "view_taken"] == [gap[edge]] * taken


# -- viewers ----------------------------------------------------------------------------------------------------------
def test_a_viewer_reads_a_note_only_of_a_camera_that_shows_them_a_zone(site):
    camera(site, zones=("Drive",))
    camera(site, zones=(), sensor="hidden")
    for sensor in ("porch", "hidden"):
        say(site, 10, "blocked", 0, sensor=sensor)
        say(site, 20, "moved", 0, sensor=sensor)
    zones = tuple(AlertRules(site.core).zones_shown(at(24)))
    got = site.ask(0, 24, viewer_zones=zones)
    assert {tuple(n[2]) for n in notes(got.as_json())} == {("porch",)} and len(got.notes) == 2
    assert {tuple(n[2]) for n in notes(site.ask(0, 24).as_json())} == {("hidden", "porch")}
    assert [n.what for n in got.notes_in("Drive")] == ["moved", "blocked"] and got.notes_in("Garden") == []


def test_a_viewer_is_told_the_same_whether_a_camera_hides_all_its_zones_or_was_never_blocked():
    told = []
    for blocked in (False, True):
        s = Site()
        camera(s, zones=("Drive",))
        camera(s, zones=(), sensor="other")
        if blocked:
            say(s, 10, "blocked", 0, sensor="other")
            say(s, 23.9, "moved", 10, sensor="other")
        zones = tuple(AlertRules(s.core).zones_shown(at(24)))
        days = periods(date(2026, 12, 1), date(2026, 12, 2), "day", at(24), UTC)
        rows = totals(s.core, days, at(24), UTC, False, zones)
        out = advisories.for_viewer(advisories.views(s.core, set(), set(), at(24)), zones)
        strip = timeline(s.core, at(24), exclude=cameras.OPERATOR_TYPES, zones=zones)
        status = s.core.sensor_status(at(24), exclude=cameras.OPERATOR_TYPES, zones=zones)
        told.append(json.dumps([s.ask(0, 24, viewer_zones=zones).as_json(), rows, out, strip, status], default=str))
        s.core.close()
    assert told[0] == told[1]


# -- needs attention --------------------------------------------------------------------------------------------------
def advised(site, now, quiet=(), resting=()):
    found = advisories.views(site.core, set(quiet), set(resting), at(now))
    return [(a["node"], a["sensor"], a["cause"]) for a in found]


@pytest.mark.parametrize("view,cause", [
    ("blocked", "view_blocked"), ("moved", "view_moved"), ("other_view", "view_moved"), ("dark", None),
    ("ok", None), ("learning", None), ("not_checked", None)])
def test_the_newest_report_makes_an_advisory(site, view, cause):
    camera(site)
    say(site, 22.8, "blocked")
    say(site, 23.5, view, 10)
    assert advised(site, 24) == ([("n1", "porch", cause)] if cause else [])
    assert advised(site, 24, quiet=["n1"]) == advised(site, 24, resting=[("n1", "porch")]) == []


def test_a_report_that_comes_late_does_not_take_the_place_of_a_newer_one(site):
    camera(site)
    say(site, 23.8, "moved", 10)
    say(site, 23.5, "ok")
    assert advised(site, 24) == [("n1", "porch", "view_moved")]
    say(site, 23.9, "ok")
    assert advised(site, 24) == []


def test_an_advisory_goes_after_75_minutes_and_with_the_camera(site):
    camera(site, 23)
    say(site, 23, "moved", 10)
    assert advised(site, 24.24) and not advised(site, 24.26)
    site.health(23.5, "disabled")
    assert not advised(site, 23.6)
    site.health(23.7)
    assert advised(site, 23.8)
    site.health(23.9, "failed")
    assert not advised(site, 24), "its own problem is on the list"


def test_an_advisory_ends_when_the_camera_is_started_again(site):
    """Its checks may be switched off now, and then no report would end it."""
    camera(site)
    site.health(23.4, started=True)
    say(site, 23.5, "blocked", 10)
    assert advised(site, 23.6), "a start before the report ends nothing"
    site.health(23.7)
    assert advised(site, 23.8)
    site.health(23.85, started=True)
    site.health(23.9)
    assert not advised(site, 23.95)
    say(site, 24.1, "blocked", 0)
    assert advised(site, 24.2)


def test_a_report_that_came_late_is_no_news(site):
    camera(site)
    say(site, 20, "moved", 10, came=23.9)
    assert not advised(site, 24)
    say(site, 23.95, "moved", 10, came=23.9)  # by a node whose clock is ahead
    assert advised(site, 23.9 + 1.25) and advised(site, 23.91 + 1.25) == []


def test_a_camera_that_is_on_no_list_yet_has_its_advisory(site):
    site.health(23.5)
    say(site, 23.9, "moved", 10)
    assert cameras.load(site.core) is None and advised(site, 24) == [("n1", "porch", "view_moved")]


@pytest.mark.parametrize("reports,said", [
    ([(23.5, 23.5, "ok"), (23.2, 23.8, "blocked")], []),  # that one was kept back, and says what was before
    ([(23.2, 23.8, "blocked"), (23.5, 23.81, "ok")], []),
    ([(23.5, 23.5, "blocked"), (23.5, 23.5, "ok")], [])])
def test_the_report_that_was_sent_last_makes_the_advisory(site, reports, said):
    camera(site)
    for sent, came, view in reports:
        say(site, sent, view, came=came)
    assert [a["cause"] for a in advisories.views(site.core, set(), set(), at(24))] == said


def test_the_id_of_an_advisory_is_like_the_others_and_stays(site):
    camera(site)
    say(site, 23.9, "moved", 10)
    ((a,), (b,)) = (advisories.views(site.core, set(), set(), at(h)) for h in (24, 24.5))
    assert a == b and len(a["id"]) == len(advisories.alert_delivery((3, "timeout"))[0]["id"])


def test_which_advisories_a_viewer_is_given():
    def item(cause, node=None, sensor=None):
        return {"cause": cause, "node": node, "sensor": sensor}

    server, mine, other, lost = (item("server_storage"), item("view_moved", "n1", "porch"),
                                 item("view_moved", "n1", "hidden"), item("events_lost", "n1"))
    assert advisories.for_viewer([server, mine, other, lost], [("n1", "porch", "Drive")]) == [server, mine]
    assert advisories.for_viewer([server, mine, other, lost], []) == [server]


def test_two_cameras_of_a_node_have_their_own_advisory_and_no_alert(site):
    camera(site)
    camera(site, sensor="yard")
    for sensor in ("porch", "yard"):
        say(site, 23.9, "blocked", 10, sensor=sensor)
    now = at(24)
    report, fault = attention(site.core, now)
    items = [a for a in advisories.standing(site.core, report, Attention(site.core).silent_nodes(), fault, now, 0)
             if a["cause"] == "view_blocked"]
    assert [a["sensor"] for a in items] == ["porch", "yard"] and len({a["id"] for a in items}) == 2
    assert all(a["severity"] == "warning" and a["experimental"] for a in items)
    assert not [i for g in report["nodes"] for i in g["issues"]], "it is no problem of the list, so no alert says it"


# -- the other places -------------------------------------------------------------------------------------------------
def test_the_report_has_a_last_column(site):
    from signalweave_api.exporting import REPORT_COLUMNS, report_csv
    camera(site, 48, zones=("Drive",))
    camera(site, 48, zones=("Garden",), sensor="yard")
    say(site, 10, "blocked", 0)
    say(site, 20, "dark", 0)
    say(site, 23, "dark", 0, sensor="yard")
    rows = totals(site.core, periods(date(2026, 12, 1), date(2026, 12, 3), "day", at(48), UTC), at(48), UTC, False)
    assert {(r["period"][-2:], r["zone"]): r["view_notes"] for r in rows} == {
        ("01", None): ["blocked", "dark"], ("01", "Drive"): ["blocked", "dark"], ("01", "Garden"): ["dark"],
        ("02", None): ["dark"], ("02", "Drive"): [], ("02", "Garden"): ["dark"]}
    assert REPORT_COLUMNS[-1] == "view_notes"
    table = list(csv.reader(io.StringIO(report_csv(rows, "now"))))
    # after it comes only the column of what nodes lost
    assert table[0][-2:] == ["view_notes", "node_losses"] and table[1][-2] == "blocked;dark"
    assert all(r["state"] == "watched" for r in rows if r["period"].endswith("01"))


def test_the_export_has_rows_for_it(site):
    from signalweave_api.exporting import coverage_rows
    blocked_day(site)
    rows = coverage_rows(site.ask(0, 24).as_json(limit=None), {}, UTC)
    rows = [r for r in rows if r["event_type"] == "coverage.note"]
    a, b = span(10 - 1 / 6, 15.5 - 2 / 60)
    assert [(r["timestamp"], r["node_id"], r["sensor_id"], r["metadata"]) for r in rows] == [
        (a, "n1", "porch", {"until": b, "what": "blocked"})]


def test_the_digest_has_one_line_and_one_for_the_dark(site):
    assert view_lines([], UTC) == []
    camera(site)
    for h in (3, 6, 9, 12):
        say(site, h, "blocked", 0)
        say(site, h + 1, "ok", 0)
    (line,) = view_lines(site.ask(0, 24).notes, UTC)
    assert len(site.ask(0, 24).notes) == 4 and " more" not in view_lines(site.ask(0, 24).notes[:3], UTC)[0]
    assert line.startswith(
        "Views that may not have been right, so that counts may be wrong: n1/porch blocked or turned to a plain view "
        "from 2026-12-01T12:00:00Z to 2026-12-01T13:00:00Z; ") and line.endswith("; and 1 more.")
    say(site, 20, "dark", 0)
    say(site, 21, "ok", 0)
    got = view_lines(site.ask(0, 24).notes, UTC)
    assert got == [line, "Too dark for a camera to see: n1/porch from 2026-12-01T20:00:00Z to 2026-12-01T21:00:00Z."]
    assert view_lines(site.ask(20, 21).notes, UTC) == got[1:], "for a yard that is dark every night no other words"
    assert [x.split(":")[0].endswith("(to the hour)") for x in view_lines(
        site.ask(0, 24).notes, UTC, by_hour=True)] == [True, True]


def test_a_walk_test_says_it_beside_its_result(site):
    camera(site, 23)
    say(site, 22.9, "blocked", 10)
    tests = WalkTests(site.core)
    tests.start("n1", "porch", ["Drive"], at(23), "admin")
    site.beats(23 + 1 / 12, 23.25)
    (got,) = tests.results(at(23.2), {("n1", "porch"): ["Drive"]})
    assert got["view"] == ["The view of the camera looked blocked, or was turned to something plain."]
    assert got["zones"][0]["text"] == "Not seen yet"
    (got,) = tests.results(at(23.2), {("n1", "porch"): []})
    assert got["view"] == [], "of a camera whose zones are not shown, nothing"


# -- what it does not count as ----------------------------------------------------------------------------------------
def test_a_view_report_is_no_sign_of_life(site):
    site.beats(0, 1, started=True)
    for m in range(0, 180, 10):
        say(site, 1 + m / 60, "ok", 0)
    assert site.core.sensor_status(at(4))["porch"]["stale"] is True
    site.look(4)
    assert site.ask(0, 4).as_json()["now"] == "unknown"


def test_a_view_report_alone_is_no_camera_and_no_reading(site):
    site.beats(0, 1, sensor="thing")
    say(site, 1, "ok", 0, sensor="thing")
    assert cameras.kind(site.core, "n1", "thing", False) == "unknown"


def views_kept(site):
    return site.core.db.execute("SELECT COUNT(*) FROM events WHERE event_type='sensor.view'").fetchone()[0]


@pytest.mark.parametrize("which", [{}, {"sensor": "porch"}])
def test_forget_takes_it_and_the_notes_of_that_time(site, which):
    blocked_day(site)
    site.car(3, "Drive")
    crit = {"since": stamp(0), "until": stamp(23), **which}
    n = privacy_surface.forget_count(site.core, **crit)["count"]
    assert n == 25, "the car and 24 reports"
    privacy_surface.forget(site.core, at(24), "admin", expect=n, **crit)
    assert views_kept(site) == 1
    got = site.ask(0, 24, 24.1).as_json()
    assert got["notes"] == [] and "deleted" in {g["reason"] for g in got["gaps"]}
    assert site.core.sensor_status(at(24))["porch"]["stale"] is False


def test_forgetting_only_what_cameras_said_of_their_view_makes_no_time_unknown(site):
    camera(site)
    hourly(site, 0, 24, "ok")
    site.car(20, "Drive")
    before = site.ask(0, 24, 24.1).as_json()
    crit = {"since": stamp(2), "until": stamp(8)}

    def forget():
        n = privacy_surface.forget_count(site.core, **crit)["count"]
        privacy_surface.forget(site.core, at(24), "admin", expect=n, **crit)
        said = [d for _, k, d in site.core.audit_log(10) if k == "privacy.forgotten"][-1]
        return n, json.loads(said) if isinstance(said, str) else said
    n, record = forget()
    assert n == record["removed"] == 6 and record["views_only"] is True
    after = site.ask(0, 24, 24.1).as_json()
    assert after == before and after["watched_s"] == 24 * 3600
    listed = site.ask(0, 24, 24.1, types=("sensor.view",), others=True).as_json()
    assert "deleted" in {g["reason"] for g in listed["gaps"]}, "a list of just these lacks them"
    assert "views_only" not in forget()[1], "nothing was left"
    site.car(3, "Drive")
    say(site, 4, "ok")
    assert "views_only" not in forget()[1]
    assert "deleted" in {g["reason"] for g in site.ask(0, 24, 24.1).as_json()["gaps"]}


def test_a_forget_of_an_older_version_counts_as_before(site):
    camera(site)
    site.core.audit(at(24), "privacy.forgotten", {"by": "admin", "since": stamp(2), "until": stamp(8), "sensor": None,
                                                  "zone": None, "removed": 6})
    assert "deleted" in {g["reason"] for g in site.ask(0, 24, 24.1).as_json()["gaps"]}


def test_a_note_ends_where_the_camera_was_started_again(site):
    site.beats(0, 3, started=True)
    site.describe(0, "Drive")
    say(site, 2.9, "blocked", 30)
    site.beats(3.1, 5, started=True)
    site.look(5)
    whole = notes(site.ask(0, 5).as_json())
    assert [n[0] for n in whole] == [span(2.4, 3)], "until it was last heard"
    assert not site.ask(3.5, 5).notes, "also if it was started before the time asked for"


def test_forget_by_zone_says_that_it_leaves_what_names_no_zone(site):
    blocked_day(site)
    site.car(3, "Drive")
    before = views_kept(site)
    privacy_surface.forget(site.core, at(24), "admin", expect=1, zone="Drive")
    assert views_kept(site) == before
    assert privacy_surface.VIEWS_KEPT in privacy_surface.not_removed("Drive")
    assert privacy_surface.VIEWS_KEPT not in privacy_surface.not_removed(None)


def test_after_a_consent_ended_it_is_refused_and_that_says_nothing_more_of_the_camera(site):
    """As for its counts: the camera is still heard, and is not called faulty because of it."""
    c = site.core
    camera(site, 2)
    for hours in (0, 0.1):  # the consent clock wants a second reading
        privacy_surface.clock(c, at(hours), advance=True)
    privacy_surface.set_consent(c, "n1", "porch", 30, at(0.2), "ann")
    for day in (6, 12, 18, 24, 30):
        privacy_surface.clock(c, at(day * 24), advance=True)
    end = 30 * 24 + 1
    privacy_surface.consent_sweep(c, at(end))
    site.beats(end, end + 3)
    site.look(end + 3)

    def told():
        return (site.ask(end, end + 3).as_json(), c.sensor_status(at(end + 3)),
                repr(attention(c, at(end + 3))), views_kept(site))
    before = told()
    for h in range(3):
        say(site, end + h, "dark", 60, wants="rejected")
    assert told() == before and views_kept(site) == 0
    assert advisories.views(c, set(), set(), at(end + 3)) == []


def test_the_checklist_takes_it_for_no_reading():
    assert "sensor.view" not in checklist.READINGS and "vision.vehicle.entered" in checklist.READINGS


# -- by the hour, for who is not told of single events ----------------------------------------------------------------
KOLKATA = ZoneInfo("Asia/Kolkata")  # its hours begin at half past


def test_a_note_is_widened_to_whole_hours_of_the_site_and_clipped(site):
    camera(site)
    say(site, 10.4, "dark", 6)  # from 10:18
    say(site, 11.2, "ok", 0)
    say(site, 12.9, "dark", 0)
    say(site, 13.1, "ok", 0)
    asked = {"hours": UTC}
    assert notes(site.ask(0, 24, **asked).as_json()) == [(span(10, 14), "dark", ["porch"])], "they touch"
    assert notes(site.ask(0, 24, hours=KOLKATA).as_json()) == [
        (span(12.5, 13.5), "dark", ["porch"]), (span(9.5, 11.5), "dark", ["porch"])]
    assert notes(site.ask(10.5, 11.1, **asked).as_json()) == [(span(10.5, 11.1), "dark", ["porch"])]
    exact = site.ask(0, 24).as_json()
    assert notes(exact)[1][0] == span(10.3, 11.2) and "notes_by_hour" not in exact
    assert site.ask(0, 24, **asked).as_json()["notes_by_hour"] is True


def test_no_period_narrows_an_hour_down(site):
    """Who asks for one minute after the other reads the same of each minute of the hour."""
    camera(site)
    say(site, 10.4, "dark", 0)
    say(site, 10.6, "ok", 0)
    zones = tuple(AlertRules(site.core).zones_shown(at(24)))
    for asked in ({"hours": UTC}, {"viewer_zones": zones}, {"viewer_zones": zones, "hours": UTC}):
        got = [bool(site.ask(10 + m / 60, 10 + (m + 1) / 60, 24, **asked).notes) for m in range(0, 60, 7)]
        assert got == [True] * 9
        assert not site.ask(9, 10, 24, **asked).notes and not site.ask(11, 12, 24, **asked).notes
        assert site.ask(10.7, 10.8, 24, **asked).notes_in("Drive")


def test_when_a_view_was_taken_as_right_is_told_by_the_hour_too(site):
    camera(site)
    say(site, 10.4, "moved")
    say(site, 16.7, "ok", 0, "person")

    def taken(a, b):
        return [(c["at"], c["after"]) for c in site.ask(a, b, 24, hours=UTC).as_json()["changes"]
                if c["what"] == "view_taken"]
    assert taken(5, 24) == [(stamp(16), stamp(10))]
    for m in range(0, 60, 7):  # whichever minute is asked for
        assert taken(16 + m / 60, 16 + (m + 1) / 60) == [(stamp(16 + m / 60), stamp(10))]
    assert taken(15, 16) == taken(17, 18) == []
    assert [c["what"] for c in site.ask(0, 1, 24, hours=UTC).as_json()["changes"]] == ["first_report"]


# -- old and new ------------------------------------------------------------------------------------------------------
def test_an_older_core_refuses_the_report_and_counts_as_before(site, monkeypatch):
    camera(site)
    before = site.ask(0, 24).as_json()
    known = dict(policy.EVENT_TYPES)
    del known["sensor.view"]
    with monkeypatch.context() as older:
        older.setattr(policy, "EVENT_TYPES", known)
        older.setattr("signalweave_core.service.EVENT_TYPES", known)
        for h in range(24):
            say(site, h, "blocked", 0, wants="rejected")
    assert site.ask(0, 24).as_json() == before
    records = [d for _, k, d in site.core.audit_log() if k == "reject.unregistered_event_type"]
    assert len(records) == 24 and {d["event_type"] for d in records} == {"unregistered"}


def test_a_node_that_says_nothing_of_the_view_gets_no_word_about_it(site):
    camera(site)
    got = site.ask(0, 24).as_json()
    assert (got["notes"], got["notes_more"]) == ([], 0) and advised(site, 24) == []


def test_reading_a_year_of_reports(site):
    """Hourly for a year: the notes are right, and it is not read more than once for one answer."""
    camera(site, 24)
    rows, calls = [], []
    for n in range(365 * 24):
        rows.append(ViewReport(T0 + n * H, "dark" if n % 24 < 6 else "ok", timedelta(0)))
    out = noted(rows, Spans([(T0, T0 + 365 * D)]))
    assert len(out["dark"]) == 365
    say(site, 3, "blocked", 0)
    real = site.core.view_reports
    site.core.view_reports = lambda *a, **kw: calls.append(a) or real(*a, **kw)
    got = site.ask(0, 24)
    assert got.zones and got.notes_in("Drive") and got.notes and len(calls) == 1
