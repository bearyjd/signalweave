"use strict";
// Timeline (ADR-0049): rows of one period in equal cells. textContent only. What is not known is left empty.

// One strip: `cells` is a list of values, `look` gives [class, shade 0..1 or null, words] for each.
function tlStrip(name, simulated, cells, look, at, changed = []) {
  const row = el("div", null, "striprow"), label = el("span", null, "stripname"), strip = el("div", null, "strip");
  label.append(el("span", name));
  if (simulated) label.append(simBadge());
  const count = {};
  cells.forEach((value, i) => {
    const [kind, shade, words] = look(value, i), c = el("span", null, `cell ${kind}`);
    // the colour is thinned, not the cell: its opacity would thin the bar of a change too
    if (shade !== null) c.style.setProperty("--shade", `${Math.round(20 + 80 * shade)}%`);
    const marked = changed.includes(i);
    if (marked) c.classList.add("changed");
    c.title = `${at(i)} ${words}${marked ? "; cameras, zones or settings changed" : ""}`;
    count[kind] = (count[kind] || 0) + 1;
    strip.append(c);
  });
  strip.setAttribute("role", "img");
  strip.setAttribute("aria-label", `${name}: ` + Object.entries(count).map(([k, n]) => `${TL_WORDS[k] || k} in ${n} of ${cells.length} cells`).join(", ")
    + (changed.length ? `, a change marked in ${changed.length}` : ""));
  row.append(label, strip);
  return row;
}
const TL_WORDS = { moved: "moving", stood: "standing", none: "not known", level: "measured", seen: "something counted",
  quiet: "watched, nothing counted", silent: "not watched or view in doubt", home: "there", away: "not there" };

async function periodTimeline() {
  const mine = session, data = await api(`/api/timeline?hours=${Number($("#tlhours").value) || 24}`);
  if (mine !== session) return;
  drawPeriod(data);
}

function drawPeriod(data) {
  const box = $("#tlrows"), start = Date.parse(data.start), step = data.cell_s * 1000;
  const at = (i) => timeIn(start + i * step, shownZone()).replace(/(\d\d:\d\d):\d\d/, "$1");
  const rows = [], head = (text) => rows.push(el("h3", text));
  if (data.moving.length) {
    head("The box");
    for (const r of data.moving) {
      rows.push(tlStrip(r.node_id, r.simulated, r.cells, (v) => v === null ? ["none", null, "not known"]
        : v ? ["moved", null, "moving"] : ["stood", null, "standing"], at));
    }
  }
  if (data.bands.length) {
    head("Radio, loudest in each cell, each band against itself");
    for (const r of data.bands) {
      const known = r.cells.filter((v) => v !== null), low = Math.min(...known), span = Math.max(...known) - low;
      rows.push(tlStrip(`${r.node_id} ${r.band}`, r.simulated, r.cells, (v) => v === null ? ["none", null, "nothing measured"]
        : ["level", span ? (v - low) / span : 0, `${Math.round(v)} dB`], at, r.changed));
    }
  }
  if (data.cameras.length) {
    head("Cameras, visits and crossings counted");
    for (const camera of data.cameras) {
      const zones = camera.zones.length ? camera.zones
        : [{ zone: "", counts: camera.watched.map(() => 0), watched: camera.watched, changed: camera.changed }];
      for (const z of zones) {
        const most = Math.max(1, ...z.counts);
        const name = `${camera.node_id} ${camera.sensor_id}${z.zone ? ` ${z.line ? "line " : ""}${z.zone}` : ""}`;
        rows.push(tlStrip(name, camera.simulated, z.counts, (n, i) => {
          const state = z.watched[i];
          if (n) return ["seen", n / most, `${n} counted${state === "watched" ? "" : ", not watched throughout"}`];
          if (state === "watched") return ["quiet", null, "watched, nothing counted"];
          if (state === "noted") return ["silent", null, "view dark, blocked, moved or in doubt"];
          return state ? ["silent", null, "not watched, or not known"] : ["none", null, "not known"];
        }, at, z.changed));
      }
    }
  }
  if (data.devices.length) {
    head("Your registered devices");
    for (const d of data.devices) {
      const count = d.episodes === undefined ? "" : ` · ${d.episodes} reported presence episode${d.episodes === 1 ? "" : "s"}`;
      rows.push(tlStrip(`${d.node_id} ${d.ref}${count}`, d.simulated, d.present, (v) => v === null ? ["none", null, "not known"]
        : v ? ["home", null, "there"] : ["away", null, "not there"], at));
    }
  }
  if (!rows.length) rows.push(el("p", "Nothing is stored for this period.", "muted"));
  else {
    const axis = el("div", null, "stripaxis axis"), ends = el("div", null, "ends");
    ends.append(el("span", at(0)), el("span", "now"));
    axis.append(el("span", null, "stripname"), ends);
    rows.push(axis);
  }
  box.replaceChildren(...rows);
  const lost = lossesOf(data.coverage);
  drawLines("#tlnotes", [...sayChanges(data.coverage, atNow()),
    ...(lost ? [`${lost[0].toUpperCase()}${lost.slice(1)}. When is not known, so what is shown here may be incomplete.`] : [])]);
}
