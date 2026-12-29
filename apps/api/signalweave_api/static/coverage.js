"use strict";
// What the "coverage" of an answer says, in words (ADR-0029): was anybody watching while this was counted? Pure functions
// and fixed text: no page, network or stored data. Times are written with places.js. The strongest claim is that no gap
// is known; whatever is not clear is "not known".

const VIEWERS_READ = "The figures cover what this account may see. Changes to zones are shown to operators only.";
const PLACES_READ = "The figures are for all your places together. Changes to zones are shown to operators only.";  // an account that sees only some (ADR-0041)
const HIDDEN_PLACE = "Not known: a place that you were given cannot be shown now.";
const NOBODY = "Not known: no camera was watching.";
const HIGHER = "The real number may be higher.";
const NOT_EMPTY = "That does not mean that nothing happened.";
const GONE_DAYS = 7;  // a camera that is silent for longer may have been taken down
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
  "December"];

// Rounded down: it must not say that more was watched than was.
function duration(s) {
  const m = Math.floor(s / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
  const say = (n, unit, rest, small) => `${n} ${unit}${rest ? ` ${rest} ${small}` : ""}`;
  return m < 1 ? "under a minute" : h < 1 ? `${m} min` : d < 2 ? say(h, "h", m % 60, "min") : say(d, "days", h % 24, "h");
}
const listed = (items) => (items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`);

// "21 December", with the year if it is not this one's
function sayDay(day, today) {
  const [y, m, d] = day.split("-").map(Number);
  return `${d} ${MONTHS[m - 1]}${day.slice(0, 4) === today.slice(0, 4) ? "" : ` ${y}`}`;
}
// "3 to 5, 9 and 21 December": days in a row are one entry. Only the newest `most` entries.
function sayDays(days, today, most = 6) {
  const runs = [];
  for (const day of [...days].sort()) {
    if (runs.length && addDays(runs.at(-1)[1], 1) === day) runs.at(-1)[1] = day; else runs.push([day, day]);
  }
  const more = runs.length - most;
  const said = runs.slice(-most).map(([a, b]) => (a === b ? sayDay(a, today) : `${sayDay(a, today)} to ${sayDay(b, today)}`));
  return listed(more > 0 ? [`${more} earlier`, ...said] : said);
}

// `at`: {zone, now, mixed}: the time zone shown, the server's time in ms, and whether the figure is a list of all kinds of
// events: then some of them are gone sooner than others
function coverageTimes({ zone, now }) {
  // in the hour that comes twice when the clocks go back, a time says which of the two it is
  const twice = (t) => [-3600000, -1800000, 1800000, 3600000].some((ms) =>
    timeIn(Date.parse(t) + ms, zone).slice(0, 16) === timeIn(t, zone).slice(0, 16));
  const clock = (t) => { const s = timeIn(t, zone); return s.slice(11, 16) + (twice(t) ? ` (UTC${s.slice(19)})` : ""); };
  const today = dayIn(now, zone);
  const moment = (t, day = today) => (dayIn(t, zone) === day ? clock(t) : `${sayDay(dayIn(t, zone), today)}, ${clock(t)}`);
  const span = (g) => `from ${moment(g.from)} to ${moment(g.to, dayIn(g.from, zone))}`;
  return { today, moment, span };
}

// Its name; with its node if two have the same.
function sensorNames(c) {
  const all = [...c.sensors, ...[...c.gaps, ...(c.notes ?? [])].flatMap((g) => g.sensors)];
  const twice = (s) => all.some((o) => o.sensor_id === s.sensor_id && o.node_id !== s.node_id);
  return (s) => (twice(s) ? `${s.sensor_id} on ${s.node_id}` : s.sensor_id);
}

// reason -> the sentence. who: the sensors, when: the time, before: set if the gap begins with the period.
const REASONS = {
  failed: ({ who, when }) => `${who} reported a fault ${when}. Counts from then may be missing.`,
  off: ({ who, were, when }) => `${who} ${were} switched off ${when}.`,
  restarted: ({ who, were, when }) => `${who} ${were} starting ${when}.`,
  silent: ({ who, when }) => `${who} sent no reports ${when}.`,
  motion_only: ({ who, when }) => `${who} could only see motion, not vehicles, ${when}.`,
  expired: ({ when, before, mixed }) => `Not known ${before ?? when}: ${mixed ? "some kinds of events" : "records"} from then are no longer kept.`,
  deleted: ({ when }) => `Not known ${when}: data from then was deleted.`,
  refused: ({ who, when }) => `Not known ${when}: events of ${who} were refused. The node and the server may have different versions, or a consent has ended.`,
  clock: ({ nodes, when }) => `Not certain ${when}: the clock of ${nodes} was wrong or could not be checked.`,
  zone_not_reported: ({ who, when }) => `Not known ${when}: ${who} did not report this zone.`,
  line_not_reported: ({ who, when }) => `Not known ${when}: ${who} did not report this line.`,
  not_recorded: ({ who, when, before }) => `Not known ${before ?? when}: it was not recorded yet ${who ? `what ${who} could detect` : "which cameras there were"}.`,
  not_shown: ({ who }) => `Not known: nothing was heard from ${who} for days, and what it saw before is not shown.`,
  no_camera: ({ when, before, cameras, mine }) => `${mine ? "No camera was known for a zone of yours" : cameras ? "No camera was set up" : "No sensor for this was known"} ${before ?? when}.`,
  place_not_shown: () => "A place that you were given cannot be shown now, so nothing here is complete.",
};

// One sentence for each reason, the newest first; for a silence that still lasts one for each stretch, and one of its own
// for the sensors of which it is true of the whole period.
function reasonsOf(c, at, cameras = true) {
  const { moment, span } = coverageTimes(at), name = sensorNames(c), groups = new Map(), out = [];
  for (const g of c.gaps.filter((x) => !edge(c, x))) {
    if (g.reason === "not_heard") {
      const who = sensorsSaid(g.sensors, name);
      out.push(`${g.from === c.since ? `Nothing heard from ${who} in all this time` : `Nothing more heard from ${who} since ${moment(g.from)}`}. What it counted may still arrive.`);
    } else {
      const whole = g.from === c.since && g.to === c.until, key = `${g.reason} ${whole}`;
      if (!groups.has(key)) groups.set(key, { reason: g.reason, whole, gaps: [] });
      groups.get(key).gaps.push(g);
    }
  }
  for (const { reason, whole, gaps } of groups.values()) {
    const sensors = [...new Map(gaps.flatMap((g) => g.sensors).map((s) => [`${s.node_id}/${s.sensor_id}`, s])).values()];
    const newest = gaps[0];
    const when = whole ? "in all this time" : gaps.length === 1 ? span(newest)
      : `${c.gaps_more ? "at least " : ""}${gaps.length} times, the last time ${span(newest)}`;
    const say = Object.hasOwn(REASONS, reason) ? REASONS[reason] : (x) => `Not certain ${x.when}.`;
    out.push(say({ who: sensorsSaid(sensors, name), were: sensors.length > 1 ? "were" : "was", when, mixed: at.mixed, mine: at.mine, cameras,
      nodes: listed([...new Set(sensors.map((s) => s.node_id))]),
      before: !whole && gaps.length === 1 && newest.from === c.since ? `before ${moment(newest.to)}` : undefined }));
  }
  return out;
}
const sensorsSaid = (sensors, name) => (sensors.length > 3 ? `${sensors.length} sensors` : listed(sensors.map(name)));

const lossesOf = (c) => (c.losses.length ? listed(c.losses.map((x) => (x.lost ? `${x.node_id} lost ${x.lost} event${x.lost === 1 ? "" : "s"}`
  : `the store of ${x.node_id} was damaged`))) : "");
// Nobody watched at any time of the period: a count of 0 says nothing.
const nobody = (c) => !!c && c.some_s === 0 && c.length_s > 0;
const hidesPlace = (c) => c.gaps.some((g) => g.reason === "place_not_shown");
const onlyMotion = (c) => c.gaps.some((g) => g.reason === "motion_only");
// Why a count is "–". That no camera was watching is said only if that is known of every one.
const whyNothing = (c) => (hidesPlace(c) ? HIDDEN_PLACE : onlyMotion(c) ? "Not measured: the camera could only see motion, not vehicles."
  : c.sensors.length && c.sensors.every((s) => s.state === "not_watched") ? NOBODY : "Not known whether a camera was watching.");

const length = (g) => (Date.parse(g.to) - Date.parse(g.from)) / 1000;
// The first minutes of a long period have always just expired (for a viewer up to an hour): that is not worth a word.
// How much time these gaps cover together, in seconds: those of several sensors can overlap.
function covered(gaps) {
  let sum = 0, end = -Infinity;
  for (const [a, b] of gaps.map((g) => [Date.parse(g.from), Date.parse(g.to)]).sort((x, y) => x[0] - y[0])) {
    if (b > end) { sum += b - Math.max(a, end); end = b; }
  }
  return sum / 1000;
}
const edge = (c, g) => g.reason === "expired" && g.from === c.since && length(g) <= 3600 && c.length_s > 2 * 86400;

// What a camera said of its own view (ADR-0035): beside the figure, whatever was watched, because it changes no count.
const VIEWS = {
  dark: (who, when) => `It was too dark for ${who} to see ${when}.`,
  blocked: (who, when) => `The view of ${who} looked blocked, or was turned to something plain, ${when}. Counts from then may be wrong.`,
  moved: (who, when) => `${who} looked at another place than before ${when}. Counts from then may be wrong.`,
  other_view: (who, when) => `The view of ${who} looked different than before ${when}. Counts from then may be wrong.`,
};
function sayViews(c, at) {
  const { span } = coverageTimes(at), name = sensorNames(c), groups = new Map(), more = c.notes_more ?? 0;
  for (const n of c.notes ?? []) if (Object.hasOwn(VIEWS, n.what)) groups.set(n.what, [...(groups.get(n.what) ?? []), n]);
  const out = [...groups].map(([what, notes]) => {
    const sensors = [...new Map(notes.flatMap((n) => n.sensors).map((s) => [`${s.node_id}/${s.sensor_id}`, s])).values()];
    return VIEWS[what](sensorsSaid(sensors, name), notes.length === 1 ? span(notes[0])
      : `${more ? "at least " : ""}${notes.length} times, the last time ${span(notes[0])}`);
  });
  if (more) out.push(`${more} earlier note${more === 1 ? " is" : "s are"} not listed here.`);
  if (out.length && c.notes_by_hour) out.push("Times of the view are given to the hour.");
  return out;
}

// The sentences that stand beside a figure. `cameras`: false where the figure is not made from cameras alone.
function sayCoverage(c, at, cameras = true) {
  return !c || !c.length_s ? [] : [...sayWatched(c, at, cameras), ...sayViews(c, at)];
}
function sayWatched(c, at, cameras) {
  const lost = lossesOf(c), out = [];
  if (c.state === "watched") return [lost ? `No gap over 15 minutes known, but ${lost}. ${HIGHER}` : "No gap over 15 minutes known."];
  // the time before there was a camera is told on its own: it is no failure of one
  const none = covered(c.gaps) - covered(c.gaps.filter((g) => g.reason !== "no_camera" && !edge(c, g)));
  const rest = { ...c, unknown_s: Math.max(0, c.unknown_s - none) };
  if (rest.unknown_s < 2) rest.unknown_s = 0;  // rounding
  if (nobody(c)) out.push(cameras ? whyNothing(c) : "Not known for any of this time.");
  else if (!rest.not_watched_s && !rest.unknown_s) out.push(`No gap over 15 minutes known while there was a ${cameras ? "camera" : "sensor"}.`);
  else out.push(`${sayMissing(rest, cameras)}. ${cameras ? HIGHER : "Something may be missing."}`);
  out.push(...reasonsOf(c, at, cameras));
  if (c.gaps_more) out.push(`${c.gaps_more} earlier gap${c.gaps_more === 1 ? " is" : "s are"} not listed here, so the reasons above do not explain all of this.`);
  if (lost) out.push(`${lost[0].toUpperCase()}${lost.slice(1)}. ${HIGHER}`);
  return out;
}
// "Not watched for 3 h 20 min, and not known for 1 h", of the whole period, a day or a week. Where at least one camera was
// watching it says "not every camera".
function sayMissing(t, cameras = true) {
  const no = t.not_watched_s && duration(t.not_watched_s), ask = t.unknown_s && duration(t.unknown_s);
  if (t.some_s > t.watched_s) {
    const every = cameras ? "every camera was watching" : "every sensor was reporting";
    return no ? `Not ${every} for ${no}${ask ? `, and for ${ask} that is not known` : ""}` : `For ${ask} it is not known whether ${every}`;
  }
  return no ? `${cameras ? "Not watched" : "No reports"} for ${no}${ask ? `, and not known for ${ask}` : ""}` : `Not known for ${ask}`;
}
// The column "Watched"
function sayShare(t) {
  if (!t || !t.length_s) return "not known";
  if (t.watched_s === t.length_s) return "all of it";
  if (!t.some_s) return t.not_watched_s === t.length_s ? "none of it" : "not known";
  return t.watched_s ? `${duration(t.watched_s)} of ${duration(t.length_s)}` : `not by every camera (${duration(t.some_s)} by some)`;
}
// A day of the chart: "" (watched), "part" or "unknown" (no count can be given)
const dayMark = (t, count) => (!t || !t.length_s || t.state === "watched" ? "" : !t.some_s && !count ? "unknown" : "part");
// The period mostly begins within its first day: what is counted of that day then begins at this time. "": a whole day.
function beginsAt(c, day, zone) {
  const at = timeIn(c.since, zone);
  return at.slice(0, 10) === day && at.slice(11, 19) !== "00:00:00" ? at.slice(11, 16) : "";
}

// Whether every sensor (or `one` of them) was out for over 15 minutes between two readings (ms).
function outBetween(c, from, to, one = false) {
  const out = (g) => Math.min(to, Date.parse(g.to)) - Math.max(from, Date.parse(g.from)) > 900000;
  const gaps = c ? c.gaps.filter(out) : [];
  return gaps.some((g) => one || !g.sensors.length) || gaps.length > 0
    && c.sensors.every((s) => gaps.some((g) => g.sensors.some((x) => x.node_id === s.node_id && x.sensor_id === s.sensor_id)));
}
// The time between two readings, as it mostly is. An outage is no sign of it: with few readings it would seem usual.
// A reading does not name its sensor, so the outage of any one counts here, except when a sensor that sent nothing did
// so well before and after both readings (its own come up to 15 minutes late): then they are of another one. One with a
// fault may have sent them or not. Both are tried, and the shorter time is taken: better a gap too many than one hidden.
const aside = (c, a, b, faults) => c && { ...c, gaps: c.gaps.filter((g) =>
  g.state !== "not_watched" || (g.reason === "failed" && !faults) || (g.from !== c.since && Date.parse(g.from) > a - 900000)
    || (g.to !== c.until && Date.parse(g.to) < b + 900000)) };  // what reaches the end of the period may go on
function usualStep(times, c) {
  const pairs = times.slice(1).map((t, i) => [times[i], t]).filter(([a, b]) => !outBetween(c, a, b));
  return Math.min(...[true, false].map((faults) => {
    const steps = pairs.filter(([a, b]) => !outBetween(aside(c, a, b, faults), a, b, true)).map(([a, b]) => b - a).sort((a, b) => a - b);
    return steps[(steps.length - 1) >> 1] || 60000;
  }));
}
const isGap = (from, to, step, c) => to - from > Math.max(900000, 3 * step) || outBetween(c, from, to);

// Beside "Vehicles present"
function sayPresent(c) {
  if (!c || c.now === "watched") return "";
  if (c.now !== "not_watched" && c.now !== "unknown") return "not certain";
  const why = c.gaps.filter((g) => g.to === c.until).map((g) => g.reason);
  const all = (...reasons) => why.length && why.every((r) => reasons.includes(r));
  return all("failed") ? "not certain: a camera reports a fault"
    : all("silent", "not_heard", "not_shown") ? "not certain: a camera is not reporting" : "not certain: a camera may not be watching";
}
// Beside the alert rules: the server's one word for the last 15 minutes
const sayCamerasNow = (word) => ({ not_watched: "A camera is not watching now", unknown: "It is not known whether every camera is watching now" }[word] ?? "");

const CHANGES = {
  first_report: (s, t) => `${s} reported for the first time on ${t}. It counted nothing before.`,
  returned: (s, t) => `${s} reported again on ${t}. Before that, nothing counted as missing without it.`,
  removed: (s, t) => `${s} was removed on ${t}. From then on nothing counts as missing without it.`,
  zone_added: (s, t, z) => `The zone ${z} of ${s} is reported since ${t}. While it was not reported, nothing was counted in it.`,
  zone_shape: (s, t, z) => `The zone ${z} was redrawn on ${t}. Counts before and after are not comparable.`,
  zone_not_reported: (s, t, z) => `The zone ${z} of ${s} is no longer reported since ${t}.`,
  line_added: (s, t, z) => `The line ${z} of ${s} is reported since ${t}. While it was not reported, nothing was counted at it.`,
  line_shape: (s, t, z) => `The line ${z} was moved or turned round on ${t}. Counts before and after are not comparable.`,
  line_not_reported: (s, t, z) => `The line ${z} of ${s} is no longer reported since ${t}.`,
  detector: (s, t) => `What ${s} can detect changed on ${t}. Counts before and after are not comparable.`,
  view_taken: (s, t) => `${s} took the view it had on ${t} as the right one, after it had looked different or blocked. Counts before and after may not be comparable.`,
  choice: (s, t) => `Another camera was chosen for ${s} on ${t}. Counts before and after are not comparable.`,
  detector_settings: (s, t) => `The detector settings of ${s} changed on ${t}. Counts before and after are not comparable.`,
  radio_settings: (s, t) => `The settings of the radio ${s} changed on ${t}. Levels before and after are not comparable.`,
  radio_software: (s, t) => `The software of the radio ${s} changed on ${t}. Levels before and after may differ.`,
  software: (s, t) => `The software of ${s} changed on ${t}. Counts before and after may differ.`,
};
// Beside an alert banner: the kinds of change in the time it counts (the alert history names them)
const sayChanged = (whats = []) => (!whats.length ? ""
  : whats.every((w) => ["first_report", "returned", "removed"].includes(w)) ? "A camera was added or removed in this time"
    : "Cameras, zones or settings changed in this time");
// The newest changes to the cameras. A viewer's answer holds only when a camera came or went.
function sayChanges(c, at, most = 5) {
  if (!c) return [];
  const { today, moment } = coverageTimes(at), name = sensorNames(c);
  const on = (t) => (dayIn(t, at.zone) === today ? `${sayDay(today, today)}, ${moment(t)}` : moment(t)).replace(", ", " at ");
  const known = c.changes.filter((x) => Object.hasOwn(CHANGES, x.what)), more = known.length - most;
  const out = known.slice(0, most).map((x) =>
    (x.simulated ? "Simulated data · " : "") + CHANGES[x.what](name(x), on(x.at), x.zone));
  if (more > 0) out.push(`${more} earlier change${more === 1 ? " is" : "s are"} not listed here.`);
  if (c.changes_from) out.push(`What the zones and the software were before ${moment(c.changes_from)} is not recorded.`);
  return out;
}
// In the table of zones: what became of this one
function sayZone(c, zone, at) {
  const { today } = coverageTimes(at), day = (t) => sayDay(dayIn(t, at.zone), today);
  const words = { zone_added: "reported since", zone_shape: "redrawn on", zone_not_reported: "no longer reported since" };
  return c.changes.filter((x) => x.zone === zone && Object.hasOwn(words, x.what)).slice(0, 3).map((x) => `${words[x.what]} ${day(x.at)}`).join(", ");
}

// The cameras of this period that nobody watched through and that were last heard long ago, or whose reports are no
// longer stored. `sensors`: the answer of /api/sensors. An admin can say that such a camera was removed.
// One that is heard now is not silent, whatever its clock says, unless all it says is that it is switched off: the node
// does so for as long as it is, also for a camera that was taken down.
function longSilent(c, sensors, now) {
  if (!c) return [];
  const same = (x, s) => x.node_id === s.node_id && x.sensor_id === s.sensor_id;
  const removed = (s) => c.changes.find((x) => same(x, s) && ["first_report", "returned", "removed"].includes(x.what))?.what === "removed";
  return c.sensors.filter((s) => s.watched_s === 0 && !removed(s)).map((s) => {
    const heard = Object.entries(sensors).find(([id, x]) => x.node_id === s.node_id && (id === s.sensor_id || id === `${s.node_id}/${s.sensor_id}`));
    const here = heard?.[1].stale === false, off = here && heard[1].reported_state === "disabled";
    return { node: s.node_id, sensor: s.sensor_id, last: off ? null : heard?.[1].last_seen ?? null, here, off };
  }).filter((s) => s.off || !s.here && (s.last === null || now - Date.parse(s.last) > GONE_DAYS * 86400000));
}

// How many events and how many rows about coverage an exported file holds. Those rows stand before the events.
async function countRows(blob, format) {
  const covers = (line) => (format === "csv" ? line.split(",", 3)[2] ?? "" : String(JSON.parse(line).event_type)).startsWith("coverage.");
  let rest = "", events = 0, rows = 0, head = format === "csv";
  const take = (line) => {
    if (!line.trim()) return;
    if (head) head = false; else if (!events && covers(line)) rows++; else events++;
  };
  const reader = blob.stream().pipeThrough(new TextDecoderStream()).getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    const lines = (rest + value).split("\n");
    rest = lines.pop();
    lines.forEach(take);
  }
  take(rest);
  return { events, rows };
}
