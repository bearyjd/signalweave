"use strict";
// Unrecognized devices (ADR-0048): when, how many at once and where the node was. textContent only. The map has no
// streets: tiles would come from outside, and nothing here does.

async function unrecognizedSeen() {
  const mine = session, data = await api(`/api/unrecognized?hours=${Number($("#unhours").value) || 24}`);
  if (mine !== session) return;
  drawUnrecognized(data);
}

function unMap(points) {
  const NS = "http://www.w3.org/2000/svg", W = 600, H = 360, PAD = 30, M = 111320; // metres in a degree of latitude
  const node = (kind, attrs) => {
    const n = document.createElementNS(NS, kind);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
    return n;
  };
  const lat0 = points.reduce((s, p) => s + p.lat, 0) / points.length, lon0 = points[0].lon;
  const xy = points.map((p) => [((((p.lon - lon0 + 540) % 360) - 180) * M * Math.cos(lat0 * Math.PI / 180)), (p.lat - lat0) * M]);
  const xs = xy.map((p) => p[0]), ys = xy.map((p) => p[1]);
  const mid = [(Math.min(...xs) + Math.max(...xs)) / 2, (Math.min(...ys) + Math.max(...ys)) / 2];
  const scale = Math.min((W - 2 * PAD) / Math.max(200, Math.max(...xs) - Math.min(...xs)),
    (H - 2 * PAD) / Math.max(200, Math.max(...ys) - Math.min(...ys)));
  const svg = node("svg", { viewBox: `0 0 ${W} ${H}`, class: "unmap", role: "img",
    "aria-label": `Map, north up: ${points.length} times with something unrecognized. The table gives each.` });
  points.forEach((p, i) => {
    const dot = node("circle", { cx: W / 2 + (xy[i][0] - mid[0]) * scale, cy: H / 2 - (xy[i][1] - mid[1]) * scale,
      r: Math.min(14, 4 + 2 * p.count), class: p.simulated ? "sim" : "" });
    const title = node("title", {});
    title.textContent = `${when(p.at)}, ${p.node_id}: ${p.count} at once${p.simulated ? " (simulated)" : ""}`;
    dot.append(title);
    svg.append(dot);
  });
  const nice = [10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000, 500000, 1000000];
  const length = nice.filter((m) => m * scale <= W / 4).pop() || nice[0];
  svg.append(node("path", { d: `M${PAD} ${H - 12}h${length * scale}`, class: "bar" }));
  const label = node("text", { x: PAD, y: H - 18 });
  label.textContent = `${length < 1000 ? `${length} m` : `${length / 1000} km`}, north up`;
  svg.append(label);
  return svg;
}

function drawUnrecognized(data) {
  // with no sensor on record, "no sensor was known" would claim more than is stored
  drawLines("#unwatched", !data.coverage.sensors.length ? ["Not known whether a presence sensor was reporting: none is on record."]
    : [...sayCoverage(data.coverage, atNow(), false), ...data.no_answer.map((s) =>
      `No answer about unrecognized devices is stored from ${s.sensor_id} on ${s.node_id}: it may not report them.`)]);
  $("#unmap").replaceChildren(...(data.points.length ? [unMap(data.points)] : []));
  table($("#unrows"), ["From", "To", "Node", "Most at once", "Node position"], data.stretches.map((s) => [
    when(s.from), when(s.to), s.simulated ? `${s.node_id} (simulated)` : s.node_id, s.most,
    s.lat === null ? "not known" : `${s.lat.toFixed(5)}, ${s.lon.toFixed(5)}`]),
  "Nothing stored for this period. That does not show that nothing was there.");
  $("#unnote").textContent = [
    data.stretches.length && !data.points.length ? "No positions: the node's GPS has to send them and have a fix." : "",
    data.more ? "Only the newest answers of this period are shown." : ""].join(" ").trim();
}
