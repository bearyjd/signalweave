"""What the dashboard says about time that nobody watched (static/coverage.js). No page, network or clock."""
import json
import re
import shutil
import subprocess
from datetime import timezone
from pathlib import Path

import pytest
from coverage_site import Site
from signalweave_api.exporting import as_csv, coverage_rows, jsonl
from signalweave_core.coverage import FOR_VIEWERS

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apps/api/signalweave_api/static"
SCRIPTS = "".join((STATIC / name).read_text() for name in ("places.js", "names.js", "coverage.js"))
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="requires Node")

HELP = """
const assert = require("node:assert/strict");
const at = {zone: "UTC", now: Date.parse("2026-12-23T18:00:00Z")};
const cam = (sensor_id, node_id = "porch") => ({node_id, sensor_id});
const gap = (from, to, state, reason, ...sensors) => ({from, to, state, reason, sensors});
// one day, of which `no` and `ask` seconds were not watched and not known
const day = (no, ask, some, gaps, more = {}) => ({since: "2026-12-23T00:00:00Z", until: "2026-12-24T00:00:00Z",
  state: no + ask === 0 ? "watched" : no === 86400 ? "not_watched" : ask === 86400 ? "unknown" : "partly",
  length_s: 86400,
  watched_s: 86400 - no - ask, not_watched_s: no, unknown_s: ask, some_s: some, now: null, gaps, gaps_more: 0,
  sensors: [{...cam("front"), state: no === 86400 ? "not_watched" : "partly", watched_s: 86400 - no - ask}],
  changes: [], changes_from: null, losses: [], ...more});
const T = (h) => `2026-12-23T${h}:00Z`;
const front = cam("front");
"""


def node(script: str) -> str:
    done = subprocess.run(["node", "-e", SCRIPTS + HELP + script], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_length_is_never_rounded_up():
    node("""
const says = {30:"under a minute", 60:"1 min", 3599:"59 min", 3600:"1 h", 12000:"3 h 20 min", 172799:"47 h 59 min",
  172800:"2 days", 604799:"6 days 23 h"};
for (const [s, text] of Object.entries(says)) assert.equal(duration(Number(s)), text);
""")


def test_a_report_begins_with_the_days_or_weeks_that_are_over():
    node("""
assert.deepEqual(reportRange("2026-12-24", "day"), ["2026-12-17", "2026-12-24"]);
assert.deepEqual(reportRange("2026-12-24", "week"), ["2026-11-23", "2026-12-21"]);
assert.deepEqual(reportRange("2026-12-21", "week"), ["2026-11-23", "2026-12-21"]);  // a Monday
assert.deepEqual(reportRange("2026-12-27", "week"), ["2026-11-23", "2026-12-21"]);  // a Sunday
""")


def test_the_sentence_of_a_period():
    node("""
const say = (c, ...x) => sayCoverage(c, at, ...x);
assert.deepEqual(say(day(0, 0, 86400, [])), ["No gap over 15 minutes known."]);
const lost = {losses: [{node_id: "porch", lost: 40, damaged: 0}]};
assert.deepEqual(say(day(0, 0, 86400, [], lost)),
  ["No gap over 15 minutes known, but porch lost 40 events. The real number may be higher."]);
const silent = gap(T("02:10"), T("05:30"), "not_watched", "silent", front);
assert.deepEqual(say(day(12000, 0, 74400, [silent])), ["Not watched for 3 h 20 min. The real number may be higher.",
  "front sent no reports from 02:10 to 05:30."]);
assert.ok(say(day(12000, 0, 74400, [silent], lost)).at(-1).startsWith("Porch lost 40 events."));
assert.equal(say(day(12000, 3600, 70800, [silent]))[0],
  "Not watched for 3 h 20 min, and not known for 1 h. The real number may be higher.");
// another camera went on watching: it does not say that nobody was
assert.equal(say(day(12000, 3600, 86400, [silent]))[0],
  "Not every camera was watching for 3 h 20 min, and for 1 h that is not known. The real number may be higher.");
assert.equal(say(day(0, 3600, 86400, []))[0],
  "For 1 h it is not known whether every camera was watching. The real number may be higher.");
assert.equal(say(day(12000, 0, 74400, [silent]), false)[0], "No reports for 3 h 20 min. Something may be missing.");
assert.deepEqual(say(undefined), []);
assert.deepEqual(say(day(0, 0, 0, [], {length_s: 0, state: "unknown"})), []);  // a day to come
""")


def test_nothing_is_called_unwatched_unless_that_is_known_of_every_camera():
    node("""
const all = (state, reason) => gap(T("00:00"), "2026-12-24T00:00:00Z", state, reason, front);
const dead = day(86400, 0, 0, [all("not_watched", "failed")]);
assert.ok(nobody(dead));
assert.equal(whyNothing(dead), "Not known: no camera was watching.");
const mixed = {...dead, sensors: [...dead.sensors, {...cam("back"), state: "unknown", watched_s: 0}]};
assert.equal(whyNothing(mixed), "Not known whether a camera was watching.");
assert.equal(whyNothing(day(0, 86400, 0, [all("unknown", "not_heard")])), "Not known whether a camera was watching.");
assert.equal(whyNothing({...dead, sensors: []}), "Not known whether a camera was watching.");
assert.equal(whyNothing(day(86400, 0, 0, [all("not_watched", "motion_only")])),
  "Not measured: the camera could only see motion, not vehicles.");
assert.ok(!nobody(day(80000, 0, 6400, [])));
assert.ok(!nobody(undefined));
""")


def test_an_account_with_some_places_is_told_of_those():
    """ADR-0041. Whatever the cameras that are shown did."""
    node("""
const gone = {from: T("00:00"), to: "2026-12-24T00:00:00Z", state: "unknown", reason: "place_not_shown", sensors: []};
const c = day(0, 86400, 0, [gone]);
assert.equal(whyNothing(c), "Not known: a place that you were given cannot be shown now.");
assert.deepEqual(sayWatched(c, at, true), ["Not known: a place that you were given cannot be shown now.",
  "A place that you were given cannot be shown now, so nothing here is complete."]);
assert.ok(PLACES_READ.endsWith("Changes to zones are shown to operators only."));
const none = {...c, gaps: [{...gone, reason: "no_camera"}]};
assert.equal(reasonsOf(none, {...at, mine: true})[0], "No camera was known for a zone of yours in all this time.");
assert.equal(reasonsOf(none, at)[0], "No camera was set up in all this time.");
""")


def test_each_reason_has_its_words_and_a_new_one_reads_as_not_certain():
    node("""
const say = (reason, ...sensors) => reasonsOf(day(0, 7200, 79200, [gap(T("10:00"), T("12:00"), "unknown", reason,
  ...(sensors.length ? sensors : [front]))]), at)[0];
assert.equal(say("failed"), "front reported a fault from 10:00 to 12:00. Counts from then may be missing.");
assert.equal(say("off"), "front was switched off from 10:00 to 12:00.");
assert.equal(say("off", front, cam("back")), "front and back were switched off from 10:00 to 12:00.");
assert.equal(say("restarted"), "front was starting from 10:00 to 12:00.");
assert.equal(say("motion_only"), "front could only see motion, not vehicles, from 10:00 to 12:00.");
assert.equal(say("not_heard"), "Nothing more heard from front since 10:00. What it counted may still arrive.");
assert.equal(say("deleted"), "Not known from 10:00 to 12:00: data from then was deleted.");
assert.ok(say("refused").startsWith("Not known from 10:00 to 12:00: events of front were refused."));
assert.equal(say("clock"), "Not certain from 10:00 to 12:00: the clock of porch was wrong or could not be checked.");
assert.equal(say("zone_not_reported"), "Not known from 10:00 to 12:00: front did not report this zone.");
assert.equal(say("line_not_reported"), "Not known from 10:00 to 12:00: front did not report this line.");
assert.equal(say("other"), "Not certain from 10:00 to 12:00.");
assert.equal(say("constructor"), "Not certain from 10:00 to 12:00.");
// two cameras of one name are told apart
assert.equal(say("off", front, cam("front", "shed")),
  "front on porch and front on shed were switched off from 10:00 to 12:00.");
const start = (reason, ...s) => reasonsOf(day(0, 36000, 50400, [
  gap(T("00:00"), T("10:00"), "unknown", reason, ...s)]), at)[0];
assert.equal(start("expired", front), "Not known before 10:00: records from then are no longer kept.");
assert.equal(reasonsOf(day(0, 7200, 79200, [gap(T("10:00"), T("12:00"), "unknown", "expired", front)]),
  {...at, mixed: true})[0],
  "Not known from 10:00 to 12:00: some kinds of events from then are no longer kept.");
assert.equal(start("not_recorded", front), "Not known before 10:00: it was not recorded yet what front could detect.");
assert.equal(start("not_recorded"), "Not known before 10:00: it was not recorded yet which cameras there were.");
assert.equal(start("no_camera"), "No camera was set up before 10:00.");
assert.equal(start("not_heard", front), "Nothing heard from front in all this time. What it counted may still arrive.");
""")
    source = (ROOT / "apps/core/signalweave_core/coverage.py").read_text()
    said = "expired|deleted|refused|clock|zone_not_reported|line_not_reported|not_recorded"
    reasons = {*FOR_VIEWERS, *re.findall(rf'"({said})"', source)}
    node(f"for (const r of {json.dumps(sorted(reasons - {'not_heard'}))}) assert.ok(Object.hasOwn(REASONS, r), r);")


def test_many_gaps_are_one_sentence_and_the_day_is_named_if_it_is_not_today():
    node("""
const c = day(0, 0, 0, []);
const gaps = [gap("2026-12-21T23:00:00Z", "2026-12-22T01:00:00Z", "not_watched", "silent", front),
  gap("2025-12-20T03:00:00Z", "2025-12-20T04:00:00Z", "not_watched", "silent", front)];
assert.deepEqual(reasonsOf({...c, gaps}, at),
  ["front sent no reports 2 times, the last time from 21 December, 23:00 to 22 December, 01:00."]);
assert.deepEqual(reasonsOf({...c, gaps, gaps_more: 9}, at)[0].slice(0, 38), "front sent no reports at least 2 times");
assert.deepEqual(reasonsOf({...c, gaps: [gaps[1]]}, at),
  ["front sent no reports from 20 December 2025, 03:00 to 04:00."]);
assert.deepEqual(reasonsOf({...c, gaps: [gaps[0]]}, {...at, zone: "Europe/Amsterdam"}),
  ["front sent no reports from 22 December, 00:00 to 02:00."]);
""")


def test_the_time_before_the_first_camera_is_no_failure_of_one():
    node("""
const D = 86400, long = (gaps, more) => ({...day(0, 0, 0, gaps), since: "2026-09-24T18:00:00Z",
  until: "2026-12-23T18:00:00Z", length_s: 90 * D, state: "partly", ...more});
const none = gap("2026-09-24T18:00:00Z", "2026-12-03T18:00:00Z", "unknown", "no_camera");
const said = (c) => sayCoverage(c, at);
assert.deepEqual(said(long([none], {watched_s: 20 * D, some_s: 20 * D, unknown_s: 70 * D})), [
  "No gap over 15 minutes known while there was a camera.", "No camera was set up before 3 December, 18:00."]);
assert.equal(said(long([none], {watched_s: 19 * D, some_s: 19 * D, unknown_s: 71 * D}))[0],
  "Not known for 24 h. The real number may be higher.");
// the first minutes of a long period have always just expired
const edge_ = (to) => long([gap("2026-09-24T18:00:00Z", to, "unknown", "expired", front)],
  {watched_s: 90 * D - 600, some_s: 90 * D - 600, unknown_s: 600});
assert.deepEqual(said(edge_("2026-09-24T18:10:00Z")), ["No gap over 15 minutes known while there was a camera."]);
assert.equal(said(edge_("2026-09-24T20:00:00Z")).length, 2);
""")


def test_a_fault_of_the_whole_period_is_told_of_the_camera_that_had_it_and_no_other():
    node("""
const all = ["2026-12-23T00:00:00Z", "2026-12-24T00:00:00Z"], back = cam("back");
const c = day(86400, 0, 84600, [gap(T("10:00"), T("10:30"), "not_watched", "failed", back),
  gap(...all, "not_watched", "failed", front), gap(...all, "not_watched", "off", front, cam("side"))]);
assert.deepEqual(reasonsOf(c, at), ["back reported a fault from 10:00 to 10:30. Counts from then may be missing.",
  "front reported a fault in all this time. Counts from then may be missing.",
  "front and side were switched off in all this time."]);
""")


def test_a_radio_a_door_or_a_weather_station_is_not_called_a_camera():
    """`cameras` is false for a figure that is not made from cameras alone."""
    node("""
const none = (to) => gap("2026-12-23T00:00:00Z", to, "unknown", "no_camera");
const all = day(0, 86400, 0, [none("2026-12-24T00:00:00Z")], {sensors: []});
assert.deepEqual(sayCoverage(all, at, false),
  ["Not known for any of this time.", "No sensor for this was known in all this time."]);
assert.equal(sayCoverage(all, at)[1], "No camera was set up in all this time.");
const late = day(0, 36000, 50400, [none(T("10:00"))]);
assert.deepEqual(sayCoverage(late, at, false),
  ["No gap over 15 minutes known while there was a sensor.", "No sensor for this was known before 10:00."]);
assert.equal(sayCoverage(late, at)[0], "No gap over 15 minutes known while there was a camera.");
const rest = (reason) => [["unknown", 0, 3600], ["not_watched", 3600, 0]].map(([state, no, ask]) => sayCoverage(
  day(no, ask, 82800, [gap(T("10:00"), T("11:00"), state, reason, front)]), at, false).join(" ")).join(" ");
for (const reason of Object.keys(REASONS)) assert.ok(!/camera/.test(rest(reason)), rest(reason));
""")


def test_gaps_that_are_not_listed_are_said_to_be_missing():
    node("""
const c = (gaps_more) => day(1800, 40000, 44600, [gap(T("20:00"), T("20:30"), "not_watched", "silent", front)],
  {gaps_more});
assert.equal(sayCoverage(c(0), at).length, 2);
assert.equal(sayCoverage(c(1), at).at(-1),
  "1 earlier gap is not listed here, so the reasons above do not explain all of this.");
assert.equal(sayCoverage(c(20), at).at(-1),
  "20 earlier gaps are not listed here, so the reasons above do not explain all of this.");
""")


def test_days_and_weeks():
    node("""
const t = (watched, no, ask, some = watched) => ({length_s: watched + no + ask, watched_s: watched, not_watched_s: no,
  unknown_s: ask, some_s: some, state: !no && !ask ? "watched" : "partly"});
assert.deepEqual([t(9, 0, 0), t(9, 1, 0), t(0, 9, 0), t(0, 0, 9), undefined].map((x) => dayMark(x, 0)),
  ["", "part", "unknown", "unknown", ""]);
assert.equal(dayMark(t(0, 9, 0), 2), "part");      // something was counted all the same
assert.equal(dayMark(t(0, 9, 0, 9), 0), "part");   // another camera was watching
assert.deepEqual([t(7200, 0, 0), t(7200, 3600, 0), t(0, 60, 0), t(0, 0, 60), t(0, 60, 0, 60), undefined].map(sayShare),
  ["all of it", "2 h of 3 h", "none of it", "not known", "not by every camera (1 min by some)", "not known"]);
const today = "2026-12-23";
assert.equal(sayDays(["2026-12-05", "2026-12-03", "2026-12-04", "2026-12-09"], today),
  "3 December to 5 December and 9 December");
assert.equal(sayDays(["2025-12-31", "2026-01-01"], today), "31 December 2025 to 1 January");
assert.equal(sayDays(["2026-12-01", "2026-12-03", "2026-12-05"], today, 2), "1 earlier, 3 December and 5 December");
""")


def test_what_changed_and_who_is_present():
    node("""
const change = (what, zone = null, when = "2026-12-21T10:02:00Z") => ({at: when, after: null, ...front, what, zone});
const c = day(0, 0, 86400, [], {changes: [change("zone_shape", "Porch"), change("zone_added", "Side")]});
assert.equal(sayChanges(c, at)[0],
  "The zone Porch was redrawn on 21 December at 10:02. Counts before and after are not comparable.");
for (const what of ["radio_settings", "radio_software"]) {
  const line = simulated => sayChanges({...c, changes: [{...change(what), simulated}]}, at)[0];
  assert.equal(line(true), "Simulated data · " + line(false));
  assert.ok(!line(false).includes("Simulated"));
}
assert.equal(sayZone(c, "Side", at), "reported since 21 December");
assert.equal(sayZone(c, "Porch", at), "redrawn on 21 December");
for (const what of ["first_report", "returned", "removed", "zone_added", "zone_shape", "zone_not_reported", "detector",
  "choice", "software"]) {
  assert.ok(sayChanges({...c, changes: [change(what, "Z", T("10:02"))]}, at)[0].includes("23 December at 10:02"), what);
}
assert.equal(sayChanges({...c, changes: Array(7).fill(change("software"))}, at).at(-1),
  "2 earlier changes are not listed here.");
assert.deepEqual(sayChanges({...c, changes: [], changes_from: T("08:00")}, at),
  ["What the zones and the software were before 08:00 is not recorded."]);
const now = (word, reason) => sayPresent({...c, now: word, gaps: [gap(T("10:00"), c.until, word, reason, front)]});
assert.equal(now("watched", "silent"), "");
assert.equal(now("not_watched", "failed"), "not certain: a camera reports a fault");
assert.equal(now("unknown", "not_heard"), "not certain: a camera is not reporting");
assert.equal(now("not_watched", "off"), "not certain: a camera may not be watching");
assert.equal(now("not_watched", "motion_only"), "not certain: a camera may not be watching");
assert.deepEqual(["watched", undefined].map(sayCamerasNow), ["", ""]);
assert.ok(sayCamerasNow("unknown").startsWith("It is not known"));
""")


def test_a_camera_is_offered_for_removal_only_after_a_week_of_silence():
    node("""
const c = day(0, 86400, 0, [], {sensors: [cam("a"), cam("b"), cam("c"), cam("a", "shed"), cam("d")]
  .map((s) => ({...s, watched_s: s.sensor_id === "d" ? 5 : 0}))});
const seen = (node_id, last_seen) => ({node_id, last_seen});
const sensors = {"porch/a": seen("porch", "2026-12-16T18:00:01Z"), "shed/a": seen("shed", "2026-12-16T17:59:59Z"),
  b: seen("porch", "2026-12-01T00:00:00Z"), d: seen("porch", "2026-12-01T00:00:00Z")};
assert.deepEqual(longSilent(c, sensors, at.now).map((s) => [s.node, s.sensor, s.last]), [
  ["porch", "b", "2026-12-01T00:00:00Z"], ["porch", "c", null], ["shed", "a", "2026-12-16T17:59:59Z"]]);
assert.deepEqual(longSilent(undefined, sensors, at.now), []);
// it is heard now, only its clock is behind: the server would refuse
for (const [stale, n] of [[false, 2], [true, 3]]) {
  assert.equal(longSilent(c, {...sensors, b: {...sensors.b, stale}}, at.now).length, n);
}
""")


def test_a_camera_that_is_switched_off_or_was_just_removed():
    """The node goes on saying that it is off, so it seems to be heard; the server takes no such report for a camera
    that is there. One that was removed today is still in the answer for the hours before."""
    node("""
const c = day(0, 86400, 0, [], {sensors: [{...cam("a"), watched_s: 0}]});
const sensors = (reported_state, stale = false) =>
  ({a: {node_id: "porch", last_seen: "2026-12-23T17:58:00Z", stale, reported_state}});
assert.deepEqual(longSilent(c, sensors("disabled"), at.now).map((s) => [s.sensor, s.last, s.off]), [["a", null, true]]);
for (const state of ["ok", "failed"]) assert.deepEqual(longSilent(c, sensors(state), at.now), []);
const change = (what) => ({at: T("10:00"), after: null, ...cam("a"), what, zone: null});
const offered = (...changes) => longSilent({...c, changes: changes.map(change)}, {}, at.now).length;
assert.deepEqual([offered(), offered("removed"), offered("returned", "removed"), offered("software", "removed"),
  offered("removed", "returned")], [1, 0, 1, 0, 0]);
""")


def test_expired_minutes_of_several_cameras_are_taken_off_once():
    node("""
const D = 86400, since = "2026-09-24T18:00:00Z";
const c = {...day(0, 0, 0, []), since, until: "2026-12-23T18:00:00Z", length_s: 90 * D, state: "partly",
  unknown_s: 14 * 60 + 20 * 60, watched_s: 90 * D - 34 * 60, some_s: 90 * D - 34 * 60,
  gaps: [gap("2026-12-01T10:00:00Z", "2026-12-01T10:20:00Z", "unknown", "deleted", front),
    ...[14, 13, 11].map((m) => gap(since, `2026-09-24T18:${m}:00Z`, "unknown", "expired", cam(`c${m}`)))]};
assert.equal(sayCoverage(c, at)[0], "Not known for 20 min. The real number may be higher.");
// what another camera did in those minutes is not taken off with them
const failed = {...c, not_watched_s: 14 * 60, unknown_s: 20 * 60,
  gaps: [...c.gaps, gap(since, "2026-09-24T18:14:00Z", "not_watched", "failed", front)]};
assert.equal(sayCoverage(failed, at)[0],
  "Not watched for 14 min, and not known for 20 min. The real number may be higher.");
""")


def test_a_time_in_the_hour_that_comes_twice_says_which_it_is():
    node("""
const ny = {zone: "America/New_York", now: Date.parse("2026-11-01T20:00:00Z")};
const c = (from, to) => ({...day(1800, 0, 84600, [gap(from, to, "not_watched", "silent", front)]),
  since: "2026-11-01T04:00:00Z", until: "2026-11-01T20:00:00Z"});
assert.equal(reasonsOf(c("2026-11-01T05:45:00Z", "2026-11-01T06:15:00Z"), ny)[0],
  "front sent no reports from 01:45 (UTC-04:00) to 01:15 (UTC-05:00).");
assert.equal(reasonsOf(c("2026-11-01T04:45:00Z", "2026-11-01T07:15:00Z"), ny)[0],
  "front sent no reports from 00:45 to 02:15.");
""")


def test_a_zone_that_is_reported_again_may_have_had_counts():
    node("""
const c = day(0, 0, 86400, [], {changes: [{at: T("10:02"), after: null, ...front, what: "zone_added", zone: "Drive"}]});
assert.equal(sayChanges(c, at)[0], "The zone Drive of front is reported since 23 December at 10:02. " +
  "While it was not reported, nothing was counted in it.");
""")


def test_the_first_day_of_a_period_begins_with_the_period():
    node("""
const c = day(0, 0, 86400, []), from = (since, d, zone = "UTC") => beginsAt({...c, since}, d, zone);
assert.equal(from("2026-12-22T17:00:00Z", "2026-12-22"), "17:00");
assert.equal(from("2026-12-22T17:00:00Z", "2026-12-23"), "");
assert.equal(from("2026-12-22T00:00:00Z", "2026-12-22"), "");
assert.equal(from("2026-12-22T05:00:00Z", "2026-12-22", "America/New_York"), "");
""")


def test_an_outage_is_not_the_usual_time_between_two_readings():
    node("""
const t = (h) => Date.parse(T(h)), radio = (...gaps) => ({...day(0, 0, 0, gaps), sensors: [front, cam("b")]});
const step = (times, c) => usualStep(times.map(t), c);
const out = (...s) => gap(T("00:30"), T("22:00"), "not_watched", "silent", ...s);
const two = ["00:10", "22:10"];
for (const c of [radio(out(front, cam("b"))), radio(out(front)), radio(out())]) {
  assert.equal(step(two, c), 60000);
  assert.ok(isGap(...two.map(t), step(two, c), c));
}
assert.equal(step(two, radio()), 22 * 3600000);  // nothing says that it was out
assert.equal(step(["00:10", "00:11", "22:10"], undefined), 60000);
// one radio is down all the time, and the other samples every 20 minutes
const refused = radio(gap(T("00:00"), T("23:59"), "unknown", "refused", front));  // that one may have sent both
assert.equal(step(two, refused), 60000);
const whole = radio(gap(T("00:00"), day(0, 0, 0).until, "not_watched", "silent", front));  // out all the time
assert.equal(whole.since, T("00:00"));
assert.equal(step(["23:37", "23:57"], whole), 1200000);
assert.equal(step(["00:03", "00:23"], whole), 1200000);
// a radio with a fault may still send some of its bands: its few readings are no usual interval
const faulty = radio(gap(whole.since, whole.until, "not_watched", "failed", front));
assert.equal(step(["00:03", "18:03"], faulty), 60000);
assert.ok(isGap(t("00:03"), t("18:03"), step(["00:03", "18:03"], faulty), faulty));
// one radio every 90 minutes; from 14:00 on also one with a fault, every 20 minutes; nothing from 19:50 to 23:50
const clock = (m) => `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
const both = [...Array(9).keys()].map((n) => clock(90 * n))
  .concat([...Array(18).keys()].map((n) => clock(850 + 20 * n)), ["23:50"]);
const late = radio(gap(T("14:00"), whole.until, "not_watched", "failed", front));
assert.equal(step(both, late), 1200000);
assert.ok(isGap(t("19:50"), t("23:50"), step(both, late), late));
const edges = ["00:32", "21:55"];  // the readings of the radio that was out, at the edges of the outage
assert.equal(step(edges, radio(out(front))), 60000);
const slow = ["10:00", "10:20", "10:40", "11:00"], one = radio(out(front));
assert.equal(step(slow, one), 1200000);
assert.ok(!isGap(t("10:20"), t("10:40"), step(slow, one), one));
// readings every ten minutes: half an hour is no gap by itself, unless every radio was out
const short = (...s) => radio(gap(T("10:01"), T("10:19"), "not_watched", "silent", ...s));
assert.ok(isGap(t("10:00"), t("10:20"), 600000, short(front, cam("b"))));
assert.ok(!isGap(t("10:00"), t("10:20"), 600000, short(front)));
""")


def test_the_words_fit_what_the_server_answers_and_a_file_is_counted_right():
    """The real answer and the real export of a camera that was silent for four hours."""
    site = Site()
    site.running(6, "Drive")
    site.beats(10, 24)
    site.look(24)
    told = site.ask(0, 24).as_json()
    assert told["changes"], told
    rows = coverage_rows(told, {}, timezone.utc)
    events = [{"timestamp": "2026-12-01T01:00:00Z", "event_type": "vision.vehicle.entered", "node_id": "n1",
               "sensor_id": "porch", "zone": 'a "b", c', "metadata": {"x": "coverage."}, "confidence": None,
               "provenance": {"synthetic": False}}] * 3

    files = [(fmt, len(first), len(some), "".join(as_csv(iter([first, some]), timezone.utc) if fmt == "csv"
                                                  else jsonl(iter([first, some]))))
             for fmt in ("csv", "jsonl") for first in (rows, []) for some in (events, [])]
    node(f"""
const said = sayCoverage({json.dumps(told)}, {{...at, now: Date.parse("2026-12-02T00:00:00Z")}});
assert.match(said[0], /^Not watched for 4 h/);
assert.match(said[1], /^porch sent no reports from 1 December, 06:00 to 10:00\\.$/);
(async () => {{
  for (const [format, rows, events, text] of {json.dumps(files)}) {{
    assert.deepEqual(await countRows(new Blob([text]), format), {{events, rows}}, format);
  }}
}})().catch((e) => {{ console.error(e); process.exit(1); }});
""")


def test_what_a_camera_said_of_its_view_stands_beside_any_figure():
    node("""
const note = (what, from, to, ...sensors) => ({what, from: T(from), to: T(to), sensors});
const say = (notes, more = {}) => sayCoverage(day(0, 0, 86400, [], {notes, notes_more: 0, ...more}), at).slice(1);
assert.deepEqual(say([]), []);
assert.deepEqual(sayCoverage(day(0, 0, 86400, []), at).length, 1);  // a server from before ADR-0035
assert.deepEqual(say([note("blocked", "02:10", "05:30", front)]),
  ["The view of front looked blocked, or was turned to something plain, from 02:10 to 05:30. " +
   "Counts from then may be wrong."]);
assert.deepEqual(say([note("moved", "09:00", "10:00", front), note("dark", "03:00", "05:00", front, cam("yard")),
  note("moved", "01:00", "02:00", front)]),
  ["front looked at another place than before 2 times, the last time from 09:00 to 10:00. " +
   "Counts from then may be wrong.",
   "It was too dark for front and yard to see from 03:00 to 05:00."]);
assert.ok(say([note("other_view", "01:00", "02:00", front)])[0].includes("looked different"));
assert.equal(say([note("dark", "01:00", "02:00", front)], {notes_by_hour: true}).at(-1),
  "Times of the view are given to the hour.");
assert.deepEqual(say([], {notes_by_hour: true}), []);
assert.deepEqual(say([note("toString", "01:00", "02:00", front)]), []);  // a word of a newer server
const many = say([note("dark", "03:00", "05:00", front), note("dark", "01:00", "02:00", front)], {notes_more: 3});
assert.ok(many[0].includes("at least 2 times")); assert.equal(many[1], "3 earlier notes are not listed here.");
assert.ok(say([note("dark", "01:00", "02:00", cam("front", "gate"))])[0].includes("front on gate"));
// it never replaces what is said of the time that was not watched
const silent = gap(T("02:10"), T("05:30"), "not_watched", "silent", front);
const both = day(12000, 0, 74400, [silent], {notes: [note("dark", "06:00", "07:00", front)]});
assert.equal(sayCoverage(both, at).length, 3);
""")


def test_a_view_that_was_taken_as_right_is_told_as_a_change():
    node("""
assert.ok(CHANGES.view_taken("front", "24 December").startsWith("front took the view it had on 24 December as"));
""")


def test_a_view_check_reads_as_words_in_the_history():
    node("""
const said = (m) => SAY["sensor.view"](m);
assert.ok(said({view: "blocked", for_s: 600}).startsWith("looks blocked"));
assert.ok(said({view: "blocked", for_s: 600}).includes("for 10 min"));
assert.equal(said({view: "ok"}), "nothing found");
assert.ok(said({view: "ok", learned: "error"}).includes("after the check had failed"));
assert.ok(said({view: "ok", for_s: 0, learned: "person"}).includes("somebody"));
""")
