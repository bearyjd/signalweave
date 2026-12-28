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
    drawn = json.loads(node(f"const all = {json.dumps(lines)}.map((l) => {{"
                            f" const d = lineDrawing(l, {w}, {h}, 24); return {{...d, ...arrowOf(d, 0, 34)}}; }});"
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


def test_what_the_arrows_and_words_of_all_lines_say_together():
    """Random lines, up to four, side by side, crossing and along the edges, in pictures of several shapes, with
    letters of two sizes. What a browser makes of it: line_words in dashboard_smoke.py."""
    assert "ok" in node("""
let seed = 7, all = 0, told = 0;
const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
const near = () => [random(), random() * 0.06, 1 - random() * 0.06, 0, 1][Math.floor(random() * 5)];
const off = ([x, y, w, h], [a, b]) => Math.hypot(
  Math.max(0, Math.abs(a - x) - w / 2), Math.max(0, Math.abs(b - y) - h / 2));
const steps = ([a, b]) => [...Array(41)].map((_, k) => [0, 1].map((v) => a[v] + (b[v] - a[v]) * k / 40));
const one = (any) => { for (;;) { const l = [[any(), any()], [any(), any()]]; if (longEnough(l)) return l; } };
const rows = (n) => [...Array(n)].map((_, k) => {
  const y = 0.2 + k * (0.02 + random() * 0.15), l = [[0.3, y], [0.7, y]];
  return random() < 0.5 ? l : turnedRound(l);
});
for (const [W, H] of [[640, 360], [640, 480], [640, 1280], [640, 214]]) for (let n = 0; n < 150; n++) {
  const any = n % 2 ? random : near, big = n % 3 ? 1 : 1.7, many = 1 + n % 4;
  const lines = n % 5 ? [...Array(many)].map(() => one(any)) : rows(many);
  const drawn = lines.map((l) => ({ ...lineDrawing(l, W, H, 24 * big),
    words: [[14 * big, 17 * big], [24 * big, 17 * big]],
    names: [[90 * big, 17 * big], [30 * big, 17 * big]], reach: n % 5 ? 0 : 24 }));
  const zone = { size: [50 * big, 17 * big], places: [[random() * W, random() * H], [W / 2, H / 2]] };
  const laid = layTexts(drawn, [zone], W, H), say = `${JSON.stringify(lines)} in ${W}x${H}`;
  const boxes = laid.words.map((two, i) => two.map((c, w) => c && [...c, ...drawn[i].words[w]]));
  const named = laid.names.map((l, i) => l && [...l.at, ...drawn[i].names[l.which]]);
  const along = laid.arrows.map((a) => a && a.parts.flatMap(steps));
  drawn.forEach((d, i) => {
    const [a, b] = d.at, side = ([x, y]) => (b[0] - a[0]) * (y - a[1]) - (b[1] - a[1]) * (x - a[0]);  // over 0: "in"
    const arrow = laid.arrows[i];
    all++; told += !!arrow;
    assert.equal(!!arrow, !!boxes[i][0], say);
    assert.ok(arrow || !boxes[i][1], say);
    boxes[i].forEach((t, w) => {
      if (!t) return;
      const [x, y, dx, dy] = [t[0], t[1], t[2] / 2, t[3] / 2];
      const corners = [[x - dx, y - dy], [x + dx, y - dy], [x - dx, y + dy], [x + dx, y + dy]];
      for (const p of corners) assert.ok(side(p) * (w ? -1 : 1) > 0, say);
      const far = along.map((p) => (p ? Math.min(...p.map((q) => off(t, q))) : Infinity));
      assert.ok(far.every((f, k) => k === i || f > far[i]), say);
    });
    if (!arrow) return;
    assert.ok(side(arrow.tip) > 0, say);
    assert.ok(along[i].every(([x, y]) => x >= 1.9 && x <= W - 1.9 && y >= 1.9 && y <= H - 1.9), say);
    assert.ok(drawn.every((o, k) => k === i || along[i].every((p) => farFrom(p, o.at) > 5)), say);
    const near = off(boxes[i][0], arrow.tip);
    for (const t of boxes.flat()) if (t && t !== boxes[i][0]) assert.ok(off(t, arrow.tip) > near, say);
  });
  const texts = [...boxes.flat(), ...named].filter(Boolean);
  texts.forEach((t, k) => {
    assert.ok(t[0] >= t[2] / 2 && t[1] >= t[3] / 2 && t[0] <= W - t[2] / 2 && t[1] <= H - t[3] / 2, say);
    for (const o of texts.slice(0, k)) {
      assert.ok(Math.abs(t[0] - o[0]) >= (t[2] + o[2]) / 2 || Math.abs(t[1] - o[1]) >= (t[3] + o[3]) / 2, say);
    }
    assert.ok(along.every((p) => !p || p.every((q) => off(t, q) > 0)), say);
  });
}
assert.ok(told > 0.6 * all, `${told} of ${all}`);
console.log("ok", told, all);
""")


def test_what_has_no_arrow_is_said_in_words():
    node("""
const at = (line, points, sensor_id) => ({ line, points, node_id: "n", sensor_id });
assert.equal(sayNoRoom([], [], 640, 360), "");
const gate = at("Gate", level, "a"), other = at("Gate", turnedRound(level), "b");
assert.equal(sayNoRoom([gate], [gate, at("Side", level, "b")], 640, 360),
  "This line has no arrow on the map, because other lines or the edge of the picture are too close. "
  + "Gate: in is towards the bottom of the picture.");
assert.match(sayNoRoom([gate, other], [gate, other], 640, 360),
  /^These lines have .* Gate \\(n\\/a\\): in is towards the bottom .* Gate \\(n\\/b\\): in is towards the top/);
// the other one has its arrow on the map, and points the other way
assert.match(sayNoRoom([other], [gate, other], 640, 360), /^This line has .* Gate \\(n\\/b\\): in is towards the top/);
const unsure = { ...gate, uncertain: true };
assert.match(sayNoRoom([unsure], [unsure], 640, 360), / Gate \\(not certain\\): in is towards the bottom/);
assert.match(sayNoRoom([unsure], [unsure, other], 640, 360), / Gate \\(n\\/a\\) \\(not certain\\): in is towards/);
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
    lines = json.loads(node("""
const lines = [];
for (let n = 0; n < 4; n++) lines.push({ points: newLine(lines, 640, 360) });
console.log(JSON.stringify(lines.map((l) => l.points)));"""))
    assert lines[0] == [[0.3, 0.45], [0.7, 0.45]]
    assert min(abs(a[0][1] - b[0][1]) for a in lines[:3] for b in lines[:3] if a != b) >= 0.3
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


def test_the_corners_of_a_zone_can_be_placed_by_keyboard():
    assert "ok" in node("""
let pen = [0.5, 0.5], points = [];
const press = (key, shift) => { const got = penKey(pen, points, key, shift); ({ pen, points } = got); };
press("Enter"); press("ArrowRight", true); press("ArrowDown"); press(" "); press("ArrowUp", true); press("Enter");
assert.deepEqual(points, [[0.5, 0.5], [0.55, 0.51], [0.55, 0.46]]);
press("Backspace");
assert.equal(points.length, 2);
const same = points; press("ArrowLeft"); assert.equal(points, same);  // only the pen moved
for (let i = 0; i < 30; i++) { press("ArrowLeft", true); press("ArrowUp", true); }
assert.deepEqual(pen, [0, 0]);
for (const key of ["Tab", "Escape", "a"]) assert.equal(penKey(pen, points, key, false), null);
console.log("ok");
""")


def test_what_an_event_about_lines_and_zones_says():
    assert "ok" in node("""
const said = (metadata) => SAY["sensor.lines"](metadata);
assert.equal(said({ count: 1 }), "counts at 1 line");
assert.equal(said({ zones: 1 }), "has 1 zone");
assert.equal(said({ zones: 0 }), "has 0 zones");
assert.equal(said({ points: [0, 0, 1, 1] }), "where a line is");
console.log("ok");
""")


def test_the_passages_by_week():
    node("""
const n = {people_in: 3, people_out: 2, vehicles_in: 0, vehicles_out: 0, animals_in: null, animals_out: null};
const none = Object.fromEntries(Object.keys(n).map((k) => [k, null]));
const whole = {state: "watched", length_s: 7200, watched_s: 7200, some_s: 7200, not_watched_s: 0, unknown_s: 0};
const weeks = {"2026-W51": whole, "2026-W52": whole};
const summary = {lines: {Gate: {by_week: {"2026-W51": none, "2026-W52": n}, watched_by_week: weeks},
  Old: {gone: true, by_week: {"2026-W51": n, "2026-W52": none}, watched_by_week: weeks}},
  coverage: {lines: {}, weeks: {"2026-W51": {over: true}, "2026-W52": {over: false}}}};
const got = lineWeeks(summary);
assert.deepEqual(got.head, ["Week", "Line", "People", "Vehicles", "Animals", "Watched"]);
assert.deepEqual(got.rows, [["2026-W52, so far", "Gate", "3 in, 2 out", "0 in, 0 out", "–", "all of it"],
  ["2026-W51", "Gate", "–", "–", "–", "all of it"],
  ["2026-W51", "Old", "3 in, 2 out", "0 in, 0 out", "–", "all of it"]]);
assert.equal(lineWeeks(summary, 1).rows.length, 1);
const viewer = {lines: {Gate: {by_week: {"2026-W52": n}}}, coverage: {}};
assert.deepEqual(lineWeeks(viewer).rows, [["2026-W52", "Gate", "3 in, 2 out", "0 in, 0 out", "–"]]);
// who is not told of the watching reads 0 before the line was drawn: those weeks are left out
const zero = Object.fromEntries(Object.keys(n).map((k) => [k, 0]));
const drawn = {lines: {Gate: {by_week: {"2026-W50": zero, "2026-W51": n, "2026-W52": zero}},
  New: {by_week: {"2026-W50": zero, "2026-W51": zero, "2026-W52": zero}}}, coverage: {}};
assert.deepEqual(lineWeeks(drawn).rows.map(([w, name]) => [w, name]), [["2026-W52", "Gate"], ["2026-W51", "Gate"]]);
assert.deepEqual(lineWeeks({coverage: null}).rows, []);
""")
