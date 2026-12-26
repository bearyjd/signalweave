"use strict";
// Which accounts see only some places (ADR-0041, experimental): the window on the Admin view, and the warning in the
// editor of zones and lines. Loaded before app.js, whose helpers it uses only once that has run. The rules are the server's.
const placeKey = (p) => JSON.stringify([p.node_id, p.sensor_id, p.place]);
const counted = (n) => (n === 0 ? "no places" : `${n} place${n === 1 ? "" : "s"}`);
const placeName = (p) => `${p.place} (${p.node_id}/${p.sensor_id})`;
const SOME_NAMES = 8;
// "a, b and c"; of a long list only the first, and how many more there are
function someOf(names) {
  if (names.length > SOME_NAMES + 1) return `${names.slice(0, SOME_NAMES).join(", ")} and ${names.length - SOME_NAMES} more`;
  return names.length > 1 ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}` : names[0] ?? "";
}
// What the window lists, by camera: what viewers are shown now, and what the account has beside that (`now` false).
function placeCameras(shown, had) {
  const now = new Set(shown.map(placeKey)), cameras = new Map();
  for (const p of [...shown, ...had.filter((x) => !now.has(placeKey(x)))]) {
    const id = JSON.stringify([p.node_id, p.sensor_id]);
    if (!cameras.has(id)) cameras.set(id, { title: `${p.node_id}/${p.sensor_id}`, places: [] });
    cameras.get(id).places.push({ ...p, now: now.has(placeKey(p)) });
  }
  return [...cameras.values()].sort((a, b) => (a.title < b.title ? -1 : 1));
}
function placesChange(cameras, had, ticked) {
  const before = new Set(had.map(placeKey)), all = cameras.flatMap((c) => c.places);
  return { add: all.filter((p) => ticked.has(placeKey(p)) && !before.has(placeKey(p))),
    remove: all.filter((p) => !ticked.has(placeKey(p)) && before.has(placeKey(p))) };
}
function bySensor(places) {  // as the server takes them
  const out = new Map();
  for (const { node_id, sensor_id, place } of places) {
    const id = JSON.stringify([node_id, sensor_id]);
    if (!out.has(id)) out.set(id, { node_id, sensor_id, places: [] });
    out.get(id).places.push(place);
  }
  return [...out.values()];
}
function givenToNobody(shown, accounts) {
  const limited = accounts.filter((a) => a.places), given = new Set(limited.flatMap((a) => a.places.map(placeKey)));
  const left = limited.length ? shown.filter((p) => !given.has(placeKey(p))) : [];
  return left.length ? `${left.length} place${left.length === 1 ? " was" : "s were"} given to nobody: ${someOf(left.map(placeName))}. Only accounts without a limit see ${left.length === 1 ? "it" : "them"}.` : "";
}
// `left`: how many places it has then that are shown now; `kept`: how many it keeps that are not
function sayPlacesChange(name, first, { add, remove }, left, kept = 0) {
  const said = [];
  if (first) said.push(left ? `${name} will see only ${someOf(add.map(placeName))}.` : `${name} will see nothing until you give it a place.`);
  else {
    if (add.length) said.push(`${name} will also see ${someOf(add.map(placeName))}, with what was seen there before.`);
    if (remove.length) said.push(`${name} will no longer see ${someOf(remove.map(placeName))}.`);
    if (!left) said.push(`Then it sees nothing${kept ? `: what it keeps (${counted(kept)}) is not there now` : ""}.`);
  }
  return `${said.join(" ")} It is signed out on all its devices.`;
}
const sayLift = (a) => `${a.name} will then see all that every ${a.role} sees: every zone and line of every camera, also those drawn later, the weather, the sensors and what needs attention. ${
  a.places.length ? `Its ${counted(a.places.length)} are forgotten. ` : ""}It is signed out on all its devices, and signs in with the password it has.`;

// Accounts that have one of the places [node, sensor, name]: [{ place, names }]
function seersOf(accounts, node, sensor) {
  const seers = new Map();
  for (const a of accounts) {
    for (const p of a.places ?? []) {
      if (p.node_id === node && p.sensor_id === sensor) seers.set(p.place, [...(seers.get(p.place) ?? []), a.name]);
    }
  }
  return seers;
}
// The warning of the editor: names drawn anew, or in another way, that are among somebody's places. "" if there are none.
function sayRedrawn(draft) {
  const shapes = (zones, lines) => new Map([...zones, ...lines].map((x) => [x.name, JSON.stringify(x.polygon ?? { line: x.points })]));
  const all = draftSettings({ ...draft, was: [] }), was = shapes(...draft.was.map((s) => JSON.parse(s)));
  const now = shapes(all.zones?.[draft.sensor] ?? [], all.lines?.[draft.sensor] ?? []);
  return [...now].filter(([name, shape]) => draft.seers.has(name) && was.get(name) !== shape).map(([name]) => {
    const names = draft.seers.get(name), one = names.length === 1;
    return `${name} is among the places of ${someOf(names)}. ${one ? "This account sees" : "These accounts see"} whatever you draw under this name. If ${one ? "it" : "they"} should not, use another name.`;
  }).join(" ");
}
// The same for putting back what a camera had, or what a sensor was: which of its names come back is not known here, so all are said.
async function sayPutBack({ node_id: node, settings }) {
  const sensors = [...new Set([...Object.keys(settings.zones ?? {}), ...Object.keys(settings.lines ?? {}), ...Object.keys(settings.options ?? {})])];
  if (!sensors.length) return "";
  const { accounts } = await api("/api/accounts/places");
  return sensors.flatMap((s) => [...seersOf(accounts, node, s)].map(([place, names]) => ` ${someOf(names)} will see ${place} if it is among what is put back.`)).join("");
}
// And for another sensor in the place of this one: it says itself what its zones are called.
async function sayOtherSensor(node, sensor) {
  let seers;
  try { seers = await seersOn(node, sensor); } catch (e) {
    rethrowSignedOut(e);
    return " It could not be checked which limited accounts have places on this sensor. They see what it reports under the same names.";
  }
  const all = [...seers].map(([place, names]) => `${place} (${someOf(names)})`);
  return all.length ? ` These places on it were given to accounts that see only some: ${someOf(all)}. They see what the new sensor reports under the same names.` : "";
}
async function seersOn(node, sensor) { return seersOf((await api("/api/accounts/places")).accounts, node, sensor); }

// ---- the window ----
let picking = null;  // what it shows: { account (null: a new one), cameras, had, ticked, first }
let askedFrom = null;  // the label of the button that opened it: the list may be drawn again before it closes
function clearPlaces() {
  ["#placessaid", "#placestrouble", "#placeslist", "#placesnobody"].forEach((s) => $(s).replaceChildren());
  $("#stepplaces").reset(); $("#placespassword").type = "password";
}
const labelOf = (b) => b.getAttribute("aria-label") ?? b.textContent;
const focusOn = (label) => [...document.querySelectorAll("#accountscard button")].find((b) => labelOf(b) === label)?.focus();
function focusBack() {
  const at = document.activeElement;  // still in the window for a moment after it has closed
  if (askedFrom && !$("#stepbox").open && (!at || at === document.body || $("#stepbox").contains(at))) focusOn(askedFrom);
}
function placesButton(a) {
  const b = el("button", "Places...", "quiet"); b.type = "button"; b.setAttribute("aria-label", `Places of ${a.name}`);
  b.onclick = () => openPlaces(a.name).catch(placesFailed);
  return b;
}
function placesFailed(e) { if (!(e instanceof SignedOut)) $("#accountsmsg").textContent = `The places could not be loaded: ${e.message}.`; }
async function openPlaces(name) {  // null: a new account
  const n = stepGen;
  askedFrom = name === null ? $("#accountnew").textContent : `Places of ${name}`;
  $("#accountsmsg").textContent = "";
  const { places, accounts } = await api("/api/accounts/places");
  if (n !== stepGen || tab !== "Admin") return;  // something else was opened meanwhile
  const account = accounts.find((a) => a.name === name) ?? null;
  if (name !== null && !account) { $("#accountsmsg").textContent = `${name} is not a viewer any more. Reload the page.`; return; }
  const had = account?.places ?? [];
  picking = { account, had, first: !account?.places, cameras: placeCameras(places, had), ticked: new Set(had.map(placeKey)), nobody: givenToNobody(places, accounts), name: "", password: "" };
  showPlaces();
}
function showPlaces() {
  const { account: a, first, cameras, ticked, nobody } = picking;
  stepGen++;
  showStep("places", a ? `Places of ${a.name}` : "New account that sees only some places");
  const fixed = !!a && (a.damaged || a.role !== "viewer");  // then only what is written there helps
  $("#placessaid").textContent = !a ? "It is a viewer, and sees only the places that you tick. You can also tick none now, and give it some later."
    : fixed ? "" : first ? `${a.name} sees everything that viewers see now. If you go on, it sees only the places that you tick.`
      : `${a.name} sees only the places that are ticked. A zone or line that is drawn later is hidden from it until you give it here.`;
  $("#placestrouble").textContent = a?.trouble ? `${a.trouble}${fixed ? "" : " The button below does the same as --unlimited."}` : "";
  $("#placesnew").hidden = !!a;
  document.querySelectorAll("#placesnew input:not([type=checkbox])").forEach((i) => (i.required = !a));
  $("#placesname").value = picking.name; $("#placespassword").value = picking.password;
  $("#placesnobody").textContent = fixed ? "" : nobody;
  $("#placesgo").hidden = fixed;
  $("#placeslift").hidden = first || fixed;
  if (fixed) return;
  if (!cameras.length) $("#placeslist").textContent = "No zone or line is shown to viewers now, so none can be given. A camera must report it first; a new one can take a few hours.";
  cameras.forEach((c) => $("#placeslist").append(cameraPlaces(c, ticked, cameras.length <= 4)));
}
function cameraPlaces(camera, ticked, open) {
  const box = el("details"), head = el("summary"), list = el("ul"), can = camera.places.filter((p) => p.now);
  const count = () => { head.textContent = `${camera.title}: ${camera.places.filter((p) => ticked.has(placeKey(p))).length} of ${camera.places.length} ticked`; };
  const boxes = camera.places.map((p) => {
    const tick = el("input"), label = el("label"), li = el("li");
    tick.type = "checkbox"; tick.checked = ticked.has(placeKey(p));
    tick.onchange = () => { ticked[tick.checked ? "add" : "delete"](placeKey(p)); count(); };
    label.append(tick, ` ${p.place}${p.line ? " (line)" : ""}`);
    if (!p.now) label.append(" ", el("span", "not there now: no viewer is shown it. If you take it away, you cannot give it back until it is there again.", "muted"));
    li.append(label); list.append(li);
    return tick;
  });
  const all = el("button", "Tick all of this camera", "quiet"); all.type = "button";
  all.setAttribute("aria-label", `Tick all of ${camera.title}`); all.hidden = can.length < 2;
  all.onclick = () => { camera.places.forEach((p, i) => { if (p.now) { ticked.add(placeKey(p)); boxes[i].checked = true; } }); count(); };
  box.open = open || camera.places.some((p) => ticked.has(placeKey(p)));
  count();
  box.append(head, all, list);
  return box;
}
function placesPicked() {  // "Continue": what will change, and the question for the password
  const { account: a, had, cameras, ticked, first } = picking, change = placesChange(cameras, had, ticked);
  const kept = cameras.flatMap((c) => c.places).filter((p) => !p.now && ticked.has(placeKey(p))).length, left = ticked.size - kept;
  const add = bySensor(change.add), remove = bySensor(change.remove), back = showPlaces;
  if (!a) {
    const name = picking.name = $("#placesname").value.trim(), password = picking.password = $("#placespassword").value;
    askPerson({ title: `Make the account ${name}`, text: sayPlacesChange(name, true, change, left).replace(" It is signed out on all its devices.", ""), go: "Make it", back,
      path: "/api/accounts/limited", body: { name, new_password: password, add },
      said: `The account ${name} is made. Tell this person the name and the password.` });
    return;
  }
  if (!first && !change.add.length && !change.remove.length) { $("#stepmsg").textContent = "Nothing to change: no place was ticked or taken away."; return; }
  askPerson({ title: `Places of ${a.name}`, text: sayPlacesChange(a.name, first, change, left, kept), go: "Change it", back, method: "PUT",
    path: "/api/accounts/places", body: { name: a.name, seen: a.seen, add, remove },
    said: `${a.name} now has ${counted(ticked.size)}, and is signed out.` });
}
function setUpPlaces() {
  $("#accountnew").onclick = () => openPlaces(null).catch(placesFailed);
  $("#stepplaces").onsubmit = (ev) => { ev.preventDefault(); if (picking) placesPicked(); };
  $("#placesshow").onchange = (ev) => { $("#placespassword").type = ev.target.checked ? "text" : "password"; };
  $("#placeslift").onclick = () => {
    const a = picking.account;
    askPerson({ title: `Let ${a.name} see everything`, text: sayLift(a), go: "Take the limit away", back: showPlaces, path: "/api/accounts/unlimited",
      body: { name: a.name, seen: a.seen }, said: `${a.name} sees all that every ${a.role} sees, and is signed out.` });
  };
}
