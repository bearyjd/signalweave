"use strict";
// API tokens (ADR-0033, experimental), the card on the Admin view; and the second step at sign-in (ADR-0034, experimental),
// further down. Loaded before app.js, whose helpers (api, el, $) it uses only once that has run. A new token is in the page only until it is hidden, the view is left or somebody signs out.
const TOKEN_STATE = { active: "active", ended: "ended", revoked: "revoked", maker_changed: "ended: its maker's account was changed",
  ahead: "refused: made later than the server's clock says it is. Check that clock first. If it is right now, revoke the token and make another" };
const tokenSees = (t) => `${t.view === "operator" ? "an operator's view" : "a viewer's view"}${t.places ? ` of only ${someOf(t.places.map(placeName))}` : ""}, ${t.events ? "with single events" : "figures only"}`;
let tokenPicked = null, pickGen = 0;  // of the form: { cameras, ticked } of the places for a token that is limited to them
function forgetTokenPlaces() {
  tokenPicked = null; pickGen++;
  $("#tokenplaceslist").replaceChildren();
  $("#tokenplaces").hidden = true;
  $("#tokenform").elements.view.disabled = false;
}
async function pickTokenPlaces() {  // the box "Only some places" was ticked or cleared
  const f = $("#tokenform").elements;
  forgetTokenPlaces();
  if (!f.limited.checked) return;
  f.view.value = "viewer"; f.view.disabled = true;
  $("#tokenplaces").hidden = false;
  const n = pickGen;
  let places;
  try { ({ places } = await api("/api/accounts/places")); } catch (e) {
    if (!(e instanceof SignedOut) && n === pickGen) $("#tokenplaceslist").textContent = `The places could not be loaded: ${e.message}. Clear the box and tick it again.`;
    return;
  }
  if (n !== pickGen) return;
  const cameras = placeCameras(places, []), ticked = new Set();
  tokenPicked = { cameras, ticked };
  if (!cameras.length) $("#tokenplaceslist").textContent = "No zone or line is shown to viewers now, so none can be given. A camera must report it first; a new one can take a few hours.";
  cameras.forEach((c) => $("#tokenplaceslist").append(cameraPlaces(c, ticked, cameras.length <= 4)));
}
// As the server takes them. An empty list while nothing is loaded or ticked: it refuses that, so no token is made that reads all.
const tokenPlaces = () => bySensor((tokenPicked?.cameras ?? []).flatMap((c) => c.places).filter((p) => tokenPicked.ticked.has(placeKey(p))));
let tokensGen = 0, tokenShown = null;  // the id of the new one that is in the page

function hideToken() {
  ["#tokentext", "#tokencurl", "#tokencopied"].forEach((s) => $(s).replaceChildren());
  $("#tokennew").hidden = true;
  tokenShown = null;
}
function leaveTokens() {  // the view is left, or somebody signed out
  hideToken();
  $("#tokenform").reset(); forgetTokenPlaces(); $("#tokenmsg").textContent = "";
}
function resetTokens() {
  leaveTokens(); tokensGen++;
  $("#tokenmake").disabled = false;
  $("#tokens").replaceChildren();
}

async function loadTokens() {
  const n = ++tokensGen, { tokens } = await api("/api/tokens");
  if (n !== tokensGen) return;  // asked for again since
  table($("#tokens"), ["Name", "Sees", "Made by", "Ends", "Last used", "State", ""], tokens.map((t) => {
    const td = el("td");
    if (["active", "ahead"].includes(t.state)) {
      const b = el("button", "Revoke", "quiet"); b.type = "button"; b.setAttribute("aria-label", `Revoke ${t.name}`);
      b.onclick = () => revokeToken(t);
      td.append(b);
    }
    return [t.name, tokenSees(t), t.by, when(t.ends), t.used ? `${when(t.used)} from ${t.used_from}` : "never",
      el("td", TOKEN_STATE[t.state] ?? t.state, t.state === "active" ? "good" : "muted"), td];
  }), "There is no token.");
}
async function revokeToken(t) {
  if (!confirm(`Revoke the token ${t.name}? Whatever uses it stops at once. This cannot be undone.`)) return;
  let said = `${t.name} is revoked.`;
  try {
    const { recorded } = await api(`/api/tokens/${t.id}/revoke`, { method: "POST" });
    if (t.id === tokenShown) hideToken();  // another new one may still have to be copied
    if (!recorded) said += " The audit log could not be written; the server tries again within an hour.";
  } catch (e) {
    if (e instanceof SignedOut) return;
    said = e.status < 500 ? `Could not revoke ${t.name}: ${e.message}`
      : `Not known whether ${t.name} was revoked: ${e.message}. The list shows its state.`;
  }
  await tokensChanged(said);
}
async function tokensChanged(said) {
  try { await loadTokens(); } catch (e) { if (e instanceof SignedOut) return; said += ` The list could not be loaded again: ${e.message}. Reload the page to see it.`; }
  if (tab === "Admin") $("#tokenmsg").textContent = said;
}

function setUpTokens() {
  $("#tokenform").onsubmit = async (ev) => {
    ev.preventDefault();
    const f = ev.target, button = $("#tokenmake"), mine = shown;
    const body = { name: f.name.value, view: f.view.value, days: Number(f.days.value), events: f.events.checked, password: f.password.value, code: f.code.value };
    if (f.limited.checked) body.places = tokenPlaces();
    f.password.value = ""; f.code.value = "";
    hideToken();
    button.disabled = true;
    $("#tokenmsg").textContent = "";
    let said = "";
    try {
      const { id, token } = await api("/api/tokens", { method: "POST", body: JSON.stringify(body) });
      if (mine !== shown) said = `The token ${body.name} was made while you were away, so it was not shown. Revoke it and make another.`;
      else {
        f.reset(); forgetTokenPlaces();
        $("#tokentext").textContent = token;
        tokenShown = id;
        $("#tokencurl").textContent = `curl ${location.protocol === "https:" ? "--cacert ca.crt " : ""}-H @token-header ${location.origin}/api/summary`;
        $("#tokennew").hidden = false;
        $("#tokennew").focus();
        said = `The token ${body.name} is made.`;
      }
    } catch (e) {
      if (e instanceof SignedOut) return;
      if (e.need) codeFields(true);  // turned on elsewhere since this page was loaded
      said = e.status < 500 ? `No token was made: ${e.message}`  // else its answer may be lost, and the token with it
        : `Not known whether the token ${body.name} was made: ${e.message}. If it is in the list, revoke it and make another.`;
    }
    button.disabled = false;
    await tokensChanged(said);
  };
  $("#tokenform").elements.limited.onchange = () => pickTokenPlaces();
  $("#tokencopy").onclick = async () => {
    let said = "Copied.";
    try { await navigator.clipboard.writeText($("#tokentext").textContent); }
    catch {  // a browser offers this only over https, and may ask first
      getSelection().selectAllChildren($("#tokentext"));
      said = "It is selected: copy it with your keyboard or the menu.";
    }
    if (!$("#tokennew").hidden) $("#tokencopied").textContent = said;
  };
  $("#tokendone").onclick = () => { hideToken(); $("#tokenform").elements.name.focus(); };
  addEventListener("pagehide", leaveTokens);  // the browser may keep the page, to go back to
}

// ---- the second step (ADR-0034) --------------------------------------------------------------------------------------
// One window for all of it: what is on, the question for the password, a new key, and the recovery codes. The key and
// the codes are in the page only while that window shows them.
const FEW_CODES = 3, CLOCKS_APART_MS = 30000;
let step = null;  // what the open window does: { ask, confirm, after }, each a function or missing
let stepGen = 0, accountsGen = 0;

function codeFields(on) {  // beside each question for the password
  document.querySelectorAll(".codefield").forEach((row) => {
    row.hidden = !on;
    const field = row.querySelector("input");
    field.required = !!on; field.value = "";
  });
}
function clockNote() {  // no code fits if the clocks are apart, and nobody would guess that
  const apart = Math.abs(clockSkew) > CLOCKS_APART_MS, minutes = Math.max(1, Math.round(Math.abs(clockSkew) / 60000));
  document.querySelectorAll(".clocknote").forEach((n) => {
    n.hidden = !apart;
    n.textContent = apart ? `The clocks of the server and of this device are about ${minutes} minute${minutes === 1 ? "" : "s"} apart. If no code fits, that is why. A recovery code works all the same.` : "";
  });
}
function clearStep() {
  ["#stepkeytext", "#stepcodelist", "#stepmsg", "#stepsaid", "#stepasktext", "#steptitle", "#stepwhy", "#accountsaid", "#stepasksees"].forEach((s) => $(s).replaceChildren());
  $("#steplink").removeAttribute("href");
  $("#stepask").reset(); askFields([]); $("#stepkey").reset(); clearPlaces();
  $("#stepkept").checked = false; $("#stepdone").disabled = true;
}
function showStep(part, title) {
  clearStep();
  ["home", "account", "ask", "key", "codes", "places"].forEach((p) => ($(`#step${p}`).hidden = p !== part));
  document.querySelectorAll("#stepbox button:not(#stepdone)").forEach((b) => (b.disabled = false));
  $("#stepclose").hidden = part === "codes";
  $("#steptitle").textContent = title;
  const about = { ask: "stepasktext", account: "accountsaid" }[part];  // read out with the title: the keyboard goes past it
  if (about) $("#stepbox").setAttribute("aria-describedby", about); else $("#stepbox").removeAttribute("aria-describedby");
  clockNote();
  if (!$("#stepbox").open) $("#stepbox").showModal();
  $("#steptitle").focus();
}
function closeStep() {  // also for who signs out, or leaves the page
  stepGen++; step = picking = null;
  clearStep();
  if ($("#stepbox").open) $("#stepbox").close();
  focusBack();
}
function resetSecondStep() {
  askedFrom = null;
  closeStep(); accountsGen++; accountsSending = accountsAgain = 0; accountsNow = null;
  codeFields(false); askLoginCode(false); askLoginNew(false);
  $("#login").reset();
  $("#signinnote").hidden = true; $("#signinnote").replaceChildren();
  $("#accounts").replaceChildren(); accountsSay(); $("#ruleform").reset();
}

// Runs what a form of the window asks for, one at a time. What it threw is told in the window, unless that is another by now.
async function stepRun(form, work) {
  const n = stepGen, button = form.querySelector("button");
  button.disabled = true; $("#stepmsg").textContent = "";
  try { await work(() => n === stepGen); } catch (e) {
    if (e instanceof SignedOut || n !== stepGen) return;
    form.elements.code.value = "";
    if (e.need === "code") {
      const row = form.querySelector(".codefield");
      if (row?.hidden) { codeFields(true); if (me) me.second_step = true; }  // turned on elsewhere since
      (row ? form.elements.code : button).focus();
    } else if (form.elements.password) form.elements.password.value = "";
    clockNote();
    $("#stepmsg").textContent = e.status < 500 ? e.message
      : step?.unknown?.(e.message) ?? `Not known whether this was done: ${e.message}. Close this and look before you try again.`;
  } finally { if (n === stepGen) button.disabled = false; }
}
// Asks for the password, and the code if there is a second step, and sends both with `body`. `back`: to what was asked before.
// `said`: for a change that the list of accounts shows, what to say when it is done. The person may close this window at any
// moment, or the connection fail: the list is loaded again all the same, and the outcome stands beside it.
// `fields`: what else is asked for, see `askFields`; then `said` may be a function of what was sent. `unknown`: what to say, for
// a change that the list does not show, when its answer was lost. `away`: called with the error, or nothing, if the window is gone.
function askPerson({ title, text, go, method = "POST", path, body = {}, then, back, said, fields = [], unknown, away }) {
  stepGen++;
  showStep("ask", title);
  $("#stepasktext").textContent = text; $("#stepgo").textContent = go;
  $("#stepback").hidden = !back; $("#stepback").onclick = back ?? null;
  askFields(fields);
  const question = { title };
  step = { ask: async (form, current) => {
    const given = { password: form.password.value, code: form.code.value };
    if (fields.includes("again") && !sameTwice(form.elements.new_password, form.elements.again, $("#stepmsg"))) return;
    const sent = { ...body, ...asked(form, fields) }, what = fields.includes("name") ? `${title} ${sent.name}` : title;
    question.title = what;  // two new accounts are two questions
    if (said) accountsSent();
    let got;
    const answer = api(path, { method, body: JSON.stringify({ ...sent, ...given }), limit: said || unknown ? CHANGE_MS : undefined });
    if (path === OWN_PASSWORD) renews(answer);
    try { got = await answer; } catch (e) {
      if (!current() && !(e instanceof SignedOut)) away?.(e);
      if (said && !(e instanceof SignedOut)) accountsAnswered(question, e.status < 500 ? `${what}: nothing was changed. ${e.message}`
        : `${what}: it is not known whether this was done (${e.message}).`, e.status < 500 ? "refused" : "unknown");
      throw e;
    }
    if (said) {
      if (current()) closeStep();
      await accountsAnswered(question, typeof said === "function" ? said(sent) : said);
    } else if (current()) await then(got);
    else away?.();
  }, unknown };
  $("#stepask").querySelector("div:not([hidden]) :is(input:not([readonly]), select)")?.focus();
  if (!fields.length) $("#stepask").elements.password.focus();
}
function showKey({ key, link }, title, confirm) {
  showStep("key", title);
  $("#stepkeytext").textContent = key;
  if (link.startsWith("otpauth://")) $("#steplink").href = link;  // nothing else may stand there
  step = { confirm };
}
function showCodes(codes, after) {
  showStep("codes", "Your recovery codes");
  $("#stepcodelist").replaceChildren(...codes.map((c) => el("li", c)));
  step = { after };
}

// ---- your own ----
const isAdmin = () => me?.role === "admin";
function codesLeft(left) {  // how many recovery codes there are, and what to do while that still helps
  if (left === 0) return `No recovery code is left. New ones, and a change to another phone, now take a code from the app. Without the phone, ask ${isAdmin()
    ? "another admin to reset your second step, or turn it off on the server (docs/DEPLOYMENT.md, Lost phone)" : "an admin to reset your second step"}.`;
  if (left === 1) return `Only one recovery code is left. Use it now for New recovery codes: that gives you eight, also without the phone. If you sign in with it instead, only ${isAdmin()
    ? "another admin or the server" : "an admin"} can help you without the phone.`;
  return `${left} recovery codes are left.${left < FEW_CODES ? " Make new recovery codes now. It takes one code, from the app or one of these." : ""}`;
}
async function openOwn(said = "") {
  const n = stepGen, a = await api("/api/account");
  if (n !== stepGen) return;
  stepGen++;
  if (me) me.second_step = a.on;  // it may have been changed in another tab
  showStep("home", "Your sign-in");
  codeFields(a.on);
  const lines = [a.on ? `The second step is on since ${when(a.since)}. ${codesLeft(a.codes_left)}`
    : "The second step is off: your password alone signs you in."];
  if (a.on && a.codes_left >= FEW_CODES) lines.push("If you do not have them on paper, make new ones.");
  if (a.required) lines.push("This server asks for it, so it cannot be turned off.");
  if (a.wrong_codes) lines.push(wrongCodes(a.wrong_codes));
  $("#stepsaid").textContent = lines.join(" ");
  $("#stepownpassword").hidden = false;
  $("#stepon").hidden = a.on; $("#stepcodesnew").hidden = $("#stepphone").hidden = !a.on;
  $("#stepoff").hidden = !a.on || a.required;
  $("#stepmsg").textContent = said;
}
function ownFailed(e, said = "") {
  if (e instanceof SignedOut) return;
  stepGen++;
  showStep("home", "Your sign-in");
  document.querySelectorAll("#stephome button").forEach((b) => (b.hidden = true));
  $("#stepmsg").textContent = `${said} Your sign-in could not be loaded: ${e.message}. Close this and open it again.`.trim();
}
const ownAgain = (said) => openOwn(said).catch((e) => ownFailed(e, said));  // after a change, which stands either way
const wrongCodes = (n) => `Somebody who knows your password entered ${n} wrong codes in the last day. If that was not you, change your password now, under Your sign-in.`;
function beginOwn(title, text) {
  askPerson({ title, text, go: "Continue", path: "/api/account/second-step", then: (got) => {
    showKey(got, title, async (form, current) => {
      const { codes } = await api("/api/account/second-step/confirm", { method: "POST", body: JSON.stringify({ code: form.code.value }) });
      if (!current()) return;
      if (me) me.second_step = true;
      codeFields(true);
      showCodes(codes, () => ownAgain("The second step is on. Your other devices have been signed out."));
    });
  } });
}

// ---- at sign-in ----
function askLoginCode(on) {
  const field = $("#login").elements.code;
  $("#logincode").hidden = !on; $("#loginagain").hidden = !on;
  field.required = !!on; field.value = "";
  if (on) field.focus();
}
// What the server still wants after the right password. False if it is something else.
function loginNeeds(e, f) {
  clockNote();
  if (loginNew(e, f)) return true;
  if (e.need === "code") {
    const first = $("#logincode").hidden;
    askLoginCode(true);
    $("#loginerror").textContent = first ? "" : e.message;
    return true;
  }
  if (e.need !== "setup") return false;
  if (!e.key) { askLoginCode(false); return false; }  // it was reset meanwhile: the next try, without a code, gets a key
  const given = { username: f.get("username"), password: f.get("password"), new_password: f.get("new_password") };
  stepGen++; $("#loginerror").textContent = "";
  showKey(e, "Set up your second step", async (form, current) => {
    let got;
    try {
      got = await api("/api/login", { method: "POST", body: JSON.stringify({ ...given, code: form.code.value }), limit: CHANGE_MS });
    } catch (err) {
      if (current() && (err.restart || err.need === "code" || err.need === "password")) {  // the key is void, or it is on already
        closeStep(); askLoginCode(err.need === "code");
        $("#loginerror").textContent = err.message;
        return;
      }
      throw err;
    }
    if (!current()) return;  // closed meanwhile: it is on, and signing in again asks for a code
    showCodes(got.codes, async () => {
      closeStep();
      $("#login").reset();
      try { signedIn(await api("/api/me")); } catch (err) { if (!(err instanceof SignedOut)) $("#loginerror").textContent = err.message; }
    });
  });
  step.unknown = (why) => setupUnknown(why, given.new_password);
  $("#stepwhy").textContent = e.message;
  return true;
}
function noteSignIn(got, code) {  // what a person should know right after signing in
  const said = [], left = got.codes_left;
  if (left !== undefined && (left < FEW_CODES || !/^\d{6}$/.test((code ?? "").replace(/[\s-]/g, "")))) {
    said.push(codesLeft(left));
  }
  if (got.wrong_codes) said.push(wrongCodes(got.wrong_codes));
  if (!said.length) return;
  const open = el("button", "Your sign-in", "quiet"), hide = el("button", "Hide", "quiet");
  open.type = hide.type = "button";
  open.onclick = () => $("#mysignin").click();
  hide.onclick = () => { $("#signinnote").hidden = true; };
  $("#signinnote").replaceChildren(said.join(" "), open, hide);
  $("#signinnote").hidden = false;
}

// ---- for all accounts, by an admin ----
const RULE_WORDS = { nobody: "nobody", admins: "every admin", everyone: "everyone" };
const LOOK_AGAIN_MS = 15000;  // a request whose answer was lost may still be at work for this long
let accountsNow = null, accountsSending = 0;  // changes that were sent and have no answer yet
const CHANGE_MS = 30000;  // without an answer by then it is not known whether a change was done; the password check and the locks take less
let accountsTold = [], accountsAgain = 0;  // what came of each change since a window was opened: { question, text, how }; loads still to come
function accountsShow() {
  const lines = accountsTold.map((t) => t.text), msg = $("#accountsmsg");
  if (accountsNow && !accountsSending && accountsTold.some((t) => t.how === "unknown"))
    lines.push(accountsAgain ? "The list is as of now, and is loaded once more soon." : "The list was loaded once more after that.");
  if ([...msg.children].map((n) => n.textContent).join("\n") !== lines.join("\n")) msg.replaceChildren(...lines.map((l) => el("span", l)));  // it is read out when set
}
// Two changes can be under way, so one outcome does not take another away. Of one question asked again only the last counts,
// but a refusal does not settle what came of a try before it that had no answer. A refusal goes once the same is asked in a
// window opened anew, and answered.
function accountsTell(text, question = null, how = "done") {
  accountsTold = accountsTold.filter((t) => !question || (t.question === question ? t.how === "unknown" && how === "refused"
    : t.how !== "refused" || t.question.title !== question.title));
  accountsTold.push({ question, text, how });
  accountsShow();
}
function accountsSay(text = "") { accountsTold = []; if (text) accountsTell(text); else accountsShow(); }  // and nothing else
const ACCOUNT_HEAD = ["Name", "Role", "Second step", ""];
const accountsUnknown = (why) => { accountsNow = null; table($("#accounts"), ACCOUNT_HEAD, [], why); accountsShow(); };
function accountsSent() {  // what the list said is not known to be true any more
  accountsGen++; accountsSending++;
  accountsUnknown("Not known now: a change is being saved. Then the list is loaded again.");
}
async function loadAccounts() {
  const n = ++accountsGen, got = await api("/api/accounts");
  if (n !== accountsGen || accountsSending) return;  // it may be from before the change
  accountsNow = got;
  const held = $("#accounts").contains(document.activeElement) ? labelOf(document.activeElement) : null;
  table($("#accounts"), ACCOUNT_HEAD, got.accounts.map((a) => {
    const td = el("td");
    if (a.on && a.name !== me?.name) {
      const b = el("button", "Reset", "quiet"); b.type = "button"; b.setAttribute("aria-label", `Reset the second step of ${a.name}`);
      b.onclick = () => askPerson({ title: `Reset the second step of ${a.name}`, go: "Reset it",
        text: "Do this only if you are sure who asks. All devices of this account are signed out, and the password alone signs in until the second step is set up again. API tokens that it made go on working: revoke them below if in doubt.",
        path: "/api/accounts/second-step-reset", body: { name: a.name }, said: `The second step of ${a.name} is reset.` });
      td.append(b);
    }
    if (a.name !== me?.name) td.append(td.firstChild ? " " : "", changeButton(a));
    if (a.role === "viewer" || "places" in a) td.append(td.firstChild ? " " : "", placesButton(a));
    const role = "places" in a ? `${a.role}, ${counted(a.places)}` : a.role;
    if (a.given && !a.shut) return [a.name, `${role}. Has not chosen a password yet`, el("td", a.on ? "on" : "off", a.on ? "good" : "muted"), td];
    return [a.name, a.shut ? el("td", `${role}. Cannot sign in: "Places..." says why, and what to do`, "error") : role, el("td", a.on ? "on" : "off", a.on ? "good" : "muted"), td];
  }), "There is no account.");
  if (held) focusOn(held);
  $("#ruleform").rule.value = got.rule;
  accountsShow();
}
async function accountsReload() {
  const mine = session;
  try { await loadAccounts(); } catch (e) {
    if (e instanceof SignedOut || mine !== session) return;
    if (!accountsSending) accountsUnknown(`The list could not be loaded again: ${e.message}. ${accountsAgain ? "It is tried once more soon." : "Reload the page to see it."}`);
  }
}
async function accountsAnswered(question, said, how) {
  const mine = session, again = how === "unknown";
  accountsSending--;
  if (again) {
    accountsAgain++;
    setTimeout(() => {
      if (mine !== session) return;
      accountsAgain--;
      if (me?.role === "admin" && tab === "Admin") accountsReload();
    }, LOOK_AGAIN_MS);
  }
  accountsTell(said, question, how);
  await accountsReload();
  if (mine === session) focusBack();
}
function ruleText(rule, accounts) {
  if (rule === "nobody") return "Nobody has to have a second step any more. Whoever has one keeps it.";
  const without = accounts.filter((a) => !a.on && (rule === "everyone" || a.role === "admin")).map((a) => a.name);
  return `${rule === "everyone" ? "Everyone" : "Every admin"} will need a second step. ${without.length
    ? `Without one now: ${without.join(", ")}. They are signed out at once and set it up at their next sign-in. Whoever knows the password first can do that, so tell them now.`
    : "All of them have one."}`;
}

function setUpSecondStep() {
  $("#mysignin").onclick = () => openOwn().catch(ownFailed);
  $("#stepon").onclick = () => beginOwn("Turn on the second step", "Enter your password to begin. Have your phone at hand.");
  $("#stepphone").onclick = () => beginOwn("Change to another phone", "This uses up one code. If you have only one or two recovery codes and no phone, make new recovery codes first. If you do not finish within 10 minutes, or close this window, the next try takes another one: have the new phone at hand. The old phone works until the new one is confirmed. Then its codes and the old recovery codes are void.");
  $("#stepcodesnew").onclick = () => askPerson({ title: "New recovery codes", text: "You get eight new codes, and the old ones stop working. It takes one code: from the app, or a recovery code.", go: "Make them",
    path: "/api/account/recovery-codes", then: ({ codes }) => showCodes(codes, () => ownAgain("The new recovery codes are ready to use.")) });
  $("#stepoff").onclick = () => askPerson({ title: "Turn off the second step", text: "Then your password alone signs you in. The recovery codes stop working.", go: "Turn it off",
    path: "/api/account/second-step/off", then: async () => { if (me) me.second_step = false; codeFields(false); await ownAgain("The second step is off. Delete SignalWeave from the app."); } });
  $("#stepask").onsubmit = (ev) => { ev.preventDefault(); const run = step?.ask; if (run) stepRun(ev.target, (current) => run(ev.target, current)); };
  $("#stepkey").onsubmit = (ev) => { ev.preventDefault(); const run = step?.confirm; if (run) stepRun(ev.target, (current) => run(ev.target, current)); };
  $("#stepkept").onchange = (ev) => { $("#stepdone").disabled = !ev.target.checked; };
  $("#stepdone").onclick = () => { const after = step?.after; closeStep(); Promise.resolve(after?.()).catch(ownFailed); };
  $("#stepclose").onclick = closeStep;
  setUpPlaces(); setUpPeople();
  $("#stepbox").oncancel = (ev) => { if (!$("#stepcodes").hidden && !$("#stepkept").checked) ev.preventDefault(); };
  $("#stepbox").onclose = () => {  // also with the Escape key, which a browser does not let a page refuse twice
    if ($("#stepbox").open) return;  // it was opened again since, and that is not to be closed
    const after = step?.after;
    if (step) closeStep();
    if (after) Promise.resolve(after()).catch(ownFailed);
  };
  $("#loginagain").onclick = () => { $("#login").reset(); askLoginCode(false); askLoginNew(false); $("#loginerror").textContent = ""; $("#login").username.focus(); };
  $("#ruleform").onsubmit = (ev) => {
    ev.preventDefault();
    const rule = ev.target.rule.value;
    accountsSay();
    if (!accountsNow) { accountsSay("The list of accounts is not loaded. Wait for it, or reload the page."); return; }
    if (rule === accountsNow.rule) { accountsSay("Nothing to change: that is the rule now."); return; }
    const order = Object.keys(RULE_WORDS), asksMore = order.includes(accountsNow.rule) && order.indexOf(rule) > order.indexOf(accountsNow.rule);
    if (asksMore && !me?.second_step) { accountsSay("Turn on your own second step first, with Your sign-in at the top. That shows that codes fit this server's clock."); return; }
    askPerson({ title: "Who must have a second step", text: `${ruleText(rule, accountsNow.accounts)}${asksMore ? " Use a code from the app here, not a recovery code." : ""}`, go: "Change it",
      method: "PUT", path: "/api/accounts/second-step-rule", body: { rule }, said: `Changed. A second step is asked of ${RULE_WORDS[rule]}.` });
  };
  addEventListener("pagehide", closeStep);  // the browser may keep the page, to go back to
}
