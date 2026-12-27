"use strict";
// Timeline (ADR-0049): rows of one period in equal cells. textContent only. What is not known is left empty.

// One strip: `cells` is a list of values, `look` gives [class, shade 0..1 or null, words] for each.
function tlStrip(name, simulated, cells, look, at) {
  const row = el("div", null, "striprow"), label = el("span", null, "stripname"), strip = el("div", null, "strip");
  label.append(el("span", name));
  if (simulated) label.append(simBadge());
  const count = {};
  cells.forEach((value, i) => {
    const [kind, shade, words] = look(value, i), c = el("span", null, `cell ${kind}`);
    if (shade !== null) c.style.opacity = String(0.2 + 0.8 * shade);
    c.title = `${at(i)} ${words}`;
    count[kind] = (count[kind] || 0) + 1;
    strip.append(c);
  });
  strip.setAttribute("role", "img");
  strip.setAttribute("aria-label", `${name}: ` + Object.entries(count).map(([k, n]) => `${TL_WORDS[k] || k} in ${n} of ${cells.length} cells`).join(", "));
  row.append(label, strip);
  return row;
}
const TL_WORDS = { moved: "moving", stood: "standing", none: "not known", level: "measured", seen: "something counted",
  quiet: "watched, nothing counted", silent: "not watched", home: "there", away: "not there" };

async function periodTimeline() {
  const mine = session, data = await api(`/api/timeline?hours=${Number($("#tlhours").value) || 24}`);
  if (mine !== session) return;
  drawPeriod(data);
}

function drawPeriod(data) {
  const box = $("#tlrows"), start = Date.parse(data.start), step = data.cell_s * 1000;
  const at = (i) => timeIn(start + i * step, shownZone()).replace(/:\d\d( |$)/, "$1");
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
        : ["level", span ? (v - low) / span : 0, `${Math.round(v)} dB`], at));
    }
  }
  if (data.cameras.length) {
    head("Cameras, visits counted");
    for (const camera of data.cameras) {
      const zones = camera.zones.length ? camera.zones : [{ zone: "", counts: camera.watched.map(() => 0) }];
      for (const z of zones) {
        const most = Math.max(1, ...z.counts);
        rows.push(tlStrip(`${camera.node_id} ${camera.sensor_id}${z.zone ? ` ${z.zone}` : ""}`, camera.simulated, z.counts, (n, i) => {
          if (n) return ["seen", n / most, `${n} counted${camera.watched[i] === "watched" ? "" : ", not watched throughout"}`];
          if (camera.watched[i] === "watched") return ["quiet", null, "watched, nothing counted"];
          return camera.watched[i] ? ["silent", null, "not watched, or not known"] : ["none", null, "not known"];
        }, at));
      }
    }
  }
  if (data.devices.length) {
    head("Your registered devices");
    for (const d of data.devices) {
      rows.push(tlStrip(`${d.node_id} ${d.ref}`, false, d.present, (v) => v === null ? ["none", null, "not known"]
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
}
