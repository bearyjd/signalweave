"use strict";
// Making, changing and deleting accounts, and passwords of one's own (ADR-0042, experimental): in the window of signin.js.
// Loaded before app.js, whose helpers it uses only once that has run. The rules are the server's.
const ROLE_SEES = { viewer: "A viewer sees the figures, the history and the state of the sensors, and changes nothing.",
  operator: "An operator also sees the map, the picture and who is at home, and sets alerts.",
  admin: "An admin sees and changes everything, also accounts and passwords, and can delete data." };
const aRole = (role) => `${role === "viewer" ? "a" : "an"} ${role}`;
const accountMade = (name) => `The account ${name} is made. Tell this person the name and the password. At the first sign-in the page asks for another password, which you do not know.`;

// ---- what the question for the password asks for beside it: "name", "role", "fresh" (a new password), "show"; "who" and "again" with it for one's own ----
function askFields(fields) {
  document.querySelectorAll("#stepask [data-ask]").forEach((part) => {
    part.hidden = !fields.includes(part.dataset.ask);
    part.querySelectorAll("input:not([type=checkbox])").forEach((i) => { i.required = !part.hidden; });
  });
  const { username, new_password: fresh } = $("#stepask").elements, mine = fields.includes("again");
  username.value = mine ? me?.name ?? "" : "";  // a password manager keeps the new password under this name,
  fresh.autocomplete = mine ? "new-password" : "off";  // and is not to put somebody else's in the place of the admin's own
  showNew(false);
}
function showNew(on) { ["new_password", "again"].forEach((name) => { $("#stepask").elements[name].type = on ? "text" : "password"; }); }
function asked(form, fields) {  // as the server takes it
  const { name, role, new_password: fresh } = form.elements;
  return { ...(fields.includes("name") ? { name: name.value.trim().normalize("NFC") } : {}), ...(fields.includes("role") ? { role: role.value } : {}),
    ...(fields.includes("fresh") ? { new_password: fresh.value } : {}) };
}
function sameTwice(first, again, msg) {  // a slip in a password that nobody else knows would lock its owner out
  if (first.value === again.value) return true;
  msg.textContent = "The two new passwords are not the same. Type them again.";
  again.value = ""; again.focus();
  return false;
}

// ---- one's own ----
const OWN_PASSWORD = "/api/account/password";
const ownUnknown = (why) => `Not known whether your new password was saved: ${why}. Try the new one. If it is refused, the one before still holds.`;
const setupUnknown = (why, fresh) => `${fresh ? ownUnknown(why) : `Not known whether your second step is on: ${why}. Close this and sign in again.`} If a code is asked for, your second step is on: use the app, and then make new recovery codes under Your sign-in, because you have not seen the first ones.`;
function askLoginNew(on) {
  const field = $("#login").elements.new_password;
  $("#loginnew").hidden = !on;
  if (on) $("#loginagain").hidden = false;
  [field, $("#loginnewagain")].forEach((i) => { i.required = !!on; i.value = ""; });
  if (on) field.focus();
}
function loginNew(e, f) {  // whether this answer to a sign-in is about a password of one's own
  if (e.need === "password") {
    const first = $("#loginnew").hidden;
    askLoginNew(true);
    $("#loginerror").textContent = first ? "" : e.message;
    return true;
  }
  if (e.need || (e.status < 500 && e.status !== 401) || !f.get("new_password")) return false;
  askLoginNew(false); $("#login").elements.password.value = "";
  $("#loginerror").textContent = e.status === 401 ? e.message : ownUnknown(e.message);  // the server says there what to try
  return true;
}
// The answer has the cookie of a new session, so other requests wait for it (`api`). If it is lost, the cookie may be too: then
// the next request ends at the sign-in, which has to say why.
function renews(answer) {
  const over = renewing = answer.then(() => { renewed = performance.now(); }, (e) => {
    if (!(e instanceof SignedOut) && !(e.status < 500)) $("#loginerror").textContent = ownUnknown(e.message);
  }).finally(() => { if (renewing === over) renewing = null; });
}
function noteOwn(e) {  // what came of it, for who closed the window before
  const hide = el("button", "Hide", "quiet"); hide.type = "button";
  hide.onclick = () => { $("#signinnote").hidden = true; };
  $("#signinnote").replaceChildren(!e ? "Your password is changed. Your other devices have been signed out." : e.status < 500 ? `Your password was not changed: ${e.message}` : ownUnknown(e.message), hide);
  $("#signinnote").hidden = false;
}
function ownPassword() {
  askPerson({ title: "Change your password", go: "Change it", path: OWN_PASSWORD, fields: ["who", "fresh", "again", "show"], unknown: ownUnknown,
    away: noteOwn,
    text: `Your other devices are signed out, and this one stays signed in.${isAdmin() ? " API tokens that you made end: make new ones for the tools that use them." : ""} Enter your present password below the new one.`,
    then: async () => {
      $("#loginerror").textContent = "";
      if (isAdmin() && tab === "Admin") tokensChanged("Your password is changed, so the tokens that you made have ended.");
      await ownAgain("Your password is changed. Your other devices have been signed out.");
    } });
}

// ---- somebody else's, by an admin ----
function changeButton(a) {
  const b = el("button", "Change...", "quiet"); b.type = "button"; b.setAttribute("aria-label", `Change ${a.name}`);
  b.onclick = () => { askedFrom = `Change ${a.name}`; accountsSay(); openAccount(a); };
  return b;
}
const roleFixed = (a) => !!a.shut && a.role !== "viewer";  // an older version gave a limited account another role
function sayAccount(a) {
  const said = [`${a.name} is ${aRole(a.role)}${"places" in a ? ` that sees only ${counted(a.places)}` : ""}.`];
  if (a.shut) said.push(roleFixed(a) ? "Nobody can sign in to it. Make it a viewer again, and then give it a new password: it keeps its places." : "Nobody can sign in to it. A new password lets this person in again, with the places it has: look at them first.");
  else if (a.given) said.push("This person has not chosen a password yet. After a sign-in with one that an admin gave, the page asks for another. If none was given, give one.");
  if ("places" in a && !a.shut) said.push("It can have another role only without that limit: Places..., Let it see everything.");
  return said.join(" ");
}
function sayNewPassword(a) {
  return [`${a.name} is signed out on all its devices. Give the password only to this person. The page asks for another one at the next sign-in; until then whoever knows this one can take the account.`,
    "places" in a ? `It keeps its limit, with ${counted(a.places)}.` : "", a.on ? "It keeps its second step: if the phone is lost as well, reset that too." : "",
    a.role === "admin" ? "API tokens that this account made end." : ""].filter(Boolean).join(" ");
}
function sayRole(a, rule) {
  return [`${a.name} is ${aRole(a.role)} now. It is signed out on all its devices and keeps its password.`, a.role === "admin" ? "API tokens that this account made end." : "",
    a.role !== "admin" && !a.on && rule === "admins" ? "Every admin needs a second step here: as an admin it sets one up at the next sign-in, so tell this person now. Whoever knows the password first can do it." : ""].filter(Boolean).join(" ");
}
const sayDelete = (a) => `Nobody can sign in as ${a.name} any more, and all its devices are signed out.${a.role === "admin" ? " API tokens that it made end." : ""}${
  "places" in a ? ` Its ${counted(a.places)} are forgotten.` : ""} The audit log keeps the name. This cannot be undone: an account made again under this name is a new one.`;
function openAccount(a) {
  stepGen++; step = null;
  showStep("account", `Account ${a.name}`);
  $("#accountsaid").textContent = sayAccount(a);
  $("#accountpassword").hidden = roleFixed(a);
  $("#accountrole").hidden = "places" in a && !roleFixed(a);
  const back = () => openAccount(a), body = { name: a.name, seen: a.seen };
  $("#accountpassword").onclick = () => askPerson({ title: `New password for ${a.name}`, text: sayNewPassword(a), go: "Set it", back, path: "/api/accounts/password", body,
    fields: ["fresh", "show"], said: `${a.name} has a new password. Tell it to this person: at the next sign-in the page asks for another one.` });
  $("#accountrole").onclick = () => {
    askPerson({ title: `Role of ${a.name}`, text: sayRole(a, accountsNow?.rule), go: "Change it", back, method: "PUT", path: "/api/accounts/role", body,
      fields: ["role"], said: ({ role }) => `${a.name} is ${aRole(role)} now, and is signed out.` });
    askRole(a.role);
  };
  $("#accountsignout").onclick = () => askPerson({ title: `Sign ${a.name} out everywhere`, go: "Sign it out", back, path: "/api/accounts/sign-out", body: { name: a.name },
    text: `Every device of ${a.name} is signed out. Whoever knows the password can sign in again: if somebody else does, give it a new password instead.${a.role === "admin" ? " API tokens go on: revoke them below." : ""}`,
    said: `${a.name} is signed out on every device.` });
  $("#accountdelete").onclick = () => askPerson({ title: `Delete ${a.name}`, text: sayDelete(a), go: "Delete it", back, path: "/api/accounts/delete", body,
    said: () => { askedFrom = $("#accountmake").textContent; return `The account ${a.name} is deleted.`; } });
}
function askRole(role) { $("#stepask").elements.role.value = role; $("#stepasksees").textContent = ROLE_SEES[role]; }
function setUpPeople() {
  $("#stepownpassword").onclick = ownPassword;
  $("#accountmake").onclick = () => {
    askedFrom = $("#accountmake").textContent; accountsSay();
    askPerson({ title: "New account", go: "Make it", path: "/api/accounts", fields: ["name", "role", "fresh", "show"], said: ({ name }) => accountMade(name),
      text: "It sees all that its role sees. For somebody who is to see only some zones and lines, close this and take the other button. You know the password that you give here, so the page asks this person for another one at the first sign-in." });
    askRole("viewer");
  };
  $("#stepask").elements.role.onchange = (ev) => askRole(ev.target.value);
  $("#stepaskshow").onchange = (ev) => showNew(ev.target.checked);
  $("#login").elements.username.addEventListener("input", () => { if (!$("#loginnew").hidden) askLoginNew(false); });  // that was asked of another account
}
