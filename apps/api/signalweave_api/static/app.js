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
let leaving = false;  // from the click on "Sign out" until the sign-in form is up: nothing more is asked for
let session = 0, shown = 0;  // bumped at each sign-out and each tab shown, so older work can tell it is stale

// Times are shown in the site's time zone, or in UTC if the viewer asks for it (a choice kept in the address).
let utcTimes = false;
let clockSkew = 0, clockAsked = 0;  // the server's clock minus this browser's, and when the newest answer that told it was asked for
const shownZone = () => (utcTimes ? "UTC" : me?.timezone || "UTC");
const zoneArg = () => (utcTimes ? "&tz=UTC" : "");
const serverNow = () => Date.now() + clockSkew;

// api() has already shown the sign-in form when it throws this; callers with no message of their own ignore it.
class SignedOut extends Error { constructor() { super("signed out"); } }
const unlessSignedOut = (e) => { if (!(e instanceof SignedOut)) throw e; };
const rethrowSignedOut = (e) => { if (e instanceof SignedOut) throw e; };  // for a failure the caller shows itself

// A newer load of the same view speaks for it, and this one stopped drawing: it says nothing about how current the view is.
class Superseded extends Error { constructor() { super("a newer load has started"); } }

// The server refused, failed or could not be reached. Its message is fit to show.
class LoadError extends Error {}
const ANSWER_MS = 60000;  // a read that takes longer counts as failed, or old figures would look current for ever

function refusal(r, body) {
  const d = body.detail;
  return Array.isArray(d) ? d.map((x) => x.msg).join("; ") : d || r.statusText || `error ${r.status}`;
}
// The own password may just have been changed in another tab: the old cookie ends a moment before the new one is here.
let secondLook = null;
function stillSignedIn() {
  secondLook ??= (async () => {
    await new Promise((done) => setTimeout(done, 1000));
    try { const r = await fetch("/api/me", { signal: AbortSignal.timeout(10000) }); return r.ok ? await r.json() : null; } catch { return null; }
  })().finally(() => { secondLook = null; });
  return secondLook;
}
const samePerson = (a, b) => !!a && !!b && a.name === b.name && a.role === b.role && JSON.stringify(a.places) === JSON.stringify(b.places);
let renewing = null, renewed = -1;  // while one's own password is changed: a promise that never fails; and when the last one ended
async function api(path, { as, limit, again, ...options } = {}) {  // `limit`: how long to wait at most, in ms
  if (leaving && !path.startsWith("/api/logout")) throw new SignedOut();
  const mine = session;
  await countOver(path);  // while a person taps for a count check, nothing else is asked for or handed out
  if (mine !== session) throw new SignedOut();  // it waited for that, and somebody signed out meanwhile
  const asked = performance.now();
  try {
    const r = await fetch(path, { signal: limit ? AbortSignal.timeout(limit) : options.method || as === "blob" ? undefined : AbortSignal.timeout(ANSWER_MS),
      ...options, headers: { "x-signalweave": "1", "content-type": "application/json" } });
    checkPage(r.headers.get("x-signalweave-page"));
    const at = Date.parse(r.headers.get("date"));  // to the second
    if (at && asked >= clockAsked) {  // an answer that a newer one overtook may be from before the server's clock was set
      clockAsked = asked;
      clockSkew = skewAfter(clockSkew, at, Date.now(), performance.now() - asked);
    }
    // every response body is read: an unread one leaves the request open in the browser
    if (r.status === 401 && path !== "/api/login") {
      await r.text();
      if (renewing && path !== OWN_PASSWORD) await renewing;
      // it had the cookie from before the own new password, and was refused, so it did nothing: once more with the new one
      if (!again && mine === session && renewed >= asked && path !== OWN_PASSWORD) return await api(path, { as, limit, again: true, ...options });
      if (!again && me && mine === session && path !== OWN_PASSWORD) {
        const now = await stillSignedIn();
        if (mine === session && samePerson(now, me)) return await api(path, { as, limit, again: true, ...options });
      }
      if (mine === session) showLogin();
      throw new SignedOut();
    }
    if (!r.ok) {  // `need`: what is missing beside the password (ADR-0034), with a new key if there is one to set up
      const body = await r.json().catch(() => ({})), { need, key, link, restart } = body;
      throw Object.assign(new LoadError(refusal(r, body)), { status: r.status, need, key, link, restart });
    }
    if (as === "blob") return await r.blob();
    return await ((r.headers.get("content-type") || "").includes("json") ? r.json() : r.text());
  } catch (e) {
    if (e instanceof SignedOut || e instanceof LoadError) throw e;
    throw new LoadError(e.name === "TimeoutError" ? "the server did not answer in time"
      : e instanceof SyntaxError ? "the answer could not be read" : "the server could not be reached");
  } finally {
    await countOver(path);
    // signed out since the request was made: its answer, good or bad, must not reach the next user's page
    if (mine !== session) throw new SignedOut();
  }
}

// Tables with the class "stack" are drawn as one block per row on a phone: each cell then carries its column's name. The
// roles are written out because a browser forgets them once a table is no longer laid out as one.
const role = (node, name) => { node.setAttribute("role", name); return node; };
function headRow(head) {
  const tr = role(el("tr", null, "head"), "row");
  head.forEach((h) => { const th = role(el("th", h), "columnheader"); if (!h) th.setAttribute("aria-label", "Actions"); tr.append(th); });
  return tr;
}
function bodyRow(head, cells) {
  const tr = role(el("tr"), "row");
  cells.forEach((c, i) => {
    const td = role(c instanceof Node ? c : el("td", c), "cell"); td.dataset.label = head[i]; tr.append(td);
  });
  return tr;
}
// `empty`: what an empty table means here (nothing stored, nothing unusual, not ready yet), never just "no data".
function table(node, head, rows, empty) {
  role(node, "table").replaceChildren(headRow(head), ...rows.map((r) => bodyRow(head, r)));
  if (!rows.length) {
    const r = role(el("tr"), "row"), d = role(el("td", empty, "muted empty"), "cell");
    d.colSpan = head.length; r.append(d); node.append(r);
  }
}
// The plain name of something, with its internal name small beside it (names.js).
function coded(tag, kind, name, cls) {
  const n = el(tag, plainName(kind, name), cls);
  if (n.textContent !== name) n.append(" ", el("small", name, "code"));
  return n;
}
const stateCell = (state) => el("td", plainName("state", state), ["ok", "recovered"].includes(state) ? "good" : state === "disabled" ? "muted" : "bad");
const when = (t) => timeIn(t, shownZone());
const stat = (label, value, note) => {
  const c = el("div", null, "card");
  c.append(el("span", label, "muted"), el("b", value));
  if (note) c.append(el("span", note, "note"));
  return c;
};

const kindCell = (e) => { const td = el("td", eventName(e.event_type)); td.title = e.event_type; return td; };

let previewUrl = null, previewAspect = 9 / 16, previewGen = 0;  // own copy of the masked preview frame, drawn behind the zone editor
let zoneDraft = null;  // {node, sensor, zones: [{zone, polygon}], points: [], lines: [{line, points}], was, others} while an admin edits
let mapZones = [], mapCamera = null, mapGone = null;  // the zones as reported; the camera chosen for the map (null: nobody chose); since when it is gone
let mapLines = [], lineCameras = [], lineHeld = false;  // lines as reported; which cameras can have one; an end is being dragged
// Experimental (W10): boxes of the latest detections over the preview frame, and suggested zones. Both are numbers and
// fixed words from the server; nothing of them is kept once the editor closes, the frame goes or the user signs out.
let detBoxes = [], detGen = 0, suggestions = [], suggestNote = "";
const KINDS = ["person", "vehicle", "animal", "package", "motion"];  // the closed class list; anything else is not drawn
function resetExtras() {
  detBoxes = []; detGen++; suggestions = []; suggestNote = "";
  $("#zoneboxes").checked = false;
  $("#linename").value = ""; $("#linesaid").textContent = "";
  $("#zoneboxmsg").textContent = ""; $("#zonesuggestmsg").textContent = ""; $("#zonesuggestnote").textContent = "";
}

// What stands on the map now: its lines and the names of its zones. `layMap` puts each thing in its place. It runs again when
// the map gets another width or its letters another size; in a tab that is not shown they have none.
let mapDrawn = null;
const mapSizes = () => `${$("#zones-map").clientWidth} ${getComputedStyle(mapDrawn.lines[0]?.name ?? $("#zones-map")).fontSize}`;
function layMap() {
  if (!mapDrawn) return;
  const { W, H, lines, labels } = mapDrawn, width = $("#zones-map").clientWidth, reach = 24 * W / Math.min(W, width || W);  // 48 CSS pixels wide, also on a phone
  if (mapDrawn.sizes !== mapSizes()) {  // measured once for each size: not at every step of a drag
    mapDrawn.sizes = mapSizes();
    for (const l of lines) { l.sizes = l.words.map((t) => textBox(t)); l.names = l.forms.map((f) => { l.name.textContent = f; return textBox(l.name); }); }
    for (const l of labels) l.box = textBox(l.node);
  }
  const size = (b) => [b.width, b.height];
  const drawn = lines.map((l) => ({ ...lineDrawing(l.line.points, W, H, reach),
    words: l.sizes.map(size), names: l.names.map(size), reach: zoneDraft ? reach : 0 }));
  const middle = (b, [x, y]) => [x + b.x + b.width / 2, y + b.y + b.height / 2];
  const put = (node, b, c) => {
    node.setAttribute("visibility", c ? "visible" : "hidden");
    if (c) { node.setAttribute("x", c[0] - b.x - b.width / 2); node.setAttribute("y", c[1] - b.y - b.height / 2); }
  };
  const laid = layTexts(drawn, lines.length ? labels.map((l) => ({ size: size(l.box), places: l.places.map((p) => middle(l.box, p)) })) : [], W, H);
  lines.forEach((l, i) => {
    l.place(drawn[i], laid.arrows[i], reach);
    l.words.forEach((t, w) => put(t, l.sizes[w], laid.words[i][w]));
    const named = laid.names[i];
    if (named) l.name.textContent = l.forms[named.which];
    put(l.name, l.names[named?.which ?? 0], named?.at);
  });
  if (lines.length) labels.forEach((l, i) => put(l.node, l.box, laid.zones[i]));
  const without = sayNoRoom(lines.filter((_, i) => !laid.arrows[i]).map((l) => l.line), lines.map((l) => l.line), W, H), said = $("#linesnoroom");
  if (said.textContent !== without) said.textContent = without;
  said.hidden = !without;
}
// The box of a text as it would be at 0, 0, with what the style sheet moves it by. A tab that is not shown has no sizes.
function textBox(node) {
  const old = ["x", "y"].map((a) => node.getAttribute(a));
  node.setAttribute("x", 0); node.setAttribute("y", 0);
  const b = node.getBBox(), down = new DOMMatrix(getComputedStyle(node).transform).f;
  ["x", "y"].forEach((a, k) => node.setAttribute(a, old[k] ?? 0));
  return b.width ? { x: b.x, y: b.y + down, width: b.width, height: b.height } : { x: 0, y: -13, width: 9 * node.textContent.length, height: 17 };
}
const layAgain = () => { if (mapDrawn && mapDrawn.sizes !== mapSizes()) layMap(); };
if (globalThis.ResizeObserver) new ResizeObserver(layAgain).observe($("#zones-map"));
globalThis.matchMedia?.("(max-width: 640px)").addEventListener("change", layAgain);  // the letters change there, the map's width need not

// One line with its arrow and words. In the editor also a handle at each end; they move the line where it is, so that a
// drag and the keyboard's place are not lost to a new drawing. `top`: what is drawn over everything else.
function drawLine(s, names, top, line, i, W, H) {
  const g = svg("g", { class: "countline" }), part = (to, tag, attrs) => { const n = svg(tag, attrs); to.append(n); return n; };
  const edge = part(g, "line", { class: "halo" }), stroke = part(g, "line", { class: "stroke" });
  const rim = part(top, "path", { class: "arrowrim" }), arrow = part(top, "path", { class: "arrow" });
  const word = (to, cls, text) => { const t = part(to, "text", { class: cls }); t.textContent = text; return t; };
  const name = word(names, "linename", line.line), words = ["in", "out"].map((w) => word(top, "lineword", w));
  const ends = zoneDraft ? LINE_ENDS.map((end, e) => {
    const h = svg("g", { class: "lineend", tabindex: 0, role: "slider", "data-end": `${i}/${e}`, "aria-label": `${end} of ${line.line}`,
      "aria-valuemin": 0, "aria-valuemax": 100 });
    const grip = svg("circle", { class: "grip" }), dot = svg("circle", { r: 5, class: "dot" });
    h.append(grip, dot); g.append(h);
    return { h, grip, dot };
  }) : [];
  const place = (d, a, reach) => {
    const xy = (n, [x, y], a, b) => { n.setAttribute(a, x); n.setAttribute(b, y); };
    for (const n of [edge, stroke]) { xy(n, d.at[0], "x1", "y1"); xy(n, d.at[1], "x2", "y2"); }
    for (const n of [rim, arrow]) n.setAttribute("d", a ? `M${a.foot}L${a.tip}M${a.barbs[0]}L${a.tip}L${a.barbs[1]}` : "");
    ends.forEach(({ h, grip, dot }, e) => {
      grip.setAttribute("r", reach); xy(grip, d.grips[e], "cx", "cy"); xy(dot, d.at[e], "cx", "cy");
      h.setAttribute("aria-valuenow", Math.round(line.points[e][0] * 100)); h.setAttribute("aria-valuetext", sayPlace(line.points[e]));
    });
  };
  const move = (e, to) => {
    const before = sayLine(line, W, H);
    line.points = withEnd(line.points, e, to);
    layMap(); listLines(); showSeen();
    if (sayLine(line, W, H) !== before) $("#linesaid").textContent = `${sayLine(line, W, H)}.`;
  };
  ends.forEach(({ h }, e) => {
    h.onkeydown = (ev) => {
      const step = stepOf(ev.key, ev.shiftKey);
      if (!step || ev.ctrlKey || ev.altKey || ev.metaKey) return;
      ev.preventDefault(); move(e, line.points[e].map((v, k) => v + step[k]));
    };
    h.onclick = (ev) => ev.stopPropagation();  // it places no corner of a zone
    h.addEventListener("touchstart", (ev) => ev.preventDefault(), { passive: false });  // or a finger scrolls the page
    h.onpointerdown = (ev) => {
      if (ev.button || lineHeld) return;
      const r = s.getBoundingClientRect(), begun = line.points[e], from = [ev.clientX, ev.clientY];
      if (!(r.width > 0 && r.height > 0)) return;
      h.setPointerCapture(ev.pointerId); lineHeld = true;
      h.onpointermove = (to) => {
        if (to.pointerId === ev.pointerId) move(e, [begun[0] + (to.clientX - from[0]) / r.width, begun[1] + (to.clientY - from[1]) / r.height]);
      };
      h.onlostpointercapture = () => { h.onpointermove = h.onlostpointercapture = null; lineHeld = false; if (zoneDraft) showDraft(); };
    };
  });
  s.append(g);
  return { line, name, words, forms: nameForms(line.line, line.uncertain), place };
}

// Where the pen for zone corners is (lines.js). It takes no clicks, and is seen while it has the focus.
function drawPen(W, H) {
  const pen = svg("g", { class: "pen", tabindex: 0, role: "slider", "aria-valuemin": 0, "aria-valuemax": 100,
    "aria-label": `Pen for the corners of a zone, ${zoneDraft.points.length} placed. Arrow keys move it, Enter places a corner, Backspace takes the last one away` });
  const mark = svg("path", {});
  pen.append(mark);
  const place = () => {
    const [x, y] = zoneDraft.pen;
    mark.setAttribute("d", `M${x * W - 12},${y * H}h24M${x * W},${y * H - 12}v24`);
    pen.setAttribute("aria-valuenow", Math.round(x * 100)); pen.setAttribute("aria-valuetext", sayPlace(zoneDraft.pen));
  };
  pen.onkeydown = (ev) => {
    if (ev.ctrlKey || ev.altKey || ev.metaKey) return;
    const got = penKey(zoneDraft.pen, zoneDraft.points, ev.key, ev.shiftKey);
    if (!got) return;
    ev.preventDefault();
    if (got.points === zoneDraft.points) { zoneDraft.pen = got.pen; place(); }
    else if (!ev.repeat) { zoneDraft.points = got.points; showDraft(); }  // a key that is held down places one corner
  };
  place();
  return pen;
}

const cameraOf = (x) => `${x.node_id}/${x.sensor_id}`;
// The map is the picture of one camera: two have no place in common.
// The picture and the boxes of what was detected on it, each in a group of its own that takes no clicks: they can change while
// a pointer is down or a zone is half drawn, and always change together.
const showsPicture = () => !!(zoneDraft && previewUrl && $("#zoneoverlay").checked && !$("#zoneoverlayrow").hidden);
function fillBackdrop(s) {
  const picture = s.querySelector(".picture"), boxes = s.querySelector(".detected"), [W, H] = s.getAttribute("viewBox").split(" ").slice(2).map(Number);
  boxes.replaceChildren();
  if (!showsPicture()) { picture.replaceChildren(); return; }
  if (!picture.firstChild) picture.append(svg("image", { x: 0, y: 0, width: W, height: H, preserveAspectRatio: "none", class: "backdrop" }));
  picture.firstChild.setAttribute("href", previewUrl);
  if (!$("#zoneboxes").checked) return;
  const unit = (v) => typeof v === "number" && v >= 0 && v <= 1;
  detBoxes.filter((b) => KINDS.includes(b.kind) && b.box.length === 4 && b.box.every(unit)).forEach((b) => {  // a box and a class name, nothing else
    const [x1, y1, x2, y2] = b.box;
    boxes.append(svg("rect", { x: x1 * W, y: y1 * H, width: (x2 - x1) * W, height: (y2 - y1) * H, class: "detbox" }));
    const t = svg("text", { x: x1 * W + 3, y: Math.max(12, y1 * H - 3), class: "detlabel" });
    t.textContent = b.kind; boxes.append(t);
  });
}
function drawZones() {
  if (lineHeld && zoneDraft) return;  // it is drawn anew when the end is let go
  const camera = zoneDraft ? cameraOf({ node_id: zoneDraft.node, sensor_id: zoneDraft.sensor }) : $("#zonecam").value;
  const [zones, lines] = zoneDraft ? [zoneDraft.zones, zoneDraft.lines] : [mapZones, mapLines].map((all) => all.filter((x) => cameraOf(x) === camera));
  const held = document.activeElement?.closest?.(".lineend")?.dataset.end;
  const penHeld = !!document.activeElement?.classList?.contains("pen");
  $("#zonecard").hidden = !camera;
  $("#zonesnone").hidden = zones.length > 0;
  $("#zonesnone").textContent = zoneDraft ? "No zones are drawn yet." : "No zones of this camera are known now.";
  const backdrop = showsPicture();
  const box = $("#zones-map"), W = 640, H = backdrop ? Math.round(W * previewAspect) : 360;
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: zoneDraft ? "group" : "img",
    "aria-label": [`Property zones and lines of ${camera}`, ...lines.map((l) => sayLine(l, W, H))].join(". "), class: "zonemap" });
  s.append(svg("rect", { x: 0, y: 0, width: W, height: H, class: "frame" }));
  s.append(svg("g", { class: "picture" }));
  const labels = [];
  zones.filter((z) => z.polygon.length >= 3).forEach((z, i) => {
    s.append(svg("polygon", { points: z.polygon.map(([x, y]) => `${x * W},${y * H}`).join(" "), class: `zone z${i % 4}` }));
    const label = svg("text", { x: z.polygon[0][0] * W + 6, y: z.polygon[0][1] * H + 16 });
    label.textContent = z.uncertain ? `${z.zone} (not certain)` : z.zone; s.append(label);
    const places = z.polygon.map(([x, y]) => [x * W + 6, y * H + 16]);
    const centre = [0, 1].map((k) => places.reduce((sum, p) => sum + p[k], 0) / places.length);
    labels.push({ node: label, places: [...places, centre, ...places.map(([x, y]) => [x, y - 26])] });
  });
  s.append(svg("g", { class: "detected" }));
  fillBackdrop(s);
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
  const [names, top] = ["linenames", "linetop"].map((c) => svg("g", { class: c }));
  const pen = zoneDraft && drawPen(W, H);
  if (pen) s.append(pen);  // before the ends of the lines, also for Tab
  mapDrawn = { W, H, labels, lines: lines.map((line, i) => drawLine(s, names, top, line, i, W, H)) };
  s.append(names, top);
  box.replaceChildren(s);
  layMap();
  if (held) s.querySelector(`[data-end="${held}"]`)?.focus({ preventScroll: true });
  if (penHeld) pen?.focus({ preventScroll: true });
}
const mapShape = () => ($("#zones-map svg")?.getAttribute("viewBox") ?? "0 0 640 360").split(" ").slice(2).map(Number);
function listLines() {
  const [W, H] = mapShape(), items = $("#linelist").children;
  if (items.length === zoneDraft.lines.length && lineHeld) {  // only the words change while an end is dragged
    zoneDraft.lines.forEach((l, i) => (items[i].firstChild.textContent = `${sayLine(l, W, H)}.`));
    return;
  }
  $("#linelist").replaceChildren(...zoneDraft.lines.map((l, i) => {
    const li = el("li"), turn = el("button", "Swap in and out", "quiet"), away = el("button", "Remove", "quiet");
    turn.type = away.type = "button";
    turn.setAttribute("aria-label", `Swap in and out of ${l.line}`); away.setAttribute("aria-label", `Remove the line ${l.line}`);
    turn.onclick = () => {
      l.points = turnedRound(l.points); showDraft();
      $("#linesaid").textContent = `${sayLine(l, W, H)}.`; $("#linelist").children[i]?.querySelector("button").focus();
    };
    away.onclick = () => { zoneDraft.lines.splice(i, 1); showDraft(); $("#lineadd").focus(); };
    li.append(el("span", `${sayLine(l, W, H)}.`), " ", turn, " ", away);
    const also = alsoElsewhere(l.line, zoneDraft.others);
    if (also) li.append(el("div", also, "muted"));
    return li;
  }));
}

function dropPreview() {  // no frame to show or to draw behind the editor
  const had = previewUrl || detBoxes.length;
  URL.revokeObjectURL($("#preview").src);
  $("#preview").removeAttribute("src");
  if (previewUrl) URL.revokeObjectURL(previewUrl);
  previewUrl = null;
  detBoxes = []; detGen++;
  if (zoneDraft && had) refreshDraft();  // else nothing changes, and the map must not be drawn anew under somebody's hand
}

const showSeen = () => {
  const seen = zoneDraft ? sayRedrawn(zoneDraft) : "";
  if ($("#zoneseen").textContent !== seen) $("#zoneseen").textContent = seen;  // it is read out when set
};
// What a refresh changes waits while a pointer is down in the editor: what it was put on would be gone when it is let go, and
// the click with it. The map also waits while a zone is half drawn. A picture that is out of date goes at once either way.
let draftDown = false, draftLate = false;
const LET_GO_MS = 100;  // on a touch screen the click comes after the finger is up
$("#zonecard").addEventListener("pointerdown", () => { draftDown = true; }, true);
["pointerup", "pointercancel"].forEach((kind) => addEventListener(kind, () => {
  if (!draftDown) return;
  draftDown = false;
  setTimeout(() => { if (draftLate && !draftDown && zoneDraft) refreshDraft(); }, LET_GO_MS);
}, true));
function newBackdrop() {
  const s = $("#zones-map svg");
  if (s) fillBackdrop(s);
}
function refreshDraft() {
  draftLate = draftDown;
  if (draftDown) newBackdrop(); else showDraft(!zoneDraft.points.length);
}

function showDraft(map = true) {
  $("#zonecam").disabled = !!zoneDraft;  // it names the camera that is being edited
  $("#zonedraft").hidden = !zoneDraft;
  showSeen();
  if (!zoneDraft) return;
  // /api/preview is one frame from one camera, with no node or sensor: offer it only when there is one camera to edit
  $("#zoneoverlayrow").hidden = !previewUrl || $("#zonecam").options.length > 1;
  $("#zoneboxrow").hidden = $("#zoneoverlayrow").hidden || !$("#zoneoverlay").checked;
  $("#zonesuggestrow").hidden = $("#zoneoverlayrow").hidden;
  if ($("#zoneboxrow").hidden) $("#zoneboxes").checked = false;
  if (map) drawZones(); else newBackdrop();
  drawSuggestions();
  const can = zoneDraft.can === "yes";
  $("#linetools").hidden = !can; $("#linecannot").hidden = can; $("#linecannot").textContent = can ? "" : LINE_CANNOT[zoneDraft.can];
  $("#lineguess").hidden = !zoneDraft.lines.length || (!$("#zoneoverlayrow").hidden && $("#zoneoverlay").checked);
  $("#lineguess").textContent = $("#zoneoverlayrow").hidden ? LINE_BY_GUESS : "Tick \"Draw over the camera preview\" to place the line on the picture.";
  listLines();
  $("#zonelist").replaceChildren(...zoneDraft.zones.map((z, i) => {
    const li = el("li", z.zone), b = el("button", "Remove", "quiet"); b.type = "button";
    b.onclick = () => { zoneDraft.zones.splice(i, 1); showDraft(); };
    li.append(b); return li;
  }));
}

// Latest detections over the preview (experimental). Fetched only while the box is ticked, through the guarded route.
async function loadBoxes(mine = session, gen = previewGen, show = refreshDraft) {
  if (!zoneDraft || !$("#zoneboxes").checked) return;
  const mineBoxes = ++detGen;
  let out = null;
  try { out = await api("/api/preview/detections"); } catch (e) { if (e instanceof SignedOut) throw e; }
  if (mine !== session || gen !== previewGen || mineBoxes !== detGen || !zoneDraft) return;  // a newer frame or request owns it
  detBoxes = out && Array.isArray(out.boxes) ? out.boxes : [];
  $("#zoneboxmsg").textContent = out ? `${out.note} ${detBoxes.length ? "" : "Nothing detected in the latest frame."}`.trim() : "No detections available now.";
  show();
}
$("#zoneboxes").onchange = () => { detBoxes = []; detGen++; if ($("#zoneboxes").checked) loadBoxes(session, previewGen, showDraft).catch(unlessSignedOut); else showDraft(); };

// Suggested zones (experimental): computed on the server from coarse counts; accepted into the editor or discarded.
function drawSuggestions() {
  $("#zonesuggestnote").textContent = suggestNote;
  $("#zonesuggestlist").replaceChildren(...suggestions.map((g, i) => {
    const li = el("li", `Suggestion ${i + 1}: ${g.reason} Experimental, a suggestion, check it.`);
    const ok = el("button", "Accept into the editor", "quiet"), no = el("button", "Discard", "quiet");
    ok.type = no.type = "button";
    ok.onclick = () => {
      let n = 1; while (lineNameFault(`Suggested ${n}`, zoneDraft.zones, zoneDraft.lines)) n++;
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
    (t.view ?? []).forEach((text) => box.append(el("p", text, "muted")));  // what the camera said of its own view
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
    const n = ++overviewGen, out = await api("/api/walktests");
    if (newest("walk", n)) drawWalk(out);
  } catch (e) { if (!(e instanceof SignedOut)) $("#walkmsg").textContent = e.message; }
}
$("#walkstart").onclick = () => {
  const [node, sensor] = $("#zonecam").value.split("/");
  chooseCamera($("#zonecam").value); drawMap();
  walkCall("/api/walktests", node, sensor);
};

const CHOICE_KEPT_MS = 3600e3;  // how long a camera that is gone stays chosen, and is spoken of
// The choice of camera, and the map of the one that is chosen. Offered are those that this user was sent zones or lines of,
// and to an admin also those that can get their first one. The same choice is for the map, the editor and the walk test.
function drawMap() {
  if (zoneDraft) return;  // not while an admin is drawing
  const admin = me?.role === "admin", drawn = [...mapZones, ...mapLines].map(cameraOf);
  const cams = [...new Set([...drawn, ...(admin ? [...lineCameras.filter((c) => c.can === "yes").map(cameraOf), ...bareCameras()] : [])])];
  const pick = $("#zonecam"), said = $("#zonecamsaid"), before = pick.value;
  const unsure = new Set([...mapZones, ...mapLines].filter((x) => x.uncertain).map(cameraOf)), title = (c) => (unsure.has(c) ? `${c} (not certain)` : c);
  if ([...pick.options].map((o) => o.textContent).join() !== cams.map(title).join()) {
    pick.replaceChildren(...cams.map((c) => Object.assign(el("option", title(c)), { value: c })));
  }
  const there = cams.includes(mapCamera);
  mapGone = there || !mapCamera ? null : mapGone ?? performance.now();
  if (mapGone !== null && performance.now() - mapGone >= CHOICE_KEPT_MS) mapCamera = mapGone = null;  // removed, not only restarted
  const shown = there ? mapCamera : cams.includes(before) ? before : cams[0] ?? "";
  if (pick.value !== shown) pick.value = shown;
  // the choice stays for when it is back; until then it is said, or another picture would be taken for that one
  const gone = there || !mapCamera || !shown ? "" : `No zones or lines of ${mapCamera} are known now. This is ${shown}.`;
  if (said.textContent !== gone) said.textContent = gone;
  $("#zonecamrow").hidden = !admin && cams.length < 2 && !gone;
  $("#zonetools").hidden = !admin || !cams.length;
  drawZones();
}
// The latest thing that the person did decides: a choice, an editor that opened, a walk test.
function chooseCamera(camera) { mapCamera = camera; mapGone = null; }
$("#zonecam").onchange = () => { chooseCamera($("#zonecam").value); drawMap(); };

// Real cameras that report no zone yet: known from the setup checklist, so only to an admin, who can draw the first one.
const bareCameras = () => (setupList?.cameras || []).filter((c) => !c.zones).map((c) => `${c.node_id}/${c.sensor_id}`);

function closeDraft() { zoneDraft = null; zoneOpening++; resetExtras(); showDraft(); }
let zonePresets = [], zoneOpening = 0;  // the closed list of ready-made shapes, from the server; Edit clicks and closings
$("#zoneedit").onclick = () => {
  const camera = $("#zonecam").value, [node, sensor] = camera.split("/"), n = ++zoneOpening, chosen = mapCamera;
  // what is drawn on and its stamps come in one answer, so that no change can lie between them
  Promise.all([api(`/api/zones/drawn?${new URLSearchParams({ node, sensor })}`), zonePresets.length ? zonePresets : api("/api/zones/presets"),
    api("/api/lines"), api("/api/lines/cameras"), seersOn(node, sensor)]).then(([now, presets, allLines, able, seers]) => {
    if (n !== zoneOpening) return;  // another camera was chosen, or the editor closed
    zonePresets = presets; fillPresets();
    const here = (l) => l.node_id === node && l.sensor_id === sensor, closed = whyClosed(now.unknown, camera);
    if (closed) { $("#zonemsg").textContent = closed; return; }  // what is sent replaces every zone, so it must start from what is there
    zoneDraft = { node, sensor, seers, points: [], pen: [0.5, 0.5], zones: now.zones.map((z) => ({ zone: z.name, polygon: z.polygon })),
      lines: now.lines.map((l) => ({ line: l.name, points: l.points })), stamps: now.stamps,
      others: allLines.filter((l) => !here(l)).map((l) => l.line),
      can: now.stamps.lines ? "yes" : able.find((c) => here(c) && c.can !== "yes")?.can ?? "older" };
    zoneDraft.was = draftWas(zoneDraft);
    if (mapCamera === chosen) chooseCamera(camera);  // else another one was chosen since: that is shown afterwards
    const pick = $("#zonecam");  // it may have left the list meanwhile
    if (![...pick.options].some((o) => o.value === camera)) pick.append(Object.assign(el("option", camera), { value: camera }));
    pick.value = camera; $("#zonecamsaid").textContent = "";
    resetExtras(); $("#zonemsg").textContent = now.sent.length ? SENT_SHOWN : ""; showDraft();
  }).catch((e) => { if (!(e instanceof SignedOut)) $("#zonemsg").textContent = `Could not open the editor: ${e.message}`; });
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
  const fault = lineNameFault(name, zoneDraft.zones, zoneDraft.lines);
  if (fault) { $("#zonemsg").textContent = fault; return; }
  zoneDraft.zones.push({ zone: name, polygon: zoneDraft.points }); zoneDraft.points = [];
  $("#zonename").value = ""; $("#zonemsg").textContent = ""; showDraft();
};
$("#lineadd").onclick = () => {
  const name = $("#linename").value.trim(), fault = lineNameFault(name, zoneDraft.zones, zoneDraft.lines);
  if (fault) { $("#zonemsg").textContent = fault; return; }
  if (zoneDraft.lines.length >= LINE_LIMIT) { $("#zonemsg").textContent = `A camera can have ${LINE_LIMIT} lines.`; return; }
  zoneDraft.lines.push({ line: name, points: newLine(zoneDraft.lines, ...mapShape()) });
  $("#linename").value = ""; $("#zonemsg").textContent = ""; showDraft();
  $(`#zones-map [data-end="${zoneDraft.lines.length - 1}/0"]`).focus();
};
$("#zoneoverlay").onchange = () => { if (zoneDraft) showDraft(); };
$("#zoneundo").onclick = () => { zoneDraft?.points.pop(); showDraft(); };
$("#zonecancel").onclick = () => { closeDraft(); $("#zonemsg").textContent = ""; load("Overview"); };
$("#zonesend").onclick = async () => {
  if (zoneDraft.outdated) { $("#zonemsg").textContent = zoneDraft.outdated; return; }
  const draft = zoneDraft, all = () => JSON.stringify([draft.zones, draft.lines]);
  if (draft.sending) return;  // a second click
  const nothing = (settings) => {
    const none = settings.zones ? !draft.zones.length : !settings.lines;
    if (none) $("#zonemsg").textContent = draft.can === "yes" && !settings.zones ? "Add a zone or a line." : "Add at least one zone.";
    return none;
  };
  if (nothing(draftSettings(draft))) return;
  draft.sending = true; $("#zonemsg").textContent = "Sending...";
  try {
    draft.seers = await seersOn(draft.node, draft.sensor);  // another admin may have given a place since
    if (zoneDraft !== draft) return;
    // from here to the request nothing can change: the question is about what is sent
    const settings = draftSettings(draft), before = all(), sent = draftWas(draft), body = JSON.stringify(draftToSend(draft));
    if (nothing(settings)) return;
    const seen = sayRedrawn(draft);
    showSeen();
    if (seen && !confirm(`${seen} Send it?`)) { $("#zonemsg").textContent = "Not sent."; return; }
    const out = await api(`/api/nodes/${encodeURIComponent(draft.node)}/settings`, { method: "POST", body });
    const changed = all() !== before;  // while it was sent: the editor stays open with that
    if (zoneDraft === draft && !changed) closeDraft();
    draft.was = draft.was.map((was, i) => (settings[["zones", "lines"][i]] ? sent[i] : was));  // what goes on, goes on from this
    draft.stamps = { ...draft.stamps, ...Object.fromEntries(Object.entries(out.stamps ?? {}).map(([kind, of]) => [kind, of[draft.sensor]])) };
    $("#zonemsg").textContent = `Sent for ${draft.node}/${draft.sensor} (command ${out.seq})${out.pushes === "off"
      ? ", but this node has settings pushes switched off." : ". The map updates when the node confirms."}${
      changed ? " What was changed since then is not sent." : ""}${
      settings.lines && draft.lines.length && out.pushes !== "off" ? ` ${LINE_SENT}` : ""}`;
  } catch (e) {
    if (e instanceof SignedOut) return;
    // the camera may have other zones than the editor was opened with: this draft is not sent later either
    if (e.status === 409) draft.outdated = `${e.message} What is drawn here cannot be sent: press Cancel first.`;
    $("#zonemsg").textContent = draft.outdated || e.message;
  } finally { draft.sending = false; }
};

// "Needs attention": fixed wording from the server, written with textContent only. Redrawn only when it changed, so
// that a keyboard user's focus is not lost to the periodic refresh.
let attentionShown = null, attentionAsOf = null;
// The time line says how old the list is, and says so loudly when a refresh failed, so an old "nothing flagged" is never
// mistaken for a current one.
function attentionStatus(failed) {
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
  try { await api(path, { method: "POST", body: JSON.stringify({ id, hours: 24 }) }); attentionShown = null; await refreshAttention(); }
  catch (e) { rethrowSignedOut(e); button.disabled = false; $("#attention").prepend(el("p", `Could not change that: ${e.message}`, "error")); }
}
// Commands for a shell on the server are for an admin only.
const toDo = (i) => (me.role === "admin" ? i.fix : withoutCommands(i.fix));
function attentionItem(i) {
  const li = el("li");
  const head = el("p");
  head.append(el("span", i.severity === "error" ? "Problem" : "Warning", `sev ${i.severity}`),
    el("span", i.sensor ? `${i.sensor}: ${i.text}` : i.text));
  li.append(head, el("p", `What to do: ${toDo(i)}`), el("p", i.first_seen ? `Since ${when(i.first_seen)} (${i.cause})` : `Cause: ${i.cause}`, "muted"));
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
  try { await api("/api/attention/maintenance/end", { method: "POST", body: JSON.stringify({ node: m.node, sensor: m.sensor }) }); attentionShown = null; await refreshAttention(); }
  catch (e) { rethrowSignedOut(e); button.disabled = false; $("#attention").prepend(el("p", `Could not change that: ${e.message}`, "error")); }
}
function maintenanceItem(m) {
  const li = el("li");
  li.append(el("p", `${m.node}${m.sensor ? " / " + m.sensor : ""}: ${timesIn(m.text, shownZone())}${m.held ? ` (${m.held} item${m.held === 1 ? "" : "s"} held back)` : ""}`));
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
    attentionShown = null; await refreshAttention();
  } catch (e) { rethrowSignedOut(e); msg.textContent = `Could not change that: ${e.message}`; }
}
$("#maintstart").onclick = startMaintenance;
function renderAttention(a) {
  const box = $("#attention");
  box.replaceChildren();
  const live = a.nodes.map((g) => ({ ...g, issues: g.issues.filter((i) => !i.ignored) })).filter((g) => g.issues.length);
  const ignoredCount = a.nodes.reduce((n, g) => n + g.issues.filter((i) => i.ignored).length, 0);
  // After core was away the list is not "clear" about nodes it has not heard from since: one fixed line, from the server
  const checking = a.checking ? el("p", shownZone() !== "UTC" && a.checking.until  // the sentence names only the time of day
    ? a.checking.text.replace(/\d\d:\d\d:\d\dZ/, when(a.checking.until).slice(11)) : a.checking.text, "muted checking") : null;
  const advisoryCount = (a.advisories || []).length;  // never say "nothing flagged" (green) above an advisory
  const serverProblem = (a.advisories || []).some((i) => i.severity === "error");  // then the list itself is old
  if (serverProblem) box.append(el("p", "The server has a problem, so this list may be out of date. See below.", "error"));
  if (!live.length && !serverProblem) {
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
  if ((live.length || serverProblem) && checking) box.append(checking);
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
      const bad = i.severity === "error";
      head.append(el("span", bad ? "Problem" : "Advisory", bad ? "sev error" : "sev warning"), el("span", i.node ? `${i.sensor ? `${i.node}/${i.sensor}` : i.node}: ${i.text}` : i.text));
      li.append(head, el("p", `What to do: ${toDo(i)}`), el("p", i.experimental ? `(${i.cause}, experimental)` : `(${i.cause})`, "muted"));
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
async function refreshAttention(n = ++overviewGen) {
  const a = await api("/api/attention").catch((e) => { rethrowSignedOut(e); return null; });
  if (!newest("attention", n)) return;
  if (a) drawAttention(a);
  else attentionStatus(true);  // keeps what was drawn before, marked as possibly out of date
}
function drawAttention(a) {
  attentionAsOf = a.generated;
  attentionStatus(false);
  const key = me.role + shownZone() + JSON.stringify([a.nodes_seen, a.status, a.checking, a.nodes, a.maintenance, a.advisories]);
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
  empty: "Nothing is stored yet: no node has reported.",
  silent: "No sensor has reported in the last 15 minutes.",
};
const NEXT_STEP_TEXT = {
  start_edge: "Next step: install a Pi. In the server's SignalWeave folder run 'python3 scripts/pi_deploy.py --node <name> --host <user@pi>' (docs/INSTALL.md). Data appears within a minute or two.",
  check_edge: "Next step: check that the node is running and can reach this server; the stored history is unchanged.",
  enable_real: "Next step: in the server's SignalWeave folder run 'python3 scripts/pi_deploy.py sensor use <sensor> <type> --host <user@pi>' for one sensor (sensors: gps, sdr, cam; real types: gpsd, sdr, camera). See docs/INSTALL.md, Real sensors.",
  finish_switching: "Next step: switch the sensors still marked SIMULATED the same way, or leave them as they are.",
};
// What the others are told instead of a command they cannot run.
const NEXT_STEP_OTHERS = {
  start_edge: "An admin can connect the first node.",
  check_edge: "The stored history is unchanged. An admin can check the node.",
  enable_real: "An admin can switch the sensors to real ones.",
  finish_switching: "",
};
// activitySource, rfSource: which data the Activity charts and the Radio page show (null: not decided yet);
// *Chosen: the viewer picked it, so real data appearing later does not move it
// *Drawn: which source the figures on the page are of (null: none drawn)
let frTimer = null, frGen = 0, activitySource = null, rfSource = null, activityChosen = false, rfChosen = false;
let activityDrawn = null, rfDrawn = null, activityGen = 0, rfGen = 0;

const simBadge = () => el("span", "SIMULATED", "simbadge");
const dataCell = (synthetic) => { const td = el("td"); if (synthetic) td.append(simBadge()); else td.textContent = "real"; return td; };
function markHeadings(root, on) {  // a badge in every card title under root while it shows simulated data
  root.querySelectorAll("h2 .simbadge").forEach((n) => n.remove());
  if (on) root.querySelectorAll("h2").forEach((h) => { if (!h.closest(".ownstate")) h.append(simBadge()); });
}

// The same for an account that sees only the places it was given: nothing about the site, and no step.
const BANNER_PLACES = {
  simulated: "Showing simulated data.", mixed: "Showing simulated and real data together.",
  empty: "Nothing was heard from your places in the last 15 minutes.",
  silent: "Nothing was heard from your places in the last 15 minutes.",
};

function drawFirstRun(fr) {
  const banner = $("#simbanner"), line = $("#overview-source");
  const steps = me.role === "admin" ? NEXT_STEP_TEXT : NEXT_STEP_OTHERS;
  const texts = !me.places ? BANNER_TEXT : me.places.shown.length ? BANNER_PLACES : {};
  let text = Object.hasOwn(texts, fr.state) ? texts[fr.state] : "";
  if (text && me.role !== "admin") text = text.split(": ")[0].replace(/\.?$/, ".");  // what is shown, without what to do about it
  const next = Object.hasOwn(steps, fr.next_step) ? steps[fr.next_step] : "";
  banner.hidden = !text || fr.state === "real";
  banner.className = fr.state === "empty" || fr.state === "silent" ? "simbanner info" : "simbanner";
  banner.replaceChildren(...(banner.hidden ? [] : [el("span", text), el("span", ` ${next}`, "next")]));
  const sim = fr.sensors.simulated, real = fr.sensors.real;
  line.hidden = !sim;
  line.replaceChildren(...(sim ? [simBadge(), el("span", `${sim} simulated${real === null ? "" : ` and ${real} real`} sensor(s) reporting now.`)] : []));
}

// The banner changes only when a sensor goes silent (15 min) or the kind of data changes, and every tab click
// refreshes it as well: a minute is soon enough for the rest.
const FIRST_RUN_MS = 60000;
async function refreshFirstRun() {
  if (!me) return;
  if (me.places) return refreshPlaces();
  const mine = session, n = ++frGen;  // a refresh that outlives its sign-in must neither draw nor start another round
  clearTimeout(frTimer);
  const list = refreshSetup().catch(unlessSignedOut);
  try {
    const fr = await api("/api/first-run");
    if (n === frGen) { drawFirstRun(fr); answering(null); }
  } catch (e) { if (!(e instanceof SignedOut) && n === frGen) answering(e.message); }  // the banner keeps what it showed
  await list;
  if (mine === session) {  // calls overlap (every tab click starts one): only the last timer set may live
    clearTimeout(frTimer);
    frTimer = setTimeout(() => refreshFirstRun(), FIRST_RUN_MS);
  }
}

// An account that sees only the places it was given (ADR-0041) has the views that are made for it, and above them a line
// that says so. It never says whether there is more, or the names of what cannot be shown.
const PLACES_NAMED = 8;  // the others are behind "All places"
const placeNames = (shown) => shown.map((p) => (shown.filter((x) => x.place === p.place).length > 1 ? `${p.place} (${p.node_id}, ${p.sensor_id})` : p.place));
function sayPlaces({ given, shown }) {
  if (!given) return "No place has been given to this account yet. Ask an admin.";
  const all = placeNames(shown), more = all.length > PLACES_NAMED + 1 ? all.length - PLACES_NAMED : 0;
  const names = more ? `${all.slice(0, PLACES_NAMED).join(", ")} and ${more} more` : all.join(", ");
  const places = (n) => `${n} place${n === 1 ? "" : "s"}`;
  return [shown.length ? `You see ${places(shown.length)}: ${names}. Other parts of this site are not shown.` : "",
    given > shown.length ? `You were given ${places(given)}; ${given - shown.length} cannot be shown now. Ask an admin.` : ""].filter(Boolean).join(" ");
}
function drawPlaces() {
  const says = me?.places ? sayPlaces(me.places) : "";
  $("#placesnote").hidden = !says;
  if ($("#placesnote").textContent !== says) $("#placesnote").textContent = says;  // it is read out when set
  const all = me?.places?.shown.length > PLACES_NAMED + 1 ? placeNames(me.places.shown).join(", ") : "";
  $("#placesall").hidden = !all;
  if ($("#placeslisted").textContent !== all) $("#placeslisted").textContent = all;
}
async function refreshPlaces() {
  const mine = session, n = ++frGen;
  clearTimeout(frTimer);
  try {
    const now = await api("/api/me");
    if (mine !== session || n !== frGen) return;
    if (now.name !== me.name || !now.places) return location.reload();  // somebody signed in in another tab
    const had = JSON.stringify(me.places);
    me.places = now.places;
    drawPlaces();
    // a zone may be masked now: what the alert history says of it goes as well
    if (had !== JSON.stringify(me.places) && $("#alertbox").open) loadAlertPast().catch(unlessSignedOut);
    const fr = await api("/api/first-run");
    if (mine !== session || n !== frGen) return;
    drawFirstRun(fr);
    answering(null);
  } catch (e) { if (!(e instanceof SignedOut) && n === frGen) answering(e.message); }
  if (mine === session && n === frGen) frTimer = setTimeout(() => refreshFirstRun().catch(unlessSignedOut), FIRST_RUN_MS);
}

// ---- setup checklist ---------------------------------------------------------------------------------------------
// What is left to set up, for an admin, as the server finds it in its stored data. Each step is done by the person,
// elsewhere, or with a button for a choice that the node offers (options.js). Once everything is done it goes away and is not asked for again during this sign-in.
let setupList = null, setupGen = 0;
async function refreshSetup() {
  if (me?.role !== "admin" || setupList?.complete) return;
  const n = ++setupGen;
  let list;
  try { list = await api(`/api/setup?${zoneArg().slice(1)}`); }
  catch (e) { rethrowSignedOut(e); return; }  // what it showed stays: the view says when the server does not answer
  if (n !== setupGen) return;
  setupList = list;
  drawSetup();
}
let setupShown = null;
function drawSetup() {
  const card = $("#setupcard"), key = JSON.stringify(setupList);
  card.hidden = setupList.complete;
  if (key === setupShown) return;  // not redrawn under a person who is selecting the command or on its button
  setupShown = key;
  const { steps, next } = setupList;
  $("#setupcount").textContent = `${steps.filter((s) => s.done).length} of ${steps.length} steps are done.`;
  $("#setupsteps").replaceChildren(...steps.map((s) => {
    const li = el("li", null, s.done ? "done" : next?.step === s.id ? "next" : "");
    li.append(el("span", s.done ? "Done" : "Not done", s.done ? "mark good" : "mark"), el("span", s.title));
    return li;
  }));
  $("#setupnext").replaceChildren(...(next ? [el("p", `Next: ${next.text}`)] : []));
  if (next?.command) $("#setupnext").append(el("pre", next.command));
  if (next?.choose) $("#setupnext").append(...setupChoices(next.choose));
  if (Object.hasOwn(TABS, next?.view || "")) {
    const place = { real_sensor: "#adapters", zones: "#zonecard", walk_test: "#zonecard", retention: "#privacycontrols", simulated_data: "#data" }[next.step];
    const b = el("button", "Take me there", "quiet"); b.type = "button";
    b.onclick = async () => {
      if (tab !== next.view) await go(next.view);
      const target = place && $(place).closest(".card");
      if (target && !target.hidden) { target.scrollIntoView({ block: "start" }); target.querySelector("button, input, select")?.focus({ preventScroll: true }); }
    };
    $("#setupnext").append(b);
  }
}

function forgetFirstRun() {
  setupList = setupShown = null; setupGen++;
  $("#setupcard").hidden = true;
  ["#setupcount", "#setupsteps", "#setupnext"].forEach((s) => $(s).replaceChildren());
  clearTimeout(frTimer);
  activitySource = rfSource = activityDrawn = rfDrawn = null; activityChosen = rfChosen = false;
  activityGen++; rfGen++;
  $("#simbanner").hidden = true; $("#simbanner").replaceChildren();
  ["#overview-source", "#sourcebar", "#progresscard", "#rf-source", "#rfbar"].forEach((s) => { $(s).hidden = true; });
  ["#overview-source", "#progress", "#sourcenote", "#rf-source"].forEach((s) => $(s).replaceChildren());
  document.querySelectorAll("h2 .simbadge").forEach((n) => n.remove());
}

// Activity: one source of data at a time. With real and simulated data both present the page starts on the real data
// and offers the choice; the charts never add the two together unless the viewer picks "together".
async function activityData() {
  const get = (src) => api(`/api/summary?days=90&source=${src}${zoneArg()}`);
  let s = await get(activitySource ?? "all");
  // not chosen by the viewer: real data once there is any real data beside the simulated, "all" while there is one kind
  if (activitySource === null || (!s.provenance.mixed && activitySource !== "all")
      || (!activityChosen && s.provenance.mixed && activitySource === "all")) {
    activitySource = s.provenance.mixed ? "real" : "all";
    if (s.source !== activitySource) s = await get(activitySource);
  }
  return s;
}
function drawSource(s) {
  activityDrawn = s.source;
  $("#sourcebar").hidden = !s.provenance.mixed;
  $("#sourcepick").value = s.source;
  const at = passagesOf(s), lines = at.real || at.simulated ? ` At lines: ${at.real} real and ${at.simulated} simulated passages.` : "";
  $("#sourcenote").textContent = `${s.provenance.real} real and ${s.provenance.simulated} simulated vehicle events in the last 90 days.${lines}`;
  markHeadings($("section[data-tab=Activity]"), (s.provenance.simulated > 0 || at.simulated > 0) && s.source !== "real");
}
$("#sourcepick").onchange = async (ev) => {
  activitySource = ev.target.value; activityChosen = true;
  // the old figures stay when this fails: the choice goes back to what they are
  if (!(await load("Activity")) && activityDrawn) activitySource = ev.target.value = activityDrawn;
};

function drawProgress(p) {
  const measure = { anomaly_baseline: (f) => [f.status === "ready" ? f.needed : f.collected, f.needed],
    hour_of_week: (f) => [f.cells_ready, f.cells_total], rain_comparison: (f) => [Math.min(f.wet_days, f.dry_days), f.needed] };
  $("#progresscard").hidden = false;
  $("#progress").replaceChildren(...p.features.filter((f) => Object.hasOwn(measure, f.id)).map((f) => {
    const [value, max] = measure[f.id](f), bar = el("progress");
    bar.max = max; bar.value = ["needs_detector", "not_shown", "no_zone"].includes(f.status) ? 0 : value; bar.setAttribute("aria-label", f.text);
    const li = el("li"); li.append(el("span", f.text), bar); return li;
  }));
}
// ---- end of first run and simulated data -------------------------------------------------------------------------

// One strip per sensor: the state is in the class (colour and pattern) and in each cell's title; the row's label says
// the same in words for a screen reader.
function drawTimeline(t) {
  const box = $("#timeline");
  box.replaceChildren();
  if (!t.sensors.length) { box.append(el("p", "No sensor has reported in the last 24 hours.", "muted")); return; }
  const start = Date.parse(t.start), step = t.cell_minutes * 60000;
  const at = (i) => timeIn(start + i * step, shownZone()).replace(/^\S+ (\d\d:\d\d):\d\d/, "$1");
  for (const s of t.sensors) {
    const row = el("div", null, "striprow"), name = el("span", null, "stripname");
    name.append(el("span", `${s.node_id} / ${s.sensor_id}`));
    if (s.synthetic) name.append(simBadge());
    const strip = el("div", null, "strip"), count = {};
    s.cells.forEach((state, i) => {
      count[state] = (count[state] || 0) + 1;
      const c = el("span", null, `cell ${state}`);
      c.title = `${at(i)} ${plainName("state", state)}`;
      strip.append(c);
    });
    strip.setAttribute("role", "img");
    strip.setAttribute("aria-label", `${s.node_id} ${s.sensor_id}, last 24 hours: ` + Object.entries(count)
      .map(([k, n]) => `${plainName("state", k)} ${n * t.cell_minutes} minutes`).join(", "));
    row.append(name, strip);
    box.append(row);
  }
  const axis = el("div", null, "stripaxis axis"), ends = el("div", null, "ends");
  ends.append(el("span", at(0)), el("span", "now"));
  axis.append(el("span", null, "stripname"), ends);
  box.append(axis);
}

// ---- was it watching? ---------------------------------------------------------------------------------------------
// The words are in coverage.js. Everything here is drawn again only when it changed, so that a refresh takes neither the
// focus nor a selection away.
const atNow = () => ({ zone: shownZone(), now: serverNow(), mine: !!me?.places });
function drawLines(id, lines) {
  const box = $(id), shows = [...box.children].map((n) => n.textContent);
  if (shows.length !== lines.length || shows.some((t, i) => t !== lines[i])) box.replaceChildren(...lines.map((t) => el("li", t)));
  box.hidden = !lines.length;
}
function drawWatched(id, cover) {
  drawLines(id, cover ? [...sayCoverage(cover, atNow()), ...sayChanges(cover, atNow())] : ["Not known: the server did not say whether a camera was watching."]);
}
// "This camera was removed" (admins): until then a dead camera makes every total incomplete. It takes a day: with none,
// or that of its last report, the time of the last report counts.
let goneShown = null;
function drawGone(cams) {
  const key = JSON.stringify([cams, shownZone()]), zone = zoneArg();  // the day chosen here is one of this zone
  if (key === goneShown) return;
  goneShown = key;
  $("#watchgone").replaceChildren(...cams.map((cam) => {
    const box = el("form", null, "row gone"), label = el("label", "Removed on "), day = el("input"), last = cam.last && dayIn(cam.last, shownZone());
    const b = el("button", "This camera was removed", "quiet"), today = dayIn(serverNow(), shownZone());
    Object.assign(day, { type: "date", max: today, min: last ?? "", value: last ?? "" });
    day.setAttribute("aria-label", `Day on which ${cam.sensor} was removed`);
    b.setAttribute("aria-label", `This camera was removed: ${cam.sensor} on ${cam.node}`);
    label.append(day);
    box.append(el("p", `${cam.sensor} ${cam.off ? "is switched off" : last ? `has sent nothing since ${sayDay(last, today)}` : "has sent nothing for so long that its reports are no longer kept"}. If it was removed, say so here.`), label, b);
    box.onsubmit = (ev) => { ev.preventDefault(); removeCamera(cam, day.value === last ? "" : day.value, zone, b); };
    return box;
  }));
}
async function removeCamera({ node, sensor }, day, zone, button) {
  const msg = $("#watchmsg");
  if (!confirm(`Note that ${sensor} on ${node} was removed? From then on nothing counts as missing without it. Earlier gaps stay. If it reports again, it counts again.`)) return;
  msg.textContent = ""; msg.className = "";
  button.disabled = true;
  try {
    const at = day ? (await instants(day, "", zone)).since : undefined;
    const out = await api("/api/cameras/remove", { method: "POST", body: JSON.stringify({ node, sensor, ...(at ? { at } : {}) }) });
    msg.textContent = `Noted: ${sensor} was removed on ${sayDay(dayIn(out.at, shownZone()), dayIn(serverNow(), shownZone()))}.`;
    msg.focus();  // the button goes
    await load("Overview");
  } catch (e) {
    rethrowSignedOut(e);
    msg.className = "error"; msg.textContent = `Not noted: ${e.message}.`;
    button.disabled = false;
  }
}

// A side card may fail alone; what it showed before is then marked as old, like a whole view (loadState).
function sideCard(box, ok) {
  box.closest(".card").classList.toggle("stale", !ok && box.childElementCount > 0);
  if (!ok && !box.childElementCount) box.append(el(box.tagName === "UL" ? "li" : "p", "This could not be loaded.", "error"));
}
// Each click and each refresh starts a load of the Overview, and some buttons ask for a part of it again. Each part is
// drawn as its answer comes, but never from an older request than what it shows.
let overviewGen = 0;  // loads and such requests started
const overviewDrawn = {};  // part -> the number of the request it was last drawn from
function newest(part, n) {
  if (n < (overviewDrawn[part] ?? 0)) return false;
  overviewDrawn[part] = n;
  return true;
}
// The Overview of an account that sees only the places it was given: the same figures of those, and what was seen there.
async function overviewOfPlaces() {
  const n = ++overviewGen;
  const [feed, first] = await Promise.all([api("/api/events?limit=50"), api(`/api/summary?days=1${zoneArg()}`)]);
  const summary = first.provenance.mixed ? await api(`/api/summary?days=1&source=real${zoneArg()}`) : first;
  if (!newest("figures", n)) throw new Superseded();
  drawToday(summary, first.provenance.mixed ? " (real only)" : "", []);
  drawFeed(feed.reverse(), summary.coverage?.state === "watched" ? "Nothing was seen in your places."
    : "Nothing is stored for your places, but not all of them are known to have been watched.");
}
// `more`: figures of the site that stand before them; `only`: beside each of them
function drawToday(summary, only, more) {
  const cover = summary.coverage, present = summary.vehicles_present;
  const arrived = Object.values(summary.arrivals_by_day).reduce((a, b) => a + b, 0);
  const none = nobody(cover);  // then a 0 is no count
  const cards = [...more,
    none && !arrived ? stat(`Arrivals, last 24 h${only}`, "–", whyNothing(cover)) : stat(`Arrivals, last 24 h${only}`, arrived),
    none && !present ? stat(`Vehicles present${only}`, "–", whyNothing(cover))
      : present === null ? stat(`Vehicles present${only}`, "–", "Not known: no camera is known to be watching now.") : stat(`Vehicles present${only}`, present, sayPresent(cover)),
    stat(`Typical visit${only}`, summary.dwell_median_s === null ? "–" : `${Math.round(summary.dwell_median_s / 60)} min`)];
  if (summary.provenance.simulated > 0 && summary.source !== "real") cards.forEach((c) => c.append(simBadge()));
  $("#stats").replaceChildren(...cards);
  drawWatched("#watchday", cover);
  drawLineTable("#linestoday", summary, null);
  $("#linesonly").replaceChildren(...(only ? [only] : []), ...(passagesOf(summary).simulated && summary.source !== "real" ? [" ", simBadge()] : []));
}
const drawFeed = (events, nothing) => table($("#feed"), ["Time", "Event", "Zone", "Detail", "Data"],
  events.map((e) => [when(e.timestamp), kindCell(e), e.zone || "", sayEvent(e), dataCell(e.provenance.synthetic)]), nothing);

async function overview() {
  if (me.places) return overviewOfPlaces();
  const n = ++overviewGen;
  const main = Promise.all([
    api("/api/sensors"), api("/api/events?prefix=vision.&limit=40"), api("/api/events?type=sensor.health&limit=300&skip_states=ok,disabled&keep=50"),
    api("/api/events?type=audit.privacy_drop&limit=5"), api(`/api/summary?days=1${zoneArg()}`)]);
  main.catch(() => {});  // awaited below, after the list of problems: that one is shown whatever else fails
  const side = api("/api/sensors/timeline").catch((e) => { rethrowSignedOut(e); return null; });
  side.catch(() => {});
  await refreshAttention(n);
  const strips = await side;
  if (newest("timeline", n)) {
    if (strips) drawTimeline(strips);
    sideCard($("#timeline"), !!strips);
  }
  api("/api/privacy").catch((e) => { rethrowSignedOut(e); return null; }).then((p) => {
    if (!newest("privacy", n)) return;
    if (p) drawPrivacy(p);
    $("#privacycard").hidden = false; sideCard($("#privacy"), !!p);
  }).catch(unlessSignedOut);
  const [sensors, vision, health, audits, firstSummary] = await main;
  // real and simulated data are never added together here: with both, the figures are the real data's, and say so
  const summary = firstSummary.provenance.mixed ? await api(`/api/summary?days=1&source=real${zoneArg()}`) : firstSummary;
  if (!newest("figures", n)) throw new Superseded();  // the newer load speaks for the view
  $("#maintenancetools").hidden = me.role !== "admin" || !Object.keys(sensors).length;
  if (me.role === "admin") drawMaintenanceTools(sensors);
  const list = Object.entries(sensors);
  const only = firstSummary.provenance.mixed ? " (real only)" : "";
  const cover = summary.coverage;
  drawToday(summary, only, [stat("Sensors reporting", `${list.filter(([, s]) => !s.stale).length} of ${list.length}`)]);
  if (me.role === "admin") drawGone(longSilent(cover, sensors, serverNow()));
  table($("#sensors"), ["Sensor", "State", "Last heard", "Reading takes", "Data"], list.map(([id, s]) => {
    return [id, stateCell(s.stale ? "silent" : s.reported_state), when(s.last_seen),
      s.poll_ms == null ? "" : `${s.poll_ms} ms`, dataCell(s.synthetic)];
  }), "No sensor has reported yet.");
  const feed = [...vision, ...health, ...audits].sort((a, b) => b.timestamp.localeCompare(a.timestamp)).slice(0, 50);
  drawFeed(feed, !list.length ? "Nothing is stored yet: no sensor has reported."
    : cover?.state === "watched" ? "Nothing has been seen, and no sensor has reported a problem."
      : "Nothing is stored, but not every camera is known to have been watching.");
  loadState("Overview").part = true;
  if (me.role !== "viewer") {
    const [zones, lines, able] = await Promise.all([api("/api/zones"), api("/api/lines"), api("/api/lines/cameras")]);
    if (newest("zones", n)) {
      mapZones = zones; mapLines = lines; lineCameras = able;
      drawMap();
    }
    const walk = await api("/api/walktests");
    if (newest("walk", n)) drawWalk(walk);
    const counts = await api("/api/countchecks");
    if (newest("counts", n)) drawCounts(counts, zones, lines);
    const home = await api("/api/presence");
    if (newest("presence", n)) {
      $("#presencecard").hidden = !home.length;
      // a sensor that is not reporting knows nothing of now: what it said last is only that
      table($("#presence"), ["Device", "State", "Since"], home.map((p) => {
        const state = p.present ? "home" : "away";
        return [p.ref, p.watching === "watched" ? state : `not known now (last: ${state})`, when(p.since)];
      }), "");
    }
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
        detBoxes = []; detGen++;  // they were those of the picture before
        if (zoneDraft) { refreshDraft(); loadBoxes(mine, gen).catch(unlessSignedOut); }
      };
      img.onerror = () => {  // a frame that cannot be drawn: the older one is out of date too
        URL.revokeObjectURL(url);
        if (mine === session && gen === previewGen) dropPreview();
      };
      img.src = url;
    }
  }
}

// The labels of a chart are text beside the drawing, not in it: the drawing is stretched to the card's width, and on a
// phone its text was squashed with it.
function framed(drawing, above, below) {
  const line = (texts) => { const d = el("div", null, "axis"); d.append(...texts.map((t) => el("span", t))); return d; };
  return [line(above), drawing, line(below)];
}
// `open(day)`: what a click on a day does. One day is in the tab order; arrow keys move, Enter opens. `cover`: what was
// watched, by day; a day that was not watched throughout is striped, one of which nothing is known has a "?" and no bar.
function bars(node, entries, open, cover) {
  if (!entries.length) { node.replaceChildren(el("p", noneStored("arrivals", cover), "muted")); return; }
  const unknown = ([k, v]) => cover && dayMark(cover.days?.[k], v) === "unknown";
  const W = 1000, H = 180, most = Math.max(...entries.filter((e) => !unknown(e)).map(([, v]) => v)), max = Math.max(1, most), w = W / Math.max(1, entries.length);
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "group", "aria-label": "Arrivals per day" });
  const stripes = svg("pattern", { id: "stripes", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" });
  stripes.append(svg("path", { d: "M0 0V6", class: "stripe" })); s.append(stripes);
  const plot = el("div", null, "plot"), used = new Set();
  const today = dayIn(serverNow(), shownZone()), changed = new Set((cover?.changes ?? []).map((c) => dayIn(c.at, shownZone())));
  const over = (i, text, cls) => { const m = el("span", text, cls); m.style.left = `${100 * (i * w + w / 2) / W}%`; m.setAttribute("aria-hidden", "true"); plot.append(m); };
  const held = node.querySelector(".day:focus")?.dataset.day;  // a periodic refresh must not lose the keyboard's place
  const at = entries.findIndex(([k]) => k === held), stop = at >= 0 ? at : entries.length - 1;
  let asked = -1e9;  // where the last "?" stands: days in a row share one, or a phone could not show them
  entries.forEach(([k, v], i) => {
    const t = cover?.days?.[k], seen = cover ? dayMark(t, v) : "", from = cover ? beginsAt(cover, k, shownZone()) : "";
    const mark = seen || (from && "part"), now = k === today, h = (H - 14) * v / max;
    const says = [mark === "unknown" ? "not known" : `${v} arrival${v === 1 ? "" : "s"}${now ? " so far" : ""}`,
      from && `Only the time from ${from} on is counted here`, seen && sayMissing(t), changed.has(k) && "The cameras or their zones changed on this day"].filter(Boolean).join(". ");
    const g = svg("g", { class: `day ${mark}${now ? " today" : ""}`, role: "button", tabindex: i === stop ? 0 : -1, "aria-label": `${k}: ${says}. Open this day` });
    g.dataset.day = k; g.dataset.count = v;
    const r = svg("rect", { x: i * w + 1, y: H - h, width: Math.max(1, w - 2), height: h, class: "bar" });
    // the whole column can be clicked: a quiet day has no bar to hit
    const hit = svg("path", { d: `M${i * w} 0h${w}v${H}h${-w}z`, class: "hit" });
    const label = svg("title", {}); label.textContent = `${k}: ${says}. Open this day`; hit.append(label);
    g.append(r);
    if (mark) g.append(svg("path", { d: `M${i * w} 0h${w}v${H}h${-w}z`, class: "missing" }));
    if (now) g.append(svg("path", { d: `M${i * w} 1h${w}V${H - 1}h${-w}z`, class: "sofar" }));
    g.append(hit); g.onclick = () => open(k); s.append(g);
    if (mark) used.add(mark);
    if (now) used.add("today");
    if (mark === "unknown" && (i - asked) * w >= 45) { over(i, "?", "ask"); asked = i; }
    if (changed.has(k)) { over(i, "▼", "changed"); used.add("changed"); }
  });
  s.onkeydown = (ev) => {
    const days = [...s.querySelectorAll(".day")], i = days.indexOf(ev.target);
    if (i < 0) return;
    if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); open(ev.target.dataset.day); return; }
    const to = { ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: days.length - 1 }[ev.key];
    if (to === undefined) return;
    ev.preventDefault();
    const next = days[Math.max(0, Math.min(days.length - 1, to))];
    ev.target.setAttribute("tabindex", -1); next.setAttribute("tabindex", 0); next.focus();
  };
  plot.prepend(s);
  const legend = el("p", null, "legend muted"), key = { part: "Striped: not watched, not known or not counted here for part of the day.",
    unknown: "?: not known, nobody is known to have been watching.", today: "Outlined: today so far.", changed: "▼: the cameras or their zones changed." };
  legend.append(...Object.keys(key).filter((k) => used.has(k)).map((k) => el("span", key[k], `key ${k}`)));
  node.replaceChildren(...framed(plot, [`most in a day: ${Number.isFinite(most) ? most : "not known"}`], [entries[0][0], entries.at(-1)[0]]), legend);
  if (at >= 0) s.querySelector('.day[tabindex="0"]').focus({ preventScroll: true });
}

// The card of a table of lines (lines.js) is there only if there is a line.
function drawLineTable(id, summary, at) {
  const { head, rows } = lineTable(summary, at);
  if (rows.length) table($(id), head, rows, ""); else $(id).replaceChildren();
  $(`${id}card`).hidden = !rows.length;
}

function drawWeather(wx) {
  table($("#weather"), ["Days", "Count", "Median arrivals"], [["Wet", wx.wet.days, wx.wet.median ?? "–"], ["Dry", wx.dry.days, wx.dry.median ?? "–"]], "");
  $("#weathernote").textContent = wx.enough_data
    ? "An association only: weekdays and season are not accounted for."
    : "Not enough wet and dry days yet to compare (needs 3 of each).";
  if (wx.days_compared !== undefined) {
    const days = (n) => `${n} day${n === 1 ? " was" : "s were"}`;
    $("#weathernote").textContent += ` ${days(wx.days_compared)} compared, ${days(wx.days_left_out)} left out: not watched throughout, or without a rain reading. Today is not counted here.`;
  }
}
// An account with only some places is not told that nothing is stored when that is not known.
const noneStored = (what, cover) => (me.places && nobody(cover) ? whyNothing(cover) : `No ${what} are stored for the last 90 days.`);

async function activity() {
  reportDates();
  const n = ++activityGen, s = await activityData(), query = `source=${s.source}${zoneArg()}`;
  const [progress, digest] = await Promise.all([api(`/api/progress?days=90&${query}`), api(`/api/digest?${query}`)]);
  if (n !== activityGen) throw new Superseded();  // a newer load owns the page; nothing is drawn before everything is here
  const cover = s.coverage;
  drawSource(s);
  drawProgress(progress);
  bars($("#arrivals"), Object.entries(s.arrivals_by_day), (day) => go("History", { day, type: "vision.vehicle.entered",
    ...(s.source === "all" ? {} : { source: s.source }) }), cover);
  drawWatched("#watchperiod", cover);
  const count = (n, t) => (nobody(t) && !n ? "–" : n);
  table($("#weeks"), ["Week", "Arrivals", "Departures", "Watched"], Object.entries(s.arrivals_by_week).reverse().slice(0, 8)
    .map(([w, n]) => { const t = cover?.weeks?.[w]; return [w, count(n, t), count(s.departures_by_week[w] ?? 0, t), sayShare(t) + (t?.over === false ? ", so far" : "")]; }),
  noneStored("arrivals", cover));
  if (s.weather) drawWeather(s.weather);
  // a zone in which nothing was counted is listed too: who knows of it is told whether it was watched
  const zones = cover?.zones, names = [...new Set([...Object.keys(s.zones), ...Object.keys(zones ?? {})])];
  table($("#zones"), zones ? ["Zone", "Visits", "Watched", "Changes"] : ["Zone", "Visits"], names.map((z) => (zones
    ? [z, count(s.zones[z] ?? 0, zones[z]), sayShare(zones[z]), sayZone(cover, z, atNow()) || "none known"] : [z, s.zones[z]])), noneStored("visits", cover));
  drawLineTable("#lines", s, atNow());
  const byWeek = lineWeeks(s);
  if (byWeek.rows.length) table($("#lineweeks"), byWeek.head, byWeek.rows, ""); else $("#lineweeks").replaceChildren();
  const heat = $("#heatmap"), max = Math.max(1, ...s.heatmap.flat());
  heat.replaceChildren();
  const head = el("tr"); head.append(el("th", s.timezone));
  for (let h = 0; h < 24; h++) head.append(el("th", h % 3 ? "" : h));
  heat.append(head);
  ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].forEach((day, i) => {
    const tr = el("tr"); tr.append(el("th", day));
    s.heatmap[i].forEach((v, h) => {
      const t = cover?.hour_of_week?.[i]?.[h], part = !!t && t.watched_s < t.length_s, ask = v === null || (part && !t.watched_s && !v);
      const td = el("td", ask ? "?" : v || "", part ? "part" : "");
      td.title = `${day} ${h}:00, ${ask ? "not known: no time is known in which every camera was watching" : v}${part && !ask ? `, watched for ${duration(t.watched_s)} of ${duration(t.length_s)}` : ""}`;
      td.setAttribute("aria-label", td.title);
      td.style.background = `color-mix(in srgb, var(--accent) ${Math.round(80 * v / max)}%, transparent)`;
      tr.append(td);
    });
    heat.append(tr);
  });
  drawBaseline(s, progress);
  drawDigest(digest);
  const odd = s.anomalies.filter((a) => a.status.startsWith("anomaly_")).reverse();
  const judged = odd.length + s.anomalies.filter((a) => a.status === "normal").length;
  table($("#anomalies"), ["Day", "Arrivals", "Usual", "Verdict"], odd.map((a) => [a.day, a.value, a.baseline, plainName("verdict", a.status)]),
    s.needs_detector ? "Not measured: the camera reports motion only, so no arrivals are counted."
      : !s.anomalies.length ? noneStored("arrivals", cover)
        : !judged ? "Not ready yet: no day can be judged so far. Learning progress above says what is missing."
          : `Nothing unusual in the ${judged} day${judged === 1 ? "" : "s"} judged so far.`);
  const waiting = s.anomalies.filter((a) => a.status === "insufficient_data").length;
  const today = dayIn(serverNow(), shownZone()), left = s.incomplete_days.filter((d) => d !== today);
  $("#coverage").textContent = `${waiting} day(s) are not judged yet: see Learning progress above. ` +
    (left.length ? `Left out, because they were not watched throughout or that is not known: ${sayDays(left, today)}. Today is left out until it is over.`
      : "No day before today is left out for a gap. Today is left out until it is over.");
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

function drawDigest(d) {
  $("#digest").replaceChildren(...d.lines.map((t) => el("li", t)));
  table($("#digestunusual"), ["Hour (local)", "Arrivals", "Expected", "Verdict"],
    d.unusual.map((h) => [h.local, h.count, `${h.expected[0]} to ${h.expected[1]}`, plainName("verdict", h.status)]), "");
  $("#digestunusual").hidden = !d.unusual.length;
  $("#digestrule").textContent = d.rule;
}

// Drawn by time: a stretch without readings is empty, not bridged by a line. `end`: the end of the last 24 hours, in ms.
const DAY_MS = 86400000;
function line(points, end, cover) {
  const W = 1000, H = 180, ys = points.map((p) => p[1]), lo = Math.min(...ys) - 1, hi = Math.max(...ys) + 1;
  const times = points.map((p) => Date.parse(p[0])), step = usualStep(times, cover);
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img" });
  let gaps = 0;
  const d = points.map((p, i) => {
    const x = Math.max(0, W + (times[i] - end) / DAY_MS * W).toFixed(1), y = (H - (p[1] - lo) / (hi - lo) * H).toFixed(1);
    const apart = !i || isGap(times[i - 1], times[i], step, cover);
    if (i && apart) gaps++;
    return `${apart ? "M" : "L"}${x} ${y}${apart ? "h.1" : ""}`;  // a reading on its own is a dot
  }).join("");
  if (isGap(times.at(-1), end, step, cover)) gaps++;
  s.setAttribute("aria-label", `Signal level in the last 24 hours${gaps ? `, with ${gaps} gap${gaps === 1 ? "" : "s"} without readings` : ""}`);
  s.append(svg("path", { d, "vector-effect": "non-scaling-stroke" }));
  return framed(s, [`${hi.toFixed(0)} dBm`], [`${lo.toFixed(0)} dBm`, "last 24 hours, gaps are empty"]);
}

function waterfall(rows, end, cover) {
  const times = rows.map((r) => Date.parse(r[0])), step = usualStep(times, cover), lines = [];
  rows.forEach(([, bins], i) => {  // a time without readings takes the rows it would have had
    lines.push(bins);
    const next = i + 1 < rows.length ? times[i + 1] : end;
    if (isGap(times[i], next, step, cover)) for (let n = Math.min(500, Math.round((next - times[i]) / step)); n > 1; n--) lines.push([]);
  });
  const c = el("canvas"); c.width = rows[0][1].length; c.height = lines.length;
  const lo = rows.reduce((a, r) => Math.min(a, ...r[1]), Infinity), hi = rows.reduce((a, r) => Math.max(a, ...r[1]), -Infinity);
  const ctx = c.getContext("2d"), img = ctx.createImageData(c.width, c.height);
  lines.reverse().forEach((bins, y) => bins.forEach((v, x) => {
    const k = (v - lo) / Math.max(1, hi - lo), i = (y * c.width + x) * 4;
    img.data.set([255 * Math.min(1, 2 * k), 255 * Math.max(0, 2 * k - 1), 255 * Math.max(0, 0.6 - k), 255], i);
  }));
  ctx.putImageData(img, 0, 0);
  return c;
}

async function radio() {
  sweepShow();
  const n = ++rfGen;
  const get = (src) => api(`/api/rf?hours=24&source=${src}`);
  let data = await get(rfSource ?? "all");
  const mixed = data.provenance.real > 0 && data.provenance.simulated > 0;  // radio measurements of both kinds
  if (rfSource === null || (!mixed && rfSource !== "all") || (!rfChosen && mixed && rfSource === "all")) {
    rfSource = mixed ? "real" : "all";
    if (data.source !== rfSource) data = await get(rfSource);
  }
  if (n !== rfGen) throw new Superseded();
  rfDrawn = data.source;
  $("#rfbar").hidden = !mixed; $("#rfpick").value = data.source;
  const box = $("#rf");
  const cards = [], end = data.coverage ? Date.parse(data.coverage.until) : serverNow();
  drawLines("#rfwatched", [...sayCoverage(data.coverage, atNow(), false), ...sayChanges(data.coverage, atNow())]);
  for (const band of new Set([...Object.keys(data.band_power), ...Object.keys(data.spectrum)])) {
    const card = el("div", null, "card"), points = data.band_power[band] || [];
    card.append(coded("h2", "band", band));
    if (points.length) {
      const chart = el("div", null, "chart"); chart.append(...line(points, end, data.coverage));
      const old = Math.max(0, end - Date.parse(points.at(-1)[0])) / 1000;
      card.append(chart, el("p", `Signal level. In the latest reading, ${duration(old)} old, ${Math.round(points.at(-1)[3] * 100)} % of the band was busy.`, old > 900 ? "bad" : "muted"));
    }
    const rows = data.spectrum[band];
    if (rows?.length) card.append(el("p", "Waterfall: signal level across the band, brighter is stronger, newest at the top. Empty where there were no readings.", "muted"), waterfall(rows, end, data.coverage));
    cards.push(card);
  }
  box.replaceChildren(...(cards.length ? cards : [el("p", "No radio readings in the last 24 hours.", "muted")]));
  const sim = data.provenance.simulated, real = data.provenance.real;  // the radio data cannot be filtered: label it
  markHeadings(box, sim > 0 && data.source !== "real");
  $("#rf-source").hidden = !sim;
  $("#rf-source").replaceChildren(...(sim ? [simBadge(), el("span", `${sim} simulated and ${real} real measurement(s) in the last 24 hours.`)] : []));
}

$("#sweepsetquiet").onclick = sweepSetQuiet;
$("#sweepclear").onclick = sweepClear;
$("#tlhours").onchange = () => go("Timeline");
$("#unhours").onchange = () => go("Timeline");
$("#sweepscan").onclick = sweepScan;
$("#sweepstop").onclick = sweepEnd;
$("#sweepradio").onchange = sweepState;
$("#sweepcountry").onchange = sweepState;

$("#rfpick").onchange = async (ev) => {
  rfSource = ev.target.value; rfChosen = true;
  if (!(await load("Radio")) && rfDrawn) rfSource = ev.target.value = rfDrawn;
};

let adminGen = 0, controlsGen = 0, diagnosticGen = 0;
async function admin() {
  if (!me) return;
  const n = ++adminGen;
  clearTimeout(poll);  // this asks for the same, and starts it again
  $("#lab").textContent = me.profile === "lab"
    ? "This is the LAB profile: synthetic and valid real identifier events are accepted."
    : "Production profile. The lab is a separate deployment with its own data.";
  document.querySelectorAll(".admin").forEach((n) => (n.hidden = me.role !== "admin"));
  loadServer();  // by itself: it goes on while the server is away and the rest of this fails
  const [storage, days, adapters, nodes] = await Promise.all([api("/api/storage"), api("/api/retention"), api("/api/adapters"),
    api("/api/nodes")]);
  const [commands, pushes, forgotten] = await Promise.all([api("/api/commands"), api("/api/pushes"),
    api("/api/nodes/forgotten")]);
  const options = await api("/api/sensor-options");  // after the commands: an answered one is then in this list
  const versions = await api("/api/nodes/software");
  if (n !== adminGen) throw new Superseded();
  const nodeData = (id) => {  // simulated if any of the node's sensors is; "real" only when all are known and real
    const mine = adapters.filter((a) => a.node_id === id), sim = mine.filter((a) => a.synthetic).length;
    if (!mine.length) return "unknown";
    const td = el("td"); if (sim) td.append(simBadge()); if (sim < mine.length) td.append(el("span", sim ? " and real" : "real"));
    return td;
  };
  const nodeHead = ["Node", "Last report", "Takes settings from here", "Refused commands", "Events waiting", "Data"];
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
  }), "No node has reported yet.");
  drawForgotten(forgotten);
  const head = ["Node", "Sensor", "Adapter", "Version", "Data", "Hardware", "State"];
  if (me.role === "admin") head.push("");
  table($("#adapters"), head, adapters.map((a) => {
    const off = !a.enabled;
    const row = [a.node_id, a.sensor_id, a.adapter, a.version, dataCell(a.synthetic), a.requires_hardware ? "needed" : "no",
      a.absent ? el("td", "no sensor", "muted") : stateCell(a.state)];
    if (me.role === "admin" && a.absent) row.push("");
    else if (me.role === "admin") {
      const b = el("button", off ? "Enable" : "Disable", off ? "" : "quiet"); b.type = "button";
      b.onclick = () => setAdapter(a, off);
      const td = el("td"); td.append(b); row.push(td);
      if (a.left_off) {  // the node did that by itself (ADR-0031): a person can say that it is to stay so
        const keep = el("button", "Keep off", "quiet"); keep.type = "button";
        keep.onclick = () => setAdapter(a, false);
        td.append(" ", keep);
      }
    }
    return row;
  }), nodes.length ? "No sensor's description is stored: none was sent yet, or it was deleted or has expired. A running node describes its sensors again within an hour, and when it starts."
    : "No node has reported yet, so no sensor is known.");
  drawOptions(options);
  drawVersions(versions);
  drawCommandTables(nodes, commands, pushes);
  clearTimeout(poll);
  pendingShown = pendingKey(commands);
  switchShown = switchKey(versions);
  if (pendingShown || switchShown) poll = setTimeout(pollPending, 3000);
  const mb = (n) => `${(n / 1e6).toFixed(1)} MB`;
  const low = storage.free_disk_bytes !== null && storage.free_disk_bytes < storage.free_warn_bytes;
  table($("#storage"), ["Stored", "Amount"], [["Software version", storage.version ?? "unknown"], ["Database, in use", mb(storage.used_bytes)],
    ...(storage.reusable_bytes === null ? [] : [["Freed by deletions, for new events", mb(storage.reusable_bytes)], ["Database file", mb(storage.database_bytes)]]),
    ...(storage.free_disk_bytes === null ? [] : [["Free on the server's disk", el("td", `${mb(storage.free_disk_bytes)}${low ? " (low)" : ""}`, low ? "bad" : "")]]),
    ...Object.entries(storage.events_by_type).map(([k, n]) => [coded("td", "event", k), n.toLocaleString("en-GB")])], "");
  if (storage.used_bytes > storage.warn_bytes) {
    $("#storage").append(el("caption", `Over the ${(storage.warn_bytes / 1e6).toFixed(0)} MB warning size. ${me.role === "admin" ? "Keep data for less time below." : "An admin can keep data for less time."}`, "bad"));
  }
  const form = $("#retention");
  if (!form.contains(document.activeElement)) {
    form.replaceChildren(...Object.entries(days).map(([k, v]) => {
      const l = el(me.role === "admin" ? "label" : "p"), name = coded("span", "category", k);
      if (me.role !== "admin") { l.append(name, `: ${v} day${v === 1 ? "" : "s"}`); return l; }
      const i = el("input");
      Object.assign(i, { type: "number", min: k === "audit" ? 30 : 1, max: 3650, name: k, defaultValue: v, required: true });
      l.append(name, i); return l;
    }));
    if (me.role === "admin") form.append(el("button", "Save"));
  }
  loadState("Admin").part = true;
  if (me.role !== "admin") return;
  await drawPrivacyControls();
  await loadAccounts();
  await loadTokens();
  await loadAudit();
  if (n !== adminGen) throw new Superseded();
}

// Forgetting hides a silent node until it sends something again (ADR-0024). The broker login is not touched.
async function forgetNode(node) {
  if (!confirm(`Forget ${node}? It leaves the node lists until it sends something again. Stored events are kept, and its broker login still works: to revoke that, run scripts/init_secrets.py <secrets> --revoke ${node}.`)) return;
  await changeForgotten("/api/nodes/forget", node);
}
async function showDiagnostic(node) {
  const box = $("#diagnostic"), n = ++diagnosticGen;
  $("#nodemsg").textContent = "";
  try {
    const d = await api(`/api/nodes/${encodeURIComponent(node)}/diagnostic`);
    if (n !== diagnosticGen) return;  // another node was asked about since
    const ul = el("ul");
    d.lines.forEach((l) => ul.append(el("li", timesIn(l.text, shownZone()))));
    box.replaceChildren(el("h3", `What core can see about ${d.node}`), ul);
  } catch (e) { rethrowSignedOut(e); if (n === diagnosticGen) $("#nodemsg").textContent = `Could not look at ${node}: ${e.message}`; }
}
async function changeForgotten(path, node) {
  const msg = $("#nodemsg");
  msg.textContent = "";
  try { await api(path, { method: "POST", body: JSON.stringify({ node }) }); attentionShown = null; await load("Admin"); }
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
  }), "");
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
    ...Object.entries(s.zones || {}).map(([k, v]) => `${k}: zones ${v.map((z) => z.name).join(", ")}`),
    ...Object.entries(s.lines || {}).map(([k, v]) => `${k}: ${v.length ? `lines ${v.map((l) => l.name).join(", ")}` : "no lines"}`),
    ...Object.entries(s.options || {}).map(([k, v]) => `${k}: use ${v}`),
    ...(s.release ? [`version ${s.release.from} to ${s.release.to}`] : [])].join("; ");
  const resultClass = (r) => (r === "applied" ? "good" : ["no_answer", "replaced"].includes(r) ? "muted" : "bad");
  const detail = (c) => pendingText(c) || (c.reason ? `${c.result_text} (${c.reason.replaceAll("_", " ")})` : c.result_text);
  table($("#pushresults"), ["Node", "Last settings change", "Result"], pushes.map((p) => [p.node_id, when(p.issued),
    el("td", detail(commands.find((c) => c.node_id === p.node_id && c.seq === p.seq) || { ...p, state: "" }), resultClass(p.result))]), "No settings have been sent to a node.");
  const head2 = ["Time", "Node", "By", "Change", "Result"];
  if (me.role === "admin") head2.push("");
  table($("#commands"), head2, commands.map((c) => {
    const row = [when(c.issued), c.node_id, c.actor, (c.reverts ? `revert of ${c.reverts}: ` : "") + change(c.settings),
      el("td", detail(c), resultClass(c.result))];
    if (me.role === "admin") {
      const td = el("td");
      if (c.revertable) {
        const b = el("button", "Revert", "quiet"); b.type = "button"; b.onclick = () => revertPush(c); td.append(b);
      } else if (c.result === "applied" && c.settings.release) td.append(el("span", "The switch began. How it ended, and the way back, is under Versions.", "muted"));
      else if (c.result === "applied" && c.no_previous) td.append(el("span", "No Revert: it was not known what this replaced.", "muted"));
      row.push(td);
    }
    return row;
  }), "No settings have been sent to a node.");
}

// While a command waits for its node, ask only for the commands, pushes and nodes (not the storage, adapters, privacy
// and audit that admin() reads). When none is pending any more, the whole view is loaded again.
// The same while a node switches its version: "applied" only says that it began.
let pendingShown = "", switchShown = "";
const switchKey = (v) => v.nodes.filter((x) => x.last_switch === "trying").map((x) => x.node_id).join();
const pendingKey = (commands) => commands.filter((c) => c.state === "pending").map((c) => `${c.node_id} ${c.seq}`).sort().join();
async function pollPending() {
  if (tab !== "Admin" || !me) return;
  const mine = session, n = adminGen;
  try {
    const [commands, pushes, nodes, versions] = await Promise.all([api("/api/commands"), api("/api/pushes"), api("/api/nodes"),
      switchShown ? api("/api/nodes/software") : null]);
    // a tab click, a sign-out or a newer load of the view came while the requests ran
    if (tab !== "Admin" || !me || mine !== session || n !== adminGen) return;
    // one was answered: the rest of the view shows what it changed
    if (pendingKey(commands) !== pendingShown || versions && switchKey(versions) !== switchShown) { await load("Admin"); return; }
    drawCommandTables(nodes, commands, pushes);
    clearTimeout(poll);
    poll = setTimeout(pollPending, 3000);
  } catch (e) { if (!(e instanceof SignedOut) && tab === "Admin" && n === adminGen) answering(e.message); }  // the poll stops; the view says so
}

async function revertPush(c) {
  let seen;
  try { seen = await sayPutBack(c); } catch (e) { if (!(e instanceof SignedOut)) $("#cmdmsg").textContent = e.message; return; }
  if (!confirm(`Put back what ${c.node_id} had before change ${c.seq}? This sends a new command; it does not repeat the old one.${seen}`)) return;
  const send = (more) => api(`/api/nodes/${encodeURIComponent(c.node_id)}/settings/revert`, { method: "POST",
    body: JSON.stringify({ seq: c.seq, ...more }) });
  const sent = (out) => { $("#cmdmsg").textContent = `Revert sent (command ${out.seq}); waiting for the node.`; load("Admin"); };
  try { sent(await send({})); }
  catch (e) {
    if (e instanceof SignedOut) return;
    if (e.status === 403 && c.settings.options) { askFirst(`Put back what ${c.node_id} had?`, "This starts a real sensor.", "Put it back", true, send, sent); return; }
    $("#cmdmsg").textContent = e.message;
    load("Admin");
  }
}

async function setAdapter(a, enable) {
  if (enable && !confirm(`Enable ${a.sensor_id} on ${a.node_id}? It starts collecting as soon as the node receives the command.`)) return;
  try {
    const out = await api(`/api/nodes/${encodeURIComponent(a.node_id)}/settings`, { method: "POST",
      body: JSON.stringify({ adapters: { [a.sensor_id]: { enabled: enable } } }) });
    $("#cmdmsg").textContent = sentText(out);
  } catch (e) { if (!(e instanceof SignedOut)) $("#cmdmsg").textContent = e.message; }
  load("Admin");
}

function drawPrivacy(p) {
  $("#privacy").replaceChildren(...p.items.map((i) => el("li", timesIn(i.text, shownZone()))));
  $("#privacycard").hidden = false;
}

async function drawPrivacyControls() {
  const n = ++controlsGen;
  const [p, c] = await Promise.all([api("/api/privacy"), api("/api/privacy/consents")]);
  if (n !== controlsGen) return;  // asked for again since, by a load or after a change
  const pick = $("#levelpick");
  if (!$("#levelform").contains(document.activeElement)) {
    pick.replaceChildren(...p.levels.map((l) => Object.assign(el("option", plainName("level", l)), { value: l })));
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
  table($("#consents"), ["Node", "Sensor", "Consent", ""], rows, "No sensor here needs a consent deadline.");
  $("#consents").querySelectorAll("tr:has(td)").forEach((tr) => {
    const sel = tr.querySelector("select"), cells = tr.querySelectorAll("td");
    const v = cells.length >= 2 && chosen.get(`${cells[0].textContent}\u0000${cells[1].textContent}`);
    if (sel && v && [...sel.options].some((o) => o.value === v)) sel.value = v;
  });
}

const consentsFailed = (e) => { if (!(e instanceof SignedOut)) $("#consentmsg").textContent = `Could not load the deadlines again: ${e.message}`; };
function consentButtons(days, r, label) {
  const td = el("td"), sel = el("select");
  sel.setAttribute("aria-label", `Days of consent for ${r.sensor_id}`);
  days.forEach((d) => sel.append(Object.assign(el("option", `${d} days`), { value: d })));
  const b = el("button", label); b.type = "button";
  b.onclick = async () => {
    try {
      const out = await api("/api/privacy/consent", { method: "POST",
        body: JSON.stringify({ node_id: r.node_id, sensor_id: r.sensor_id, days: Number(sel.value) }) });
      $("#consentmsg").textContent = `Consent for ${r.sensor_id} on ${r.node_id} now ends ${when(out.ends)}.`;
    } catch (e) { if (!(e instanceof SignedOut)) $("#consentmsg").textContent = e.message; }
    drawPrivacyControls().catch(consentsFailed);
  };
  td.append(sel, b);
  if (r.state) {
    const x = el("button", "Remove deadline", "quiet"); x.type = "button";
    x.onclick = async () => {
      if (!confirm(`Remove the consent deadline for ${r.sensor_id} on ${r.node_id}? Collection then carries on with no end date.`)) return;
      try { await api("/api/privacy/consent/clear", { method: "POST", body: JSON.stringify({ node_id: r.node_id, sensor_id: r.sensor_id }) }); $("#consentmsg").textContent = `Deadline for ${r.sensor_id} on ${r.node_id} removed.`; }
      catch (e) { if (!(e instanceof SignedOut)) $("#consentmsg").textContent = e.message; }
      drawPrivacyControls().catch(consentsFailed);
    };
    td.append(x);
  }
  return td;
}

let forgetPlan = null;  // what the last count said: the exact request that Forget will confirm
// The dates of a form are days of the time zone shown; the server says when they start.
async function instants(since, until, zone = zoneArg()) {
  const q = new URLSearchParams();
  if (since) q.set("since", since);
  if (until) q.set("until", until);
  return api(`/api/range?${q}${zone}`);
}
async function forgetBody() {
  const f = $("#forgetform"), v = (n) => f[n].value.trim();
  const body = {};
  if (v("forget_since") || v("forget_until")) {
    const r = await instants(v("forget_since"), v("forget_until"));
    if (r.since) body.since = r.since;
    if (r.until) body.until = r.until;
  }
  if (v("sensor")) body.sensor = v("sensor");
  if (v("zone")) body.zone = v("zone");
  return body;
}
let forgetGen = 0;  // a count that was asked for before the form or its time zone changed must not arm Forget
function forgetReset() { forgetPlan = null; forgetGen++; $("#forgetgo").disabled = true; }
const forgetChanged = () => { forgetReset(); $("#forgetmsg").textContent = ""; };
function forgetWhat({ since, until, sensor, zone }) {  // the request itself in words, not what the form says by now
  const period = since && until ? `from ${when(since)} up to ${when(until)}` : since ? `from ${when(since)} on`
    : until ? `up to ${when(until)}` : "of any time";
  return [period, sensor && `sensor ${sensor}`, zone && `zone ${zone}`].filter(Boolean).join(", ");
}

// The journal is opt-in and never uses local storage. Clear both its text and the file selection on handover.
const journeyActions = {
  start: "Start journey", end: "End journey", pause: "Pause", resume: "Resume",
  mark: "Mark incident", nearby: "Nearby scan", travel: "Phone reported travel", distress: "Urgent mark"
};
let journeyGeneration = 0, journeyWriting = false;
let uncertainReport = null, retryExpiry;
const RETRY_MS = 5 * 60 * 1000;
function expireRetry() {
  pendingReport(null);
  $("#journeymessage").textContent = "Retry expired. Check the timeline before marking again.";
}
function pendingReport(report) {
  clearTimeout(retryExpiry);
  uncertainReport = report;
  if (report) retryExpiry = setTimeout(expireRetry, Math.max(0, RETRY_MS - (Date.now() - report.at)));
  $("#journeyuncertain").hidden = !report;
  for (const b of document.querySelectorAll("#journeybuttons button")) b.disabled = !!report || journeyWriting;
  if (report) $("#journeymessage").textContent = "Save unconfirmed. Retry this report within five minutes or dismiss the retry.";
  $("#journeyimport").disabled = !!report;
}
function forgetJourney() {
  pendingReport(null);
  ++journeyGeneration;
  journeyWriting = false;
  for (const name of ["buttons", "state", "review", "rows", "message", "gps", "coverage", "stats"]) $("#journey" + name).replaceChildren();
  $("#journeyhelp").open = false;
  $("#journeyfile").value = "";
  $("#journeyimport").disabled = false;
  $("#journeyfile").closest("details").open = false;
}
function drawJourney(data) {
  $("#journeystate").textContent = { idle: "No journey open", active: "Journey active", paused: "Journey paused" }[data.state];
  if (data.state !== "idle") $("#journeystate").textContent += " · " + { routine: "Routine", review: "Review requested", urgent: "Urgent mark" }[data.urgency];
  const modes = { stationary: "No confirmed movement", moving: "Moving", pedestrian: "Possible walking",
    vehicular: "Possible vehicle travel", stopped: "Stopped", parked: "Possible parking" };
  const gps = data.gps;
  $("#journeygps").textContent = data.state === "paused" ? "Journey GPS paused."
    : !gps.armed ? "Automatic start suspended."
    : gps.mode ? "GPS at " + when(gps.last_fix) + " · " + modes[gps.mode] : "No recent journey GPS fix.";
  $("#journeycoverage").replaceChildren(...gps.coverage.slice().reverse().map(span =>
    el("li", when(span.since) + " – " + when(span.until) + " · " + modes[span.mode] + " · segment " + span.segment)));
  const controls = ["mark", ...data.controls, "nearby", "travel", "distress"];
  const container = $("#journeybuttons");
  const focused = container.contains(document.activeElement);
  for (const old of [...container.children]) if (!controls.includes(old.dataset.action)) old.remove();
  controls.forEach((action, i) => {
    let button = container.children[i];
    if (button?.dataset.action !== action) {
      button = el("button", journeyActions[action], action === "mark" ? "" : "quiet");
      button.dataset.action = action;
      button.type = "button";
      container.insertBefore(button, container.children[i] || null);
    }
    button.disabled = !!uncertainReport || journeyWriting;
    button.onclick = () => saveJourney(action, data.revision);
  });
  if (focused && !container.contains(document.activeElement)) container.firstElementChild.focus();
  const reasons = [];
  if (data.reasons.includes("owner_marks_in_separate_segments")) reasons.push("You marked concerns in separate journey segments.");
  if (data.history_reasons.includes("explicit_distress")) reasons.push("An urgent mark was saved.");
  if (data.history_reasons.includes("phone_reported_travel")) reasons.push("A phone warning reported travel with you.");
  $("#journeyreview").textContent = reasons.join(" ") || "No urgent marks or travel warnings recorded in this period.";
  const counts = [["Incident marks", "mark"], ["Urgent marks", "distress"],
    ["Phone travel reports", "travel"], ["Nearby scans", "nearby"]];
  $("#journeystats").replaceChildren(...counts.map(([label, action]) => {
    const item = el("div", label);
    item.append(el("strong", String(data.entries.filter(entry => entry.action === action).length)));
    return item;
  }));
  $("#journeyrows").replaceChildren(...data.entries.slice().reverse().map(entry =>
    el("li", when(entry.at) + " · " + journeyActions[entry.action] + (entry.imported ? " · imported" : "")
      + (entry.segment ? " · segment " + entry.segment : "")
      + (entry.separate_marks ? " · concerns marked in different segments" : ""))));
}
async function currentJourney() {
  if (journeyWriting) throw new Superseded();
  const generation = ++journeyGeneration;
  try {
    const data = await api("/api/journey");
    if (generation !== journeyGeneration) throw new Superseded();
    drawJourney(data);
  } catch (error) {
    if (generation !== journeyGeneration) throw new Superseded();
    // Clear private history on failed reads. Keep only a short-lived retry through network loss.
    const retry = !error.status || error.status >= 500 ? uncertainReport : null;
    forgetJourney();
    if (retry) pendingReport(retry);
    throw error;
  }
}
$("#journeydiscard").onclick = () => {
  pendingReport(null);
  $("#journeymessage").textContent = "Retry dismissed. Check the timeline before marking again.";
};
$("#journeyretry").onclick = () => {
  if (!uncertainReport) return;
  if (Date.now() - uncertainReport.at >= RETRY_MS || Date.now() < uncertainReport.at) {
    expireRetry();
    return;
  }
  saveJourney(uncertainReport.command.action, null, uncertainReport);
};
async function saveJourney(action, revision, retry = null) {
  if (uncertainReport && !retry) return;
  if (journeyWriting || !me?.journey) return;
  const generation = ++journeyGeneration;
  journeyWriting = true;
  const lock = on => {
    document.querySelectorAll("#journeybuttons button").forEach(b => b.disabled = on || !!uncertainReport);
    document.querySelectorAll("#journeyuncertain button").forEach(b => b.disabled = on);
    $("#journeyimport").disabled = on || !!uncertainReport;
  };
  lock(true);
  const message = $("#journeymessage");
  let sent = false, command;
  const attempted = Date.now();
  message.textContent = "Saving…";
  try {
    if (action === "import") {
      const file = $("#journeyfile").files[0];
      if (!file || file.size > 16384) throw new LoadError("Choose a report file up to 16 KiB.");
      command = JSON.parse(await file.text());
      if (!Array.isArray(command?.reports) || Object.keys(command).length !== 1) throw new LoadError("Invalid report file.");
    } else {
      command = retry?.command || { id: crypto.randomUUID(), action };
      if (["start", "pause", "resume", "end"].includes(action)) command.revision = revision;
    }
    if (generation !== journeyGeneration) return;
    sent = true;
    const data = await api("/api/journey", { method: "POST", body: JSON.stringify(command), limit: ANSWER_MS });
    if (generation !== journeyGeneration) return;
    pendingReport(null);
    drawJourney(data);
    $("#journeyfile").value = "";
    message.textContent = action === "import"
      ? `Saved ${data.saved}, already present ${data.duplicates}, expired ${data.expired}.`
      : data.duplicates ? "Already saved in your private journal." : "Saved in your private journal.";
  } catch (error) {
    if (generation !== journeyGeneration) return;
    if (error.status === 403 || error.status === 404) {
      forgetJourney();
      message.textContent = "Save refused. Private journal access is unavailable.";
      return;
    }
    if (sent && (!error.status || error.status >= 500) && command.id && !("revision" in command)) {
      pendingReport(retry || { command, at: attempted });
      return;
    }
    message.textContent = error instanceof LoadError && (error.status < 500 || !error.status && action === "import" && !sent) ? error.message
      : error instanceof SyntaxError ? "Invalid report file." : "Save unconfirmed. Refresh to check before retrying.";
  } finally {
    if (generation === journeyGeneration) { journeyWriting = false; lock(false); }
  }
}
$("#journeyimport").onclick = () => saveJourney("import");

// Both workspaces query the same synthetic history. Keep review details out of addresses and storage.
const macroForm = $("#patternsform"), tacticalForm = $("#tacticalform");
let reviewGeneration = 0;
function clearReviews() {
  reviewGeneration++;
  macroForm.reset(); tacticalForm.reset();
  $("#patternsout").replaceChildren(); $("#tacticalout").replaceChildren();
}
function reviewCard(parent, heading) {
  const card = el("article", null, "card");
  card.append(el("h2", heading)); parent.append(card);
  return card;
}
function evidence(card, title, lines) {
  const details = el("details");
  details.append(el("summary", title));
  for (const line of lines) details.append(el("p", line));
  card.append(details);
}
function reviewAssociations(parent, data) {
  const card = reviewCard(parent, data.status);
  if (!data.estimates.length && !data.incomplete.length) {
    card.append(el("p", "No association estimate is available for this window.")); return;
  }
  const pct = x => (100 * x).toFixed(1) + "%";
  card.append(el("p", data.limitations + " These estimates cannot establish identity or intent."));
  for (const a of data.estimates) {
    evidence(card, a.cohort + " · same " + a.kind + " estimate " + pct(a.probability), [
      a.selectors.join(" + ") + " · prior " + pct(a.prior) + " · uncertainty range " + a.uncertainty_range.map(pct).join(" – "),
      "With 1% and 10% priors: " + a.sensitivity.map(pct).join(" and "),
      ...a.history.map(h => h.timestamp + " · " + h.reason + " · log odds change " + h.log_odds_delta +
        " → " + pct(h.probability) + " · lag " + h.lag_s + " s · direction " + (h.direction || "unknown") +
        " · separation (m) " + (h.distance_m ?? "unknown") + " · GPS age (s) " + h.fixes.map(f => f?.age_s ?? "unknown").join(", ") +
        " · sources " + h.sources.map(s => s.sensor_id + " / " + s.event_id).join(", "))
    ]);
  }
  for (const row of data.incomplete) card.append(el("p", row.timestamp + " · " + row.reason + " · " + (row.kinds || []).join(", ")));
}
function reviewPatterns(parent, data) {
  const card = reviewCard(parent, "Recurring observations");
  if (!data.patterns.length) card.append(el("p", "No recurrence in this selection."));
  for (const p of data.patterns) {
    evidence(card, p.label + " · " + p.observation_count + " observations", [p.claim,
      ...p.observations.map((o, i) => {
        const link = p.links[i - 1];
        return o.timestamp + " · " + o.node_id + " · " + (o.zone || "zone unknown") +
          (link ? " · " + link.seconds + " s later · " + (link.distance_m == null ? "distance unavailable" : link.distance_m + " m") +
            " · " + (link.direction || "direction unavailable") + (link.ambiguous ? " · possibly one visit" : "") : "") +
          " · " + o.event_ids.join(", ");
      })]);
  }
}
function comparePatterns(parent, data, params) {
  const card = reviewCard(parent, "Patterns · synthetic data");
  card.append(el("p", data.since + " to " + data.until + " · grouped in " + data.timezone + " · " +
    (data.node || "all nodes") + " · " + data.category, "muted"));
  const summary = r => r.patterns + " patterns · " + r.gps_node_hours + " GPS node-hours · " + r.gaps + " gaps" +
    (r.person_episodes == null ? "" : " · " + r.person_episodes + " person episodes (" + (r.person_episodes_per_hour ?? "unavailable") + " per hour)") +
    (r.selector_observations == null ? "" : " · " + r.selector_observations + " selectors (" + (r.selector_observations_per_hour ?? "unavailable") + " per hour)");
  card.append(el("p", "Selected · " + summary(data.current)), el("p", "Previous equal period · " + summary(data.previous), "muted"));
  if (!data.groups.length) card.append(el("p", "No synthetic events. Try a different period or node."));
  const max = Math.max(1, ...data.groups.map(g => g.patterns));
  for (const g of data.groups) {
    const row = el("div", null, "trend"), bar = el("meter");
    bar.max = max; bar.value = g.patterns; bar.setAttribute("aria-label", g.bucket + " patterns");
    row.append(el("strong", g.bucket), bar, el("span", summary(g))); card.append(row);
  }
  card.append(el("p", "Each group counts its own recurrences. Rates use GPS coverage. Empty periods may have no coverage.", "muted"));
  for (const fmt of ["csv", "json"]) {
    const link = el("a", "Export " + fmt.toUpperCase());
    link.href = "/api/fusion/macro/export?" + params + "&fmt=" + fmt;
    card.append(link, document.createTextNode("   "));
  }
  const b = el("button", "Review last selected day", "quiet");
  b.onclick = () => {
    tacticalForm.end.value = dayIn(Date.parse(data.until) - 1, shownZone());
    tacticalForm.hours.value = ""; tacticalForm.site.value = data.node || ""; go("Tactical");
  };
  card.append(b);
}
function tacticalFindings(parent, data, day, site) {
  const t = data.tactical, card = reviewCard(parent, t.question + " · synthetic review");
  card.classList.add("fieldhero");
  card.append(el("p", t.answer));
  const stats = el("div", undefined, "stats fieldstats");
  for (const [name,count] of [["Findings", t.findings.length], ["Recurring patterns", data.patterns.length],
                             ["GPS gaps", data.coverage.gaps.length]]) {
    const item = el("div", name);
    item.append(el("strong", String(count)));
    stats.append(item);
  }
  card.append(stats);
  if (!data.coverage.covered_node_hours) card.append(el("p", "GPS coverage unavailable. Missing observations are possible."));
  else if (data.coverage.gaps.length) card.append(el("p", "Coverage is partial. Inspect the gaps in the timeline."));
  for (const finding of t.findings) evidence(card, finding.text, [finding.uncertainty, finding.citations.join(", ")]);
  card.append(el("h3", "Other explanations"), el("p", t.alternative_explanations.join(" · ")), el("p", t.uncertainty.join(" ")));
  const timeline = data.patterns.flatMap(p => p.observations.map(o => ({
    at: o.timestamp, label: p.label, node: o.node_id, ids: o.event_ids
  })));
  for (const g of data.coverage.gaps) timeline.push({at: g.start, node: g.node_id,
    label: "GPS gap through " + g.end, ids: g.event_ids});
  for (const a of data.associations.estimates) {
    for (const h of a.history) timeline.push({at: h.timestamp, node: h.sources[0].node_id,
      label: a.cohort + " · " + h.reason, ids: h.sources.map(s => s.event_id)});
  }
  if (timeline.length) {
    timeline.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
    evidence(card, "Evidence timeline · UTC", timeline.map(item =>
      item.at + " · " + item.node + " · " + item.label + " · " + item.ids.join(", ")));
  }
  const b = el("button", "Compare the last seven days");
  b.onclick = () => {
    macroForm.end.value = day; macroForm.start.value = addDays(day, -6);
    macroForm.site.value = site; macroForm.category.value = "all"; go("Patterns");
  };
  card.append(b);
}
async function reviewWindow(macro) {
  const gen = ++reviewGeneration, form = macro ? macroForm : tacticalForm;
  const out = macro ? $("#patternsout") : $("#tacticalout"), zone = shownZone(), today = dayIn(serverNow(), zone);
  if (!form.end.value) form.end.value = today;
  if (macro && !form.start.value) form.start.value = addDays(form.end.value, -6);
  const site = form.site.value.trim(), day = form.end.value, params = new URLSearchParams({tz: zone});
  if (site) params.set("node", site);
  if (macro) {
    params.set("category", form.category.value); params.set("group", form.group.value);
    const dates = await api("/api/range?" + new URLSearchParams({tz: zone, since: form.start.value, until: addDays(day, 1)}));
    params.set("since", dates.since); params.set("until", dates.until);
  } else if (form.hours.value) {
    const now = serverNow();
    params.set("since", new Date(now - Number(form.hours.value) * 3600000).toISOString());
    params.set("until", new Date(now).toISOString());
  } else params.set("day", day);
  if (gen !== reviewGeneration) return;
  const data = await api("/api/fusion/" + (macro ? "macro" : "tactical") + "?" + params);
  if (gen !== reviewGeneration) return;
  out.replaceChildren();
  if (macro) comparePatterns(out, data, params);
  else tacticalFindings(out, data, form.hours.value ? today : day, site);
  const coverage = reviewCard(out, "GPS coverage");
  coverage.append(el("p", data.coverage.covered_node_hours + " node-hours · " + data.coverage.gaps.length + " gaps · " + data.coverage.changes.length + " changes"));
  if (!data.coverage.covered_node_hours) coverage.append(el("p", "No measured coverage. Observations may be missing."));
  if (data.coverage.changes.length) evidence(coverage, "Coverage changes",
    data.coverage.changes.map(c => c.at + " · " + c.node_id + " · " + c.state.replaceAll("_", " ")));
  for (const g of data.coverage.gaps) coverage.append(el("p", g.node_id + " · " + g.start + " – " + g.end + " · " + g.reason));
  reviewPatterns(out, data);
  if (data.category !== "enrolled") reviewAssociations(out, data.associations);
}
macroForm.onsubmit = e => { e.preventDefault(); load("Patterns"); };
tacticalForm.onsubmit = e => { e.preventDefault(); load("Tactical"); };

const TABS = { Overview: overview, Journey: currentJourney, Activity: activity, History: eventHistory, Patterns: () => reviewWindow(true), Tactical: () => reviewWindow(false), Timeline: () => Promise.all([periodTimeline(), unrecognizedSeen()]), Radio: radio, Admin: admin };
// Overview shows what is happening now; Activity and Radio show hourly and daily quantities, a minute is enough. A list
// being read (History) and forms being filled in (Admin) are not replaced under the reader: they have a button.
const REFRESH_MS = { Journey: 10000, Overview: 10000, Activity: 60000, Timeline: 60000, Radio: 60000 };

// Admin holds nothing a viewer may see or do, so a viewer has no such view.
const views = () => Object.keys(TABS).filter((v) => ["Patterns", "Tactical"].includes(v) ? me.role === "admin" : v === "Journey" ? !!me.journey : (me.places ? ["Overview", "Activity", "History"].includes(v) : (v !== "Admin" && v !== "Timeline") || me.role !== "viewer"));

// ---- how current a view is ---------------------------------------------------------------------------------------
// Each view keeps the time of its last good load. A failed one says so, with that time and a retry, and what the view
// still shows is marked as old; a view that never loaded shows no empty cards.
let loadStates = {};
// started, done: numbers of the latest load begun and finished; part: some of the view is drawn; quiet: the error is
// from the check that the server answers, not from a load
const loadState = (view) => (loadStates[view] ??= { started: 0, done: 0, at: null, error: null, part: false, quiet: false });

function drawLoadState() {
  const v = loadState(tab), section = $(`section[data-tab=${tab}]`), has = v.at !== null || v.part;
  const put = (s, text) => { if ($(s).textContent !== text) $(s).textContent = text; };  // an alert is read out when set
  $("#loadstate").hidden = !me;
  section.classList.toggle("stale", !!v.error && has);
  section.classList.toggle("unloaded", !!v.error && !has);
  put("#loadedat", v.error ? "" : v.at === null ? "Loading…" : `Updated ${when(v.at)}`);
  put("#loaderror", !v.error ? "" : `Could not load this view: ${v.error}. ` + (v.at !== null
    ? `What it shows is old: it was last updated ${when(v.at)}.` : v.part ? "Only part of it is shown, and it may be out of date."
      : "It has not been loaded yet, so there is nothing to show."));
  put("#reload", v.error ? "Retry" : "Refresh");
}

// Draws a view and records how that went. False only if this was the latest load of the view and it failed.
async function load(view) {
  const v = loadState(view), n = ++v.started, mine = session;
  let error = null;
  try { await TABS[view](); }
  catch (e) {
    if (e instanceof SignedOut || e instanceof Superseded) return true;
    error = e;
  }
  if (mine !== session) return true;
  if (n > v.done) {  // else a later load has finished already and speaks for the view
    Object.assign(v, { done: n, error: error && error.message, quiet: false }, error ? {} : { at: serverNow() });
    if (view === tab) drawLoadState();
  }
  if (error && !(error instanceof LoadError)) setTimeout(() => { throw error; });  // a fault in this page: not hidden
  return !error || n !== v.started;
}
$("#reload").onclick = () => load(tab);

// The minute-by-minute request tells a view without a timer of its own whether the server still answers.
function answering(problem) {
  const v = loadState(tab);
  if (tab in REFRESH_MS || !me) return;
  if (problem && !v.error && v.at !== null) Object.assign(v, { error: problem, quiet: true });
  else if (!problem && v.quiet) {
    Object.assign(v, { error: null, quiet: false });
    if (tab === "Admin") load(tab);  // its poll for a waiting command may have stopped meanwhile
  }
  drawLoadState();
}

async function show(name) {
  const mine = ++shown;
  if (tab === "Journey" && name !== tab) forgetJourney();
  tab = name;
  if (name !== "Admin") leaveTokens();
  refreshFirstRun();
  clearInterval(timer);
  clearTimeout(poll);
  document.querySelectorAll("section[data-tab]").forEach((s) => (s.hidden = s.dataset.tab !== name));
  document.querySelectorAll("#tabs button").forEach((b) => b.setAttribute("aria-current", b.textContent === name ? "page" : "false"));
  drawLoadState();
  await load(name);
  if (mine !== shown) return;  // a later click or sign-in owns the refresh timer
  if (name in REFRESH_MS) timer = setInterval(() => { if (!countHides()) load(tab); }, REFRESH_MS[name]);  // also after a failure: it recovers by itself
}

// ---- addresses ---------------------------------------------------------------------------------------------------
// The view and its filters are in the address, so reload, back and bookmarks work. Every address this page makes
// carries the number of the sign-in that made it. The browser keeps old addresses after a sign-out, and they say what
// was looked at: one from another sign-in is not followed but replaced. A bookmark has no number and is followed.
let signIn = null, kept = {};  // kept: the filters of History, while another tab is looked at
const SIGN_IN_KEY = "signalweave-signin";
function startSignIn(user) {
  const who = `${user.name} ${user.role}`;
  let held = null;
  try { held = JSON.parse(sessionStorage.getItem(SIGN_IN_KEY)); } catch { /* storage is switched off: a reload is then a new sign-in */ }
  signIn = held?.who === who ? held.id : [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16)).join("-");
  try { sessionStorage.setItem(SIGN_IN_KEY, JSON.stringify({ who, id: signIn })); } catch { /* as above */ }
  $("#tzpick").replaceChildren(...[["", user.timezone], ["UTC", "UTC"]].map(([v, t]) => Object.assign(el("option", t), { value: v })));
  $("#tzbox").hidden = user.timezone === "UTC";
}
const foreign = () => !!history.state?.signIn && history.state.signIn !== signIn;
const cleanAddress = () => history.replaceState(null, "", location.pathname);
function setUtc(on) {
  const utc = on && me.timezone !== "UTC";
  if (utc !== utcTimes) forgetChanged();  // its dates now mean another period than the one that was counted
  const rezoned = utc !== utcTimes;
  utcTimes = utc;
  $("#tzpick").value = utcTimes ? "UTC" : "";
  document.querySelectorAll(".zonename").forEach((n) => { n.textContent = `(${shownZone()})`; });
  if (rezoned) alertsRezoned();
}
function go(view, chosen = view === "History" ? kept : {}, replace = false) {
  if (view === "History") kept = Object.fromEntries(Object.entries(chosen).filter(([, v]) => v));
  const address = addressOf(view, chosen, utcTimes);
  history[replace || address === location.hash ? "replaceState" : "pushState"]({ signIn }, "", address);
  document.title = `${view} - SignalWeave`;
  return show(view);
}
function arrive() {  // at the address in the browser's bar
  const place = foreign() ? null : placeOf(location.hash, views());
  setUtc(!!place?.utc);
  return go(place?.view ?? views()[0], place?.chosen ?? {}, true);
}
addEventListener("popstate", () => { if (me) arrive(); else if (foreign()) cleanAddress(); });
$("#tzpick").onchange = (ev) => { setUtc(ev.target.value === "UTC"); go(tab, tab === "History" ? kept : {}, true); };
function forgetPlaces(keepAddress) {
  if (!keepAddress) {
    if (signIn || foreign()) cleanAddress();
    try { sessionStorage.removeItem(SIGN_IN_KEY); } catch { /* nothing was kept */ }
  }
  signIn = null; kept = {}; utcTimes = false; loadStates = {}; list = {}; listGen++;
  document.title = "SignalWeave";
  $("#tzpick").replaceChildren();
  document.querySelectorAll(".zonename").forEach((n) => n.replaceChildren());
  document.querySelectorAll(".stale, .unloaded").forEach((n) => n.classList.remove("stale", "unloaded"));
  $("#histform").reset(); $("#histcover").checked = true; $("#histmore").hidden = true; $("#histexport").hidden = true;
}

// ---- History: the events of one day ------------------------------------------------------------------------------
const HISTORY_HEAD = ["Time", "Event", "Zone or line", "Node", "Sensor", "Detail", "Data"];
let list = {}, listGen = 0;  // what is listed: its query, day, next page, counts

function clearList() {
  list = {};
  ["#histtitle", "#histstatus", "#histwatched", "#histnote", "#histrows", "#histmsg"].forEach((s) => $(s).replaceChildren());
  $("#histmore").hidden = true; $("#histexport").hidden = true;
}
async function eventHistory() {
  const n = ++listGen, day = kept.day || dayIn(serverNow(), shownZone());
  const query = new URLSearchParams({ ...kept, day });
  $("#histday").value = day;
  if (list.key !== query + zoneArg()) {  // another selection: the old rows must not stand under its name
    clearList();
    loadState("History").at = null;
    drawLoadState();
  }
  const [page, choices] = await Promise.all([api(`/api/history?${query}${zoneArg()}`),
    api(`/api/history/choices?day=${day}${zoneArg()}`)])
    .catch((e) => { throw e instanceof LoadError && n !== listGen ? new Superseded() : e; });  // it was for another selection
  if (n !== listGen) throw new Superseded();
  clearList();
  list = { key: query + zoneArg(), query, day, listed: 0, total: page.total, choices };
  drawChoices(choices);
  $("#histtitle").textContent = `${dayName(day)} (${page.timezone})`;
  const hours = (Date.parse(page.until) - Date.parse(page.since)) / 3600000;
  $("#histnote").textContent = [hours === 24 ? "" : `The clocks changed: this day has ${hours} hours.`,
    me.role === "viewer" && !me.places ? "Some kinds of events are listed for operators only, and nothing is shown of a zone that a camera may be masking." : "",
    me.places ? PLACES_READ : me.role === "viewer" ? VIEWERS_READ : ""].filter(Boolean).join(" ");
  addPage(page);
  // on the first page only; the list is of all kinds of sensors, unless it is filtered to what cameras see
  const clothing = !!(kept.upper_color || kept.lower_color);
  const cover = page.coverage, seen = clothing || /^vision\./.test(kept.type || "");
  if (!cover) return;
  if (!list.listed && cover.length_s && cover.state !== "watched") $("#histstatus").textContent += ` ${NOT_EMPTY}`;
  drawLines("#histwatched", [...sayCoverage(cover, { ...atNow(), mixed: !kept.type && !clothing }, seen), ...sayChanges(cover, atNow())]);
}
function drawChoices(c) {
  const fill = (id, any, items, name = String) => {
    const pick = $(id), chosen = kept[pick.dataset.filter] || "";
    // a filter from another day stays chosen, and says that this day has nothing for it
    if (chosen && !items.some(([v]) => v === chosen)) items.push([chosen, `${name(chosen)} (none on this day)`]);
    pick.replaceChildren(...[["", any], ...items].map(([v, t]) => Object.assign(el("option", t), { value: v })));
    pick.value = chosen;
  };
  const plain = (names) => names.map((v) => [v, v]);
  fill("#histtype", "All events", c.types.map((t) => [t.name, `${eventName(t.name)} (${t.count})`]), eventName);
  const colors = clothingColors;
  fill("#histupper", "Any color", plain(colors));
  fill("#histlower", "Any color", plain(colors));
  fill("#histzone", "All zones and lines", plain(c.zones));
  fill("#histnode", "All nodes", plain(c.nodes));
  fill("#histsensor", "All sensors", plain(c.sensors));
  $("#histsource").value = kept.source || ""; $("#historder").value = kept.order || "";
}
function addPage(page) {
  const rows = $("#histrows"), many = (n) => `${n} event${n === 1 ? "" : "s"}`;
  if (!rows.childElementCount && page.events.length) {
    role(rows, "table").append(headRow(HISTORY_HEAD));
  }
  if (page.late && page.events.length && list.listed && !list.late) {
    const tr = role(el("tr"), "row"), th = el("th", "These arrived after the list was opened:", "late");
    th.colSpan = HISTORY_HEAD.length; tr.append(th); rows.append(tr);
    list.late = true;
  }
  for (const e of page.events) {
    rows.append(bodyRow(HISTORY_HEAD, [when(e.timestamp), coded("td", "event", e.event_type), e.zone || "", e.node_id, e.sensor_id,
      sayEvent(e), dataCell(e.provenance.synthetic)]));
  }
  list.listed += page.events.length;
  list.total = Math.max(list.total, list.listed);
  list.next = page.next;
  $("#histexport").hidden = me.role !== "admin";  // of an empty list too: the file then says who was watching
  const stored = list.choices.types.length > 0;
  $("#histstatus").textContent = page.more && list.listed === list.total ? `${many(list.listed)} listed, and there are more.`
    : list.listed ? `${many(list.total)}, ${list.listed === list.total ? (page.limited ? "all that your account may see are listed" : "all listed") : `${list.listed} listed`}.`
    : page.limited ? (stored ? "No events of this day that your account may see match the filters." : "Nothing that your account may see is stored for this day.")
    : stored ? "No events of this day match the filters." : "Nothing is stored for this day: nothing was recorded, or it is older than the data that is kept.";
  $("#histmore").hidden = false;
  $("#histmore").textContent = page.more ? "Load more" : "Check for events that arrived since";
}
$("#histmore").onclick = async () => {
  const mine = list, button = $("#histmore");
  button.disabled = true;
  $("#histmsg").textContent = "";
  try {
    const page = await api(`/api/history?${mine.query}${zoneArg()}&cursor=${mine.next}`);
    if (mine !== list) return;
    if (!page.events.length && !page.more) $("#histmsg").textContent = `Nothing new as of ${when(serverNow())}.`;
    addPage(page);
  } catch (e) {
    if (!(e instanceof SignedOut) && mine === list) $("#histmsg").textContent = `Could not load more: ${e.message}. What is listed is unchanged; try again, or refresh the list.`;
  } finally { button.disabled = false; }
};
const pickDay = (day) => { if ($("#histday").checkValidity() && realDay(day)) go("History", { ...kept, day }); };
$("#histday").onchange = (ev) => pickDay(ev.target.value);
$("#histprev").onclick = () => pickDay(addDays($("#histday").value, -1));
$("#histnext").onclick = () => pickDay(addDays($("#histday").value, 1));
document.querySelectorAll("#histform [data-filter]").forEach((pick) => {
  pick.onchange = () => go("History", { ...kept, day: $("#histday").value, [pick.dataset.filter]: pick.value });
});
$("#histclear").onclick = () => go("History", { day: $("#histday").value });
$("#histform").onsubmit = (ev) => ev.preventDefault();
for (const format of ["csv", "jsonl"]) {
  $(`#hist${format}`).onclick = () => save(list.query, format, `signalweave-${list.day}`, $("#histmsg"), [$("#histcsv"), $("#histjsonl")], $("#histcover").checked);
}

// Everything drawn or typed for one user. The next one may have a lower role, or fail to load a replacement.
function forget(keepAddress) {
  forgetJourney();
  forgetFirstRun();
  forgetOptions();
  forgetServer();
  forgetPlaces(keepAddress);
  resetAlerts();
  resetCount();
  resetTokens();
  resetSecondStep();
  sweepForget();
  $("#sweepquiet").textContent = "";
  $("#reportform").reset(); $("#reportform button").disabled = false; reportPicked = false; $("#reportmsg").textContent = "";
  $("#placesnote").hidden = $("#placesall").hidden = true; $("#placesall").open = false;
  ["#placesnote", "#placeslisted", "#zoneseen", "#whoname", "#stats", "#tlrows", "#tlnotes", "#unwatched", "#unmap", "#unrows", "#unnote", "#presence", "#zones-map", "#linesnoroom", "#zonecam", "#zonecamsaid", "#zonelist", "#zonemsg", "#walklist", "#walkmsg", "#walknote", "#sensors", "#feed",
    "#arrivals", "#weeks", "#weather", "#weathernote", "#zones", "#heatmap", "#baseline", "#baselinenote", "#digest", "#digestunusual", "#digestrule", "#anomalies", "#coverage", "#rf",
    "#storage", "#nodes", "#adapters", "#cmdmsg", "#versions", "#versionsmsg", "#commands", "#pushresults", "#retention", "#retentionmsg", "#datamsg",
    "#watchday", "#watchgone", "#watchmsg", "#watchperiod", "#rfwatched", "#histwatched",
    "#chain", "#audit", "#lab", "#privacy", "#levelpick", "#levelmsg", "#consents", "#consentmsg", "#forgetmsg", "#attention", "#attentionstatus", "#maintnode", "#maintmsg",
    "#timeline", "#nodemsg", "#diagnostic", "#forgotten",
    "#linelist", "#linesaid", "#linecannot", "#linestoday", "#lines", "#lineweeks", "#linesonly",
    "#loadedat", "#loaderror", "#histtitle", "#histstatus", "#histnote", "#histrows", "#histmsg", "#histtype", "#histupper", "#histlower", "#histzone", "#histnode", "#histsensor"].forEach((s) => $(s).replaceChildren());
  document.querySelectorAll("#sweepcard, #presencecard, #zonecard, #zonetools, #zonedraft, #walkbox, #previewcard, #maintenancetools, #forgottenbox, #linestodaycard, #linescard, .admin").forEach((n) => (n.hidden = true));
  $("#chain").className = "";
  mapDrawn = null;
  clearReviews();
  resetAudit();
  $("#auditraw").checked = false; $("#audit").classList.remove("raw");
  attentionShown = null;
  attentionAsOf = null;
  goneShown = null;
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
  zoneDraft = null; $("#zonecam").disabled = false;
  mapZones = []; mapCamera = mapGone = null; mapLines = []; lineCameras = []; lineHeld = false;
}

// keepAddress: nobody has signed out as far as this page knows. The address and the number of its sign-in stay, so that
// a reload returns to it; whoever signs in as someone else gets another number, and the address is then not followed.
function showLogin(keepAddress = false) {
  session += 1;
  leaving = false;
  shown += 1;  // a view still loading must not start its refresh timer
  clearInterval(timer);
  clearTimeout(poll);
  me = null;
  forget(keepAddress);
  $("#login").hidden = false; $("#tabs").hidden = true; $("#who").hidden = true; $("#loadstate").hidden = true;
  document.querySelectorAll("section[data-tab]").forEach((s) => (s.hidden = true));
}

function signedIn(user) {
  me = user;
  $("#login").hidden = true; $("#tabs").hidden = false; $("#who").hidden = false;
  $("#whoname").textContent = `${user.name} (${user.role})`;
  drawPlaces();
  document.querySelectorAll("#tabs button").forEach((b) => { b.hidden = !views().includes(b.textContent); });
  document.querySelectorAll(".viewersread").forEach((n) => { n.hidden = user.role !== "viewer"; n.textContent = user.places ? PLACES_READ : VIEWERS_READ; });
  document.querySelectorAll(".wholesite").forEach((n) => { n.hidden = !!user.places; });
  document.querySelectorAll(".placesonly").forEach((n) => { n.hidden = !user.places; });
  // the saved alerts are in the card of the list of problems, which an account limited to places does not have
  $(user.places ? "#placealerts" : "#attentioncard").append($("#alertbox"));
  $("#reportof").textContent = user.places ? "all your places together" : "the whole site";
  startSignIn(user);
  codeFields(user.second_step);
  arrive();
  startAlerts();
}

$("#tabs").append(...Object.keys(TABS).map((name) => { const b = el("button", name); b.type = "button"; b.onclick = () => go(name); return b; }));
$("#login").onsubmit = async (ev) => {
  ev.preventDefault();
  if (!sameTwice($("#login").elements.new_password, $("#loginnewagain"), $("#loginerror"))) return;
  const f = new FormData(ev.target), button = ev.target.querySelector("button");
  button.disabled = true;  // of two sign-ins at once, the page could show one user and the session be the other's
  try {
    const got = await api("/api/login", { method: "POST", body: JSON.stringify(Object.fromEntries(f)), limit: CHANGE_MS });
    ev.target.reset(); $("#loginerror").textContent = ""; askLoginCode(false); askLoginNew(false);
    signedIn(await api("/api/me"));
    noteSignIn(got, f.get("code"));
  } catch (e) { if (!loginNeeds(e, f)) $("#loginerror").textContent = e.message; }
  finally { button.disabled = false; }
};
async function signOut(path, more = "") {
  if (leaving) return;
  let failed = false;
  leaving = true;
  session += 1;  // from here on nothing that is still under way is shown or saved: the next person may be at the screen
  try {
    // the time limit is for a server that never answers: the page must not stay filled while it hangs
    await api(path, { method: "POST", signal: AbortSignal.timeout(10000) });
  } catch (e) {
    if (e instanceof SignedOut) return;  // the sign-in form is already up
    failed = true;
  }
  showLogin();
  // the session cookie is HttpOnly, so this page cannot drop it itself
  $("#loginerror").textContent = failed
    ? "This page was cleared, but the server could not end the session: reloading may sign you back in. Sign in and out again later."
    : more;
}
$("#logout").onclick = () => signOut("/api/logout");
$("#logouteverywhere").onclick = () => {
  if (confirm("Sign out on every device, this one included? API tokens go on working: an admin can revoke them in Admin.")) signOut("/api/logout-everywhere", "Signed out on every device.");
};
// Both ways to keep data for less time, the days per category and the level, ask first what the next sweep would delete,
// by its own rule, and send that count back with the confirmation; the server refuses anything else. `what` opens the
// sentence shown and names what is sent: the form can be changed while the count runs. Returns the
// server's answer, or null if the person did not confirm.
async function confirmRetention(path, word, change, what, msg) {
  const put = (extra) => api(path, { method: "PUT", body: JSON.stringify({ ...change, ...extra }) });
  const plan = await put({ dry_run: true });
  if (!plan.lowers) return { out: await put({}), deleted: null };
  const kinds = Object.entries(plan.by_category).map(([k, n]) => `${plainName("category", k)}: ${n}`).join(", ");
  msg.textContent = `${what} keeps data for less time: ${plan.count} stored records would be deleted${kinds ? ` (${kinds})` : ""}. Nothing has changed yet.`;
  if (!confirm(`${what} deletes older data at the next sweep (${plan.count} records now${kinds ? `: ${kinds}` : ""}). This cannot be undone and is recorded in the audit log. Apply it?`)) return null;
  return { out: await put({ confirm: word, expect: plan.count, as_of: plan.as_of }), deleted: plan.count };
}
$("#retention").onsubmit = async (ev) => {
  ev.preventDefault();
  const form = ev.target, msg = $("#retentionmsg");
  // only what was changed here: another admin may have changed the rest since this form was drawn
  const edited = [...form.querySelectorAll("input")].filter((i) => i.value !== i.defaultValue);
  if (!edited.length) { msg.textContent = "Nothing to save: no number was changed."; return; }
  const change = Object.fromEntries(edited.map((i) => [i.name, Number(i.value)]));
  const what = Object.entries(change).map(([k, v]) => `${plainName("category", k)}: ${v} day${v === 1 ? "" : "s"}`).join(", ");
  try {
    const done = await confirmRetention("/api/retention", "retention", change, `This change (${what})`, msg);
    if (!done) return;
    msg.textContent = done.deleted === null ? `Saved (${what}). Nothing is deleted by this.`
      : `Saved (${what}). At the next sweep older data is deleted (${done.deleted} records counted); it does not come back.`;
    form.replaceChildren();  // the form is drawn again with what is stored now
    load("Admin");
  } catch (e) { if (!(e instanceof SignedOut)) msg.textContent = `Not saved: ${e.message}`; }
};
setUpAudit();
$("#auditraw").onchange = (ev) => $("#audit").classList.toggle("raw", ev.target.checked);
$("#forgetform").oninput = forgetChanged;
$("#levelform").onsubmit = async (ev) => {
  ev.preventDefault();
  const level = $("#levelpick").value;
  if (!level) return;
  const name = `The level ${plainName("level", level)}`;
  try {
    const done = await confirmRetention("/api/privacy/level", "level", { level }, name, $("#levelmsg"));
    if (!done) return;
    $("#levelmsg").textContent = done.deleted !== null
      ? `${name} is saved. At the next sweep older data is deleted (${done.deleted} records counted); it does not come back.`
      : `${name} is saved. It applies at the next sweep; nothing is deleted by it, and data already deleted does not come back.`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#levelmsg").textContent = e.message; }
  load("Admin");
};
$("#forgetcount").onclick = async () => {
  forgetReset();
  if (!$("#forgetform").reportValidity()) return;
  const mine = forgetGen;
  try {
    const body = await forgetBody();
    if (mine !== forgetGen) return;
    const out = await api("/api/privacy/forget", { method: "POST", body: JSON.stringify(body) });
    if (mine !== forgetGen) return;
    const kinds = Object.entries(out.by_type).map(([k, n]) => `${eventName(k)}: ${n}`).join(", ");
    $("#forgetmsg").textContent = `${out.count} events match${kinds ? ` (${kinds})` : ""}. Nothing has been deleted. Not removed: ${(out.not_removed || []).join(" ")}`;
    if (out.count > 0) { forgetPlan = { body, count: out.count }; $("#forgetgo").disabled = false; }
  } catch (e) { if (!(e instanceof SignedOut) && mine === forgetGen) $("#forgetmsg").textContent = e.message; }
};
$("#forgetgo").onclick = async () => {
  const plan = forgetPlan;
  if (!plan || !confirm(`Permanently delete ${plan.count} events (${forgetWhat(plan.body)})? This cannot be undone and is recorded in the audit log.`)) return;
  forgetReset();
  try {
    const out = await api("/api/privacy/forget", { method: "POST",
      body: JSON.stringify({ ...plan.body, confirm: "forget", expect: plan.count }) });
    $("#forgetmsg").textContent = `Deleted ${out.removed} events. Not removed: ${(out.not_removed || []).join(" ")}`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#forgetmsg").textContent = e.message; }
};
async function range() {
  const f = $("#data");
  if (!f.reportValidity()) return null;
  const { since, until } = await instants(f.since.value, f.until.value);
  return { since, until };
}
function keep(file, name) {
  const a = el("a"), url = URL.createObjectURL(file);
  a.href = url; a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
  return name;
}
// The report. Until a person picks a date it is for the last 7 days, or the last 4 weeks, that are over.
let reportPicked = false;
function reportDates() {
  const f = $("#reportform");
  if (!reportPicked) [f.since.value, f.until.value] = reportRange(dayIn(serverNow(), shownZone()), f.by.value);
}
$("#reportform").onchange = (ev) => { if (ev.target.type === "date") reportPicked = true; else reportDates(); };
$("#reportform").onsubmit = async (ev) => {
  ev.preventDefault();
  const mine = session, f = ev.target, msg = $("#reportmsg"), button = f.querySelector("button"), q = new URLSearchParams(new FormData(f));
  const kind = f.by.value === "week" ? "weekly" : "daily";
  button.disabled = true;
  msg.textContent = "Making the report…";
  try {
    const file = await api(`/api/report?${q}${zoneArg()}`, { as: "blob" });
    const periods = (await file.text()).trim().split("\n").slice(1).map((row) => row.split(",", 1)[0]);
    if (mine !== session) return;
    msg.textContent = !periods.length ? "No file was saved: none of these days has begun yet."
      : `Saved ${keep(file, `signalweave-${kind}-${periods[0]}-to-${periods.at(-1)}.csv`)}. The columns state and reasons say when nobody was watching.`;
  } catch (e) { if (!(e instanceof SignedOut)) msg.textContent = `The report failed, no file was saved: ${e.message}.`; }
  finally { if (mine === session) button.disabled = false; }  // else it is the next user's
};
// An export is fetched and then saved, so a refusal or a break half-way is shown here and the page stays.
// `cover`: the file begins with rows that say when nobody was watching.
async function save(query, format, name, msg, buttons, cover) {
  const mine = session;  // the count goes on after a sign-out, and the next user must not read what was exported
  buttons.forEach((b) => { b.disabled = true; });
  msg.textContent = "Exporting…";
  try {
    const file = await api(`/api/export?${query}&format=${format}${zoneArg()}${cover ? "&coverage=rows" : ""}`, { as: "blob" });
    const saved = keep(file, `${name}.${format}`);
    const { events, rows } = await countRows(file, format), many = (n, what) => `${n} ${what}${n === 1 ? "" : "s"}`;
    if (mine === session) msg.textContent = `Exported to ${saved}: ${many(events, "event")}${rows ? `, after ${many(rows, "row")} that say${rows === 1 ? "s" : ""} when nobody was watching` : ""}.`;
  } catch (e) { if (!(e instanceof SignedOut) && mine === session) msg.textContent = `The export failed, no file was saved: ${e.message}.`; }
  finally { buttons.forEach((b) => { b.disabled = false; }); }
}
const EXPORTS = { "#export": "jsonl", "#exportcsv": "csv" };
for (const [id, format] of Object.entries(EXPORTS)) {
  $(id).onclick = async () => {
    const f = $("#data"), name = `signalweave-${f.since.value}-to-${f.until.value}`;
    try {
      const r = await range();
      if (r) await save(new URLSearchParams(r), format, name, $("#datamsg"), Object.keys(EXPORTS).map($), f.cover.checked);
    } catch (e) { if (!(e instanceof SignedOut)) $("#datamsg").textContent = `The export failed: ${e.message}.`; }
  };
}
// The bundle holds everything of the days, simulated events too (marked), with coverage and the audit records.
$("#handover").onclick = async () => {
  const f = $("#data"), msg = $("#datamsg"), button = $("#handover"), mine = session;
  button.disabled = true;
  try {
    const r = await range();
    if (!r) return;
    msg.textContent = "Making the bundle…";
    const file = await api(`/api/handover?${new URLSearchParams(r)}${zoneArg()}`, { as: "blob" });
    const saved = keep(file, `signalweave-handover-${f.since.value}-to-${f.until.value}.zip`);
    if (mine === session) msg.textContent = `Saved ${saved}. Its README says what the data shows and what it does not.`;
  } catch (e) { if (!(e instanceof SignedOut) && mine === session) msg.textContent = `No bundle was made: ${e.message}.`; }
  finally { button.disabled = false; }
};
$("#delete").onclick = async () => {
  $("#datamsg").textContent = "";  // what an earlier export or delete said
  const only = $("#data").simulated.checked;
  let r;
  try { r = await range(); }
  catch (e) { if (!(e instanceof SignedOut)) $("#datamsg").textContent = `Nothing was deleted: ${e.message}.`; return; }
  if (!r || !confirm(only ? `Permanently delete the simulated events from ${when(r.since)} up to ${when(r.until)}? Real events are kept.`
    : `Permanently delete all events, real ones too, from ${when(r.since)} up to ${when(r.until)}?`)) return;
  // a delete waits for readers of the database (up to its 10 s busy timeout), so it says it is working
  $("#delete").disabled = true;
  $("#datamsg").textContent = "Deleting…";
  try {
    const out = await api("/api/delete", { method: "POST", body: JSON.stringify({ ...r, simulated_only: only, confirm: "delete" }) });
    $("#datamsg").textContent = `Deleted ${out.removed} ${only ? "simulated " : ""}events.`;
  } catch (e) { if (!(e instanceof SignedOut)) $("#datamsg").textContent = e.message; }
  finally { $("#delete").disabled = false; }
};

setUpAlerts();
setUpTokens();
setUpSecondStep();
api("/api/me").then(signedIn, (e) => {
  if (e instanceof SignedOut) return;  // api() has shown the sign-in form
  showLogin(true);
  $("#loginerror").textContent = `Could not tell whether you are signed in: ${e.message}. Reload the page to try again, or sign in.`;
});
