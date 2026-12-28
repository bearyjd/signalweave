"use strict";
// Count check (ADR-0030, experimental): a person taps once for each one that enters a zone, or passes a line one way,
// and the server compares that with what the camera counted. Loaded before app.js, whose helpers (api, el, $, load) it uses only once that has run.
// While the tapping page is open, this page asks the server for nothing else and shows no other answer (`countHides`):
// any other view could show what the camera counted, and that would steer the person. Nothing is lost by it: whoever
// asked just waits until the tapping page is closed (api() in app.js).

// ---- in words: pure functions ------------------------------------------------------------------------------------
const COUNT_KINDS = { person: "people", vehicle: "vehicles", animal: "animals", package: "packages" };
const COUNT_VOID = {
  clock: "the clocks of the server and the node differed by more than 3 seconds, or that could not be checked",
  not_watched: "the camera is not known to have been watching",
  redrawn: "the zone was changed during the check",
  software: "the camera's software or detector changed during the check",
  other_camera: "another camera was chosen for this sensor during the check",
  deleted: "the camera's reports of that time were deleted",
  no_report: "no later report of the camera arrived within a day" };
const COUNT_LIMITS = "One place, one time, one person's tally. It does not say how the camera does at night, in rain or elsewhere.";
const COUNT_VOID_LINE = { redrawn: "the line was changed during the check" };
const passesOf = (n) => `${n} ${n === 1 ? "pass" : "passes"}`;

function countTimes(check, zone) {  // "24 December 2026, 14:00 to 14:20"
  const day = (t) => { const [y, m, d] = dayIn(t, zone).split("-").map(Number); return `${d} ${MONTHS[m - 1]} ${y}`; };
  const from = day(check.started), minute = (t) => timeIn(t, zone).slice(11, 16);
  const to = check.ended && `${day(check.ended) === from ? "" : `${day(check.ended)}, `}${minute(check.ended)}`;
  return `${from}, ${minute(check.started)}${to ? ` to ${to}` : ""} (${zone})`;
}
const isLine = (check) => check.line !== undefined;
const countWhere = (check) => (isLine(check) ? `going ${check.way} at line ${check.line}` : `in ${check.zone}`);
// The lines of one check, the result first. A result is always "18 of 20", never a percentage or a verdict.
function sayCheck(check, zone) {
  const { passes, hits, misses, close } = check, judged = hits + misses, wrong = check.false;
  if (check.state === "running") return [`Running: ${passesOf(passes)} tapped so far.`];
  if (check.state === "settling") {
    return [`${passesOf(passes)} tapped. Waiting for what the camera counted until then: a few minutes, or longer if its node is cut off.`];
  }
  const lines = [];
  const why = (isLine(check) && COUNT_VOID_LINE[check.reason]) || (COUNT_VOID[check.reason] ?? check.reason);
  if (check.state === "void") lines.push(`No result: ${why}. ${passesOf(passes)} tapped.`);
  else {
    const said = judged ? `${hits} of ${passesOf(judged)} counted, ${misses} missed` : passes ? "No pass could be compared" : "Nobody passed";
    lines.push(`${said}, ${wrong} false ${wrong === 1 ? "count" : "counts"} in ${duration(check.watched_s)}.`);
    if (check.not_judged) lines.push(`${check.not_judged}${judged ? " more" : ""} ${check.not_judged === 1 ? "pass was" : "passes were"} not compared: the camera is not known to have been watching then.`);
    if (check.range) lines.push(`If passes like these were repeated, between about ${check.range[0]} and ${check.range[1]} of 100 would fit this result.`);
    else if (judged) lines.push("Too few passes for a range (10 needed).");
    if (close) lines.push(`${passesOf(close)} came less than 15 seconds after or before another. Which of them were missed cannot be told, only how many.`);
  }
  if (check.redrawn) lines.push(`The ${isLine(check) ? "line" : "zone"} has been changed since (${timeIn(check.redrawn, zone).slice(0, 16)}): this is about its old ${isLine(check) ? "place" : "shape"}.`);
  if (check.software && check.state === "done") lines.push(`The camera's software or detector has changed since (${timeIn(check.software, zone).slice(0, 16)}): this is about the old one.`);
  if (check.state === "done") lines.push(check.simulated ? "Simulated events, not a measurement." : COUNT_LIMITS);
  return lines;
}

// The taps of one check as the page keeps them: numbered, with the time since the start, until the server has them.
function tapList() {
  const live = [], unsent = new Map(), undone = new Set();
  let last = 0;
  return {
    get count() { return live.length; },
    get full() { return live.length >= 500 || last >= 1000; },
    add(at) { live.push(++last); unsent.set(last, at); },
    undo() {
      if (!live.length) return;
      const n = live.pop();
      unsent.delete(n); undone.add(n);  // the server may have it already, or only later
    },
    // what to send now, and what to call once the server has taken it
    batch() {
      const taps = [...unsent].map(([n, at_ms]) => ({ n, at_ms })), undo = [...undone];
      return { taps, undo, taken() { taps.forEach((t) => unsent.delete(t.n)); undo.forEach((n) => undone.delete(n)); } };
    },
  };
}

// ---- the card ----------------------------------------------------------------------------------------------------
let countDrawn = null, countLines = [];  // the lines of the picker, for the words of which side is "in"

function resetCount() {  // at sign-out
  if (tally) endTally("");
  countDrawn = null; countLines = [];
  ["#countway", "#countplace", "#countlist", "#countmsg", "#countnote"].forEach((s) => $(s).replaceChildren());
  $("#countbox").hidden = $("#counttools").hidden = true;
}
// What can be counted: each zone, and each way of each line
const countPlaces = (zones, lines) => [...zones.map((z) => [z.node_id, z.sensor_id, z.zone]),
  ...lines.flatMap((l) => ["in", "out"].map((way) => [l.node_id, l.sensor_id, l.line, way]))];
function countKinds() {  // nothing counts a package at a line
  const line = !!$("#countplace").value && JSON.parse($("#countplace").value).length > 3, kind = $("#countkind");
  [...kind.options].forEach((o) => { if (o.value === "package") o.disabled = line; });
  if (line && kind.value === "package") kind.value = "person";
  const way = line ? chosenWay(JSON.parse($("#countplace").value)) : "";
  $("#countway").textContent = way ? `Tap only for those who go ${way}` : "";
}
// Which side of the picture one way of a line leads to. The tapping page covers the map, so it is said in words.
function sayWayTowards(points, way, W, H) {
  return `${way}, towards ${inTowards(way === "in" ? points : turnedRound(points), W, H)} of the camera's picture.`;
}
function chosenWay([node, sensor, name, way]) {
  const line = countLines.find((l) => l.node_id === node && l.sensor_id === sensor && l.line === name);
  if (!line) return "";
  // of the shape of the map, if that shows this camera; else of the map without a picture
  const shown = $("#zonecam").value === cameraOf(line);
  return sayWayTowards(line.points, way, ...(shown ? mapShape() : [640, 360]));
}
function drawCounts(out, zones, lines) {
  const admin = me.role === "admin", places = countPlaces(zones, lines);
  countLines = lines;
  $("#countbox").hidden = !out.checks.length && !(admin && places.length);
  $("#counttools").hidden = !admin || !places.length;
  $("#countstart").onclick = () => startTally();
  const key = JSON.stringify([out, places, shownZone(), me.role]);
  if (key === countDrawn) return;  // not redrawn under a person who is on one of its buttons
  countDrawn = key;
  const pick = $("#countplace"), chosen = pick.value;
  pick.replaceChildren(...places.map((p) => Object.assign(el("option", `${p[3] ? `Line ${p[2]}, ${p[3]}` : p[2]} (${p[0]}/${p[1]})`), { value: JSON.stringify(p) })));
  if ([...pick.options].some((o) => o.value === chosen)) pick.value = chosen;
  pick.onchange = countKinds; countKinds();
  $("#countnote").textContent = out.note;
  const items = out.checks.map((c) => countItem(c, admin)), older = el("details");
  older.append(el("summary", `${items.length - 5} older`), ...items.slice(5));
  $("#countlist").replaceChildren(...items.slice(0, 5), ...(items.length > 5 ? [older] : []));
}
function countItem(check, admin) {
  const box = el("div", null, "countcheck"), head = el("p", null, "counthead"), zone = shownZone();
  head.append(`${countTimes(check, zone)}, ${check.node_id}/${check.sensor_id}, ${COUNT_KINDS[check.kind] ?? check.kind} ${countWhere(check)}, tapped by ${check.by}`);
  if (check.simulated) head.append(" ", simBadge());
  box.append(head, ...sayCheck(check, zone).map((line, i) => el("p", line, i ? "muted" : "")));
  if (admin) {
    const button = (text, act) => {
      const b = el("button", text, "quiet"); b.type = "button"; b.onclick = act;
      b.setAttribute("aria-label", `${text} the check of ${countTimes(check, zone)}`); box.append(b, " ");
    };
    const url = `/api/countchecks/${check.id}`;
    if (check.state === "running") button("Stop", () => countCall(`${url}/stop`, { method: "POST", body: "{}" }));
    button("Delete", () => { if (confirm("Delete this count check? This cannot be undone.")) countCall(url, { method: "DELETE" }); });
  }
  return box;
}
async function countCall(path, options) {
  let problem = "";
  try { await api(path, options); } catch (e) { rethrowSignedOut(e); problem = e.message; }
  $("#countmsg").textContent = problem;
  await loadCounts();
}
async function loadCounts() {
  const n = ++overviewGen;
  try {
    const [out, zones, lines] = await Promise.all([api("/api/countchecks"), api("/api/zones"), api("/api/lines")]);
    if (newest("counts", n)) drawCounts(out, zones, lines);
  } catch (e) { rethrowSignedOut(e); }  // the view says it when the server does not answer
}

// ---- tapping -----------------------------------------------------------------------------------------------------
const CONTACT_MS = 5000, COUNT_ANSWER_MS = 4000, MOST_MS = 3600000;
let tally = null;  // from the press of Start until the end: {id, zero, taps, ...}
const countHides = (path = "") => !!tally?.page && !path.startsWith("/api/logout") && !path.startsWith("/api/countchecks");
let countWaits = [];
const countOver = async (path) => { while (countHides(path)) await new Promise((go) => countWaits.push(go)); };
const pause = (ms) => new Promise((done) => setTimeout(done, ms));

async function startTally() {
  if (tally || !$("#countplace").value) return;
  const place = JSON.parse($("#countplace").value), [node, sensor, name, way] = place, mine = tally = { taps: tapList() };
  const towards = way ? chosenWay(place) : "";
  $("#countmsg").textContent = "Starting…"; $("#countstart").disabled = true;
  const asked = performance.now();
  try {
    const { id } = await api("/api/countchecks", { method: "POST", signal: AbortSignal.timeout(10000),
      body: JSON.stringify({ node, sensor, ...(way ? { line: name, way } : { zone: name }), kind: $("#countkind").value }) });
    const waited = performance.now() - asked;
    if (waited > 2000 || document.hidden) {  // when the server started is not known well enough, or nobody is looking
      await api(`/api/countchecks/${id}`, { method: "DELETE", signal: AbortSignal.timeout(COUNT_ANSWER_MS) }).catch(rethrowSignedOut);
      throw new LoadError("The connection is too slow just now, so nothing was started. Try again.");
    }
    if (tally !== mine) return;
    Object.assign(mine, { id, zero: asked + waited / 2, name, way, towards });
    $("#countmsg").textContent = "";
    openTally(mine);
    keepContact(mine);
  } catch (e) {
    if (tally === mine) { tally = null; $("#countstart").disabled = false; }
    if (!(e instanceof SignedOut)) { $("#countmsg").textContent = e.message; loadCounts().catch(unlessSignedOut); }
  }
}
const sinceStart = (t) => Math.max(0, Math.round(performance.now() - t.zero));

// What the tapping page says of a zone, or of one way of a line
const tallyWords = (name, way, towards) => (way
  ? { title: `Counting at line ${name}, ${way}`, tap: `One went ${way} over ${name}`,
    how: `Tap each time one passes over the line going ${towards || `${way}.`} Do not tap for the other way. Two together are two taps. One who turns back on the line is none. Keep this page open.` }
  : { title: `Counting in ${name}`, tap: `One entered ${name}`,
    how: "Tap each time one enters the zone. Two together are two taps. Out and straight back in is one. Keep this page open." });
function openTally(t) {
  const page = t.page = el("dialog", null, "tally"), row = el("div", null, "tallyrow");
  const button = (text, act, cls) => { const b = el("button", text, cls); b.type = "button"; b.onclick = act; return b; };
  t.count = el("p", "0 tapped", "tallycount"); t.count.setAttribute("role", "status");
  t.time = el("p", null, "muted"); t.said = el("p", null, "tallysaid"); t.said.setAttribute("role", "status");
  const changed = () => { t.count.textContent = `${t.taps.count} tapped`; t.undo.disabled = !t.taps.count; };
  const words = tallyWords(t.name, t.way, t.towards);
  t.big = button(words.tap, () => {
    if (t.stopping) return;
    if (t.taps.full) { t.said.textContent = "This check is full. Stop it to see the result."; return; }
    t.taps.add(Math.min(sinceStart(t), MOST_MS)); changed();
  }, "tallytap");
  t.undo = button("Undo last", () => { if (!t.stopping) t.taps.undo(); changed(); t.big.focus(); }, "quiet");
  t.undo.disabled = true;
  t.stop = button("Stop", () => stopTally(t), "quiet");
  row.append(t.undo, t.stop);
  const title = el("h2", words.title); title.id = "tallytitle"; page.setAttribute("aria-labelledby", title.id);
  page.append(title, el("p", words.how),
    t.count, t.time, t.said, row, t.big);
  page.addEventListener("keydown", (ev) => { if (ev.repeat) ev.preventDefault(); });  // a key held down is one tap
  page.addEventListener("cancel", (ev) => ev.preventDefault());  // Escape does not end it
  page.addEventListener("close", () => { if (tally === t) leaveTally(); });  // the browser closed it all the same
  document.body.append(page);
  page.showModal(); t.big.focus();
  t.wake = navigator.wakeLock?.request("screen").catch(() => null);  // where the browser has it: the screen stays on
}

// Everything the server does not have yet. True once it took it; the answer in `t.answer`.
async function sendTaps(t, what, extra, keepalive = false) {
  const { taps, undo, taken } = t.taps.batch();
  const answer = await api(`/api/countchecks/${t.id}/${what}`, { method: "POST", keepalive, signal: AbortSignal.timeout(COUNT_ANSWER_MS),
    body: JSON.stringify({ elapsed_ms: sinceStart(t), taps, undo, ...extra }) });
  if (answer.taken) taken();
  t.answer = answer;
  return answer.taken;
}
const refused = (e) => e.status >= 400 && e.status < 500 && e.status !== 429;
const whyRefused = (e) => (e.status === 404 ? "This count check was deleted." : `The count check cannot go on: ${e.message}`);

async function keepContact(t) {
  while (tally === t && !t.stopping) {
    t.sending = sendTaps(t, "taps").then((taken) => {
      if (tally !== t || t.stopping) return;
      if (t.answer.state !== "running") endTally("The count check is over: contact with the server was lost for two minutes, or it was stopped elsewhere.");
      else t.said.textContent = taken ? "" : "The server's clock and this page's do not agree just now. Go on tapping: your taps are kept and sent again.";
    }, (e) => {
      if (tally !== t || t.stopping || e instanceof SignedOut) return;
      if (refused(e)) endTally(whyRefused(e));
      else t.said.textContent = "No connection just now. Go on tapping: your taps are kept and sent again.";
    });
    await t.sending;
    if (tally !== t) return;
    t.time.textContent = `Counting for ${duration(sinceStart(t) / 1000)}.`;
    if (sinceStart(t) >= MOST_MS) return void stopTally(t);
    await pause(CONTACT_MS);
  }
}
async function stopTally(t) {
  if (t.stopping) return;
  t.stopping = true;
  const end_ms = t.end_ms = sinceStart(t);
  t.big.disabled = t.undo.disabled = t.stop.disabled = true;
  t.said.textContent = "Sending your last taps…";
  await t.sending;
  let said = "The server could not be reached. The check ends at its last contact, with the taps that arrived until then.";
  for (let i = 0; i < 5 && tally === t; i++) {
    try {
      if (await sendTaps(t, "stop", { end_ms }) || t.answer.state !== "running") { said = ""; break; }
    } catch (e) {
      if (e instanceof SignedOut) return;
      if (refused(e)) { said = whyRefused(e); break; }
    }
    await pause(2000);
  }
  if (tally !== t) return;
  if (said && !said.startsWith("This")) api(`/api/countchecks/${t.id}/stop`, { method: "POST", body: "{}" }).catch(() => {});
  endTally(said || `Stopped with ${passesOf(t.answer.passes)}. The result comes in a few minutes, below.`);
}
// The page is hidden or goes away: nobody is tapping any more, so it ends now. The request outlives the page.
function leaveTally() {
  const t = tally;
  if (!t?.id) return;
  t.stopping = true;
  sendTaps(t, "stop", { end_ms: t.end_ms ?? sinceStart(t) }, true).catch(() => {});
  endTally("The count check ended when you left its page.");
}
function endTally(said) {
  const t = tally;
  tally = null;
  t.wake?.then((lock) => lock?.release()).catch(() => {});
  if (t.page) { t.page.close(); t.page.remove(); }
  countWaits.splice(0).forEach((go) => go());
  $("#countstart").disabled = false;
  $("#countmsg").textContent = said;
  if (!me) return;
  $("#countstart").focus();
  load(tab); pollAlerts().catch(unlessSignedOut);  // these were skipped meanwhile
}
document.addEventListener("visibilitychange", () => { if (document.hidden) leaveTally(); });
addEventListener("pagehide", leaveTally);
