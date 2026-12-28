"use strict";
// Lines at which passages are counted (ADR-0038): where "in" is, what the editor does with a line, and what is said of
// the counts. Pure functions and fixed text: no page, network or stored data. A point is [x, y], 0 to 1, y downwards.
// Whoever goes from the first point to the second has "in" on the right hand.

const LINE_LIMIT = 4, LINE_SHORTEST = 0.05;  // of the server: signalweave_events/commands.py
const LINE_NAME = /^[A-Za-z][A-Za-z0-9 _-]{0,31}$/;
const LINE_ENDS = ["Start", "End"];
const LINE_BY_GUESS = "There is no picture of this camera here, so this line is placed by guess. After sending, walk over it once each way and look at the numbers under Lines today.";
const LINE_SENT = "Sent. Walk over the line once each way: it should count 1 in and 1 out. A count appears a few seconds after you passed.";
const LINE_CANNOT = {
  motion: "This camera only sees motion, so it cannot count at lines.",
  older: "This camera's node does not say that it can count at lines. Its software is too old, or its first report is still to come.",
};
const LINE_COLUMNS = [["People", "people"], ["Vehicles", "vehicles"], ["Animals", "animals"]];

const inPicture = (v) => Math.round(Math.min(1, Math.max(0, v)) * 1000) / 1000;
const longEnough = ([a, b]) => Math.hypot(b[0] - a[0], b[1] - a[1]) >= LINE_SHORTEST - 1e-9;

// The direction of "in" in a picture of W by H: at a right angle to the line as it is seen, of length 1.
function inwards([a, b], W, H) {
  const dx = (b[0] - a[0]) * W, dy = (b[1] - a[1]) * H, long = Math.hypot(dx, dy) || 1;
  return [-dy / long, dx / long];
}
// "the bottom", "the top left": the nearest of eight
function inTowards(points, W, H) {
  const [x, y] = inwards(points, W, H), near = Math.sin(Math.PI / 8);
  const up = y > near ? "bottom" : y < -near ? "top" : "", side = x > near ? "right" : x < -near ? "left" : "";
  return `the ${[up, side].filter(Boolean).join(" ")}`;
}
const sayLine = (line, W, H) => `${line.line}${line.uncertain ? " (not certain)" : ""}: in is towards ${inTowards(line.points, W, H)} of the picture`;
const sayPlace = ([x, y]) => `${Math.round(x * 100)}% from the left, ${Math.round(y * 100)}% from the top`;

const turnedRound = ([a, b]) => [b, a];
// One end at another place, or the same points where the line would be too short.
function withEnd(points, end, [x, y]) {
  const next = points.map((p, i) => (i === end ? [inPicture(x), inPicture(y)] : p));
  return longEnough(next) ? next : points;
}
// What a key does to an end: 1% a step, 5% with Shift. null: not a key for this.
function stepOf(key, shift) {
  const by = shift ? 0.05 : 0.01;
  return { ArrowLeft: [-by, 0], ArrowRight: [by, 0], ArrowUp: [0, -by], ArrowDown: [0, by] }[key] ?? null;
}
// The pen places the corners of a zone by keyboard: the arrows move it, Enter or Space places a corner where it is,
// Backspace takes the last one away. The same `points` if only the pen moved. null: not a key for this.
function penKey(pen, points, key, shift) {
  const step = stepOf(key, shift);
  if (step) return { pen: pen.map((v, k) => inPicture(v + step[k])), points };
  if (key === "Enter" || key === " ") return { pen, points: [...points, [...pen]] };
  return key === "Backspace" ? { pen, points: points.slice(0, -1) } : null;
}
// A new line: level, where the lines of this camera leave room for its arrow and words, or where they leave most.
function newLine(lines, W, H) {
  const size = ([x, y]) => [x * W, y * H], there = lines.map((l) => l.points.map(size)), wide = 0.29 * H;
  const places = [[0.3, 0.7], [0.05, 0.35], [0.65, 0.95]].flatMap(([a, b]) => [0.45, 0.15, 0.75, 0.3, 0.6].map((y) => [[a, y], [b, y]]));
  const room = (p) => Math.min(wide, ...there.map((o) => apart(p.map(size), o))), most = Math.max(...places.map(room));
  return places.find((p) => room(p) === most);
}

// Where things are drawn, in the units of a picture of W by H. `reach`: how far a finger's place reaches from its middle.
// That place lies beside the end, so that a finger does not cover it: further out along the line, or, where the picture
// ends there, on the side with more room.
function lineDrawing(points, W, H, reach) {
  const at = points.map(([x, y]) => [x * W, y * H]), [nx, ny] = inwards(points, W, H);
  const middle = [(at[0][0] + at[1][0]) / 2, (at[0][1] + at[1][1]) / 2], along = [ny, -nx];  // from the first to the second
  const from = ([x, y], [dx, dy], by) => [x + dx * by, y + dy * by];
  const inside = ([x, y]) => x >= reach && x <= W - reach && y >= reach && y <= H - reach;
  const held = ([x, y]) => [Math.min(W - reach, Math.max(reach, x)), Math.min(H - reach, Math.max(reach, y))];
  const grips = at.map((p, i) => {
    const out = i ? along : [-along[0], -along[1]];
    const places = [out, [nx, ny], [-nx, -ny], [-out[0], -out[1]]].map((way) => from(p, way, reach));
    return places.find(inside) ?? held(from(p, [W / 2 - p[0], H / 2 - p[1]].map((v) => v / (Math.hypot(W / 2 - p[0], H / 2 - p[1]) || 1)), reach));
  });
  return { at, middle, along, inward: [nx, ny], grips };
}
// The arrow of a line, `t` units along it from the middle: from the line to `tip`, on the side of "in"
function arrowOf({ middle, along, inward }, t, long) {
  const from = ([x, y], [dx, dy], by) => [x + dx * by, y + dy * by];
  const foot = from(middle, along, t), tip = from(foot, inward, long), back = from(foot, inward, long - 9);
  const barbs = [from(back, along, 6), from(back, along, -6)];
  return { t, long, foot, tip, barbs, parts: [[foot, tip], ...barbs.map((b) => [b, tip])] };
}

// Boxes of text on the map: [left, top, right, bottom], around a middle.
const boxAt = ([x, y], [w, h], room = 0) => [x - w / 2 - room, y - h / 2 - room, x + w / 2 + room, y + h / 2 + room];
const boxesMeet = (a, b) => a[0] < b[2] && b[0] < a[2] && a[1] < b[3] && b[1] < a[3];
// Whether the stretch from a to b touches a box. Asked millions of times for a full map, so it makes no lists.
function boxMeets([left, top, right, bottom], a, b) {
  let first = 0, last = 1;
  for (let k = 0; k < 2; k++) {
    const at = a[k], by = b[k] - at, low = k ? top : left, high = k ? bottom : right;
    if (Math.abs(by) < 1e-9) { if (at < low || at > high) return false; continue; }
    const one = (low - at) / by, two = (high - at) / by;
    first = Math.max(first, Math.min(one, two)); last = Math.min(last, Math.max(one, two));
  }
  return first <= last;
}
function farFrom([x, y], [a, b]) {
  const [dx, dy] = [b[0] - a[0], b[1] - a[1]], t = Math.min(1, Math.max(0, ((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy || 1)));
  return Math.hypot(x - a[0] - dx * t, y - a[1] - dy * t);
}
// How far apart: two stretches, and a box and a point or a stretch
const crossing = ([a, b], [c, d]) => {
  const turn = (p, q, r) => (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0]);
  return turn(a, b, c) * turn(a, b, d) < 0 && turn(c, d, a) * turn(c, d, b) < 0;
};
const apart = (a, b) => (crossing(a, b) ? 0 : Math.min(farFrom(a[0], b), farFrom(a[1], b), farFrom(b[0], a), farFrom(b[1], a)));
const boxFrom = (b, [x, y]) => Math.hypot(Math.max(b[0] - x, 0, x - b[2]), Math.max(b[1] - y, 0, y - b[3]));
const boxFar = (b, [p, q]) => (boxMeets(b, p, q) ? 0
  : Math.min(boxFrom(b, p), boxFrom(b, q), ...[[b[0], b[1]], [b[2], b[1]], [b[0], b[3]], [b[2], b[3]]].map((c) => farFrom(c, [p, q]))));

// Where the arrows and texts of all lines of the map go. An arrow and its "in" come together or not at all, and "out" only
// with them; so whoever sees an arrow sees what it means. Looked at over all lines: an arrow touches no other line and no
// other arrow, the word nearest to its head is its own "in", and every word is nearer to its own arrow than to any other.
// A word lies with its whole box on its side of its line, off all lines, arrows and other texts. Then come the names of the
// zones and last those of the lines, which give way to all of these.
// `drawn`: of `lineDrawing`, each with `words` (the sizes of "in" and "out"), `names` (those of the name, the whole one first,
// then shorter ones) and `reach`; `labels`: of the zones, each with its `size` and the `places` it can have, the usual one first.
// Middles of boxes are returned, and null for what has no room.
function layTexts(drawn, labels, W, H) {
  const ROOM = 3, CLEAR = 7, strokes = drawn.map((d) => d.at);  // the white rim of the letters; of an arrow and a line, and a little
  const usual = labels.map((l) => boxAt(l.places[0], l.size, ROOM));
  const inside = (b) => b[0] >= 0 && b[1] >= 0 && b[2] <= W && b[3] <= H;
  const own = (i, c) => { const far = farFrom(c, strokes[i]); return strokes.every((o, k) => k === i || farFrom(c, o) > far - 1); };
  const offLines = (b) => !strokes.some((o) => boxMeets(b, ...o));
  const better = (b) => 60 * usual.filter((u) => boxesMeet(b, u)).length
    + 40 * drawn.filter((o) => o.reach && o.grips.some((g) => boxesMeet(b, boxAt(g, [2 * o.reach, 2 * o.reach])))).length;
  const spot = ({ middle, along, inward }, t, by) => [middle[0] + along[0] * t + inward[0] * by, middle[1] + along[1] * t + inward[1] * by];
  const half = (d) => Math.hypot(d.at[1][0] - d.at[0][0], d.at[1][1] - d.at[0][1]) / 2;
  const reachOf = (size, [x, y]) => (size[0] * Math.abs(x) + size[1] * Math.abs(y)) / 2;
  const steps = (to, by) => [0, ...[...Array(Math.max(0, Math.floor(to / by)))].flatMap((_, k) => [(k + 1) * by, -(k + 1) * by])];
  const farOf = (b, arrow) => Math.min(...arrow.parts.map((p) => boxFar(b, p)));

  // every arrow with its "in" that a line can have if it were alone with the other lines, the best first
  const marks = drawn.map((d, i) => {
    const size = d.words[0], deep = reachOf(size, d.inward), wide = reachOf(size, d.along), out = [];
    for (const t of steps(half(d) - 8, 8)) for (const long of [34, 28, 22, 16, 11]) {
      const arrow = arrowOf(d, t, long);
      if (!arrow.parts.flat().every(([x, y]) => x >= 2 - 1e-9 && x <= W - 2 && y >= 2 - 1e-9 && y <= H - 2)) continue;
      if (strokes.some((o, k) => k !== i && arrow.parts.some((p) => apart(p, o) < CLEAR))) continue;
      const beside = [Math.max(deep + 5, long - 2), Math.max(deep + 5, long / 2)].flatMap((by) => [wide + 11, -wide - 11].map((s) => [spot(d, t + s, by), 12]));
      for (const [c, cost] of [[spot(d, t, long + deep + 6), 0], ...beside]) {
        const b = boxAt(c, size, ROOM);
        if (inside(b) && offLines(b) && own(i, c)) out.push({ arrow, at: c, box: boxAt(c, size), cost: Math.abs(t) + (34 - long) * 0.6 + cost + better(b) });
      }
    }
    return out.map((m) => ({ ...m, near: boxFrom(m.box, m.arrow.tip), beside: farOf(m.box, m.arrow) })).sort((a, b) => a.cost - b.cost);
  });
  const wider = (b, by = ROOM) => [b[0] - by, b[1] - by, b[2] + by, b[3] + by];
  const tells = (m, box, own = 4) => boxFrom(box, m.arrow.tip) >= m.near + own;  // the head of m is nearer to its own "in" than to this box
  const agree = (m, o) => !boxesMeet(wider(m.box, 6), wider(o.box, 6)) && tells(m, o.box) && tells(o, m.box)
    && farOf(m.box, o.arrow) >= Math.max(ROOM + 1, m.beside + 4) && farOf(o.box, m.arrow) >= Math.max(ROOM + 1, o.beside + 4)
    && m.arrow.parts.every((p) => o.arrow.parts.every((q) => apart(p, q) >= CLEAR));
  // one line after the other takes its best; whoever comes first can leave the next no room, so several orders are tried
  const all = drawn.map((_, i) => i), orders = all.length > 1 ? [all, [...all].reverse(), ...all.slice(1, -1).map((i) => [i, ...all.filter((k) => k !== i)])] : [all];
  let taken = null, most = -Infinity;
  for (const order of orders) {
    const got = drawn.map(() => null);
    for (const i of order) got[i] = marks[i].find((m) => got.every((o) => !o || agree(m, o))) ?? null;
    const worth = got.reduce((sum, m) => sum + (m ? 1e4 - m.cost : 0), 0);
    if (worth > most) { taken = got; most = worth; }
  }
  const boxes = taken.filter(Boolean).map((m) => wider(m.box)), arrows = taken.filter(Boolean).flatMap((m) => m.arrow.parts);
  const clear = (b) => inside(b) && !arrows.some((a) => boxMeets(b, ...a)) && !boxes.some((t) => boxesMeet(b, t));
  const best = (places, size, good, price = () => 0) => {
    let found = null, least = Infinity;
    for (const [c, cost] of places) {
      if (cost >= least) continue;
      const b = boxAt(c, size, ROOM);
      if (!clear(b) || !offLines(b) || !good(c, boxAt(c, size))) continue;
      const sum = cost + better(b) + price(c, boxAt(c, size));
      if (sum < least) { found = c; least = sum; }
    }
    return found;
  };
  const outBoxes = [];  // words of two lines keep more apart than the letters need, or they read as one
  const outs = drawn.map((d, i) => {
    const m = taken[i], size = d.words[1], deep = reachOf(size, d.inward);
    if (!m) return null;
    const places = steps(half(d) + 20, 6).flatMap((s) => [0, 8, 18].map((by) => [spot(d, m.arrow.t + s, -deep - 5 - by), Math.abs(s) + by / 2]));
    const c = best(places, size, (at, b) => {
      const far = farOf(b, m.arrow);
      return own(i, at) && tells(m, b, 1) && taken.every((o, k) => k === i || !o || (tells(o, b) && farOf(b, o.arrow) >= far + 4 && !boxesMeet(wider(b, 6), wider(o.box, 6))))
        && outBoxes.every((o) => !boxesMeet(wider(b, 6), wider(o, 6)));
    });
    if (c) { boxes.push(boxAt(c, size, ROOM)); outBoxes.push(boxAt(c, size)); }
    return c;
  });
  const zones = labels.map((l) => {
    const c = l.places.find((p, k) => { const b = boxAt(p, l.size, ROOM); return clear(b) || (!k && !arrows.some((a) => boxMeets(b, ...a)) && !boxes.some((t) => boxesMeet(b, t))); });
    if (c) boxes.push(boxAt(c, l.size, ROOM));
    return c ?? null;
  });
  const names = drawn.map((d, i) => {
    for (const [k, size] of d.names.entries()) {
      const deep = reachOf(size, d.inward), places = [-1, 1].flatMap((side) => steps(Math.max(half(d), 60) + 40, 6)
        .flatMap((t) => [0, 8, 18, 30, 42].map((by) => [spot(d, t, side * (deep + 5 + by)), Math.abs(t) + by / 2 + (side > 0 ? 30 : 0)])));
      // a name too close to another text reads as one with it, and an arrow must not seem to point at the name of another line
      const c = best(places, size, (at) => own(i, at), (at, b) => (boxes.some((t) => boxesMeet(boxAt(at, size, 14), t)) ? 40 : 0)
        + (taken.some((o, n) => n !== i && o && boxFrom(b, o.arrow.tip) < 25) ? 50 : 0));
      if (c) { boxes.push(boxAt(c, size, ROOM)); return { which: k, at: c }; }
    }
    return null;
  });
  return { arrows: taken.map((m) => m?.arrow ?? null), words: taken.map((m, i) => [m?.at ?? null, outs[i]]), zones, names };
}
// What stands below the map of the lines that have no arrow on it. It says in words what the arrow would show. `all`: every
// line on the map, because two of them can have one name while only one has no arrow.
function sayNoRoom(lines, all, W, H) {
  if (!lines.length) return "";
  const twice = (l) => all.filter((o) => o.line === l.line).length > 1 && l.node_id;
  return `${lines.length > 1 ? "These lines have" : "This line has"} no arrow on the map, because other lines or the edge of the picture are too close. ${
    lines.map((l) => `${sayLine(twice(l) ? { ...l, line: `${l.line} (${l.node_id}/${l.sensor_id})` } : l, W, H)}.`).join(" ")}`;
}
// A name and shorter forms of it, the longest first.
function nameForms(name, uncertain) {
  const letters = [...name], end = uncertain ? " (not certain)" : "";
  return [name, ...[24, 16, 11, 7, 4].filter((n) => n < letters.length - 1).map((n) => `${letters.slice(0, n).join("").trimEnd()}…`)].map((n) => n + end);
}

// Why this name cannot be given. A camera's zones and lines share their names.
function lineNameFault(name, zones, lines) {
  if (!LINE_NAME.test(name)) return "A name: letters, digits, space, _ or -, starting with a letter.";
  return [...zones.map((z) => z.zone), ...lines.map((l) => l.line)].includes(name) ? "That name is already used." : "";
}
// Lines of one name on several cameras are added up, as zones are.
const alsoElsewhere = (name, others) => (others.includes(name) ? "Another camera has a line of this name: the two are added up." : "");

// What is sent for the camera of a draft: only what was changed. If nothing was, the zones, as they are.
function draftSettings(draft) {
  const zones = draft.zones.map((z) => ({ name: z.zone, polygon: z.polygon }));
  const lines = draft.lines.map((l) => ({ name: l.line, points: l.points }));
  const now = [JSON.stringify(zones), JSON.stringify(lines)], differs = now.map((s, i) => s !== draft.was[i]);
  return { ...(differs[0] || (!differs[1] && zones.length) ? { zones: { [draft.sensor]: zones } } : {}),
    ...(differs[1] ? { lines: { [draft.sensor]: lines } } : {}) };
}
const draftWas = (draft) => { const all = draftSettings({ ...draft, was: [] }); return [JSON.stringify(all.zones[draft.sensor]), JSON.stringify(all.lines[draft.sensor])]; };
// The same with the stamps of what the draft was begun from: the server refuses it if that is not what is there now.
function draftToSend(draft) {
  const settings = draftSettings(draft), kinds = ["zones", "lines"].filter((kind) => settings[kind]);
  return { ...settings, started_from: Object.fromEntries(kinds.map((kind) => [kind, { [draft.sensor]: draft.stamps[kind] ?? "" }])) };
}
// Why the editor does not open: what a camera has is not known, which is not the same as none.
const NOT_KNOWN = {
  silent: (camera) => `${camera} has not reported for more than two hours, so it is not known which zones and lines it has, and they cannot be changed. Try again when it reports.`,
  uncertain: (camera) => `It is not certain which zones and lines ${camera} has now, so they cannot be changed. Wait for its next report (at most an hour) or restart the edge, then start again. If the node's clock is or was wrong, correct it; then this takes two hours.`,
  waiting: (camera) => `Somebody else's change of the zones or lines of ${camera} has no answer from the node yet. Try again when it has.`,
};
function whyClosed(unknown, camera) {
  const why = ["silent", "uncertain", "waiting"].find((w) => Object.values(unknown).includes(w));
  return why ? NOT_KNOWN[why](camera) : "";
}
const SENT_SHOWN = "This is what you sent last. The node has not answered yet.";
// How many passages at lines are simulated and how many real; the server names them only if there are any.
const passagesOf = (summary) => summary.provenance.passages ?? { real: 0, simulated: 0 };

// "3 in, 2 out"; "–": not known, which is not 0
const sayWays = (n, kind) => {
  const [into, out] = [n[`${kind}_in`], n[`${kind}_out`]];
  return into == null && out == null ? "–" : `${into ?? "–"} in, ${out ?? "–"} out`;
};
// In the table of lines: what became of this one
function sayLineChanges(c, line, at) {
  const { today } = coverageTimes(at), day = (t) => sayDay(dayIn(t, at.zone), today);
  const words = { line_added: "reported since", line_shape: "moved or turned round on", line_not_reported: "no longer reported since" };
  return c.changes.filter((x) => x.zone === line && Object.hasOwn(words, x.what)).slice(0, 3).map((x) => `${words[x.what]} ${day(x.at)}`).join(", ");
}
// The rows of the two tables of lines. `at`: null for that of today. Who is not told of the setup gets no such columns.
function lineTable(summary, at) {
  const cover = summary.coverage?.lines, lines = summary.lines ?? {};
  // a line that was taken away is still in the figures of the period, but not in those of today unless it counted then
  const today = (name) => !lines[name].gone || Object.values(lines[name].today).some((n) => n > 0);
  const names = [...new Set(at ? [...Object.keys(lines), ...Object.keys(cover ?? {})] : Object.keys(lines).filter(today))].sort();
  const nothing = Object.fromEntries(LINE_COLUMNS.flatMap(([, k]) => [[`${k}_in`, null], [`${k}_out`, null]]));
  return { head: ["Line", ...LINE_COLUMNS.map(([title]) => title), ...(cover ? ["Watched", ...(at ? ["Changes"] : [])] : [])],
    rows: names.map((name) => {
      const counts = (at ? lines[name]?.total : lines[name]?.today) ?? nothing;
      return [name, ...LINE_COLUMNS.map(([, kind]) => sayWays(counts, kind)), ...(cover
        ? [sayShare(at ? cover[name] : lines[name]?.watched_today), ...(at ? [sayLineChanges(summary.coverage, name, at) || "none known"] : [])] : [])];
    }) };
}
// The passages by week, the newest first. A week of a line that was taken away is left out where nothing is known of it.
// Who is not told of the watching reads 0 for the time before a line was drawn, so for them the weeks before the first
// one in which the line counted anything are left out.
function lineWeeks(summary, most = 8) {
  const lines = summary.lines ?? {}, names = Object.keys(lines).sort(), cover = summary.coverage, told = !!cover?.lines;
  const weeks = [...new Set(names.flatMap((name) => Object.keys(lines[name].by_week ?? {})))].sort().reverse().slice(0, most);
  const counted = (name) => Object.entries(lines[name].by_week ?? {})
    .filter(([, n]) => Object.values(n).some((v) => v > 0)).map(([week]) => week).sort()[0];
  const began = Object.fromEntries(told ? [] : names.map((name) => [name, counted(name)]));
  return { head: ["Week", "Line", ...LINE_COLUMNS.map(([title]) => title), ...(told ? ["Watched"] : [])],
    rows: weeks.flatMap((week) => names.flatMap((name) => {
      const counts = lines[name].by_week?.[week];
      if (!counts || (!told && !(week >= began[name])) || (lines[name].gone && Object.values(counts).every((n) => n === null))) return [];
      return [[week + (cover?.weeks?.[week]?.over === false ? ", so far" : ""), name,
        ...LINE_COLUMNS.map(([, kind]) => sayWays(counts, kind)),
        ...(told ? [sayShare(lines[name].watched_by_week?.[week])] : [])]];
    })) };
}
