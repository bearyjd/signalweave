"""What the editor does with a line and what the dashboard says of its counts (static/lines.js). No page or network."""
import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from signalweave_adapter_vision.lines import parse_lines
from signalweave_core.arrivals import WAYS
from signalweave_events.commands import MAX_LINES, MIN_LINE, lines_ok

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apps/api/signalweave_api/static"
HELP = """
const assert = require("node:assert/strict");
globalThis.document = {addEventListener() {}}; globalThis.addEventListener = () => {};
const level = [[0.2, 0.6], [0.8, 0.6]], upright = [[0.5, 0.2], [0.5, 0.8]];
"""
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="requires Node")


def node(script: str) -> str:
    scripts = "".join((STATIC / name).read_text() for name in ("places.js", "names.js", "coverage.js", "lines.js"))
    out = subprocess.run(["node", "-e", scripts + HELP + script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_the_limits_are_those_of_the_server():
    got = json.loads(node("console.log(JSON.stringify([LINE_LIMIT, LINE_SHORTEST, LINE_COLUMNS.map(([, k]) => k)]))"))
    assert got == [MAX_LINES, MIN_LINE, list(dict.fromkeys(w.rsplit("_", 1)[0] for w in WAYS))]


@pytest.mark.parametrize("shape", [(640, 360), (640, 1280)])
def test_the_arrow_points_to_the_side_that_the_camera_counts_as_in(shape):
    lines = [[[0.2, 0.6], [0.8, 0.6]], [[0.5, 0.8], [0.5, 0.2]], [[0.9, 0.1], [0.2, 0.7]], [[0.1, 0.1], [0.3, 0.9]]]
    lines += [line[::-1] for line in lines]
    w, h = shape
    drawn = json.loads(node(f"const all = {json.dumps(lines)}.map((l) => lineDrawing(l, {w}, {h}, 24));"
                            "console.log(JSON.stringify(all))"))
    for (a, b), d in zip(lines, drawn, strict=True):
        line, = parse_lines([{"name": "Gate", "points": [a, b]}])
        tip = [d["tip"][0] / w, d["tip"][1] / h]
        assert line.beside(tuple(tip)) > 0, (a, b)
        across = [(b[0] - a[0]) * w, (b[1] - a[1]) * h]  # a right angle as it is seen
        arrow = [d["tip"][0] - d["middle"][0], d["tip"][1] - d["middle"][1]]
        assert abs(across[0] * arrow[0] + across[1] * arrow[1]) < 1e-6
        for x, y in d["grips"]:
            assert 24 - 1e-6 <= x <= w - 24 + 1e-6 and 24 - 1e-6 <= y <= h - 24 + 1e-6


def test_the_words_are_on_their_side_of_the_line_and_cover_nothing_or_are_left_out():
    """Random lines, alone and up to four, also along the edges, in pictures of several shapes, with letters of several
    sizes. What a browser makes of it: line_words in dashboard_smoke.py."""
    assert "ok" in node("""
let seed = 7, all = 0;
const left = [0, 0], random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
const near = () => [random(), random() * 0.06, 1 - random() * 0.06, 0, 1][Math.floor(random() * 5)];
const meet = (a, b) => Math.abs(a[0] - b[0]) < (a[2] + b[2]) / 2 && Math.abs(a[1] - b[1]) < (a[3] + b[3]) / 2;
for (const [W, H] of [[640, 360], [640, 480], [640, 640], [640, 1280], [640, 214]]) for (let n = 0; n < 1000; n++) {
  const any = n % 2 ? random : near, big = n % 3 ? 1 : 1.7, many = n % 4 ? 1 : 2 + n % 3, lines = [];
  while (lines.length < many) { const l = [[any(), any()], [any(), any()]]; if (longEnough(l)) lines.push(l); }
  const ends = lines.map((l) => l.map(([x, y]) => [x * W, y * H]));
  const drawn = lines.map((l, i) => ({ ...lineDrawing(l, W, H, 24 * big, ends.filter((_, k) => k !== i)),
    words: [[14 * big, 17 * big], [24 * big, 17 * big]],
    names: [[90 * big, 17 * big], [30 * big, 17 * big]], reach: n % 5 ? 0 : 24 }));
  const zone = { size: [50 * big, 17 * big], places: [[random() * W, random() * H], [W / 2, H / 2]] };
  const laid = layTexts(drawn, [zone], W, H), say = `${JSON.stringify(lines)} in ${W}x${H}`, boxes = [];
  drawn.forEach((d, i) => {
    const [a, b] = d.at, side = ([x, y]) => (b[0] - a[0]) * (y - a[1]) - (b[1] - a[1]) * (x - a[0]);  // over 0: "in"
    if (d.tip) assert.ok(side(d.tip) > 0 && d.tip[0] >= 2 && d.tip[0] <= W - 2 && d.tip[1] >= 2
        && d.tip[1] <= H - 2, say);
    laid.words[i].forEach((c, w) => {
      if (many === 1) { all += w; left[w] += !c; }
      if (!c) return;
      const [x, y] = c, [dx, dy] = d.words[w].map((v) => v / 2);
      const corners = [[x - dx, y - dy], [x + dx, y - dy], [x - dx, y + dy], [x + dx, y + dy]];
      for (const p of corners) assert.ok(side(p) * (w ? -1 : 1) > 0, say);
      boxes.push([...c, ...d.words[w]]);
    });
    if (laid.names[i]) boxes.push([...laid.names[i].at, ...d.names[laid.names[i].which]]);
  });
  boxes.forEach((b, k) => {
    assert.ok(b[0] >= b[2] / 2 && b[1] >= b[3] / 2 && b[0] <= W - b[2] / 2 && b[1] <= H - b[3] / 2, say);
    for (const o of boxes.slice(0, k)) assert.ok(!meet(b, o), say);
    for (const d of drawn) if (d.tip) for (let t = 0; t <= 1; t += 0.05) {
      const [x, y] = [0, 1].map((v) => d.middle[v] + (d.tip[v] - d.middle[v]) * t);
      assert.ok(!meet(b, [x, y, 0, 0]), say);
    }
  });
}
assert.ok(left.every((n) => n < all / 5), `${left} of ${all}`);
const upper = lineDrawing([[0.8, 0], [0.3, 0]], 640, 360, 24);
assert.deepEqual([upper.tip, upper.barbs], [null, []]);
console.log("ok", left, all);
""")


def test_a_short_name_keeps_what_matters():
    node("""
assert.deepEqual(nameForms("Gate", false), ["Gate"]);
assert.deepEqual(nameForms("Front gate", true), ["Front gate (not certain)", "Front g… (not certain)",
    "Fron… (not certain)"]);
assert.equal(nameForms("Front garden gate by the road 12", false)[1], "Front garden gate by the…");
""")


def test_a_finger_does_not_cover_the_end_it_moves():
    node("""
for (const line of [level, upright, [[0, 0], [1, 1]], [[0, 0.5], [1, 0.5]], [[0, 1], [0.05, 1]], [[1, 0], [1, 1]]]) {
  const d = lineDrawing(line, 640, 360, 45);
  d.grips.forEach((g, i) => {
    const far = Math.hypot(g[0] - d.at[i][0], g[1] - d.at[i][1]);
    assert.ok(far > 44 && far < 65, `${line} ${i}: ${far}`);
  });
}""")


def test_words_for_in():
    node("""
assert.equal(sayLine({line: "Gate", points: level}, 640, 360), "Gate: in is towards the bottom of the picture");
assert.equal(inTowards(turnedRound(level), 640, 360), "the top");
assert.equal(inTowards(upright, 640, 360), "the left");
assert.equal(inTowards(turnedRound(upright), 640, 360), "the right");
assert.equal(inTowards([[0.2, 0.2], [0.8, 0.8]], 640, 640), "the bottom left");
assert.equal(inTowards([[0.8, 0.8], [0.2, 0.2]], 640, 640), "the top right");
assert.equal(sayPlace([0.2, 0.6]), "20% from the left, 60% from the top");
""")


def test_moving_an_end():
    node("""
assert.deepEqual(withEnd(level, 0, [0.25, 0.5]), [[0.25, 0.5], [0.8, 0.6]]);
assert.deepEqual(withEnd(level, 1, [1.4, -2]), [[0.2, 0.6], [1, 0]]);
assert.deepEqual(withEnd(level, 1, [0.24, 0.6]), level);  // it would be too short
assert.deepEqual(withEnd(level, 1, [0.25, 0.6]), [[0.2, 0.6], [0.25, 0.6]]);
assert.deepEqual(level, [[0.2, 0.6], [0.8, 0.6]]);
assert.deepEqual([stepOf("ArrowUp", false), stepOf("ArrowRight", true), stepOf("Tab", false), stepOf("a", true)],
  [[0, -0.01], [0.05, 0], null, null]);
""")


def test_every_new_line_is_one_the_server_takes():
    lines = json.loads(node("console.log(JSON.stringify([0, 1, 2, 3].map(newLine)))"))
    assert lines_ok([{"name": f"L{i}", "points": p} for i, p in enumerate(lines)])
    assert len({str(p) for p in lines}) == 4


def test_names():
    node("""
const zones = [{zone: "Drive"}], lines = [{line: "Gate"}];
assert.equal(lineNameFault("Door", zones, lines), "");
for (const used of ["Drive", "Gate"]) assert.equal(lineNameFault(used, zones, lines), "That name is already used.");
for (const bad of ["", "1a", "a<b", "x".repeat(33)]) assert.ok(/^A name:/.test(lineNameFault(bad, zones, lines)), bad);
assert.equal(alsoElsewhere("Gate", ["Door"]), "");
assert.ok(/added up/.test(alsoElsewhere("Gate", ["Door", "Gate"])));
""")


def test_only_what_changed_is_sent():
    node("""
const make = (zones, lines) => { const d = {sensor: "cam", zones, lines}; d.was = draftWas(d); return d; };
const zone = {zone: "Drive", polygon: [[0, 0], [1, 0], [1, 1]]}, line = {line: "Gate", points: level};
const Z = {name: "Drive", polygon: zone.polygon}, L = {name: "Gate", points: level};
let d = make([zone], []);
assert.deepEqual(draftSettings(d), {zones: {cam: [Z]}});  // nothing changed: as before there were lines
d.lines.push(line);
assert.deepEqual(draftSettings(d), {lines: {cam: [L]}});  // an old node still takes a change of zones alone
d.zones.pop();
assert.deepEqual(draftSettings(d), {zones: {cam: []}, lines: {cam: [L]}});
d = make([], [line]);
assert.deepEqual(draftSettings(d), {});
d.lines.pop();
assert.deepEqual(draftSettings(d), {lines: {cam: []}});  // the last one can be taken away, without a zone
""")


def test_what_is_sent_says_what_it_was_drawn_from():
    node("""
const d = {sensor: "cam", zones: [{zone: "Drive", polygon: [[0, 0], [1, 0], [1, 1]]}],
  lines: [{line: "Gate", points: level}]};
d.was = draftWas(d); d.stamps = {zones: "z1", lines: "l1"};
const turned = {name: "Gate", points: turnedRound(level)};
d.lines[0].points = turned.points;
assert.deepEqual(draftToSend(d), {lines: {cam: [turned]}, started_from: {lines: {cam: "l1"}}});
d.zones[0].zone = "Yard";
assert.deepEqual(draftToSend(d).started_from, {zones: {cam: "z1"}, lines: {cam: "l1"}});
d.stamps = {zones: "z1"};  // never left out: the server refuses an empty one
assert.deepEqual(draftToSend(d).started_from, {zones: {cam: "z1"}, lines: {cam: ""}});
""")


def test_why_the_editor_does_not_open():
    node("""
assert.equal(whyClosed({}, "n/cam"), "");
assert.equal(whyClosed({lines: "unsaid"}, "n/cam"), "");  // an older node still takes zones
const silent = whyClosed({zones: "silent", lines: "silent"}, "n/cam");
assert.match(silent, /^n\\/cam has not reported .* not known which zones and lines it has/);
assert.match(whyClosed({zones: "uncertain", lines: "uncertain"}, "n/cam"), /^It is not certain/);
assert.match(whyClosed({lines: "waiting"}, "n/cam"), /^Somebody else's change .* n\\/cam has no answer/);
assert.match(whyClosed({lines: "unsaid", zones: "waiting"}, "n/cam"), /^Somebody else's/);
""")


def test_the_tables_of_lines():
    node("""
const all = {people_in: 3, people_out: 2, vehicles_in: 0, vehicles_out: 0, animals_in: null, animals_out: null};
const none = Object.fromEntries(Object.keys(all).map((k) => [k, null]));
const whole = {state: "watched", length_s: 7200, watched_s: 7200, some_s: 7200, not_watched_s: 0, unknown_s: 0};
const half = {...whole, state: "partly", watched_s: 3600, some_s: 3600, not_watched_s: 3600};
const at = {zone: "UTC", now: Date.parse("2026-12-24T12:00:00Z")};
const summary = {lines: {Gate: {total: all, today: none, watched_today: half}},
  coverage: {lines: {Gate: whole, Door: half},
  changes: [{what: "line_shape", zone: "Gate", at: "2026-12-20T12:00:00Z"},
    {what: "zone_shape", zone: "Gate", at: "2026-12-21T12:00:00Z"}]}};
assert.deepEqual(lineTable(summary, at), {head: ["Line", "People", "Vehicles", "Animals", "Watched", "Changes"], rows: [
  ["Door", "–", "–", "–", "1 h of 2 h", "none known"],
  ["Gate", "3 in, 2 out", "0 in, 0 out", "–", "all of it", "moved or turned round on 20 December"]]});
assert.deepEqual(lineTable(summary, null), {head: ["Line", "People", "Vehicles", "Animals", "Watched"],
  rows: [["Gate", "–", "–", "–", "1 h of 2 h"]]});
const viewer = {lines: {Gate: {total: all, today: all}}, coverage: {changes: []}};
assert.deepEqual(lineTable(viewer, at), {head: ["Line", "People", "Vehicles", "Animals"], rows:
  [["Gate", "3 in, 2 out", "0 in, 0 out", "–"]]});
assert.deepEqual(lineTable({coverage: null}, at).rows, []);
const gone = {total: all, today: none, gone: true};
const later = {lines: {Old: gone, Gate: {total: all, today: none}, Moved: {...gone, today: all}},
  coverage: {lines: {}, changes: []}};
assert.deepEqual(lineTable(later, null).rows.map(([name]) => name), ["Gate", "Moved"]);  // a silent camera's line stays
assert.deepEqual(lineTable(later, at).rows.map(([name]) => name), ["Gate", "Moved", "Old"]);
assert.equal(sayWays({people_in: 4, people_out: null}, "people"), "4 in, – out");
""")


def test_no_two_scripts_of_the_page_give_the_same_name():
    """They share one place for names: a second function of a name silently replaces the first, a constant stops the
    script."""
    page = (STATIC / "index.html").read_text()
    names = [name for script in re.findall(r'<script src="/static/([a-z]+\.js)">', page)
             for name in re.findall(r"^(?:async )?(?:const|let|function|class) (\w+)",
                                    (STATIC / script).read_text(), re.M)]
    assert len(names) > 300 and [n for n, times in Counter(names).items() if times > 1] == []
