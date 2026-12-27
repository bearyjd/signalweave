"use strict";
// Alerts sent by mail (ADR-0044): operators choose the rules, admins set the server. Part of the box of alerts.js,
// which resets it, loads it and sets it up with its own parts. Uses the helpers of app.js; writes text only.

let mailGen = 0, mailAsks = 0, mailSaving = false;
let mailDraft = null;  // what was stored when a person began to change the form: that is what they mean to change
let mailFilled = null, mailDrawn = null;  // what the form and the list of rules were last given
const MAIL_FIELDS = ["host", "port", "security", "user", "sender", "recipients"];
const MAIL_REASONS = {
  name: "the name of the mail server was not found",
  address: "the mail server's address is not one on the site's own network, or it is this server's",
  connection: "no connection could be made", timeout: "the mail server did not answer in time",
  certificate: "the mail server's certificate was not accepted", tls: "no encrypted connection could be made with the mail server",
  login: "the mail server did not accept the user name and password", recipients: "the mail server refused every recipient",
  answer: "the mail server's answer could not be read", status: "the mail server refused the message",
};

function resetMail() {  // at sign-out: no address of this user's view stays
  mailSaving = $("#mailform").inert = false;
  mailGen++; mailFilled = mailDrawn = mailDraft = null;
  ["#mailstate", "#mailrules", "#mailmsg"].forEach((s) => $(s).replaceChildren());
  $("#mailform").reset();
  MAIL_FIELDS.forEach((f) => { if (f !== "security") $(`#mail${f}`).value = $(`#mail${f}`).defaultValue; });
  ["#mail", "#mailform"].forEach((s) => { $(s).hidden = true; });
}
function mailText(d) {
  if (!d.configured) return `No alert is sent by mail.${me.role === "admin" ? "" : " An admin can set a mail server."}`;
  const to = `${d.count} recipient${d.count === 1 ? "" : "s"} through ${d.server}`;
  const state = d.enabled ? `Alerts of the chosen rules are mailed to ${to}.`
    : d.paused ? `Paused, because this server was restored from a backup: nothing is mailed to ${to} until an admin switches it on again.`
      : `Switched off: nothing is mailed to ${to}.`;
  if (d.testing) return `${state} A test is on its way.`;
  const r = d.result;
  if (!r) return `${state} Nothing was mailed yet.`;
  const what = r.test ? "test" : "message";
  if (r.reason !== null) {
    return `${state} The last ${what} failed at ${when(r.at)}: ${MAIL_REASONS[r.reason] ?? r.reason}${r.reason === "status" && r.status ? ` (status ${r.status})` : ""}.`;
  }
  return `${state} The mail server took the last ${what} at ${when(r.at)}.${r.refused ? ` It refused ${r.refused} of the recipients: they did not get it, and it is not sent to them again.` : ""}`;
}
async function loadMail() {
  const n = ++mailGen;
  $("#mail").hidden = me.role === "viewer";
  if (me.role === "viewer") return;
  let d;
  mailAsks++;
  try { d = await api("/api/alerts/mail"); }
  catch (e) {
    rethrowSignedOut(e);
    if (n === mailGen) $("#mailstate").textContent = `Whether alerts are mailed could not be loaded: ${e.message}`;
    return;
  } finally { mailAsks--; }
  if (n !== mailGen) return;
  drawMail(d);
  if (d.testing) setTimeout(() => { if (n === mailGen) loadMail().catch(unlessSignedOut); }, 2000);
}
function mailStored(d) {  // what the form shows of a report, as text
  return { host: d.host ?? "", port: String(d.port ?? 587), security: d.security ?? "starttls", user: d.user ?? "",
    sender: d.sender ?? "", recipients: (d.recipients ?? []).join(", "), on: !!d.enabled, version: d.version ?? null };
}
function fillMail(values) {
  MAIL_FIELDS.forEach((f) => { $(`#mail${f}`).value = values[f]; });
  $("#mailon").checked = values.on;
}
function drawMail(d) {
  const admin = me.role === "admin", text = mailText(d);
  if ($("#mailstate").textContent !== text) $("#mailstate").textContent = text;  // else it is read out again
  $("#mailstate").className = d.configured && (d.result?.reason || d.result?.refused) ? "bad" : "";
  const drawn = JSON.stringify([d.configured, d.rules, d.cannot, alertState?.rules]);
  if (drawn !== mailDrawn) $("#mailrules").replaceChildren(...(d.configured ? alertState?.rules ?? [] : []).map((rule) => {
    const label = el("label"), box = Object.assign(el("input"), { type: "checkbox", checked: d.rules.includes(rule.id) });
    box.disabled = d.cannot.includes(rule.id) && !box.checked;
    box.onchange = () => mailChange(`/api/alerts/mail/rules/${rule.id}`, { method: "PUT", body: JSON.stringify({ send: box.checked }) }, box);
    label.append(box, ` Mail: ${alertRuleText(rule)}${d.cannot.includes(rule.id) ? " (never sent: it is about an enrolled device)" : rule.enabled ? "" : " (the rule is switched off)"}`);
    return label;
  }));
  mailDrawn = drawn;
  $("#mailform").hidden = !admin;
  if (!admin) return;
  $("#mailtest").hidden = $("#mailremove").hidden = !d.configured;
  $("#mailtest").disabled = !!d.testing;
  // a field follows what is stored, also when someone else changed it, until a person changes it here
  const stored = mailStored(d);
  MAIL_FIELDS.forEach((f) => { if (!mailFilled || $(`#mail${f}`).value === mailFilled[f]) $(`#mail${f}`).value = stored[f]; });
  if (!mailFilled || $("#mailon").checked === mailFilled.on) $("#mailon").checked = stored.on;
  mailFilled = stored;
  if (!mailSaving) dropOldMailDraft();
  $("#mailpassword").placeholder = d.password ? "(leave empty to keep it)" : "(none)";
}
function dropOldMailDraft() {  // someone else changed it: a password or tick entered here may not go with that
  if (!mailDraft || mailDraft.version === mailFilled.version) return;
  $("#mailpassword").value = "";
  fillMail(mailFilled);
  mailDraft = null;
  $("#mailmsg").textContent = "Someone else changed the mail settings meanwhile, so what you had entered here was cleared.";
}
async function mailChange(path, options, button) {
  const mine = session;
  $("#mailmsg").textContent = "";
  button.disabled = true;
  let ok = false;
  try { await api(path, options); ok = true; }
  catch (e) {
    if (e instanceof SignedOut) return unlessSignedOut(e);
    $("#mailmsg").textContent = `Not done: ${e.message}`;
    mailDrawn = null;  // a tick that was not taken goes back
  } finally { button.disabled = false; }
  if (mine === session) await loadMail().catch(unlessSignedOut);
  return ok;
}
async function saveMail(ev) {
  ev.preventDefault();
  const [host, port, security, user, sender] = ["host", "port", "security", "user", "sender"].map((f) => $(`#mail${f}`).value.trim());
  const body = { host, port: Number(port), security, user, password: user ? $("#mailpassword").value || null : "", sender,
    recipients: $("#mailrecipients").value.split(/[\s,;]+/).filter(Boolean), enabled: $("#mailon").checked,
    version: (mailDraft ?? mailFilled)?.version ?? null };
  const mine = session, before = mailFilled;
  mailSaving = $("#mailform").inert = true;  // what is typed meanwhile could be meant for another server
  let ok;
  try { ok = await mailChange("/api/alerts/mail", { method: "PUT", body: JSON.stringify(body) }, $("#mailsave")); }
  finally { if (mine === session) mailSaving = $("#mailform").inert = false; }
  if (mine !== session || !mailFilled) return;  // signed out meanwhile
  if (ok) {
    $("#mailpassword").value = "";
    if (mailFilled !== before) fillMail(mailFilled);  // as it is stored now; if it could not be read, as typed
    mailDraft = null;
  } else dropOldMailDraft();
  $("#mailsave").focus();
}
function setUpMail() {  // called once by alerts.js
  $("#mailform").onsubmit = saveMail;
  $("#mailform").oninput = () => { mailDraft ??= mailFilled; };
  $("#mailtest").onclick = (ev) => mailChange("/api/alerts/mail/test", { method: "POST" }, ev.currentTarget);
  $("#mailremove").onclick = (ev) => {
    if (!confirm("Remove the mail server? Nothing is mailed any more, and the addresses and the chosen rules are forgotten.")) return;
    const draft = mailDraft;
    mailDraft = null;  // what was typed goes with the server: that it is gone is no change by someone else
    mailChange("/api/alerts/mail", { method: "DELETE" }, ev.currentTarget).then((ok) => {
      if (ok && mailFilled) { $("#mailpassword").value = ""; fillMail(mailFilled); }
      else mailDraft = draft;
    });
  };
}
