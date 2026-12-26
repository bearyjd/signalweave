"use strict";
// The audit log on the Admin view: the newest records, then older ones; all, or only some kinds (ADR-0042). Loaded before
// app.js, whose helpers it uses only once that has run.
let auditStep = 100, auditGen = 0;  // how many records at a time
let auditRows = [], auditNext = null, auditAbout = "";  // what is listed, newest first; where the older ones begin, null if there are none; of which kinds
function resetAudit() {
  auditGen++; auditRows = []; auditNext = null; auditAbout = "";
  $("#auditabout").value = ""; $("#auditolder").hidden = true; $("#auditmsg").textContent = "";
}
// Older ones are of the kinds that are listed. Otherwise those of the choice: when the view is loaded again, as many as are listed.
async function loadAudit(older = false) {
  const n = ++auditGen, about = older ? auditAbout : $("#auditabout").value;
  const limit = older || about !== auditAbout ? auditStep : Math.min(2000, Math.max(auditStep, auditRows.length));
  if (about !== auditAbout) $("#auditolder").hidden = true;  // until the list is of that choice
  let log;
  try {
    log = await api(`/api/audit?limit=${limit}${about ? `&about=${about}` : ""}${older ? `&before=${auditNext}` : ""}`);
  } catch (e) {
    if (n === auditGen) { $("#auditabout").value = auditAbout; $("#auditolder").hidden = auditNext === null; }
    throw e;
  }
  if (n !== auditGen) return;  // asked for again since, or signed out
  auditRows = older ? [...auditRows, ...log.records] : log.records; auditNext = log.next; auditAbout = about;
  $("#chain").textContent = log.chain_intact ? "Hash chain intact." : "Hash chain BROKEN: records were altered.";
  $("#chain").className = log.chain_intact ? "good" : "bad";
  table($("#audit"), ["Time", "Action", "Detail"], auditRows.map(([t, k, d]) => {
    const td = el("td");
    td.append(el("span", timesIn(facts(d), shownZone()), "said"), el("code", JSON.stringify(d), "raw"));
    return [when(t), coded("td", "audit", k), td];
  }), about ? "No record of this kind is kept." : "Nothing has been recorded yet.");
  $("#auditolder").hidden = auditNext === null;
  $("#auditmsg").textContent = `${auditRows.length} record${auditRows.length === 1 ? "" : "s"} listed, ${auditNext === null ? "back to the oldest that is kept" : "and there are older ones"}.`;
}
function setUpAudit() {
  const again = (older) => loadAudit(older).catch((e) => {
    if (!(e instanceof SignedOut)) $("#auditmsg").textContent = `The records could not be loaded: ${e.message}. What is listed is unchanged.`;
  });
  $("#auditabout").onchange = () => again(false);
  $("#auditolder").onclick = () => again(true);
}
