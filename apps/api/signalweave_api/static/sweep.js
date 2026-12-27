"use strict";
// Sweep (ADR-0047): a signal strength meter per band, for searching one's own car and belongings. The quiet reading and
// the peaks are kept in this page only. Data is written with textContent only.

const SWEEP_EVERY_MS = 2000, SWEEP_FRESH_S = 15;
let sweepTimer = null, sweepPeaks = {}, sweepQuiet = {}, sweepLatest = {};

// One row per band: its newest level, the highest since "clear", and how far that newest one is above the quiet one.
// A reading older than SWEEP_FRESH_S is not the level now, and says so.
function sweepRows(data, peaks, quiet, latest) {
  return Object.keys(data.bands).sort().map((band) => {
    const points = data.bands[band], [at, power] = points.at(-1), old = (Date.parse(data.until) - Date.parse(at)) / 1000;
    peaks[band] = Math.max(peaks[band] ?? -Infinity, ...points.map((p) => p[1]));
    latest[band] = power;
    return { band, power, old, peak: peaks[band], above: band in quiet ? power - quiet[band] : null };
  });
}

function sweepStop() {
  clearTimeout(sweepTimer); sweepTimer = null;
}

// Back to the start: at sign-out, so that nothing stays for the next person at this screen.
function sweepForget() {
  sweepStop(); sweepPeaks = {}; sweepQuiet = {}; sweepLatest = {};
  $("#sweepbands").replaceChildren(); $("#sweepnote").textContent = "";
}

function sweepDraw(data) {
  const rows = sweepRows(data, sweepPeaks, sweepQuiet, sweepLatest);
  $("#sweepbands").replaceChildren(...rows.map((r) => {
    const row = el("div", null, "sweeprow"), meter = el("meter");
    Object.assign(meter, { min: -100, max: 0, value: r.power });
    meter.setAttribute("aria-label", `${r.band}: ${Math.round(r.power)} dB`);
    const stale = r.old > SWEEP_FRESH_S;
    row.append(coded("strong", "band", r.band), meter,
      el("span", stale ? `no reading for ${Math.round(r.old)} s` : `${Math.round(r.power)} dB`, stale ? "bad" : null),
      el("span", `peak ${Math.round(r.peak)} dB`, "muted"),
      el("span", r.above === null ? "" : `${r.above >= 0 ? "+" : ""}${Math.round(r.above)} dB against quiet`,
        r.above >= 10 && !stale ? "bad" : "muted"));
    return row;
  }));
  $("#sweepnote").textContent = !rows.length
    ? "No sweep readings in the last 2 minutes. An admin starts a sweep by choosing the sweep setting of the radio under Admin."
    : data.simulated ? "These readings are SIMULATED: they say nothing about what is around you." : "";
}

async function sweepPoll() {
  const mine = sweepTimer, data = await api("/api/sweep?seconds=120").catch(() => null);
  if (mine !== sweepTimer) return;  // stopped or started again meanwhile
  if (tab !== "Radio" || !me || me.role === "viewer") return sweepStop();
  if (data) sweepDraw(data);
  else $("#sweepnote").textContent = "The server does not answer: these are not the levels now.";
  sweepTimer = setTimeout(sweepPoll, SWEEP_EVERY_MS);
}

// Called each time the Radio page is drawn.
function sweepShow() {
  $("#sweepcard").hidden = !me || me.role === "viewer";
  if (!$("#sweepcard").hidden && sweepTimer === null) { sweepTimer = 0; sweepPoll(); }
}
