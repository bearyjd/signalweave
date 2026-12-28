"""What the dashboard says of a count check, and the taps it keeps (static/countcheck.js). No page, network or clock."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from signalweave_core.countcheck import KINDS, MAX_NUMBER, MAX_SECONDS, MAX_TAPS, REASONS

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apps/api/signalweave_api/static"
SOURCE = (STATIC / "countcheck.js").read_text()
HELP = """
const assert = require("node:assert/strict");
globalThis.document = {addEventListener() {}}; globalThis.addEventListener = () => {};
const done = {node_id: "porch", sensor_id: "front", zone: "Walkway", kind: "person", by: "ann", state: "done",
  started: "2026-12-24T14:00:00Z", ended: "2026-12-24T14:20:00Z", reason: null, passes: 20, hits: 18, misses: 2,
  false: 1, not_judged: 0, close: 0, range: [69, 98], watched_s: 1200, redrawn: null, simulated: false};
const say = (more) => sayCheck({...done, ...more}, "UTC");
"""
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="requires Node")


def node(script: str) -> str:
    before = ("places.js", "names.js", "coverage.js", "lines.js")
    scripts = "".join((STATIC / name).read_text() for name in before) + HELP + SOURCE
    out = subprocess.run(["node", "-e", scripts + script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_a_result():
    node("""
assert.deepEqual(say(), ["18 of 20 passes counted, 2 missed, 1 false count in 20 min.",
  "If passes like these were repeated, between about 69 and 98 of 100 would fit this result.", COUNT_LIMITS]);
assert.ok(/One place, one time/.test(COUNT_LIMITS));
""")


def test_what_else_is_said_of_a_result():
    node("""
assert.deepEqual(say({passes: 5, hits: 2, misses: 1, not_judged: 2, range: null, false: 0}).slice(0, 3),
  ["2 of 3 passes counted, 1 missed, 0 false counts in 20 min.",
   "2 more passes were not compared: the camera is not known to have been watching then.",
   "Too few passes for a range (10 needed)."]);
assert.deepEqual(say({passes: 2, hits: 0, misses: 0, not_judged: 2, range: null, false: 1, watched_s: 600}).slice(0, 3),
  ["No pass could be compared, 1 false count in 10 min.",
   "2 passes were not compared: the camera is not known to have been watching then.", COUNT_LIMITS]);
assert.ok(say({not_judged: 1})[1].startsWith("1 more pass was not compared"));
assert.ok(say({hits: 1, misses: 0, passes: 1, range: null})[0].startsWith("1 of 1 pass counted, 0 missed"));
assert.deepEqual(say({passes: 0, hits: 0, misses: 0, false: 2, range: null}),
  ["Nobody passed, 2 false counts in 20 min.", COUNT_LIMITS]);
assert.ok(say({close: 4}).some((l) => l.startsWith("4 passes came less than 15 seconds")));
assert.ok(say({redrawn: "2026-12-25T10:00:00Z"}).some((l) => l.includes("changed since (2026-12-25 10:00)")));
assert.ok(say({software: "2026-12-25T10:00:00Z"}).some(
  (l) => l.startsWith("The camera's software or detector has changed since (2026-12-25 10:00)")));
assert.ok(!say().some((l) => l.includes("software")));
assert.deepEqual(say({state: "void", reason: "software", software: "2026-12-25T10:00:00Z"}),
  ["No result: the camera's software or detector changed during the check. 20 passes tapped."]);
assert.equal(say({simulated: true}).at(-1), "Simulated events, not a measurement.");
assert.ok(!say({simulated: true}).includes(COUNT_LIMITS));
""")


def test_before_there_is_a_result_only_the_tally_is_said():
    node("""
assert.deepEqual(say({state: "running", ended: null, passes: 1}), ["Running: 1 pass tapped so far."]);
const [line, ...rest] = say({state: "settling"});
assert.ok(line.startsWith("20 passes tapped. Waiting") && !rest.length);
""")


def test_every_reason_for_no_result_and_every_kind_has_words():
    node(f"""
for (const reason of {json.dumps(REASONS)}) {{
  const lines = say({{state: "void", reason, hits: undefined, misses: undefined}});
  assert.equal(lines.length, 1);
  assert.ok(lines[0].startsWith("No result: ") && lines[0].endsWith("20 passes tapped."));
  assert.ok(Object.hasOwn(COUNT_VOID, reason));
}}
assert.deepEqual(Object.keys(COUNT_KINDS), {json.dumps(list(KINDS))});
""")
    html = (STATIC / "index.html").read_text()
    assert [k for k in KINDS if f'<option value="{k}">' in html] == list(KINDS)


def test_nothing_is_said_in_percent_or_as_a_verdict():
    node("""
for (const c of [{}, {hits: 20, misses: 0, range: [83, 100]}, {hits: 0, misses: 20, range: [0, 17]}])
  assert.ok(!/%|percent|proven|accura/i.test(say(c).join(" ")));
""")


def test_the_time_of_a_check():
    node("""
assert.equal(countTimes(done, "UTC"), "24 December 2026, 14:00 to 14:20 (UTC)");
assert.equal(countTimes({...done, ended: "2026-12-25T00:05:00Z"}, "UTC"),
  "24 December 2026, 14:00 to 25 December 2026, 00:05 (UTC)");
assert.equal(countTimes({...done, ended: null}, "Europe/Berlin"), "24 December 2026, 15:00 (Europe/Berlin)");
""")


def test_taps_are_kept_until_the_server_took_them():
    node(f"""
const t = tapList();
t.add(100); t.add(200);
const lost = t.batch();  // no answer
t.add(300);
const sent = t.batch();
assert.deepEqual(sent.taps, [{{n: 1, at_ms: 100}}, {{n: 2, at_ms: 200}}, {{n: 3, at_ms: 300}}]);
t.undo(); t.add(400);  // while the request is under way
sent.taken();
assert.deepEqual({{...t.batch(), taken: 0}}, {{taps: [{{n: 4, at_ms: 400}}], undo: [3], taken: 0}});
assert.equal(t.count, 3);
t.batch().taken();
assert.deepEqual({{...t.batch(), taken: 0}}, {{taps: [], undo: [], taken: 0}});
t.undo(); t.undo(); t.undo(); t.undo();
assert.equal(t.count, 0);
assert.deepEqual(t.batch().undo, [4, 2, 1]);
const most = tapList();
for (let i = 1; i < {MAX_TAPS}; i++) most.add(i);
assert.equal(most.full, false); most.add(9); assert.equal(most.full, true);
const again = tapList();
for (let i = 1; i < {MAX_NUMBER}; i++) {{ again.add(i); again.undo(); }}
assert.equal(again.full, false); again.add(9); assert.equal(again.full, true);
assert.equal(MOST_MS, {MAX_SECONDS * 1000});
""")


def test_the_page_asks_for_nothing_else_while_somebody_taps():
    node("""
assert.equal(countHides("/api/alerts"), false);
tally = { taps: tapList() };  // Start was pressed, and the server has not answered yet
assert.equal(countHides("/api/history"), false);
tally.page = {};
assert.equal(countHides(), true);
for (const p of ["/api/alerts", "/api/events?prefix=vision.", "/api/summary?days=1", "/api/zones", "/api/history"])
  assert.equal(countHides(p), true, p);
for (const p of ["/api/countchecks", "/api/countchecks/ab/taps"]) assert.equal(countHides(p), false, p);
""")


def test_who_asks_meanwhile_waits_and_goes_on_afterwards():
    node("""
(async () => {
  const done = [], tick = () => new Promise((go) => setTimeout(go));
  const ask = (name, path) => countOver(path).then(() => done.push(name));
  tally = {};
  await ask("while it starts", "/api/history");
  tally.page = { close() {}, remove() {} };
  ask("a", "/api/report"); ask("b", "/api/history"); ask("taps", "/api/countchecks/ab/taps");
  await tick();
  assert.deepEqual(done, ["while it starts", "taps"]);
  globalThis.$ = () => ({}); globalThis.me = null;
  endTally("over");
  await tick();
  assert.deepEqual(done, ["while it starts", "taps", "a", "b"]);
})().catch((e) => { console.error(e); process.exit(1); });
""")
    app = (STATIC / "app.js").read_text()
    body = app[app.index("async function api("):app.index("// Tables with the class")]
    assert body.count("await countOver(path);") == 2  # before it is sent, before it is handed out
    assert app.count("setInterval(() => { if (!countHides())") == 1  # else an hour of them would wait
    alerts = (STATIC / "alerts.js").read_text()
    assert "setInterval(() => { if (!countHides())" in alerts and (app + alerts).count("setInterval(") == 2


def test_what_waited_is_not_asked_for_after_a_sign_out():
    app = (STATIC / "app.js").read_text()
    node("""
let session = 0, leaving = false, clockAsked = 0, clockSkew = 0;
const ANSWER_MS = 1000, sent = [];
class SignedOut extends Error {} class LoadError extends Error {} const checkPage = () => {};
globalThis.fetch = async (path) => { sent.push(path);
  return { ok: true, status: 200, headers: { get: () => null }, text: async () => "" }; };
""" + app[app.index("async function api("):app.index("// Tables with the class")] + """
(async () => {
  const waits = (path, options) => api(path, options).then(() => "answered", (e) => e.constructor.name);
  tally = { page: { close() {}, remove() {} } };
  const asked = [waits("/api/history"), waits("/api/rules", { method: "POST" })];
  globalThis.$ = () => ({}); globalThis.me = null;
  session += 1;
  endTally("");
  assert.deepEqual(await Promise.all(asked), ["SignedOut", "SignedOut"]);
  assert.deepEqual(sent, []);
  assert.equal(await waits("/api/history"), "answered");
  leaving = true;
  assert.equal(await waits("/api/history"), "SignedOut");
  assert.equal(await waits("/api/logout"), "answered");
  assert.equal(await waits("/api/logout-everywhere"), "answered");
  assert.deepEqual(sent, ["/api/history", "/api/logout", "/api/logout-everywhere"]);
})().catch((e) => { console.error(e); process.exit(1); });
""")


def test_data_reaches_the_page_as_text_only():
    assert not any(word in SOURCE for word in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "http:",
                                               "https:", "localStorage", "sessionStorage"))


def test_what_is_said_of_a_line():
    node("""
const line = {zone: undefined, line: "Gate", way: "out"};
assert.equal(countWhere({...done, ...line}), "going out at line Gate");
assert.equal(countWhere(done), `in ${done.zone}`);
assert.deepEqual(say({...line, state: "void", reason: "redrawn"}),
  ["No result: the line was changed during the check. 20 passes tapped."]);
assert.ok(say({...line, redrawn: "2026-12-25T10:00:00Z"}).some((l) =>
  l.startsWith("The line has been changed since") && l.endsWith("its old place.")));
const id = {node_id: "n", sensor_id: "s"};
assert.deepEqual(countPlaces([{...id, zone: "Yard"}], [{...id, line: "Gate"}]),
  [["n", "s", "Yard"], ["n", "s", "Gate", "in"], ["n", "s", "Gate", "out"]]);
assert.equal(tallyWords("Gate", "out").tap, "One went out over Gate");
assert.equal(tallyWords("Yard").tap, "One entered Yard");
// which way is meant is said in words: the tapping page covers the map
const points = [[0.1, 0.6], [0.9, 0.6]];  // level, so "in" is downwards
assert.equal(sayWayTowards(points, "in", 640, 360), "in, towards the bottom of the camera's picture.");
assert.equal(sayWayTowards(points, "out", 640, 360), "out, towards the top of the camera's picture.");
const how = tallyWords("Gate", "out", sayWayTowards(points, "out", 640, 360)).how;
assert.ok(how.includes("going out, towards the top of the camera's picture.") && !how.includes("arrow"));
""")
