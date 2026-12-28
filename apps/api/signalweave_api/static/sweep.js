"use strict";
// Sweep (ADR-0047): a signal strength meter per band, for searching one's own car and belongings. The quiet reading and
// the peaks are kept in this page only. Data is written with textContent only. Nothing old is shown as current.

const SWEEP_EVERY_MS = 2000, SWEEP_FRESH_S = 30, SWEEP_QUIET_S = 45, SWEEP_OFFERS_EVERY = 3, SWEEP_WAIT_MS = 5000;
let sweepTimer = null, sweepRun = 0, sweepSince = "", sweepPeaks = {}, sweepQuiet = {}, sweepData = null;
let sweepSeen = {}, sweepClearNext = false;  // every row shown so far: a radio that falls silent stays, as silent

const sweepKey = (r) => `${r.node} ${r.sensor} ${r.band}`;

// One row per node, radio and band: its newest level, the highest since `since`, and how far the newest is above the
// quiet one. `stale`: that level is not the one now, so it says nothing against quiet.
function sweepRows(data, peaks, quiet, since) {
  return data.rows.map((r) => {
    const key = sweepKey(r), power = r.points.at(-1)[1], stale = r.age_s > SWEEP_FRESH_S;
    const heard = r.points.filter((p) => p[0] > since).map((p) => p[1]);
    if (heard.length) peaks[key] = Math.max(peaks[key] ?? -Infinity, ...heard);
    return { ...r, key, power, stale, peak: peaks[key] ?? null, above: !stale && key in quiet ? power - quiet[key] : null };
  });
}

// The rows of this answer, and those shown before that it no longer has, as old as they have become.
function sweepKeep(data, seen) {
  const now = Date.parse(data.until), out = { ...data, rows: [...data.rows] };
  for (const r of data.rows) seen[sweepKey(r)] = { row: r, at: now };
  for (const [key, { row, at }] of Object.entries(seen)) {
    if (!data.rows.some((r) => sweepKey(r) === key)) out.rows.push({ ...row, age_s: row.age_s + (now - at) / 1000 });
  }
  // a radio that reads all it is asked for has no band that fell silent: what is old of it is from another setting
  const radio = (r) => `${r.node} ${r.sensor}`, fresh = {};
  for (const r of data.rows) if (r.age_s <= SWEEP_FRESH_S) (fresh[radio(r)] ??= []).push(r);
  out.rows = out.rows.filter((r) => {
    const now_read = fresh[radio(r)];
    if (r.age_s <= SWEEP_FRESH_S || !now_read || now_read.length < Math.max(...now_read.map((f) => f.band_count))) return true;
    delete seen[sweepKey(r)];
    return false;
  });
  return out;
}

// The quiet level of each band that is being read now: the middle one of the last readings, not one instant.
function sweepQuietOf(data) {
  const out = {};
  for (const r of data.rows) {
    if (r.age_s > SWEEP_FRESH_S) continue;
    const last = Date.parse(r.points.at(-1)[0]);
    const levels = r.points.filter((p) => last - Date.parse(p[0]) <= SWEEP_QUIET_S * 1000).map((p) => p[1]).sort((a, b) => a - b);
    out[sweepKey(r)] = levels[Math.floor(levels.length / 2)];
  }
  return out;
}

// What to say under the meter, worst first.
function sweepNotes(rows) {
  if (!rows.length) return ["NOTHING IS BEING SEARCHED: no sweep readings in the last 10 minutes. An admin starts one with Scan; after one has ended, press Stop scan first. If a scan was started just now and nothing comes within a minute, the radio is not delivering."];
  const notes = [], radios = {};
  for (const r of rows) (radios[`${r.node} ${r.sensor}`] ??= []).push(r);
  for (const [name, of] of Object.entries(radios)) {
    const read = of.filter((r) => !r.stale).length, asked = Math.max(...of.map((r) => r.band_count || 0));
    if (read < Math.max(asked, of.length)) notes.push(`NOT ALL BANDS ARE BEING SEARCHED: ${read} of ${Math.max(asked, of.length)} of ${name} have a current reading.`);
  }
  if (rows.some((r) => r.stale)) notes.push("NO READING can also mean that the sweep has ended, the radio has failed, or the clocks of the node and the server differ.");
  if (rows.some((r) => r.flags.includes("overflow") || r.flags.includes("rate_suspect")))
    notes.push("The radio reports lost or doubtful samples: levels may be wrong.");
  if (rows.some((r) => r.simulated)) notes.push("Some of these readings are SIMULATED: they say nothing about what is around you.");
  if (rows.some((r) => r.flags.includes("uncalibrated"))) notes.push("Levels are relative, not calibrated: compare them with the quiet reading only.");
  return notes;
}

function sweepStop() {
  clearTimeout(sweepTimer); sweepTimer = null; sweepRun++;  // an answer that is still on its way is dropped
}

function sweepBlank(note) {
  sweepData = null;
  $("#sweepbands").replaceChildren(); $("#sweepnote").textContent = note;
}

// Back to the start: at sign-out, so that nothing stays for the next person at this screen.
function sweepForget() {
  sweepStop(); sweepPeaks = {}; sweepQuiet = {}; sweepSince = ""; sweepSeen = {}; sweepClearNext = false;
  sweepBlank("");
  sweepRadios = [];
  ["#sweepradio", "#sweepcountry", "#sweepstate"].forEach((s) => $(s).replaceChildren());
  $("#sweepstartrow").hidden = true;
}

function sweepClear() {
  sweepPeaks = {};
  if (sweepData) sweepSince = sweepData.until;  // what was heard before this is not a peak any more
  else sweepClearNext = true;
}

function sweepSetQuiet() {
  sweepQuiet = sweepData ? sweepQuietOf(sweepData) : {};
  sweepClear();
  const n = Object.keys(sweepQuiet).length;
  $("#sweepquiet").textContent = n ? `Quiet reading taken for ${n} band${n === 1 ? "" : "s"}.`
    : "No current readings: no quiet reading was taken.";
}

function sweepDraw(answer) {
  if (sweepClearNext) { sweepSince = answer.until; sweepClearNext = false; }
  const data = sweepData = sweepKeep(answer, sweepSeen);
  const rows = sweepRows(data, sweepPeaks, sweepQuiet, sweepSince);
  const several = new Set(rows.map((r) => `${r.node} ${r.sensor}`)).size > 1;
  $("#sweepbands").replaceChildren(...rows.map((r) => {
    const row = el("div", null, "sweeprow"), meter = el("meter"), name = coded("strong", "band", r.band);
    if (several) name.append(el("span", ` ${r.node} ${r.sensor}`, "muted"));
    Object.assign(meter, { min: -100, max: 0, value: r.stale ? -100 : r.power, hidden: r.stale });  // empty is not quiet
    meter.setAttribute("aria-label", r.stale ? `${r.band}: no current reading` : `${r.band}: ${Math.round(r.power)} dB`);
    row.append(name, meter,
      el("span", r.stale ? `NO READING for ${Math.round(r.age_s)} s` : `${Math.round(r.power)} dB, ${Math.round(r.age_s)} s ago`,
        r.stale ? "bad" : null),
      el("span", r.peak === null ? "" : `peak ${Math.round(r.peak)} dB`, "muted"),
      el("span", r.above === null ? "" : `${r.above >= 0 ? "+" : ""}${Math.round(r.above)} dB against quiet`,
        r.above >= 10 ? "bad" : "muted"));
    return row;
  }));
  $("#sweepnote").textContent = sweepNotes(rows).join(" ");
}

// The radios that can be told to scan, from what their nodes offer (options.js). A scan is a choice like any other, so
// it is sent the same way and takes the password.
let sweepRadios = [], sweepPolls = 0;
async function sweepOffers() {
  if (!me || me.role !== "admin") return;
  const mine = session, list = await api("/api/sensor-options").catch(() => null);
  if (mine !== session) return;
  if (list === null) { $("#sweepstate").textContent = "The server does not say now what the radios offer."; return; }
  sweepRadios = list.filter((s) => s.choices.some((o) => o.option.startsWith("scan-")));
  const pick = $("#sweepradio"), had = pick.value, names = sweepRadios.map((s) => `${s.node_id} ${s.sensor_id}`);
  if ([...pick.options].map((o) => o.textContent).join() !== names.join()) {  // else an open list would close
    pick.replaceChildren(...names.map((name, i) => Object.assign(el("option", name), { value: String(i) })));
    if (sweepRadios[had]) pick.value = had;
  }
  $("#sweepradiorow").hidden = sweepRadios.length < 2;
  sweepState();
}
function sweepState() {
  const radio = sweepRadios[$("#sweepradio").value], now = radio?.choices.find((o) => o.chosen)?.option || "";
  $("#sweepscan").disabled = !radio || radio.waiting || now.startsWith("scan-") || !$("#sweepcountry").value;
  $("#sweepstop").disabled = !radio || radio.waiting || !now.startsWith("scan-");
  $("#sweepstate").textContent = !radio ? "No radio offers a scan. It needs a fixed gain (gain_db), remote settings and a current version on its node."
    : radio.waiting ? ($("#sweepstate").textContent.startsWith("Sent") ? $("#sweepstate").textContent : "Waiting for the node.") : now.startsWith("scan-") ? "Scan chosen. It ends by itself; press Stop scan before another." : "";
}
function sweepCountries(countries) {
  const pick = $("#sweepcountry");
  if (pick.options.length) return;
  // no guess: a wrong country gives a quiet meter, which reads as good news
  pick.replaceChildren(Object.assign(el("option", "Choose a country"), { value: "" }),
    ...countries.map(([code, name, plan]) => Object.assign(el("option", name), { value: code, title: plan })));
  sweepState();
}
function sweepSend(option, title, go) {
  const radio = sweepRadios[$("#sweepradio").value];
  if (!radio || !option) return;
  askFirst(title, option === "installed" ? `The radio of ${radio.node_id} goes back to its installed setting.`
    : `${radio.node_id} changes as soon as it receives it. Only the listed mobile and short-range bands are heard.`, go, true,
    (more) => api(`/api/nodes/${encodeURIComponent(radio.node_id)}/settings`, { method: "POST",
      body: JSON.stringify({ options: { [radio.sensor_id]: option }, ...more }) }),
    (out) => { $("#sweepstate").textContent = sentText(out); $("#sweepscan").disabled = $("#sweepstop").disabled = true; });
}
function sweepScan() {
  const country = $("#sweepcountry").selectedOptions[0];
  if (country?.value) sweepSend(`scan-${country.title}`, `Scan the bands listed for ${country.textContent}?`, "Start the scan");
}
function sweepEnd() { sweepSend("installed", "Stop the scan?", "Stop the scan"); }

async function sweepPoll() {
  const run = sweepRun, data = await api("/api/sweep", { limit: SWEEP_WAIT_MS }).catch(() => null);
  if (run !== sweepRun) return;  // stopped or forgotten meanwhile
  if (tab !== "Radio" || !me || me.role === "viewer") return sweepStop();
  if (data && ++sweepPolls % SWEEP_OFFERS_EVERY === 0) sweepOffers();  // the node's answer, without a reload
  if (data) { sweepCountries(data.countries || []); sweepDraw(data); }
  else sweepBlank("The server does not answer: there are no current readings.");
  sweepTimer = setTimeout(sweepPoll, SWEEP_EVERY_MS);
}

// Called each time the Radio page is drawn.
function sweepShow() {
  $("#sweepcard").hidden = !me || me.role === "viewer";
  $("#sweepstartrow").hidden = !me || me.role !== "admin";
  if (!$("#sweepcard").hidden) sweepOffers();
  if (!$("#sweepcard").hidden && sweepTimer === null) { sweepBlank(""); sweepTimer = 0; sweepPoll(); }
}
