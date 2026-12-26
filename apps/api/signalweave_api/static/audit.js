"use strict";
// The audit log on the Admin view: the newest records, then older ones, all or only those of accounts and sign-ins. Loaded
// before app.js, whose helpers it uses only once that has run.
let auditGen = 0, auditRows = [], auditNext = null;  // what is listed, newest first; and where the older ones begin, null if there are none
function resetAudit() {
  auditGen++; auditRows = []; auditNext = null;
  $("#auditabout").value = ""; $("#auditolder").hidden = true; $("#auditmsg").textContent = "";
}
async function loadAudit(older = false) {
  const n = ++auditGen, about = $("#auditabout").value;
  const log = await api(`/api/audit?limit=100${about ? `&about=${about}` : ""}${older ? `&before=${auditNext}` : ""}`);
  if (n !== auditGen) return;  // asked for again since, or signed out
  auditRows = older ? [...auditRows, ...log.records] : log.records; auditNext = log.next;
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
