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
const sayLine = (line, W, H) => `${line.line}: in is towards ${inTowards(line.points, W, H)} of the picture`;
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
// A new line: level, in the middle, each a little below the one before
const newLine = (n) => { const y = inPicture(0.45 + 0.1 * (n % LINE_LIMIT)); return [[0.3, y], [0.7, y]]; };

// Where things are drawn, in the units of a picture of W by H. `reach`: how far a finger's place reaches from its middle.
// That place lies beside the end, so that a finger does not cover it: further out along the line, or, where the picture
// ends there, on the side with more room. The arrow is shorter where the picture ends, and a word stands on its own side
// of the line or nowhere: `tip` or a word is null if there is no room for it.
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
  const fits = ([x, y], edge) => x >= edge && x <= W - edge && y >= edge && y <= H - edge;
  const long = [34, 28, 22, 16, 10].find((by) => fits(from(middle, [nx, ny], by), 2)) ?? 0, back = from(middle, [nx, ny], long - 9);
  const far = Math.hypot(at[1][0] - at[0][0], at[1][1] - at[0][1]) / 2, beside = [26, 60, 100, 150, 220, 300].filter((t) => t < Math.max(far, 101));
  const word = (side, first) => [[0, first], ...beside.flatMap((t) => [30, 24, 18].flatMap((by) => [[t, by], [-t, by]]))]
    .map(([t, by]) => from(from(middle, along, t), [nx, ny], side * by)).find((p) => fits(p, 14)) ?? null;
  return { at, middle, tip: long ? from(middle, [nx, ny], long) : null, grips,
    barbs: long ? [from(back, along, 6), from(back, along, -6)] : [], words: [word(1, 52), word(-1, 24)] };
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
