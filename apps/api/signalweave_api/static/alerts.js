"use strict";
// Saved alerts. The server says which rules there are and what matches them now; this page decides when a banner is
// due, so that a rule shows one banner per cooldown however many events match it. Loaded before app.js, whose helpers
// (api, el, $, when, go) it uses only once that has run, as it does the plain names of events (names.js). Nothing is kept in the browser: a reload starts afresh.

const ALERT_POLL_MS = 10000;  // on every view, as often as the Overview refreshes
const ALERT_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const alertTime = (minute) => `${String(Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")}`;
const alertSpan = (minutes) => (minutes < 60 ? `${minutes} minutes` : minutes === 60 ? "hour" : `${minutes / 60} hours`);

function alertDays(days) {
  const key = days.join("");
  return key === "0123456" ? "every day" : key === "01234" ? "weekdays" : key === "56" ? "weekends"
    : days.map((d) => ALERT_DAYS[d]).join(", ");
}
function alertRuleText(rule) {
  if (rule.kind === "system") return rule.level === "error" ? "System problems" : "System problems and warnings";
  const hours = rule.start === rule.end ? (rule.start ? `from ${alertTime(rule.start)} for 24 hours` : "all day")
    : `${alertTime(rule.start)} to ${alertTime(rule.end)}`;
  return [`${eventName(rule.type)}${rule.zone === null ? "" : ` in ${rule.zone}`}`, hours, alertDays(rule.days),
    { real: "real data", simulated: "simulated data" }[rule.source]].filter(Boolean).join(", ");
}

// Which rules show a banner. `elapsed` is a clock that only runs forward: neither the server's nor the device's clock
// being set changes a cooldown. A match is known by its key, so one that was shown is not announced again.
function alertBanners() {
  const held = new Map();  // rule -> what was last announced for it
  return {
    update(report, elapsed) {
      const matches = new Map(report.alerts.map((a) => [a.rule, a])), shown = [];
      for (const rule of report.rules) {
        const key = JSON.stringify({ ...rule, zone_reported: null }), match = matches.get(rule.id);
        if (held.has(rule.id) && held.get(rule.id).key !== key) held.delete(rule.id);  // it was changed
        if (!match || report.quiet_now) continue;
        let h = held.get(rule.id);
        if (!h || elapsed - h.at >= rule.cooldown * 60000) {
          // a system problem that still stands is due again; an event is announced once
          if (h && rule.kind === "activity" && match.keys.every((k) => h.seen.has(k))) continue;
          h = { key, at: elapsed, seen: h ? h.seen : new Set(), dismissed: false };
          held.set(rule.id, h);
        }
        if (h.dismissed) continue;
        match.keys.forEach((k) => h.seen.add(k));
        shown.push({ rule, match });
      }
      return shown;
    },
    dismiss(id) { if (held.has(id)) held.get(id).dismissed = true; },
  };
}

// ---- the page ----------------------------------------------------------------------------------------------------
let alertState = null, alertTimer = null, alertGen = 0, alertDone = 0, alertAsOf = null, alertShown = null, alertPastGen = 0;
let banners = alertBanners(), alertDue = [], alertProblem = null;  // the banners of the last good check; why the latest failed
let alertEditing = null, alertOpening = 0;  // the rule in the form, {} for a new one; Edit and Cancel clicks

function resetAlerts() {  // at sign-out: nothing of this user's rules, matches or history stays
  clearInterval(alertTimer);
  alertState = alertTimer = alertAsOf = alertShown = alertEditing = quietFilled = alertProblem = null;
  alertPastGen++;
  banners = alertBanners(); alertDue = [];
  ["#alertbanners", "#alertsummary", "#alertlist", "#alertmsg", "#alertquietnow", "#alertcameras", "#alertpastwatched", "#alerttype", "#alertzone", "#alertcooldown",
    "#alertpast", "#alertpastnote", "#alertsite", "#deliverystate", "#deliveryrules", "#deliverymsg"].forEach((s) => $(s).replaceChildren());
  deliverySaving = $("#deliveryform").inert = false;
  deliveryGen++; deliveryFilled = deliveryDrawn = deliveryDraft = null;
  ["#alertform", "#alertquiet", "#alertpastrange", "#deliveryform"].forEach((s) => $(s).reset());
  ["#alertform", "#alertquiet", "#alertadd", "#delivery", "#deliveryform"].forEach((s) => { $(s).hidden = true; });
  resetMail();
  $("#alertbox").open = false;
}
function startAlerts() {
  clearInterval(alertTimer);
  alertTimer = setInterval(() => { if (!countHides()) pollAlerts().catch(unlessSignedOut); }, ALERT_POLL_MS);
  pollAlerts().catch(unlessSignedOut);
}
async function pollAlerts() {
  const n = ++alertGen;
  try {
    const report = await api("/api/alerts");
    if (n < alertDone) return;  // a later one has been answered already
    alertState = report;
    alertAsOf = report.generated;
    alertProblem = null;
    alertDue = banners.update(report, performance.now());
  } catch (e) {
    rethrowSignedOut(e);
    if (n < alertDone) return;
    alertProblem = e.message;  // the banners stay as they are: an old report cannot tell which are due now
  }
  alertDone = n;
  drawBanners();
  drawAlertRules();
  if ($("#alertbox").open && !deliveryAsks) loadDelivery().catch(unlessSignedOut);  // a slow answer is waited for
  if ($("#alertbox").open && !mailAsks) loadMail().catch(unlessSignedOut);
}
function alertsRezoned() {  // the times on the page are shown in another zone now
  if (!alertState) return;
  drawBanners();
  if ($("#alertbox").open) loadAlertPast().catch(unlessSignedOut);
}

function alertCount(n, simulated) {  // "3 matches", with what of it is simulated
  const span = el("span", `${n} match${n === 1 ? "" : "es"}`);
  if (simulated) span.append(" ", simBadge(), simulated < n ? ` (${simulated} of ${n})` : "");
  return span;
}
function bannerText(rule, match) {
  if (rule.kind === "system") {
    return `. Now on the list: ${match.nodes.map((g) => `${g.node || "Server"} (${g.count})`).join(", ")}`;
  }
  const zones = rule.zone === null && match.zones.length ? ` in ${match.zones.join(", ")}` : "";
  return ` received in the last ${alertSpan(rule.cooldown)}${zones}, latest at ${when(match.latest)}`;
}
const needsCamera = (rule) => rule.kind === "activity" && rule.type.startsWith("vision.");
// whether the coverage for these rules is that of cameras alone
const alertsSayCameras = (rules) => rules.every((rule) => rule.kind !== "activity" || needsCamera(rule));

function drawBanners() {
  const box = $("#alertbanners"), have = new Map([...box.querySelectorAll("[data-rule]")].map((n) => [n.dataset.rule, n]));
  const problem = alertProblem && `Alerts could not be checked: ${alertProblem}.${alertAsOf ? ` They were last checked at ${when(alertAsOf)}.` : ""}`;
  const said = box.querySelector(".error");
  if (said?.textContent !== (problem ?? undefined)) {
    said?.remove();
    if (problem) box.prepend(el("p", problem, "error"));
  }
  for (const { rule, match } of alertDue) {
    let node = have.get(rule.id);
    have.delete(rule.id);
    const more = needsCamera(rule) ? sayCamerasNow(alertState.cameras_now) : "";
    const changed = sayChanged(match.changes);
    const text = JSON.stringify([rule, match, more, shownZone()]);
    if (node?.dataset.shows === text) continue;  // unchanged: not read out again, and the focus stays
    if (!node) {
      node = el("div", null, "alertbanner");
      node.dataset.rule = rule.id;
      const say = el("p"), open = el("button", null, "quiet"),
        dismiss = el("button", "Dismiss", "quiet");
      open.type = dismiss.type = "button";
      open.onclick = () => openAlert(rule.id);
      dismiss.onclick = () => { banners.dismiss(rule.id); alertDue = alertDue.filter((d) => d.rule.id !== rule.id); node.remove(); };
      node.append(say, open, dismiss);
      box.append(node);
    }
    node.dataset.shows = text;
    const what = alertRuleText(rule), [say, open, dismiss] = node.children;
    say.replaceChildren(el("b", `Alert: ${what}`), " — ", alertCount(match.count, match.simulated), bannerText(rule, match),
      more && `. There may be more: ${more[0].toLowerCase()}${more.slice(1)}.`,
      changed && `${more ? " " : ". "}${changed}, so counts before and after may not be comparable.`);
    open.textContent = rule.kind === "system" ? "Show problems" : "Show events";  // the rule may have changed its kind
    open.setAttribute("aria-label", `${open.textContent}: ${what}`);
    dismiss.setAttribute("aria-label", `Dismiss: ${what}`);
  }
  have.forEach((node) => node.remove());
}
async function openAlert(id) {
  const rule = alertState?.rules.find((r) => r.id === id), match = alertState?.alerts.find((a) => a.rule === id);
  if (!rule) return;
  if (rule.kind === "activity") {
    await go("History", { day: dayIn(match ? match.latest : serverNow(), shownZone()), type: rule.type, zone: rule.zone,
      source: rule.source === "all" ? "" : rule.source });
  } else {
    await go("Overview");
    $("#attentioncard").scrollIntoView();
  }
}

function drawAlertRules() {
  if (!alertState) return;
  const key = JSON.stringify([alertState.rules, alertState.quiet, alertState.quiet_now, alertState.cameras_now, me.role]);
  if (key === alertShown) return;
  alertShown = key;
  // another list of rules can mean that a zone is masked now: what the history says of it goes as well
  if ($("#alertbox").open) loadAlertPast().catch(unlessSignedOut);
  const { rules, quiet } = alertState, may = me.role !== "viewer";
  // the server sends the word only if there is an activity rule: without it, no banner would read as "nothing happened"
  const blind = sayCamerasNow(alertState.cameras_now);
  $("#alertsummary").textContent = rules.length ? `(${rules.length} rule${rules.length === 1 ? "" : "s"}${blind ? `; ${blind[0].toLowerCase()}${blind.slice(1)}` : ""})`
    : me.places ? "(no rules for your places)" : "(no rules)";
  $("#alertcameras").textContent = blind && `${blind}, so a rule can miss something.`;
  $("#alertsite").textContent = alertState.timezone;
  $("#alertlist").replaceChildren(...rules.map((rule) => {
    const li = el("li"), what = alertRuleText(rule);
    li.append(el("span", `${what}. At most one banner every ${alertSpan(rule.cooldown)}.`, rule.enabled ? "" : "muted"));
    if (!rule.enabled) li.append(el("b", " Switched off."));
    if (rule.zone_reported === false) li.append(el("span", " No sensor reports this zone now (renamed, removed or masked): new events cannot match. Edit the rule to choose another.", "bad"));
    if (may) {
      const button = (text, act) => {
        const b = el("button", text, "quiet");
        b.type = "button"; b.setAttribute("aria-label", `${text}: ${what}`); b.onclick = () => act(b);
        return b;
      };
      li.append(" ", button(rule.enabled ? "Switch off" : "Switch on", (b) => switchRule(rule, b)),
        " ", button("Edit", () => editRule(rule)), " ", button("Delete", (b) => deleteRule(rule, b)));
    }
    return li;
  }));
  if (!rules.length) {
    $("#alertlist").append(el("li", may ? "No rules yet, so no banner is shown. Add one below." : me.places ? "No rule can be shown for your places now." : "There are no rules that you can see. An operator can add them.", "muted"));
  }
  $("#alertquietnow").textContent = quiet
    ? `Quiet hours from ${alertTime(quiet.start)} to ${alertTime(quiet.end)}${alertState.quiet_now ? ", now: no banner is shown" : ""}. Matches are still listed below.`
    : "No quiet hours.";
  $("#alertadd").hidden = !may || alertEditing !== null;
  $("#alertquiet").hidden = !may;
  if (may && !fillQuiet(quiet)) $("#alertquietnow").append(" The form below holds a change that is not saved: saving it replaces this for everyone.");
}
// The form follows what is stored, also when someone else changed it, but not under the hands of a person who is
// changing it: then it returns false.
let quietFilled = null;  // the fields as they were last filled
function fillQuiet(quiet) {
  const on = $("#alertquieton"), from = $("#alertquietstart"), to = $("#alertquietend");
  const fields = () => JSON.stringify([on.checked, from.value, to.value]);
  const saved = on.checked ? quiet && alertTime(quiet.start) === from.value && alertTime(quiet.end) === to.value : !quiet;
  if (quietFilled !== null && fields() !== quietFilled && !saved) return false;
  on.checked = !!quiet;
  if (quiet) { from.value = alertTime(quiet.start); to.value = alertTime(quiet.end); }
  quietFilled = fields();
  return true;
}

// ---- changing rules (operators) ----------------------------------------------------------------------------------
async function alertChange(path, options, button, done) {
  $("#alertmsg").textContent = "";
  if (button) button.disabled = true;
  try {
    await api(path, options);
    done?.();
    await pollAlerts();
    if ($("#alertbox").open) loadAlertPast().catch(unlessSignedOut);
    return true;
  } catch (e) {
    rethrowSignedOut(e);
    $("#alertmsg").textContent = `Not saved: ${e.message}`;
    return false;
  } finally { if (button) button.disabled = false; }
}
// A rule is always sent whole. So each change waits for those before it, each with the list that follows it, and starts from
// the rule as they left it: else a switch and an edit would undo each other.
let ruleQueue = Promise.resolve();
function inTurn(button, change) {
  const mine = session;
  button.disabled = true;
  const done = ruleQueue.then(() => { button.disabled = false; return mine === session ? change() : false; });
  ruleQueue = done.catch(() => {});
  return done;
}
const ruleNow = (id) => alertState?.rules.find((r) => r.id === id);
function sendRule({ id, zone_reported: _, ...rule }, button) {
  return alertChange(`/api/alerts/rules${id ? `/${id}` : ""}`, { method: id ? "PUT" : "POST", body: JSON.stringify(rule) }, button, () => {
    // also if the list cannot be loaded now; whole, because a rule of another kind has other fields
    if (alertState) alertState.rules = alertState.rules.map((r) => r.id === id ? { ...rule, id } : r);
  }).catch(unlessSignedOut);
}
function switchRule(rule, button) {
  inTurn(button, () => { const now = ruleNow(rule.id); return now && sendRule({ ...now, enabled: !rule.enabled }, button); });
}
function deleteRule(rule, button) {
  if (!confirm(`Delete this rule? ${alertRuleText(rule)}`)) return;
  alertChange(`/api/alerts/rules/${rule.id}`, { method: "DELETE" }, button).then((ok) => {
    if (ok && alertEditing?.id === rule.id) closeRule();
  }, unlessSignedOut);
}
const alertMinute = (field) => { const [h, m] = $(field).value.split(":").map(Number); return h * 60 + m; };
async function editRule(rule) {
  const n = ++alertOpening;  // until the choices are here the form keeps the rule it shows
  $("#alertmsg").textContent = "";
  let choices;
  try { choices = await api("/api/alerts/choices"); }
  catch (e) {
    if (!(e instanceof SignedOut) && n === alertOpening) { $("#alertmsg").textContent = `The choices could not be loaded: ${e.message}`; }
    return;
  }
  if (n !== alertOpening) return;
  alertEditing = rule || {};
  const fill = (id, items, value) => {
    $(id).replaceChildren(...items.map(([v, t]) => Object.assign(el("option", t), { value: v })));
    $(id).value = value;
  };
  const zones = choices.zones.map((z) => [`=${z}`, z]);  // "=": a zone's name cannot be taken for "any"
  zones.push(...choices.lines.filter((l) => !choices.zones.includes(l)).map((l) => [`=${l}`, `${l} (line)`]));
  if (rule?.zone && !zones.some(([v]) => v === `=${rule.zone}`)) zones.push([`=${rule.zone}`, `${rule.zone} (not reported now)`]);
  $("#alertform").reset();
  fill("#alerttype", choices.types.map((t) => [t, eventName(t)]), rule?.type || "vision.vehicle.entered");
  fill("#alertzone", [["", "Any"], ...zones], rule?.zone ? `=${rule.zone}` : "");
  fill("#alertcooldown", choices.cooldowns.map((m) => [String(m), alertSpan(m)]), String(rule?.cooldown ?? 30));
  if (rule) {
    $("#alertkind").value = rule.kind;
    if (rule.kind === "system") $("#alertlevel").value = rule.level;
    else {
      $("#alertstart").value = alertTime(rule.start); $("#alertend").value = alertTime(rule.end); $("#alertsource").value = rule.source;
      document.querySelectorAll("#alertdays input").forEach((box) => { box.checked = rule.days.includes(Number(box.value)); });
    }
  }
  $("#alertformtitle").textContent = rule ? "Change the rule" : "New rule";
  alertKind();
  $("#alertform").hidden = false; $("#alertadd").hidden = true;
  $("#alertkind").focus();
}
function alertKind() {  // only the fields of the chosen kind are shown and checked
  document.querySelectorAll("#alertform fieldset[data-kind]").forEach((f) => { f.hidden = f.disabled = f.dataset.kind !== $("#alertkind").value; });
}
function closeRule() {
  alertEditing = null;
  $("#alertform").hidden = true; $("#alertadd").hidden = me?.role === "viewer";
}
async function saveRule(ev) {
  ev.preventDefault();
  const days = [...document.querySelectorAll("#alertdays input:checked")].map((box) => Number(box.value));
  const editing = alertEditing, kind = $("#alertkind").value, cooldown = Number($("#alertcooldown").value);
  if (kind === "activity" && !days.length) { $("#alertmsg").textContent = "Choose at least one day."; return; }
  const rule = kind === "system" ? { kind, level: $("#alertlevel").value, cooldown }
    : { kind, type: $("#alerttype").value, zone: $("#alertzone").value.slice(1) || null, days, start: alertMinute("#alertstart"),
      end: alertMinute("#alertend"), source: $("#alertsource").value, cooldown };
  const saved = await inTurn($("#alertsave"), () => {
    if (!alertEditing) return false;  // the rule was deleted meanwhile
    // the form does not show the switch: it may have been used in the list since, even just now
    return sendRule({ ...rule, enabled: (ruleNow(editing.id) ?? editing).enabled ?? true, id: editing.id }, $("#alertsave"));
  });
  if (saved && editing === alertEditing) { closeRule(); $("#alertadd").focus(); }
}
async function saveQuiet(ev) {
  ev.preventDefault();
  const quiet = $("#alertquieton").checked ? { start: alertMinute("#alertquietstart"), end: alertMinute("#alertquietend") } : null;
  await alertChange("/api/alerts/quiet", { method: "PUT", body: JSON.stringify({ quiet }) }, $("#alertquietsave")).catch(unlessSignedOut);
}

// ---- sending alerts (operators choose the rules, admins set the address) -----------------------------------------
let deliveryGen = 0, deliveryAsks = 0, deliverySaving = false;
let deliveryDraft = null;  // what was stored when a person began to change the form: that is what they mean to change
let deliveryFilled = null, deliveryDrawn = null;  // what the form and the list of rules were last given
const DELIVERY_REASONS = {
  name: "the name of the address was not found", address: "the address is not one on the site's own network, or it is this server's",
  connection: "no connection could be made", timeout: "the receiver did not answer in time",
  certificate: "the receiver's certificate was not accepted", answer: "the receiver's answer could not be read",
  status: "the receiver refused the message",
};
function deliveryText(d) {
  if (!d.configured) return `No alert is sent to an address.${me.role === "admin" ? "" : " An admin can set an address."}`;
  const state = d.enabled ? `Alerts of the chosen rules are sent to ${d.receiver}.`
    : d.paused ? `Paused, because this server was restored from a backup: nothing is sent to ${d.receiver} until an admin switches it on again.`
      : `Switched off: nothing is sent to ${d.receiver}.`;
  if (d.testing) return `${state} A test is on its way.`;
  const r = d.result;
  if (!r) return `${state} Nothing was sent yet.`;
  const what = r.test ? "test" : "message";
  return `${state} ${r.reason === null ? `The last ${what} was accepted at ${when(r.at)}.${r.fresh ? " Core has reached the receiver for less than 2 minutes. If it is still starting, it may have dropped the test: look whether it arrived. Alerts wait 2 minutes." : ""}`
    : `The last ${what} failed at ${when(r.at)}: ${DELIVERY_REASONS[r.reason] ?? r.reason}${r.reason === "status" ? ` (status ${r.status})` : ""}.`}`;
}
async function loadDelivery() {
  const n = ++deliveryGen;
  $("#delivery").hidden = me.role === "viewer";
  if (me.role === "viewer") return;
  let d;
  deliveryAsks++;
  try { d = await api("/api/alerts/delivery"); }
  catch (e) {
    rethrowSignedOut(e);
    if (n === deliveryGen) $("#deliverystate").textContent = `Whether alerts are sent could not be loaded: ${e.message}`;
    return;
  } finally { deliveryAsks--; }
  if (n !== deliveryGen) return;
  drawDelivery(d);
  if (d.testing) setTimeout(() => { if (n === deliveryGen) loadDelivery().catch(unlessSignedOut); }, 2000);
}
function drawDelivery(d) {
  const admin = me.role === "admin", text = deliveryText(d);
  if ($("#deliverystate").textContent !== text) $("#deliverystate").textContent = text;  // else it is read out again
  $("#deliverystate").className = d.configured && d.result?.reason ? "bad" : "";
  const drawn = JSON.stringify([d.configured, d.rules, d.cannot, alertState?.rules]);
  if (drawn !== deliveryDrawn) $("#deliveryrules").replaceChildren(...(d.configured ? alertState?.rules ?? [] : []).map((rule) => {
    const label = el("label"), box = Object.assign(el("input"), { type: "checkbox", checked: d.rules.includes(rule.id) });
    box.disabled = d.cannot.includes(rule.id) && !box.checked;
    box.onchange = () => deliveryChange(`/api/alerts/delivery/rules/${rule.id}`, { method: "PUT", body: JSON.stringify({ send: box.checked }) }, box);
    label.append(box, ` Send: ${alertRuleText(rule)}${d.cannot.includes(rule.id) ? " (never sent: it is about an enrolled device)" : rule.enabled ? "" : " (the rule is switched off)"}`);
    return label;
  }));
  deliveryDrawn = drawn;
  $("#deliveryform").hidden = !admin;
  $("#deliverytest").hidden = $("#deliveryremove").hidden = !d.configured;
  $("#deliverytest").disabled = !!d.testing;
  $("#deliveryaddress").required = !d.configured;
  // a field follows what is stored, also when someone else changed it, until a person changes it here
  const format = $("#deliveryformat"), on = $("#deliveryon"), stored = { format: d.format ?? "json", on: !!d.enabled, version: d.version ?? null };
  if (!deliveryFilled || format.value === deliveryFilled.format) format.value = stored.format;
  if (!deliveryFilled || on.checked === deliveryFilled.on) on.checked = stored.on;
  deliveryFilled = stored;
  if (!deliverySaving) dropOldDraft();
  $("#deliveryaddress").placeholder = d.configured ? `${d.receiver}/… (leave empty to keep it)` : "the whole address, with its path";
  $("#deliverytoken").placeholder = d.token ? "(leave empty to keep it)" : "(none)";
}
function dropOldDraft() {  // someone else set another address, or switched sending on: a token or tick may not go to it
  if (!deliveryDraft || deliveryDraft.version === deliveryFilled.version) return;
  $("#deliveryaddress").value = $("#deliverytoken").value = "";
  $("#deliverynotoken").checked = false;
  $("#deliveryformat").value = deliveryFilled.format;
  $("#deliveryon").checked = deliveryFilled.on;
  deliveryDraft = null;
  $("#deliverymsg").textContent = "Someone else changed the address or switched sending on meanwhile, so what you had entered here was cleared.";
}
async function deliveryChange(path, options, button) {
  const mine = session;
  $("#deliverymsg").textContent = "";
  button.disabled = true;
  let ok = false;
  try { await api(path, options); ok = true; }
  catch (e) {
    if (e instanceof SignedOut) return unlessSignedOut(e);
    $("#deliverymsg").textContent = `Not done: ${e.message}`;
    deliveryDrawn = null;  // a tick that was not taken goes back
  } finally { button.disabled = false; }
  if (mine === session) await loadDelivery().catch(unlessSignedOut);
  return ok;
}
async function saveDelivery(ev) {
  ev.preventDefault();
  const token = $("#deliverynotoken").checked ? "" : $("#deliverytoken").value || null;
  const body = { address: $("#deliveryaddress").value.trim() || null, token, format: $("#deliveryformat").value, enabled: $("#deliveryon").checked,
    version: (deliveryDraft ?? deliveryFilled)?.version ?? null };
  const mine = session, before = deliveryFilled;
  deliverySaving = $("#deliveryform").inert = true;  // what is typed meanwhile could be meant for another address
  let ok;
  try { ok = await deliveryChange("/api/alerts/delivery", { method: "PUT", body: JSON.stringify(body) }, $("#deliverysave")); }
  finally { if (mine === session) deliverySaving = $("#deliveryform").inert = false; }
  if (mine !== session || !deliveryFilled) return;  // signed out meanwhile
  // it was saved, but what is stored could not be read again
  if (ok && deliveryFilled === before) deliveryFilled = { ...before, format: body.format, on: body.enabled };
  if (ok) {
    $("#deliveryaddress").value = $("#deliverytoken").value = "";
    $("#deliverynotoken").checked = false;
    $("#deliveryformat").value = deliveryFilled.format;
    $("#deliveryon").checked = deliveryFilled.on;
    deliveryDraft = null;
  } else dropOldDraft();
  $("#deliverysave").focus();
}

// ---- alert history -----------------------------------------------------------------------------------------------
// `limited`: an account that sees only some places is not told of every rule, and can change none.
function alertPastSays(past, limited) {
  if (!past.rules.length) {
    return limited ? "No rule that can be shown for your places is switched on now."
      : "No rule is switched on, so there is nothing to look for.";
  }
  if (past.more) return `The newest ${past.entries.length} are listed. Choose fewer days${limited ? "" : " or a narrower rule"} to see the others.`;
  return past.entries.length ? "" : `Nothing stored since ${when(past.since)} matches a rule.`;
}
async function loadAlertPast() {
  const n = ++alertPastGen, note = $("#alertpastnote"), days = $("#alertpastdays").value;
  note.className = "muted";
  note.textContent = "Loading…";
  let past;
  try { past = await api(`/api/alerts/history?days=${days}`); }
  catch (e) {
    rethrowSignedOut(e);
    if (n !== alertPastGen) return;
    note.className = "error";
    note.textContent = `The alert history could not be loaded: ${e.message}. ${$("#alertpast").childElementCount ? "What is listed is old." : ""}`;
    return;
  }
  if (n !== alertPastGen) return;
  const rules = new Map(past.rules.map((r) => [r.id, r]));
  note.textContent = alertPastSays(past, !!me.places);
  const cover = past.coverage;
  if (cover && !past.entries.length && cover.length_s && cover.state !== "watched") note.textContent += ` ${NOT_EMPTY}`;
  drawLines("#alertpastwatched", [...sayCoverage(cover, atNow(), alertsSayCameras(past.rules)), ...sayChanges(cover, atNow())]);
  if (past.problems_since) note.textContent += ` System problems that were over before ${when(past.problems_since)} cannot be listed: the reports needed to tell are no longer stored.`;
  if (!past.entries.length) { $("#alertpast").replaceChildren(); return; }
  table($("#alertpast"), ["Time", "Rule", "What matched", "Data"], past.entries.map((e) => {
    const rule = rules.get(e.rule), system = rule.kind === "system", what = el("td");
    if (system) {
      what.append(`${[e.node || "Server", e.sensor].filter(Boolean).join(" / ")}: ${e.text} `,
        el("span", e.last ? `Until ${when(e.last)}.` : e.ignored ? "Still on the list, ignored." : "Still on the list.", "muted"));
    } else {
      what.append(`${e.count} match${e.count === 1 ? "" : "es"}${rule.zone === null && e.zones.length ? ` in ${e.zones.join(", ")}` : ""}${e.count > 1 ? `, last at ${when(e.last)}` : ""}`);
    }
    const notes = [e.late && "arrived late", e.quiet && "in quiet hours"].filter(Boolean).join(", ");
    if (notes) what.append(el("span", ` (${notes})`, "muted"));
    const data = dataCell(e.simulated > 0);
    if (e.simulated && e.simulated < e.count) data.append(` ${e.simulated} of ${e.count}`);
    return [e.first ? when(e.first) : "Now", alertRuleText(rule), what, data];
  }));
}
function setUpAlerts() {  // called once by app.js
  // the banners stay at the top of the page: whatever is scrolled to stops below them, however many there are
  new ResizeObserver(() => { document.documentElement.style.scrollPaddingTop = `${$("#alertbanners").offsetHeight}px`; })
    .observe($("#alertbanners"));
  $("#alertdays").append(...ALERT_DAYS.map((name, i) => {
    const label = el("label"), box = Object.assign(el("input"), { type: "checkbox", value: String(i), defaultChecked: true });
    label.append(box, ` ${name}`);
    return label;
  }));
  $("#alertadd").onclick = () => editRule(null);
  $("#alertcancel").onclick = () => { alertOpening++; closeRule(); $("#alertmsg").textContent = ""; $("#alertadd").focus(); };
  $("#alertkind").onchange = alertKind;
  $("#alertform").onsubmit = saveRule;
  $("#alertquiet").onsubmit = saveQuiet;
  $("#alertpastrange").onsubmit = (ev) => { ev.preventDefault(); loadAlertPast().catch(unlessSignedOut); };
  $("#alertpastdays").onchange = () => loadAlertPast().catch(unlessSignedOut);
  $("#deliveryform").onsubmit = saveDelivery;
  $("#deliveryform").oninput = () => { deliveryDraft ??= deliveryFilled; };
  $("#deliverytest").onclick = (ev) => deliveryChange("/api/alerts/delivery/test", { method: "POST" }, ev.currentTarget);
  $("#deliveryremove").onclick = (ev) => {
    if (!confirm("Remove the address? Nothing is sent to it any more, and which rules were chosen is forgotten.")) return;
    deliveryChange("/api/alerts/delivery", { method: "DELETE" }, ev.currentTarget);
  };
  setUpMail();
  $("#alertbox").ontoggle = () => {
    if (!me || !$("#alertbox").open) return;
    loadAlertPast().catch(unlessSignedOut);
    loadDelivery().catch(unlessSignedOut);
    loadMail().catch(unlessSignedOut);
  };
}
