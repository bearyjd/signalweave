"use strict";
// Data is only ever written with textContent / SVG attributes, never parsed as markup.
const $ = (s) => document.querySelector(s);
const el = (tag, text, cls) => {
  const n = document.createElement(tag);
  if (text !== undefined && text !== null) n.textContent = text;
  if (cls) n.className = cls;
  return n;
};
const svg = (tag, attrs) => {
  const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
};
let me = null, tab = "Overview", timer = null, poll = null;
let session = 0, shown = 0;  // bumped at each sign-out and each tab shown, so older work can tell it is stale

// api() has already shown the sign-in form when it throws this; callers with no message of their own ignore it.
class SignedOut extends Error { constructor() { super("signed out"); } }
const unlessSignedOut = (e) => { if (!(e instanceof SignedOut)) throw e; };
const rethrowSignedOut = (e) => { if (e instanceof SignedOut) throw e; };  // for a failure the caller shows itself

async function api(path, options = {}) {
  const mine = session;
  try {
    const r = await fetch(path, { ...options, headers: { "x-signalweave": "1", "content-type": "application/json" } });
    // every response body is read: an unread one leaves the request open in the browser
    if (r.status === 401 && path !== "/api/login") { await r.text(); if (mine === session) showLogin(); throw new SignedOut(); }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return await (r.headers.get("content-type").includes("json") ? r.json() : r.text());
  } finally {
    // signed out since the request was made: its answer, good or bad, must not reach the next user's page
    if (mine !== session) throw new SignedOut();
  }
}

function table(node, head, rows) {
  node.replaceChildren();
  const tr = el("tr");
  head.forEach((h) => tr.append(el("th", h)));
  node.append(tr);
  for (const row of rows) {
    const r = el("tr");
    row.forEach((c) => r.append(c instanceof Node ? c : el("td", c)));
    node.append(r);
  }
  if (!rows.length) { const r = el("tr"); const d = el("td", "No data yet.", "muted"); d.colSpan = head.length; r.append(d); node.append(r); }
}
const when = (t) => t.slice(0, 19).replace("T", " ") + "Z";
const stat = (label, value) => { const c = el("div", null, "card"); c.append(el("span", label, "muted"), el("b", value)); return c; };

function describe(e) {
  const m = e.metadata;
  if (e.event_type.startsWith("vision.vehicle")) return [m.color, m.category].filter(Boolean).join(" ");
  if (e.event_type === "sensor.health") return m.state;
  if (e.event_type === "audit.privacy_drop") return m.reason;
  if (e.event_type === "weather.observation") return `${m.temp_c} °C${m.raining ? ", rain" : ""}`;
  return m.direction || m.name || "";
}

let previewUrl = null, previewAspect = 9 / 16, previewGen = 0;  // own copy of the masked preview frame, drawn behind the zone editor
let zoneDraft = null;  // {node, sensor, zones: [{zone, polygon}], points: []} while an admin edits zones
// Experimental (W10): boxes of the latest detections over the preview frame, and suggested zones. Both are numbers and
// fixed words from the server; nothing of them is kept once the editor closes, the frame goes or the user signs out.
let detBoxes = [], detGen = 0, suggestions = [], suggestNote = "";
const KINDS = ["person", "vehicle", "animal", "package", "motion"];  // the closed class list; anything else is not drawn
function resetExtras() {
  detBoxes = []; detGen++; suggestions = []; suggestNote = "";
  $("#zoneboxes").checked = false;
  $("#zoneboxmsg").textContent = ""; $("#zonesuggestmsg").textContent = ""; $("#zonesuggestnote").textContent = "";
}

function drawZones(zones) {
  $("#zonecard").hidden = !zones.length && !zoneDraft;
  const backdrop = !!(zoneDraft && previewUrl && $("#zoneoverlay").checked && !$("#zoneoverlayrow").hidden);
  const box = $("#zones-map"), W = 640, H = backdrop ? Math.round(W * previewAspect) : 360;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Property zones", class: "zonemap" });
  s.append(svg("rect", { x: 0, y: 0, width: W, height: H, class: "frame" }));
  if (backdrop) s.append(svg("image", { href: previewUrl, x: 0, y: 0, width: W, height: H, preserveAspectRatio: "none", class: "backdrop" }));
  const unit = (v) => typeof v === "number" && v >= 0 && v <= 1;
  zones.filter((z) => z.polygon.length >= 3).forEach((z, i) => {
    s.append(svg("polygon", { points: z.polygon.map(([x, y]) => `${x * W},${y * H}`).join(" "), class: `zone z${i % 4}` }));
    const label = svg("text", { x: z.polygon[0][0] * W + 6, y: z.polygon[0][1] * H + 16 });
    label.textContent = z.zone; s.append(label);
  });
  if (zoneDraft && backdrop && $("#zoneboxes").checked) {  // latest detections: a box and a class name, nothing else
    detBoxes.filter((b) => KINDS.includes(b.kind) && b.box.length === 4 && b.box.every(unit)).forEach((b) => {
      const [x1, y1, x2, y2] = b.box;
      s.append(svg("rect", { x: x1 * W, y: y1 * H, width: (x2 - x1) * W, height: (y2 - y1) * H, class: "detbox" }));
      const t = svg("text", { x: x1 * W + 3, y: Math.max(12, y1 * H - 3), class: "detlabel" });
      t.textContent = b.kind; s.append(t);
    });
  }
  if (zoneDraft) {  // dashed outlines of suggested zones, to accept or discard
    suggestions.forEach((g, i) => {
      s.append(svg("polygon", { points: g.polygon.map(([x, y]) => `${x * W},${y * H}`).join(" "), class: "suggestion" }));
      const t = svg("text", { x: g.polygon[0][0] * W + 6, y: g.polygon[0][1] * H + 16, class: "suggestlabel" });
      t.textContent = `Suggestion ${i + 1} (experimental)`; s.append(t);
    });
  }
  if (zoneDraft) {  // corners placed so far
    s.classList.add("editing");
    const pts = zoneDraft.points;
    if (pts.length > 1) s.append(svg("polyline", { points: pts.map(([x, y]) => `${x * W},${y * H}`).join(" "), class: "draft" }));
    pts.forEach(([x, y]) => s.append(svg("circle", { cx: x * W, cy: y * H, r: 4 })));
    s.onclick = (ev) => {
      const r = s.getBoundingClientRect();
      if (!(r.width > 0 && r.height > 0)) return;  // not laid out (a hidden tab): a click here has no position
      const clamp = (v) => Math.round(Math.min(1, Math.max(0, v)) * 1000) / 1000;
      zoneDraft.points.push([clamp((ev.clientX - r.left) / r.width), clamp((ev.clientY - r.top) / r.height)]);
      showDraft();
    };
  }
  box.replaceChildren(s);
}

function dropPreview() {  // no frame to show or to draw behind the editor
  URL.revokeObjectURL($("#preview").src);
  $("#preview").removeAttribute("src");
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  detBoxes = []; detGen++;
  if (zoneDraft) showDraft();
}

function showDraft() {
  $("#zonedraft").hidden = !zoneDraft;
  if (!zoneDraft) return;
  // /api/preview is one frame from one camera, with no node or sensor: offer it only when there is one camera to edit
  $("#zoneoverlayrow").hidden = !previewUrl || $("#zonecam").options.length > 1;
  $("#zoneboxrow").hidden = $("#zoneoverlayrow").hidden || !$("#zoneoverlay").checked;
  $("#zonesuggestrow").hidden = $("#zoneoverlayrow").hidden;
  if ($("#zoneboxrow").hidden) $("#zoneboxes").checked = false;
  drawZones(zoneDraft.zones);
  drawSuggestions();
  $("#zonelist").replaceChildren(...zoneDraft.zones.map((z, i) => {
    const li = el("li", z.zone), b = el("button", "Remove", "quiet"); b.type = "button";
    b.onclick = () => { zoneDraft.zones.splice(i, 1); showDraft(); };
    li.append(b); return li;
  }));
}

// Latest detections over the preview (experimental). Fetched only while the box is ticked, through the guarded route.
async function loadBoxes(mine = session, gen = previewGen) {
  if (!zoneDraft || !$("#zoneboxes").checked) return;
  const mineBoxes = ++detGen;
  let out = null;
  try { out = await api("/api/preview/detections"); } catch (e) { if (e instanceof SignedOut) throw e; }
  if (mine !== session || gen !== previewGen || mineBoxes !== detGen || !zoneDraft) return;  // a newer frame or request owns it
  detBoxes = out && Array.isArray(out.boxes) ? out.boxes : [];
  $("#zoneboxmsg").textContent = out ? `${out.note} ${detBoxes.length ? "" : "Nothing detected in the latest frame."}`.trim() : "No detections available now.";
  showDraft();
}
$("#zoneboxes").onchange = () => { detBoxes = []; detGen++; if ($("#zoneboxes").checked) loadBoxes().catch(unlessSignedOut); else showDraft(); };

// Suggested zones (experimental): computed on the server from coarse counts; accepted into the editor or discarded.
function drawSuggestions() {
  $("#zonesuggestnote").textContent = suggestNote;
  $("#zonesuggestlist").replaceChildren(...suggestions.map((g, i) => {
    const li = el("li", `Suggestion ${i + 1}: ${g.reason} Experimental, a suggestion, check it.`);
    const ok = el("button", "Accept into the editor", "quiet"), no = el("button", "Discard", "quiet");
    ok.type = no.type = "button";
    ok.onclick = () => {
      let n = 1; while (zoneDraft.zones.some((z) => z.zone === `Suggested ${n}`)) n++;
      zoneDraft.zones.push({ zone: `Suggested ${n}`, polygon: g.polygon.map(([x, y]) => [x, y]) });
      suggestions.splice(suggestions.indexOf(g), 1); showDraft();
    };
    no.onclick = () => { suggestions.splice(suggestions.indexOf(g), 1); showDraft(); };
    li.append(" ", ok, " ", no); return li;
  }));
}
$("#zonesuggest").onclick = async () => {
  const mine = session;
  let out = null;
  $("#zonesuggestmsg").textContent = "";
  try { out = await api("/api/zones/suggestions"); }
  catch (e) { if (e instanceof SignedOut) return; $("#zonesuggestmsg").textContent = "No suggestions available now (the camera needs a fresh preview and some activity)."; }
  if (mine !== session || !zoneDraft) return;
  const unit = (v) => typeof v === "number" && v >= 0 && v <= 1;
  suggestions = out && Array.isArray(out.suggestions) ? out.suggestions.filter((g) => Array.isArray(g.polygon) && g.polygon.length >= 3
    && g.polygon.every((p) => Array.isArray(p) && p.length === 2 && p.every(unit))) : [];
  suggestNote = out ? String(out.note || "") : "";
  if (out && !suggestions.length) $("#zonesuggestmsg").textContent = "Nothing to suggest yet. Experimental, a suggestion, check it.";
  showDraft();
};

// Admins only. The editor is only for the camera chosen; the node checks every zone again before applying.
// Walk test (experimental): per zone seen or not seen yet, counts only. Everything from the server is set as text.
function drawWalk(out) {
  $("#walkbox").hidden = !out.tests.length && me.role !== "admin";
  $("#walknote").textContent = out.note;
  $("#walklist").replaceChildren(...out.tests.map((t) => {
    const box = el("div", null, "walkcam"), head = el("p", `${t.node_id}/${t.sensor_id}: ${t.state === "running" ? `running, about ${t.seconds_left} s left (walk through each zone)` : "finished"}${t.simulated ? " (simulated events)" : ""}`);
    box.append(head);
    const ul = el("ul");
    t.zones.forEach((z) => {
      const li = el("li", `${z.zone}: ${z.text}${z.count ? ` (${z.count})` : ""}`, z.seen ? "good" : "muted");
      if (z.what) li.append(el("div", `${z.what} ${z.fix}`, "muted"));
      ul.append(li);
    });
    box.append(ul);
    if (t.state === "running" && me.role === "admin") {
      const b = el("button", "Stop walk test", "quiet"); b.type = "button";
      b.onclick = () => walkCall("/api/walktests/stop", t.node_id, t.sensor_id);
      box.append(b);
    }
    return box;
  }));
}
async function walkCall(path, node, sensor) {
  try {
    await api(path, { method: "POST", body: JSON.stringify({ node, sensor }) });
    $("#walkmsg").textContent = "";
    drawWalk(await api("/api/walktests"));
  } catch (e) { if (!(e instanceof SignedOut)) $("#walkmsg").textContent = e.message; }
}
$("#walkstart").onclick = () => {
  const [node, sensor] = $("#zonecam").value.split("/");
  walkCall("/api/walktests", node, sensor);
};

function zoneTools(zones) {
  const cams = [...new Map(zones.map((z) => [`${z.node_id}/${z.sensor_id}`, z])).keys()];
  $("#zonetools").hidden = me.role !== "admin" || !cams.length;
  const pick = $("#zonecam");
  if (!zoneDraft && [...pick.options].map((o) => o.value).join() !== cams.join()) {
    pick.replaceChildren(...cams.map((c) => Object.assign(el("option", c), { value: c })));
  }
}

let zonePresets = [];  // the closed list of ready-made shapes, from the server
$("#zoneedit").onclick = () => {
  const [node, sensor] = $("#zonecam").value.split("/");
  Promise.all([api("/api/zones"), zonePresets.length ? zonePresets : api("/api/zones/presets")]).then(([all, presets]) => {
    zonePresets = presets; fillPresets();
    zoneDraft = { node, sensor, points: [], zones: all.filter((z) => z.node_id === node && z.sensor_id === sensor)
      .map((z) => ({ zone: z.zone, polygon: z.polygon })) };
    resetExtras(); $("#zonemsg").textContent = ""; showDraft();
  }).catch(unlessSignedOut);
};
// Presets: a starting shape that is placed as the corners being drawn
function fillPresets() {
  $("#zonepreset").replaceChildren(el("option", "Preset...", ""), ...zonePresets.map((p) => Object.assign(el("option", p.name), { value: p.name })));
}
$("#zonepresetplace").onclick = () => {
  const p = zonePresets.find((x) => x.name === $("#zonepreset").value);
  if (!zoneDraft || !p) { $("#zonemsg").textContent = "Choose a preset first."; return; }
  zoneDraft.points = p.polygon.map(([x, y]) => [x, y]);
  $("#zonename").value = p.name; $("#zonemsg").textContent = ""; showDraft();
};
$("#zoneclear").onclick = () => { if (zoneDraft) { zoneDraft.points = []; showDraft(); } };

$("#zoneadd").onclick = () => {
  const name = $("#zonename").value.trim();
  if (!/^[A-Za-z][A-Za-z0-9 _-]{0,31}$/.test(name)) { $("#zonemsg").textContent = "A name: letters, digits, space, _ or -, starting with a letter."; return; }
  if (zoneDraft.points.length < 3) { $("#zonemsg").textContent = "Click at least three corners on the map first."; return; }
  if (zoneDraft.zones.some((z) => z.zone === name)) { $("#zonemsg").textContent = "That name is already used."; return; }
  zoneDraft.zones.push({ zone: name, polygon: zoneDraft.points }); zoneDraft.points = [];
  $("#zonename").value = ""; $("#zonemsg").textContent = ""; showDraft();
};
$("#zoneoverlay").onchange = () => { if (zoneDraft) showDraft(); };
$("#zoneundo").onclick = () => { zoneDraft?.points.pop(); showDraft(); };
$("#zonecancel").onclick = () => { zoneDraft = null; resetExtras(); $("#zonedraft").hidden = true; $("#zonemsg").textContent = ""; overview().catch(unlessSignedOut); };
$("#zonesend").onclick = async () => {
  if (!zoneDraft.zones.length) { $("#zonemsg").textContent = "Add at least one zone."; return; }
  try {
    const out = await api(`/api/nodes/${encodeURIComponent(zoneDraft.node)}/settings`, { method: "POST", body: JSON.stringify({
      zones: { [zoneDraft.sensor]: zoneDraft.zones.map((z) => ({ name: z.zone, polygon: z.polygon })) } }) });
    zoneDraft = null; resetExtras(); $("#zonedraft").hidden = true;
    $("#zonemsg").textContent = out.pushes === "off"
      ? `Sent (command ${out.seq}), but this node has settings pushes switched off.`
      : `Sent (command ${out.seq}). The map updates when the node confirms.`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#zonemsg").textContent = e.message; }
};

// "Needs attention": fixed wording from the server, written with textContent only. Redrawn only when it changed, so
// that a keyboard user's focus is not lost to the periodic refresh.
let attentionShown = null, attentionAsOf = null;
// The time line says how old the list is, and says so loudly when a refresh failed, so an old "nothing flagged" is never
// mistaken for a current one.
let evaluateAlerts = alertRules(), alertReport = null;
function resetAlerts() {
  evaluateAlerts = alertRules();
  alertReport = null;
  $("#alertbanner").hidden = true;
  $("#alertbanner").textContent = "";
}
function refreshAlerts() {
  const banner = $("#alertbanner");
  if (!me || !alertReport || !$("#alertrules").checkValidity()) {
    banner.hidden = true;
    return;
  }
  const minutes = (field) => $(field).valueAsNumber / 60000;
  const result = evaluateAlerts(alertReport, {
    start: minutes("#alertstart"), end: minutes("#alertend"), level: $("#alertlevel").value,
    cooldown: Number($("#alertcooldown").value),
  }, new Date(), performance.now());
  banner.hidden = result.quiet || !result.groups.size;
  if (banner.hidden) { banner.textContent = ""; return; }
  const text = "Active alerts — " + Array.from(result.groups, ([node, n]) => (node || "Server") + " (" + n + ")").join(", ");
  if (result.announce || banner.textContent !== text) banner.textContent = text;
}
$("#alertrules").onsubmit = (e) => e.preventDefault();
$("#alertrules").onchange = refreshAlerts;
function attentionStatus(failed) {
  if (failed) { alertReport = null; $("#alertbanner").hidden = true; }
  const p = $("#attentionstatus");
  if (failed) {
    p.className = "error";
    p.textContent = attentionAsOf ? `Could not refresh this list. It may be out of date: it was last loaded at ${when(attentionAsOf)}.`
      : "The list could not be loaded.";
  } else {
    p.className = "muted";
    p.textContent = `As of ${when(attentionAsOf)}`;
  }
}
async function ignoreIssue(path, id, button) {
  button.disabled = true;
  try { await api(path, { method: "POST", body: JSON.stringify({ id, hours: 24 }) }); attentionShown = null; await drawAttention(); }
  catch (e) { rethrowSignedOut(e); button.disabled = false; $("#attention").prepend(el("p", `Could not change that: ${e.message}`, "error")); }
}
function attentionItem(i) {
  const li = el("li");
  const head = el("p");
  head.append(el("span", i.severity === "error" ? "Problem" : "Warning", `sev ${i.severity}`),
    el("span", i.sensor ? `${i.sensor}: ${i.text}` : i.text));
  li.append(head, el("p", `What to do: ${i.fix}`), el("p", `Since ${when(i.first_seen)} (${i.cause})`, "muted"));
  if (me.role === "admin") {
    const b = el("button", i.ignored ? "Stop ignoring" : "Ignore for 24 hours", "quiet");
    b.type = "button";
    b.setAttribute("aria-label", `${i.ignored ? "Stop ignoring" : "Ignore for 24 hours"}: ${i.node || "server"} ${i.sensor || ""} ${i.cause}`.replace(/ +/g, " "));
    b.onclick = () => ignoreIssue(i.ignored ? "/api/attention/unignore" : "/api/attention/ignore", i.id, b);
    li.append(b);
  }
  return li;
}
// Maintenance: a node or sensor taken offline on purpose. Not "ignore": it is listed here with the end time the server
// states, whatever it raises is left out of the list above, and it ends by itself.
async function endMaintenance(m, button) {
  button.disabled = true;
  try { await api("/api/attention/maintenance/end", { method: "POST", body: JSON.stringify({ node: m.node, sensor: m.sensor }) }); attentionShown = null; await drawAttention(); }
  catch (e) { rethrowSignedOut(e); button.disabled = false; $("#attention").prepend(el("p", `Could not change that: ${e.message}`, "error")); }
}
function maintenanceItem(m) {
  const li = el("li");
  li.append(el("p", `${m.node}${m.sensor ? " / " + m.sensor : ""}: ${m.text}${m.held ? ` (${m.held} item${m.held === 1 ? "" : "s"} held back)` : ""}`));
  if (me.role === "admin") {
    const b = el("button", "End maintenance", "quiet");
    b.type = "button";
    b.setAttribute("aria-label", `End maintenance: ${m.node} ${m.sensor || ""}`.replace(/ +/g, " "));
    b.onclick = () => endMaintenance(m, b);
    li.append(b);
  }
  return li;
}
// The admin's control: the targets are the nodes and sensors core has heard from (the list of the Overview).
function drawMaintenanceTools(sensors) {
  const sel = $("#maintnode");
  const targets = [...new Set(Object.values(sensors).map((v) => v.node_id))].sort().flatMap((n) =>
    [[n, ""], ...Object.entries(sensors).filter(([, v]) => v.node_id === n).map(([k]) => [n, k.startsWith(n + "/") ? k.slice(n.length + 1) : k]).sort()]);
  const key = JSON.stringify(targets);
  if (sel.dataset.key === key) return;
  sel.dataset.key = key;
  const keep = sel.value;
  sel.replaceChildren(...targets.map(([n, s]) => {
    const o = el("option", s ? `${n} / ${s} (sensor only)` : `${n} (whole node)`);
    o.value = JSON.stringify([n, s]);
    return o;
  }));
  if (keep) sel.value = keep;
}
async function startMaintenance() {
  const msg = $("#maintmsg");
  msg.textContent = "";
  if (!$("#maintnode").value) return;
  const [node, sensor] = JSON.parse($("#maintnode").value);
  try {
    await api("/api/attention/maintenance", { method: "POST", body: JSON.stringify({ node, sensor, minutes: Number($("#maintminutes").value) }) });
    attentionShown = null; await drawAttention();
  } catch (e) { rethrowSignedOut(e); msg.textContent = `Could not change that: ${e.message}`; }
}
$("#maintstart").onclick = startMaintenance;
function renderAttention(a) {
  const box = $("#attention");
  box.replaceChildren();
  const live = a.nodes.map((g) => ({ ...g, issues: g.issues.filter((i) => !i.ignored) })).filter((g) => g.issues.length);
  const ignoredCount = a.nodes.reduce((n, g) => n + g.issues.filter((i) => i.ignored).length, 0);
  // After core was away the list is not "clear" about nodes it has not heard from since: one fixed line, from the server
  const checking = a.checking ? el("p", a.checking.text, "muted checking") : null;
  const advisoryCount = (a.advisories || []).length;  // never say "nothing flagged" (green) above an advisory
  if (!live.length) {
    if (checking) box.append(checking);
    else if (a.nodes_seen === 0) box.append(el("p", "No node has reported yet, so nothing can be checked.", "muted"));
    else if (ignoredCount) box.append(el("p", `Nothing new needs attention. ${ignoredCount} ignored item${ignoredCount === 1 ? "" : "s"} below.`, "muted"));
    else if (advisoryCount) box.append(el("p", "No problem is flagged, but there are advisories below.", "muted"));
    else box.append(el("p", "Nothing is currently flagged.", "ok"));
  }
  for (const g of live) {
    box.append(el("h3", g.node === null ? "Server (core and broker)" : g.node));
    const ul = el("ul");
    g.issues.forEach((i) => ul.append(attentionItem(i)));
    box.append(ul);
    if (g.suppressed && g.node === null) box.append(el("p", `${g.suppressed} item${g.suppressed === 1 ? "" : "s"} from nodes that went silent at the same time ${g.suppressed === 1 ? "is" : "are"} hidden under this one.`, "muted"));
    else if (g.suppressed) box.append(el("p", `${g.suppressed} more item${g.suppressed === 1 ? "" : "s"} on this node ${g.suppressed === 1 ? "is" : "are"} hidden while it is offline.`, "muted"));
  }
  if (live.length && checking) box.append(checking);
  if (a.maintenance && a.maintenance.length) {
    box.append(el("h3", "In maintenance"));
    const ul = el("ul");
    a.maintenance.forEach((m) => ul.append(maintenanceItem(m)));
    box.append(ul);
  }
  // Advisories: computed by the server on each request, fixed wording, no ignore (nothing is stored for them)
  if (a.advisories && a.advisories.length) {
    box.append(el("h3", "Worth a look"));
    const ul = el("ul", "", "advisories");
    for (const i of a.advisories) {
      const li = el("li");
      const head = el("p");
      head.append(el("span", "Advisory", "sev warning"), el("span", i.node ? `${i.node}: ${i.text}` : i.text));
      li.append(head, el("p", `What to do: ${i.fix}`), el("p", i.experimental ? `(${i.cause}, experimental)` : `(${i.cause})`, "muted"));
      ul.append(li);
    }
    box.append(ul);
  }
  const ignored = a.nodes.flatMap((g) => g.issues.filter((i) => i.ignored));
  if (ignored.length) {
    const d = el("details");
    d.append(el("summary", `Ignored (${ignored.length})`));
    const ul = el("ul");
    ignored.forEach((i) => ul.append(attentionItem(i)));
    d.append(ul);
    box.append(d);
  }
}
async function drawAttention(data) {
  const a = data || await api("/api/attention");
  attentionAsOf = a.generated;
  attentionStatus(false);
  alertReport = a;
  refreshAlerts();
  const key = me.role + JSON.stringify([a.nodes_seen, a.status, a.checking, a.nodes, a.maintenance, a.advisories]);
  if (key === attentionShown) return;
  attentionShown = key;
  renderAttention(a);
}

// ---- First run and simulated data --------------------------------------------------------------------------------
// Simulated data is never shown unlabelled: a SIMULATED badge beside it, and, while any sensor reporting now is
// simulated, a banner that cannot be dismissed. The server sends codes; the texts are fixed here.
const BANNER_TEXT = {
  simulated: "Showing simulated data: enable your real sensors.",
  mixed: "Showing simulated and real data together: switch the remaining simulated sensors to real ones (the weather sensor has no real type: remove it).",
  empty: "No data yet.",
  silent: "No sensor has reported recently.",
};
const NEXT_STEP_TEXT = {
  start_edge: "Next step: on a node, run 'python -m signalweave_edge.firstrun init', then start the node. Data appears within a minute or two.",
  check_edge: "Next step: check that the node is running and can reach this server; the stored history is unchanged.",
  enable_real: "Next step: on the node, run 'python -m signalweave_edge.firstrun use <sensor> <type> --config <your edge.toml>' for one sensor (sensors: gps, sdr, cam, wx; real types: gpsd, sdr, camera), then restart the node (docs/DEPLOYMENT.md, First run).",
  finish_switching: "Next step: switch the sensors still marked SIMULATED the same way, or leave them as they are.",
};
// activitySource, rfSource: which data the Activity charts and the Radio page show (null: not decided yet);
// *Chosen: the viewer picked it, so real data appearing later does not move it
let frTimer = null, activitySource = null, rfSource = null, activityChosen = false, rfChosen = false;

const simBadge = () => el("span", "SIMULATED", "simbadge");
const dataCell = (synthetic) => { const td = el("td"); if (synthetic) td.append(simBadge()); else td.textContent = "real"; return td; };
function markHeadings(root, on) {  // a badge in every card title under root while it shows simulated data
  root.querySelectorAll("h2 .simbadge").forEach((n) => n.remove());
  if (on) root.querySelectorAll("h2").forEach((h) => h.append(simBadge()));
}

function drawFirstRun(fr) {
  const banner = $("#simbanner"), line = $("#overview-source");
  const text = Object.hasOwn(BANNER_TEXT, fr.state) ? BANNER_TEXT[fr.state] : "";
  const next = Object.hasOwn(NEXT_STEP_TEXT, fr.next_step) ? NEXT_STEP_TEXT[fr.next_step] : "";
  banner.hidden = !text || fr.state === "real";
  banner.className = fr.state === "empty" || fr.state === "silent" ? "simbanner info" : "simbanner";
  banner.replaceChildren(...(banner.hidden ? [] : [el("span", text), el("span", ` ${next}`, "next")]));
  const sim = fr.sensors.simulated, real = fr.sensors.real;
  line.hidden = !sim;
  line.replaceChildren(...(sim ? [simBadge(), el("span", `${sim} simulated and ${real} real sensor(s) reporting now.`)] : []));
}

// The banner changes only when a sensor goes silent (15 min) or the kind of data changes, and every tab click
// refreshes it as well: a minute is soon enough for the rest.
const FIRST_RUN_MS = 60000;
async function refreshFirstRun() {
  if (!me) return;
  const mine = session;  // a refresh that outlives its sign-in must neither draw nor start another round
  clearTimeout(frTimer);
  try { drawFirstRun(await api("/api/first-run")); } catch { /* the banner keeps what it showed; a sign-out clears it */ }
  if (mine === session) {  // calls overlap (every tab click starts one): only the last timer set may live
    clearTimeout(frTimer);
    frTimer = setTimeout(() => refreshFirstRun(), FIRST_RUN_MS);
  }
}

function forgetFirstRun() {
  clearTimeout(frTimer);
  activitySource = rfSource = null; activityChosen = rfChosen = false;
  $("#simbanner").hidden = true; $("#simbanner").replaceChildren();
  ["#overview-source", "#sourcebar", "#progresscard", "#rf-source", "#rfbar"].forEach((s) => { $(s).hidden = true; });
  ["#overview-source", "#progress", "#sourcenote", "#rf-source"].forEach((s) => $(s).replaceChildren());
  document.querySelectorAll("h2 .simbadge").forEach((n) => n.remove());
}

// Activity: one source of data at a time. With real and simulated data both present the page starts on the real data
// and offers the choice; the charts never add the two together unless the viewer picks "together".
async function activityData() {
  const get = (src) => api(`/api/summary?days=90&source=${src}`);
  let s = await get(activitySource ?? "all");
  // not chosen by the viewer: real data once there is any real data beside the simulated, "all" while there is one kind
  if (activitySource === null || (!s.provenance.mixed && activitySource !== "all")
      || (!activityChosen && s.provenance.mixed && activitySource === "all")) {
    activitySource = s.provenance.mixed ? "real" : "all";
    if (s.source !== activitySource) s = await get(activitySource);
  }
  $("#sourcebar").hidden = !s.provenance.mixed;
  $("#sourcepick").value = activitySource;
  $("#sourcenote").textContent = `${s.provenance.real} real and ${s.provenance.simulated} simulated vehicle events in the last 90 days.`;
  markHeadings($("section[data-tab=Activity]"), s.provenance.simulated > 0 && activitySource !== "real");
  return s;
}
$("#sourcepick").onchange = (ev) => { activitySource = ev.target.value; activityChosen = true; activity().catch(unlessSignedOut); };

async function drawProgress() {
  const p = await api(`/api/progress?days=90&source=${activitySource ?? "all"}`);
  const measure = { anomaly_baseline: (f) => [f.status === "ready" ? f.needed : f.collected, f.needed],
    hour_of_week: (f) => [f.cells_ready, f.cells_total], rain_comparison: (f) => [Math.min(f.wet_days, f.dry_days), f.needed] };
  $("#progresscard").hidden = false;
  $("#progress").replaceChildren(...p.features.filter((f) => Object.hasOwn(measure, f.id)).map((f) => {
    const [value, max] = measure[f.id](f), bar = el("progress");
    bar.max = max; bar.value = f.status === "needs_detector" ? 0 : value; bar.setAttribute("aria-label", f.text);
    const li = el("li"); li.append(el("span", f.text), bar); return li;
  }));
  return p;
}
// ---- end of first run and simulated data -------------------------------------------------------------------------

// One strip per sensor: the state is in the class (colour and pattern) and in each cell's title; the row's label says
// the same in words for a screen reader.
function drawTimeline(t) {
  const box = $("#timeline");
  box.replaceChildren();
  if (!t.sensors.length) { box.append(el("p", "No data yet.", "muted")); return; }
  const start = Date.parse(t.start), step = t.cell_minutes * 60000;
  const at = (i) => new Date(start + i * step).toISOString().slice(11, 16) + "Z";
  for (const s of t.sensors) {
    const row = el("div", null, "striprow"), name = el("span", null, "stripname");
    name.append(el("span", `${s.node_id} / ${s.sensor_id}`));
    if (s.synthetic) name.append(simBadge());
    const strip = el("div", null, "strip"), count = {};
    s.cells.forEach((state, i) => {
      count[state] = (count[state] || 0) + 1;
      const c = el("span", null, `cell ${state}`);
      c.title = `${at(i)} ${state}`;
      strip.append(c);
    });
    strip.setAttribute("role", "img");
    strip.setAttribute("aria-label", `${s.node_id} ${s.sensor_id}, last 24 hours: ` + Object.entries(count)
      .map(([k, n]) => `${k} ${n * t.cell_minutes} minutes`).join(", "));
    row.append(name, strip);
    box.append(row);
  }
}

async function overview() {
  const [sensors, vision, health, audits, firstSummary, attention, strips] = await Promise.all([
    api("/api/sensors"), api("/api/events?prefix=vision.&limit=40"), api("/api/events?type=sensor.health&limit=300&skip_states=ok,disabled&keep=50"),
    api("/api/events?type=audit.privacy_drop&limit=5"), api("/api/summary?days=1"),
    api("/api/attention").catch((e) => { rethrowSignedOut(e); return null; }),
    api("/api/sensors/timeline").catch((e) => { rethrowSignedOut(e); return null; })]);  // a side card: may fail alone
  if (strips) drawTimeline(strips);
  api("/api/privacy").then(drawPrivacy).catch(() => {});  // a side card: its failure must not stop the page
  if (attention) await drawAttention(attention);
  else attentionStatus(true);  // keeps what was drawn before, marked as possibly out of date
  $("#maintenancetools").hidden = me.role !== "admin";
  if (me.role === "admin") drawMaintenanceTools(sensors);
  const list = Object.entries(sensors);
  // real and simulated data are never added together here: with both, the figures are the real data's, and say so
  const summary = firstSummary.provenance.mixed ? await api("/api/summary?days=1&source=real") : firstSummary;
  const only = firstSummary.provenance.mixed ? " (real only)" : "";
  const present = summary.vehicles_present;
  const cards = [
    stat("Sensors reporting", `${list.filter(([, s]) => !s.stale).length} of ${list.length}`),
    stat(`Arrivals, last 24 h${only}`, Object.values(summary.arrivals_by_day).reduce((a, b) => a + b, 0)),
    stat(`Vehicles present${only}`, present),
    stat(`Median visit${only}`, summary.dwell_median_s === null ? "–" : `${Math.round(summary.dwell_median_s / 60)} min`)];
  if (summary.provenance.simulated > 0 && summary.source !== "real") cards.forEach((c) => c.append(simBadge()));
  $("#stats").replaceChildren(...cards);
  table($("#sensors"), ["Sensor", "State", "Last seen", "Poll", "Data"], list.map(([id, s]) => {
    const state = s.stale ? "silent" : s.reported_state;
    return [id, el("td", state, ["ok", "recovered"].includes(state) ? "good" : state === "disabled" ? "muted" : "bad"), when(s.last_seen),
      s.poll_ms == null ? "" : `${s.poll_ms} ms`, dataCell(s.synthetic)];
  }));
  const feed = [...vision, ...health, ...audits].sort((a, b) => b.timestamp.localeCompare(a.timestamp)).slice(0, 50);
  table($("#feed"), ["Time", "Event", "Zone", "Detail", "Data"],
    feed.map((e) => [when(e.timestamp), e.event_type, e.zone || "", describe(e), dataCell(e.provenance.synthetic)]));
  if (me.role !== "viewer") {
    const zones = await api("/api/zones");
    if (!zoneDraft) drawZones(zones);  // not while an admin is drawing
    zoneTools(zones);
    drawWalk(await api("/api/walktests"));
    const home = await api("/api/presence");
    $("#presencecard").hidden = !home.length;
    table($("#presence"), ["Device", "State", "Since"], home.map((p) => [p.ref, p.present ? "home" : "away", when(p.since)]));
    // the generation is taken before the request: of two overlapping refreshes only the later one may set the frame
    const mine = session, gen = ++previewGen;
    let r = null, frame = null;
    try { r = await fetch("/api/preview"); frame = r.ok ? await r.blob() : null; } catch { r = null; }
    if (mine !== session) throw new SignedOut();
    if (gen !== previewGen) return;  // a newer refresh (or a sign-out) owns the frame now
    $("#previewcard").hidden = !frame;
    if (!frame) {  // refused, or the request failed: the camera deletes its frame when it closes, so keep no picture of the property
      dropPreview();
    } else {
      URL.revokeObjectURL($("#preview").src); $("#preview").src = URL.createObjectURL(frame);
      const img = new Image(), url = URL.createObjectURL(frame);
      img.onload = () => {
        if (mine !== session || gen !== previewGen) { URL.revokeObjectURL(url); return; }
        if (img.naturalWidth > 0) previewAspect = img.naturalHeight / img.naturalWidth;
        if (previewUrl) URL.revokeObjectURL(previewUrl);
        previewUrl = url;
        if (zoneDraft) { showDraft(); loadBoxes(mine, gen).catch(unlessSignedOut); }
      };
      img.onerror = () => {  // a frame that cannot be drawn: the older one is out of date too
        URL.revokeObjectURL(url);
        if (mine === session && gen === previewGen) dropPreview();
      };
      img.src = url;
    }
  }
}

function bars(node, entries) {
  const W = 1000, H = 180, max = Math.max(1, ...entries.map(([, v]) => v)), w = W / Math.max(1, entries.length);
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": "Arrivals per day" });
  entries.forEach(([k, v], i) => {
    const h = (H - 30) * v / max, r = svg("rect", { x: i * w + 1, y: H - h - 16, width: Math.max(1, w - 2), height: h });
    const t = svg("title", {}); t.textContent = `${k}: ${v}`; r.append(t); s.append(r);
  });
  const first = svg("text", { x: 0, y: H - 3 }), last = svg("text", { x: W, y: H - 3, "text-anchor": "end" });
  first.textContent = entries.length ? entries[0][0] : ""; last.textContent = entries.length ? entries.at(-1)[0] : "";
  const top = svg("text", { x: 0, y: 11 }); top.textContent = `max ${max}`;
  s.append(first, last, top); node.replaceChildren(s);
}

async function activity() {
  const s = await activityData();
  const progress = await drawProgress();
  bars($("#arrivals"), Object.entries(s.arrivals_by_day));
  table($("#weeks"), ["Week", "Arrivals", "Departures"], Object.entries(s.arrivals_by_week).reverse().slice(0, 8)
    .map(([w, n]) => [w, n, s.departures_by_week[w] ?? 0]));
  const wx = s.weather;
  table($("#weather"), ["Days", "Count", "Median arrivals"], [["Wet", wx.wet.days, wx.wet.median ?? "–"], ["Dry", wx.dry.days, wx.dry.median ?? "–"]]);
  $("#weathernote").textContent = wx.enough_data
    ? "An association only: weekdays and season are not accounted for."
    : "Not enough wet and dry days yet to compare (needs 3 of each).";
  table($("#zones"), ["Zone", "Visits"], Object.entries(s.zones));
  const heat = $("#heatmap"), max = Math.max(1, ...s.heatmap.flat());
  heat.replaceChildren();
  const head = el("tr"); head.append(el("th", s.timezone));
  for (let h = 0; h < 24; h++) head.append(el("th", h % 3 ? "" : h));
  heat.append(head);
  ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].forEach((day, i) => {
    const tr = el("tr"); tr.append(el("th", day));
    s.heatmap[i].forEach((v, h) => {
      const td = el("td", v || ""); td.title = `${day} ${h}:00, ${v}`;
      td.style.background = `color-mix(in srgb, var(--accent) ${Math.round(80 * v / max)}%, transparent)`;
      tr.append(td);
    });
    heat.append(tr);
  });
  drawBaseline(s, progress);
  await drawDigest();
  const odd = s.anomalies.filter((a) => a.status !== "normal" && a.status !== "insufficient_data").reverse();
  table($("#anomalies"), ["Day", "Arrivals", "Usual", "Verdict"], odd.map((a) => [a.day, a.value, a.baseline, a.status.replaceAll("_", " ")]));
  const waiting = s.anomalies.filter((a) => a.status === "insufficient_data").length;
  $("#coverage").textContent = `${waiting} day(s) are not judged yet: see Learning progress above. ` +
    `${s.incomplete_days.length} day(s) have incomplete data (${progress.gap_days} before today).`;
}

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const SHOWN = (v) => (Number.isInteger(v) ? String(v) : v.toFixed(1));

// The typical level of each hour of the week: a number in every cell (readable without colour), "?" while it is
// still learning, "*" when days were left out for an outage. One cell is in the tab order; arrow keys move.
function drawBaseline(s, progress) {
  const b = s.baseline_hour_of_week, grid = $("#baseline"), max = Math.max(1, ...b.all.flat().map((v) => v ?? 0));
  const ready = b.all.flat().filter((v) => v !== null).length;
  const hw = progress.features.find((f) => f.id === "hour_of_week");
  const unmeasured = b.measured === false;  // a motion-only camera: no cell may say 0
  $("#baselinenote").textContent = unmeasured ? `Not measured: ${hw ? hw.text : "the camera cannot count vehicles."}`
    : `${ready} of 168 hours have a typical value. ${hw ? hw.text : ""}`;
  // A periodic refresh can land between keystrokes. Restore focus only if it was in this grid.
  const active = grid.querySelector("td:focus");
  const row = active ? Number(active.dataset.row) : 0, col = active ? Number(active.dataset.col) : 0;
  grid.replaceChildren();
  const head = el("tr"); head.setAttribute("role", "row"); head.append(el("th", s.timezone));
  head.firstChild.setAttribute("role", "columnheader");
  for (let h = 0; h < 24; h++) { const th = el("th", h % 3 ? "" : h); th.setAttribute("role", "columnheader"); th.setAttribute("aria-label", `${h}:00`); head.append(th); }
  grid.append(head);
  DAYS.forEach((day, i) => {
    const tr = el("tr"); tr.setAttribute("role", "row");
    const rh = el("th", day); rh.setAttribute("role", "rowheader"); tr.append(rh);
    for (let h = 0; h < 24; h++) {
      const v = b.all[i][h], n = b.cell_days.all[i][h], lost = b.outage_hours.all[i][h];
      const left = lost ? `; ${lost} day(s) left out because a camera was down or silent` : "";
      const td = el("td", unmeasured ? "n/a" : v === null ? "?" : SHOWN(v) + (lost ? "*" : ""), v === null ? "learning" : "");
      td.setAttribute("role", "gridcell");
      td.tabIndex = i === row && h === col ? 0 : -1;
      td.setAttribute("aria-label", unmeasured ? `${day} ${h}:00: not measured, the camera reports motion only`
        : v === null
        ? `${day} ${h}:00: still learning, ${n} of ${b.min_days} days${left}`
        : `${day} ${h}:00: typical ${SHOWN(v)} arrivals, from ${n} days${left}`);
      if (v !== null) td.style.background = `color-mix(in srgb, var(--accent) ${Math.round(80 * v / max)}%, transparent)`;
      td.dataset.row = i; td.dataset.col = h;
      tr.append(td);
    }
    grid.append(tr);
  });
  if (active) grid.querySelector('td[tabindex="0"]').focus({ preventScroll: true });
}
$("#baseline").addEventListener("keydown", (ev) => {
  const td = ev.target.closest("td");
  if (!td) return;
  let r = Number(td.dataset.row), c = Number(td.dataset.col);
  const move = { ArrowLeft: [0, -1], ArrowRight: [0, 1], ArrowUp: [-1, 0], ArrowDown: [1, 0] }[ev.key];
  if (move) { r += move[0]; c += move[1]; } else if (ev.key === "Home") c = 0; else if (ev.key === "End") c = 23; else return;
  const next = document.querySelector(`#baseline td[data-row="${Math.max(0, Math.min(6, r))}"][data-col="${Math.max(0, Math.min(23, c))}"]`);
  ev.preventDefault();
  td.tabIndex = -1; next.tabIndex = 0; next.focus();
});

const UNUSUAL_TEXT = { unusual_high: "busier than usual", unusual_low: "quieter than usual" };
async function drawDigest() {
  const d = await api(`/api/digest?source=${activitySource ?? "all"}`);
  $("#digest").replaceChildren(...d.lines.map((t) => el("li", t)));
  table($("#digestunusual"), ["Hour (local)", "Arrivals", "Expected", "Verdict"],
    d.unusual.map((h) => [h.local, h.count, `${h.expected[0]} to ${h.expected[1]}`, UNUSUAL_TEXT[h.status]]));
  $("#digestunusual").hidden = !d.unusual.length;
  $("#digestrule").textContent = d.rule;
}

function line(points) {
  const W = 1000, H = 180, ys = points.map((p) => p[1]), lo = Math.min(...ys) - 1, hi = Math.max(...ys) + 1;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": "Band power" });
  const d = points.map((p, i) => `${i ? "L" : "M"}${(i / Math.max(1, points.length - 1) * W).toFixed(1)} ${(H - (p[1] - lo) / (hi - lo) * H).toFixed(1)}`).join("");
  s.append(svg("path", { d, "vector-effect": "non-scaling-stroke" }));
  const a = svg("text", { x: 2, y: 11 }), b = svg("text", { x: 2, y: H - 3 });
  a.textContent = `${hi.toFixed(0)} dBm`; b.textContent = `${lo.toFixed(0)} dBm`; s.append(a, b);
  return s;
}

function waterfall(rows) {
  const c = el("canvas"); c.width = rows[0][1].length; c.height = rows.length;
  const values = rows.flatMap((r) => r[1]), lo = Math.min(...values), hi = Math.max(...values);
  const ctx = c.getContext("2d"), img = ctx.createImageData(c.width, c.height);
  rows.slice().reverse().forEach(([, bins], y) => bins.forEach((v, x) => {
    const k = (v - lo) / Math.max(1, hi - lo), i = (y * c.width + x) * 4;
    img.data.set([255 * Math.min(1, 2 * k), 255 * Math.max(0, 2 * k - 1), 255 * Math.max(0, 0.6 - k), 255], i);
  }));
  ctx.putImageData(img, 0, 0);
  return c;
}

async function radio() {
  const get = (src) => api(`/api/rf?hours=24&source=${src}`);
  let data = await get(rfSource ?? "all");
  const mixed = data.provenance.real > 0 && data.provenance.simulated > 0;  // radio measurements of both kinds
  if (rfSource === null || (!mixed && rfSource !== "all") || (!rfChosen && mixed && rfSource === "all")) {
    rfSource = mixed ? "real" : "all";
    if (data.source !== rfSource) data = await get(rfSource);
  }
  $("#rfbar").hidden = !mixed; $("#rfpick").value = rfSource;
  const box = $("#rf");
  const cards = [];
  for (const band of new Set([...Object.keys(data.band_power), ...Object.keys(data.spectrum)])) {
    const card = el("div", null, "card"), points = data.band_power[band] || [];
    card.append(el("h2", band));
    if (points.length) {
      const chart = el("div", null, "chart"); chart.append(line(points));
      card.append(chart, el("p", `Channel occupancy now: ${Math.round(points.at(-1)[3] * 100)} %`, "muted"));
    }
    const rows = data.spectrum[band];
    if (rows?.length) card.append(el("p", "Waterfall, newest at top", "muted"), waterfall(rows));
    cards.push(card);
  }
  box.replaceChildren(...(cards.length ? cards : [el("p", "No radio data yet.", "muted")]));
  const sim = data.provenance.simulated, real = data.provenance.real;  // the radio data cannot be filtered: label it
  markHeadings(box, sim > 0 && rfSource !== "real");
  $("#rf-source").hidden = !sim;
  $("#rf-source").replaceChildren(...(sim ? [simBadge(), el("span", `${sim} simulated and ${real} real measurement(s) in the last 24 hours.`)] : []));
}

$("#rfpick").onchange = (ev) => { rfSource = ev.target.value; rfChosen = true; radio().catch(unlessSignedOut); };

async function admin() {
  if (!me) return;
  $("#lab").textContent = me.profile === "lab"
    ? "This is the LAB profile: synthetic identifier events are accepted."
    : "Production profile. The lab is a separate deployment with its own data.";
  document.querySelectorAll(".admin").forEach((n) => (n.hidden = me.role !== "admin"));
  if (me.role === "viewer") {
    $("#storage").replaceChildren(el("caption", "Requires the operator role."));
    ["#nodes", "#forgotten", "#adapters", "#commands", "#pushresults"].forEach((s) => $(s).replaceChildren());  // left by an earlier sign-in
    $("#forgottenbox").hidden = true;
    $("#diagnostic").replaceChildren();
    return;
  }
  const [storage, days, adapters, nodes] = await Promise.all([api("/api/storage"), api("/api/retention"), api("/api/adapters"),
    api("/api/nodes")]);
  const [commands, pushes, forgotten] = await Promise.all([api("/api/commands"), api("/api/pushes"),
    api("/api/nodes/forgotten")]);
  const nodeData = (id) => {  // simulated if any of the node's sensors is; "real" only when all are known and real
    const mine = adapters.filter((a) => a.node_id === id), sim = mine.filter((a) => a.synthetic).length;
    if (!mine.length) return "unknown";
    const td = el("td"); if (sim) td.append(simBadge()); if (sim < mine.length) td.append(el("span", sim ? " and real" : "real"));
    return td;
  };
  const nodeHead = ["Node", "Last report", "Settings pushes", "Refused commands", "Backlog", "Data"];
  if (me.role === "admin") nodeHead.push("");
  table($("#nodes"), nodeHead, nodes.map((n) => {
    const row = [
      el("td", n.conflict ? `${n.node_id}: two edges are using this node id` : n.node_id, n.conflict ? "bad" : ""),
      el("td", n.reported ? `${when(n.reported)}${n.stale ? " (silent)" : ""}` : "never", n.stale ? "bad" : n.reported ? "good" : "muted"),
      n.remote_settings === null ? "unknown" : n.remote_settings ? "on" : "off",
      n.commands_refused ?? "unknown", n.spool_backlog ?? "unknown", nodeData(n.node_id)];
    if (me.role === "admin") {
      const td = el("td");
      if (n.stale !== false) {
        const b = el("button", "Forget", "quiet"); b.type = "button"; b.setAttribute("aria-label", `Forget ${n.node_id}`);
        b.onclick = () => forgetNode(n.node_id);
        td.append(b);
      }
      row.push(td);
    }
    const why = el("button", "What can I see", "quiet"); why.type = "button";
    why.setAttribute("aria-label", `What can I see about ${n.node_id}`);
    why.onclick = () => showDiagnostic(n.node_id);
    row[0].append(document.createTextNode(" "), why);
    return row;
  }));
  drawForgotten(forgotten);
  const head = ["Node", "Sensor", "Adapter", "Version", "Data", "Hardware", "State"];
  if (me.role === "admin") head.push("");
  table($("#adapters"), head, adapters.map((a) => {
    const off = !a.enabled;
    const row = [a.node_id, a.sensor_id, a.adapter, a.version, dataCell(a.synthetic), a.requires_hardware ? "needed" : "no",
      el("td", a.state, ["ok", "recovered"].includes(a.state) ? "good" : a.state === "disabled" ? "muted" : "bad")];
    if (me.role === "admin") {
      const b = el("button", off ? "Enable" : "Disable", off ? "" : "quiet"); b.type = "button";
      b.onclick = () => setAdapter(a, off);
      const td = el("td"); td.append(b); row.push(td);
    }
    return row;
  }));
  drawCommandTables(nodes, commands, pushes);
  clearTimeout(poll);
  if (commands.some((c) => c.state === "pending")) poll = setTimeout(pollPending, 3000);
  table($("#storage"), ["Item", "Value"], [["Database", `${(storage.database_bytes / 1e6).toFixed(1)} MB`],
    ...Object.entries(storage.events_by_type)]);
  if (storage.database_bytes > storage.warn_bytes) {
    $("#storage").append(el("caption", `Over the ${(storage.warn_bytes / 1e6).toFixed(0)} MB warning size: shorten retention.`, "bad"));
  }
  const form = $("#retention");
  if (!form.contains(document.activeElement)) {
    form.replaceChildren(...Object.entries(days).map(([k, v]) => {
      const l = el("label", k + " "), i = el("input");
      Object.assign(i, { type: "number", min: 1, max: 3650, name: k, value: v, disabled: me.role !== "admin" });
      l.append(i); return l;
    }));
    if (me.role === "admin") form.append(el("button", "Save"));
  }
  if (me.role !== "admin") return;
  await drawPrivacyControls();
  const log = await api("/api/audit?limit=100");
  $("#chain").textContent = log.chain_intact ? "Hash chain intact." : "Hash chain BROKEN: records were altered.";
  $("#chain").className = log.chain_intact ? "good" : "bad";
  table($("#audit"), ["Time", "Action", "Detail"], log.records.map(([t, k, d]) => [when(t), k, JSON.stringify(d)]));
}

// Forgetting hides a silent node until it sends something again (ADR-0024). The broker login is not touched.
async function forgetNode(node) {
  if (!confirm(`Forget ${node}? It leaves the node lists until it sends something again. Stored events are kept, and its broker login still works: to revoke that, run scripts/init_secrets.py <secrets> --revoke ${node}.`)) return;
  await changeForgotten("/api/nodes/forget", node);
}
async function showDiagnostic(node) {
  const box = $("#diagnostic");
  $("#nodemsg").textContent = "";
  try {
    const d = await api(`/api/nodes/${encodeURIComponent(node)}/diagnostic`);
    const ul = el("ul");
    d.lines.forEach((l) => ul.append(el("li", l.text)));
    box.replaceChildren(el("h3", `What core can see about ${d.node}`), ul);
  } catch (e) { rethrowSignedOut(e); $("#nodemsg").textContent = `Could not look: ${e.message}`; }
}
async function changeForgotten(path, node) {
  const msg = $("#nodemsg");
  msg.textContent = "";
  try { await api(path, { method: "POST", body: JSON.stringify({ node }) }); attentionShown = null; await admin(); }
  catch (e) { rethrowSignedOut(e); msg.textContent = `Could not change that: ${e.message}`; }
}
function drawForgotten(list) {
  $("#forgottenbox").hidden = !list.length;
  const head = ["Node", "Forgotten", "By"];
  if (me.role === "admin") head.push("");
  table($("#forgotten"), head, list.map((f) => {
    const row = [f.node, when(f.since), f.by];
    if (me.role === "admin") {
      const b = el("button", "List again", "quiet"); b.type = "button"; b.setAttribute("aria-label", `List ${f.node} again`);
      b.onclick = () => changeForgotten("/api/nodes/restore", f.node);
      const td = el("td"); td.append(b); row.push(td);
    }
    return row;
  }));
}

// The two tables a settings command changes. Shared by admin() and the pending-command poll, which redraws only these.
function drawCommandTables(nodes, commands, pushes) {
  // Say why a command may be unanswered when the node's own report tells; if it never reported, a command
  // unanswered for two minutes means it is offline or has settings pushes off, and the server cannot tell which.
  const pendingText = (c) => {
    if (c.state !== "pending") return "";
    const n = nodes.find((x) => x.node_id === c.node_id);
    if (n?.stale) return `pending: node silent since ${when(n.reported)}`;
    if (n?.remote_settings === false) return "pending: this node has settings pushes switched off";
    if (c.waiting_s < 120) return "";
    return `pending ${Math.round(c.waiting_s / 60)} min: no answer (${n?.reported ? "the node reports pushes on" : "node offline, or its settings pushes are off"})`;
  };
  const change = (s) => [...Object.entries(s.adapters || {}).map(([k, v]) => `${k}: ${v.enabled ? "on" : "off"}`),
    ...Object.entries(s.zones || {}).map(([k, v]) => `${k}: zones ${v.map((z) => z.name).join(", ")}`)].join("; ");
  const resultClass = (r) => (r === "applied" ? "good" : r === "no_answer" ? "muted" : "bad");
  const detail = (c) => pendingText(c) || (c.reason ? `${c.result_text} (${c.reason.replaceAll("_", " ")})` : c.result_text);
  table($("#pushresults"), ["Node", "Last settings change", "Result"], pushes.map((p) => [p.node_id, when(p.issued),
    el("td", detail(commands.find((c) => c.node_id === p.node_id && c.seq === p.seq) || { ...p, state: "" }), resultClass(p.result))]));
  const head2 = ["Time", "Node", "By", "Change", "Result"];
  if (me.role === "admin") head2.push("");
  table($("#commands"), head2, commands.map((c) => {
    const row = [when(c.issued), c.node_id, c.actor, (c.reverts ? `revert of ${c.reverts}: ` : "") + change(c.settings),
      el("td", detail(c), resultClass(c.result))];
    if (me.role === "admin") {
      const td = el("td");
      if (c.revertable) {
        const b = el("button", "Revert", "quiet"); b.type = "button"; b.onclick = () => revertPush(c); td.append(b);
      }
      row.push(td);
    }
    return row;
  }));
}

// While a command waits for its node, ask only for the commands, pushes and nodes (not the storage, adapters, privacy
// and audit that admin() reads). When none is pending any more, admin() draws the whole view again.
async function pollPending() {
  if (tab !== "Admin" || !me) return;
  const mine = session;
  try {
    const [commands, pushes, nodes] = await Promise.all([api("/api/commands"), api("/api/pushes"), api("/api/nodes")]);
    if (tab !== "Admin" || !me || mine !== session) return;  // a tab click or sign-out came while the requests ran
    if (!commands.some((c) => c.state === "pending")) { await admin(); return; }
    drawCommandTables(nodes, commands, pushes);
    clearTimeout(poll);
    poll = setTimeout(pollPending, 3000);
  } catch { /* as before: the poll stops; the next click or reload draws the view */ }
}

async function revertPush(c) {
  if (!confirm(`Put back what ${c.node_id} had before change ${c.seq}? This sends a new command; it does not repeat the old one.`)) return;
  try {
    const out = await api(`/api/nodes/${encodeURIComponent(c.node_id)}/settings/revert`, { method: "POST",
      body: JSON.stringify({ seq: c.seq }) });
    $("#cmdmsg").textContent = `Revert sent (command ${out.seq}); waiting for the node.`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#cmdmsg").textContent = e.message; }
  admin().catch(() => {});
}

async function setAdapter(a, enable) {
  if (enable && !confirm(`Enable ${a.sensor_id} on ${a.node_id}? It starts collecting as soon as the node receives the command.`)) return;
  try {
    const out = await api(`/api/nodes/${encodeURIComponent(a.node_id)}/settings`, { method: "POST",
      body: JSON.stringify({ adapters: { [a.sensor_id]: { enabled: enable } } }) });
    $("#cmdmsg").textContent = out.pushes === "off"
      ? `Sent (command ${out.seq}), but this node has settings pushes switched off.`
      : `Sent (command ${out.seq}); waiting for the node.`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#cmdmsg").textContent = e.message; }
  admin().catch(() => {});
}

function drawPrivacy(p) {
  $("#privacy").replaceChildren(...p.items.map((i) => el("li", i.text)));
  $("#privacycard").hidden = false;
}

async function drawPrivacyControls() {
  const [p, c] = await Promise.all([api("/api/privacy"), api("/api/privacy/consents")]);
  const pick = $("#levelpick");
  if (!$("#levelform").contains(document.activeElement)) {
    pick.replaceChildren(...p.levels.map((l) => Object.assign(el("option", l), { value: l })));
    if (p.level === "custom") pick.prepend(Object.assign(el("option", "custom (edited by hand)"), { value: "", disabled: true }));
    pick.value = p.level === "custom" ? "" : p.level;
  }
  const rows = [
    ...c.consents.map((r) => [r.node_id, r.sensor_id,
      el("td", r.state === "active" ? `consent ends ${when(r.ends)}` : r.stopped ? `consent ended ${when(r.ends)}; stopped` : r.stop_failed ? `consent ended ${when(r.ends)}; the node did not accept the stop. Core stores nothing new from it. Turn the sensor off on the node or allow remote settings there` : r.stop_sent ? `consent ended ${when(r.ends)}; stop sent, waiting` : `consent ended ${when(r.ends)}; stop not sent yet. Core stores nothing new from it`,
        r.state === "active" ? "good" : "bad"), consentButtons(c.days, r, r.state === "active" ? "Renew" : "Renew (does not switch on)")]),
    ...c.without_deadline.map((r) => [r.node_id, r.sensor_id, el("td", "no deadline", "muted"), consentButtons(c.days, r, "Set deadline")])];
  // a reload (the pending-command poll ends with one) must not discard a deadline the admin is choosing: the chosen
  // days of each row are put back after the redraw (not tied to focus: a select that was changed need not have it)
  const chosen = new Map();
  $("#consents").querySelectorAll("tr:has(td)").forEach((tr) => {
    const sel = tr.querySelector("select"), cells = tr.querySelectorAll("td");
    if (sel && cells.length >= 2) chosen.set(`${cells[0].textContent}\u0000${cells[1].textContent}`, sel.value);
  });
  table($("#consents"), ["Node", "Sensor", "Consent", ""], rows);
  $("#consents").querySelectorAll("tr:has(td)").forEach((tr) => {
    const sel = tr.querySelector("select"), cells = tr.querySelectorAll("td");
    const v = cells.length >= 2 && chosen.get(`${cells[0].textContent}\u0000${cells[1].textContent}`);
    if (sel && v && [...sel.options].some((o) => o.value === v)) sel.value = v;
  });
}

function consentButtons(days, r, label) {
  const td = el("td"), sel = el("select");
  sel.setAttribute("aria-label", `Days of consent for ${r.sensor_id}`);
  days.forEach((d) => sel.append(Object.assign(el("option", `${d} days`), { value: d })));
  const b = el("button", label); b.type = "button";
  b.onclick = async () => {
    try {
      const out = await api("/api/privacy/consent", { method: "POST",
        body: JSON.stringify({ node_id: r.node_id, sensor_id: r.sensor_id, days: Number(sel.value) }) });
      $("#consentmsg").textContent = `Consent for ${r.sensor_id} now ends ${when(out.ends)}.`;
    } catch (e) { if (!(e instanceof SignedOut)) $("#consentmsg").textContent = e.message; }
    drawPrivacyControls().catch(unlessSignedOut);
  };
  td.append(sel, b);
  if (r.state) {
    const x = el("button", "Remove deadline", "quiet"); x.type = "button";
    x.onclick = async () => {
      if (!confirm(`Remove the consent deadline for ${r.sensor_id}? Collection then carries on with no end date.`)) return;
      try { await api("/api/privacy/consent/clear", { method: "POST", body: JSON.stringify({ node_id: r.node_id, sensor_id: r.sensor_id }) }); $("#consentmsg").textContent = "Deadline removed."; }
      catch (e) { if (!(e instanceof SignedOut)) $("#consentmsg").textContent = e.message; }
      drawPrivacyControls().catch(unlessSignedOut);
    };
    td.append(x);
  }
  return td;
}

let forgetPlan = null;  // what the last count said: the exact request that Forget will confirm
function forgetBody() {
  const f = $("#forgetform"), v = (n) => f[n].value.trim();
  const body = {};
  if (v("forget_since")) body.since = `${v("forget_since")}T00:00:00Z`;
  if (v("forget_until")) body.until = `${v("forget_until")}T00:00:00Z`;
  if (v("sensor")) body.sensor = v("sensor");
  if (v("zone")) body.zone = v("zone");
  return body;
}
function forgetReset() { forgetPlan = null; $("#forgetgo").disabled = true; }

const TABS = { Overview: overview, Activity: activity, Radio: radio, Admin: admin };

async function show(name) {
  const mine = ++shown;
  tab = name;
  refreshFirstRun();
  clearInterval(timer);
  clearTimeout(poll);
  document.querySelectorAll("section[data-tab]").forEach((s) => (s.hidden = s.dataset.tab !== name));
  document.querySelectorAll("#tabs button").forEach((b) => b.setAttribute("aria-current", b.textContent === name ? "page" : "false"));
  await TABS[name]();
  if (mine !== shown) return;  // a later click or sign-in owns the refresh timer
  // Overview shows what is happening now; Activity and Radio show hourly and daily quantities, a minute is enough
  if (name !== "Admin") timer = setInterval(() => TABS[tab]().catch((e) => { if (!(e instanceof SignedOut) && tab === "Overview") attentionStatus(true); }), name === "Overview" ? 10000 : 60000);
}

// Everything drawn or typed for one user. The next one may have a lower role, or fail to load a replacement.
function forget() {
  forgetFirstRun();
  resetAlerts();
  $("#alertrules").reset();
  $("#alertrules details").open = false;
  ["#whoname", "#stats", "#presence", "#zones-map", "#zonecam", "#zonelist", "#zonemsg", "#walklist", "#walkmsg", "#walknote", "#sensors", "#feed",
    "#arrivals", "#weeks", "#weather", "#weathernote", "#zones", "#heatmap", "#baseline", "#baselinenote", "#digest", "#digestunusual", "#digestrule", "#anomalies", "#coverage", "#rf",
    "#storage", "#nodes", "#adapters", "#cmdmsg", "#commands", "#pushresults", "#retention", "#retentionmsg", "#datamsg",
    "#chain", "#audit", "#lab", "#privacy", "#levelpick", "#levelmsg", "#consents", "#consentmsg", "#forgetmsg", "#attention", "#attentionstatus", "#maintnode", "#maintmsg",
    "#timeline", "#nodemsg", "#diagnostic", "#forgotten"].forEach((s) => $(s).replaceChildren());
  document.querySelectorAll("#presencecard, #zonecard, #zonetools, #zonedraft, #walkbox, #previewcard, #maintenancetools, #forgottenbox, .admin").forEach((n) => (n.hidden = true));
  $("#chain").className = "";
  attentionShown = null;
  attentionAsOf = null;
  delete $("#maintnode").dataset.key;
  URL.revokeObjectURL($("#preview").src);
  $("#preview").removeAttribute("src");
  $("#zonename").value = "";
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null; previewGen++; $("#zoneoverlay").checked = false;
  resetExtras(); $("#zonesuggestlist").replaceChildren();
  $("#data").reset();
  $("#forgetform").reset(); forgetReset();
  $("#privacycard").hidden = true;
  zoneDraft = null;
}

function showLogin() {
  session += 1;
  clearInterval(timer);
  clearTimeout(poll);
  me = null;
  forget();
  $("#login").hidden = false; $("#tabs").hidden = true; $("#who").hidden = true;
  document.querySelectorAll("section[data-tab]").forEach((s) => (s.hidden = true));
}

function signedIn(user) {
  me = user;
  $("#login").hidden = true; $("#tabs").hidden = false; $("#who").hidden = false;
  $("#whoname").textContent = `${user.name} (${user.role})`;
  show("Overview").catch(unlessSignedOut);
}

$("#tabs").append(...Object.keys(TABS).map((name) => { const b = el("button", name); b.type = "button"; b.onclick = () => show(name).catch(unlessSignedOut); return b; }));
$("#login").onsubmit = async (ev) => {
  ev.preventDefault();
  const f = new FormData(ev.target);
  try {
    await api("/api/login", { method: "POST", body: JSON.stringify(Object.fromEntries(f)) });
    ev.target.reset(); $("#loginerror").textContent = "";
    signedIn(await api("/api/me"));
  } catch (e) { $("#loginerror").textContent = e.message; }
};
$("#logout").onclick = async () => {
  let failed = false;
  try {
    // the time limit is for a server that never answers: the page must not stay filled while it hangs
    await api("/api/logout", { method: "POST", signal: AbortSignal.timeout(10000) });
  } catch (e) {
    if (e instanceof SignedOut) return;  // the sign-in form is already up
    failed = true;
  }
  showLogin();
  // the session cookie is HttpOnly, so this page cannot drop it itself
  $("#loginerror").textContent = failed
    ? "This page was cleared, but the server could not end the session: reloading may sign you back in. Sign in and out again later."
    : "";
};
$("#retention").onsubmit = async (ev) => {
  ev.preventDefault();
  const days = Object.fromEntries([...new FormData(ev.target)].map(([k, v]) => [k, Number(v)]));
  try { await api("/api/retention", { method: "PUT", body: JSON.stringify(days) }); $("#retentionmsg").textContent = "Saved."; }
  catch (e) { if (!(e instanceof SignedOut)) $("#retentionmsg").textContent = e.message; }
};
$("#forgetform").oninput = () => { forgetReset(); $("#forgetmsg").textContent = ""; };
$("#levelform").onsubmit = async (ev) => {
  ev.preventDefault();
  const level = $("#levelpick").value;
  if (!level) return;
  const put = (extra) => api("/api/privacy/level", { method: "PUT", body: JSON.stringify({ level, ...extra }) });
  try {
    // what the next sweep would delete, counted by the sweep's own rule, before anything is changed
    const plan = await put({ dry_run: true });
    let extra = {};
    if (plan.lowers) {
      const kinds = Object.entries(plan.by_category).map(([k, n]) => `${n} ${k}`).join(", ");
      $("#levelmsg").textContent = `Level ${level} keeps data for less time: ${plan.count} stored events would be deleted${kinds ? ` (${kinds})` : ""}. Nothing has changed yet.`;
      if (!confirm(`Level ${level} deletes older data at the next sweep (${plan.count} events now). This cannot be undone and is recorded in the audit log. Apply it?`)) return;
      extra = { confirm: "level", expect: plan.count };
    }
    const out = await put(extra);
    $("#levelmsg").textContent = out.lowers
      ? `Level ${level} saved. At the next sweep older data is deleted (${out.to_delete} events counted now); it does not come back.`
      : `Level ${level} saved. It applies at the next sweep; nothing is deleted by it, and data already deleted does not come back.`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#levelmsg").textContent = e.message; }
  admin().catch(() => {});
};
$("#forgetcount").onclick = async () => {
  forgetReset();
  const body = forgetBody();
  if (!$("#forgetform").reportValidity()) return;
  try {
    const out = await api("/api/privacy/forget", { method: "POST", body: JSON.stringify(body) });
    const kinds = Object.entries(out.by_type).map(([k, n]) => `${k}: ${n}`).join(", ");
    $("#forgetmsg").textContent = `${out.count} events match${kinds ? ` (${kinds})` : ""}. Nothing has been deleted. Not removed: ${(out.not_removed || []).join(" ")}`;
    if (out.count > 0) { forgetPlan = { body, count: out.count }; $("#forgetgo").disabled = false; }
  } catch (e) { if (!(e instanceof SignedOut)) $("#forgetmsg").textContent = e.message; }
};
$("#forgetgo").onclick = async () => {
  const plan = forgetPlan;
  if (!plan || !confirm(`Permanently delete ${plan.count} events? This cannot be undone and is recorded in the audit log.`)) return;
  forgetReset();
  try {
    const out = await api("/api/privacy/forget", { method: "POST",
      body: JSON.stringify({ ...plan.body, confirm: "forget", expect: plan.count }) });
    $("#forgetmsg").textContent = `Deleted ${out.removed} events. Not removed: ${(out.not_removed || []).join(" ")}`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#forgetmsg").textContent = e.message; }
};
function range() {
  const f = $("#data");
  if (!f.reportValidity()) return null;
  return { since: `${f.since.value}T00:00:00Z`, until: `${f.until.value}T00:00:00Z` };
}
$("#export").onclick = () => { const r = range(); if (r) location.href = `/api/export?${new URLSearchParams(r)}`; };
$("#delete").onclick = async () => {
  const r = range();
  if (!r || !confirm(`Permanently delete all events from ${r.since} up to ${r.until}?`)) return;
  // a delete waits for readers of the database (up to its 10 s busy timeout), so it says it is working
  $("#delete").disabled = true;
  $("#datamsg").textContent = "Deleting…";
  try {
    const out = await api("/api/delete", { method: "POST", body: JSON.stringify({ ...r, confirm: "delete" }) });
    $("#datamsg").textContent = `Deleted ${out.removed} events.`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#datamsg").textContent = e.message; }
  finally { $("#delete").disabled = false; }
};

api("/api/me").then(signedIn).catch(showLogin);
