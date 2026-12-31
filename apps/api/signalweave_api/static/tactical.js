"use strict";
// The downloaded edition embeds the same two trips as the dashboard's static fixture.
const $ = selector => document.querySelector(selector);
const main = $("main"), scenario = $("#scenario"), point = $("#point");
const tabs = [...document.querySelectorAll("nav button")];
const labels = {
  gps_available: "GPS available", gps_gap: "GPS lost", vehicular: "Vehicle travel candidate",
  stopped: "Stopped", home: "Home confirmed", mark: "Incident marked", travel: "Phone reported travel"
};
const practice = { journey: [], control: [] };
let trips, page = "Now", storageFull = false;

function element(tag, text, style = "") {
  const node = document.createElement(tag);
  node.className = style;
  if (text !== undefined) node.textContent = text;
  return node;
}
function section(title, ...children) {
  const card = element("section");
  card.append(element("h2", title), ...children);
  return card;
}
function row(label, value, style = "") {
  const line = element("div", undefined, "line");
  line.append(element("span", label), element("strong", value, style));
  return line;
}
function button(label, action, style = "link") {
  const b = element("button", label, style);
  b.onclick = action;
  return b;
}
function columns(left, right) {
  const grid = element("div", undefined, "columns");
  for (const children of [left, right]) {
    const col = element("div");
    col.append(...children);
    grid.append(col);
  }
  main.append(grid);
}
function go(name) {
  page = name;
  $("#notice").textContent = "";
  render();
  main.focus({preventScroll:true});
  window.scrollTo(0, 0);
}
function jump(name, label) {
  return button(label + " →", () => go(name));
}
function duration(seconds) {
  return Math.floor(seconds / 60) + "m " + seconds % 60 + "s";
}
function clock(trip, at) {
  return new Date(Date.parse(trip.start_utc) + at * 1000).toISOString().slice(11, 19);
}

// Each view is a prefix of the same frozen journey. Keep exploratory marks out of the rule inputs.
function snapshot(key, at) {
  const trip = trips[key];
  const events = [], coverage = [];
  let gps = false, mode = "Preparing", modeAt = 0, last = 0;
  function interval(end) {
    if (end > last) coverage.push({start:last, end, gps});
    last = end;
  }
  for (const [t, state] of trip.review.transitions) {
    if (t > at) continue;
    if (state.startsWith("gps_")) {
      interval(t);
      gps = state === "gps_available";
    } else { mode = labels[state]; modeAt = t; }
    events.push([t, labels[state], "Journey GPS", state === "gps_gap"]);
  }
  interval(at);
  const reports = Object.entries(trip.review.observations).filter(([, r]) => r.at <= at);
  const warnings = reports.filter(([, r]) => r.kind === "travel").length;
  const marks = reports.filter(([, r]) => r.kind === "mark");
  for (const [id, r] of reports) events.push([r.at, labels[r.kind], id + " · segment " + r.segment]);
  const extra = practice[key].filter(r => r.at <= at);

  const faults = trip.diagnostics.filter(d => d.at <= at);
  for (const d of faults) events.push([d.at, "Receiver overflow", "Sample excluded from analysis", true]);
  const transport = trip.transport.filter(([t]) => t <= at);
  for (const [t, label] of transport) events.push([t, label, "Portable node"]);
  const synced = transport.at(-1)[1] === "Reconnected";
  const home = synced ? trip.home : [];
  for (const stamp of home) {
    events.push([(Date.parse(stamp) - Date.parse(trip.start_utc)) / 1000, "Gate opened", "Home · received on reconnect"]);
  }
  const missing = coverage.filter(c => !c.gps).reduce((n, c) => n + c.end - c.start, 0);
  return {trip, at, gps, mode, modeAt, coverage, missing, warnings, marks, extra, faults, synced, home,
    events: events.sort((a,b) => a[0] - b[0])};
}

function timeline(s, recent = false) {
  const list = element("ol");
  const practiceRows = s.extra.map(r => [r.at, "Practice mark", r.id + " · excluded from analysis"]);
  const combined = [...s.events,...practiceRows].sort((a,b) => a[0] - b[0]);
  for (const [at, label, source, issue] of recent ? combined.slice(-4).reverse() : combined) {
    const item = element("li"), body = element("div");
    body.append(element("strong", label, issue ? "warn" : ""), element("p", source));
    item.append(element("time", clock(s.trip, at)), body);
    list.append(item);
  }
  return section(recent ? "Recent activity · UTC" : "Evidence timeline · UTC", list);
}
function gpsPanel(s) {
  const track = element("div", undefined, "track");
  track.setAttribute("aria-hidden", "true");
  const panel = section("GPS coverage", track);
  for (const interval of s.coverage) {
    const bar = element("span", undefined, interval.gps ? "" : "gap");
    bar.style.flexGrow = interval.end - interval.start;
    track.append(bar);
  }
  const axis = element("div", undefined, "split");
  axis.append(element("span", clock(s.trip, 0)), element("span", clock(s.trip, s.at) + " UTC"));
  panel.append(axis, element("p", s.gps ? "Fix available" : "No fix · marks still available", s.gps ? "accent" : "warn"));
  for (const gap of s.coverage.filter(c => !c.gps)) {
    panel.append(element("p", clock(s.trip, gap.start) + " – " + clock(s.trip, gap.end) +
      " · " + duration(gap.end - gap.start) + " without location", "warn"));
  }
  if (s.missing) panel.append(element("p", "Distance and direction are unknown during the gap."));
  return panel;
}
function health(s) {
  return section("Portable node",
    row("Connection", s.synced ? "Reconnected" : "Offline · sync pending", s.synced ? "accent" : "warn"),
    row("Sensor backlog", s.synced ? String(s.trip.backlog) : "Pending replay"),
    row("Receiver", s.faults.length ? "Overflow · sample excluded" : "No diagnostic yet"),
    row("Camera / audio", "Missing / disabled"),
    row("Practice storage", storageFull ? "Full · cannot save" : "Available", storageFull ? "warn" : "accent"),
    row("Device storage & battery", "Unmeasured"));
}
function finding(s) {
  const title = s.warnings ? "Phone warning to review" : s.marks.length ? "Owner reports recorded" : "No reports in this interval";
  const card = section(title, element("p", s.warnings ?
    "The phone reported a tracker travelling with you. The warning does not establish who was nearby or why." :
    "No travel warning was recorded. A quiet interval cannot rule out an unobserved event."));
  if (new Set(s.marks.map(([, r]) => r.segment)).size > 1) {
    card.append(element("p", "You marked concerns in separate journey segments. The marks do not independently confirm a tracker."));
  }
  return card;
}
function now(s) {
  const failure = element("p", "", "warn");
  failure.setAttribute("role", "alert");
  const mark = button("+ Mark incident", () => {
    if (storageFull) {
      failure.textContent = "⚠ Not saved. Restore practice storage in System and retry.";
      failure.scrollIntoView({block:"nearest"});
      return;
    }
    const list = practice[scenario.value];
    list.push({at:s.at, id:"practice-" + (list.length + 1)});
    render();
    $(".primary").focus({preventScroll:true});
    $("#notice").textContent = "Practice mark " + list.length + " added at " + clock(s.trip,s.at) +
      " UTC. This tab only · no media captured.";
  }, "primary");
  const header = element("div", undefined, "split"), title = element("div");
  title.append(element("div", "Portable node · " + clock(s.trip,s.at) + " UTC", "eyebrow accent"),
    element("h1", s.gps ? s.mode : "Location unavailable"), element("p", (s.synced ? "Synced" : "Offline · pending sync") + " / Video off / Audio off"));
  header.append(title, mark);
  const metrics = element("div", undefined, "metrics");
  for (const [label,value] of [["Elapsed", duration(s.at)], ["Owner marks", s.marks.length],
    ["GPS coverage", Math.round(100 * (s.at - s.missing) / s.at) + "%"]]) {
    const stat = element("div", label);
    stat.append(element("b", value));
    metrics.append(stat);
  }
  const hero = element("div", undefined, "hero");
  hero.append(header, failure, metrics);
  if (s.extra.length) hero.append(element("p", "Practice marks: " + s.extra.length + " · excluded from analysis"));
  if (!s.gps) hero.append(element("p", "Last known at " + clock(s.trip,s.modeAt) + " UTC · " + s.mode, "warn"));
  if (storageFull) hero.append(element("p", "Storage full · practice marks cannot be saved", "warn"));
  main.append(hero);
  const assessment = finding(s);
  assessment.append(jump("Review", "Review the evidence"));
  const home = section("Home", element("p", s.synced ?
    s.home.length + " gate event received on reconnect. See the timeline for the original time." :
    "Status unavailable while disconnected. Home events arrive on reconnect."));
  home.append(jump("System", "Inspect system"));
  columns([assessment, timeline(s,true)], [gpsPanel(s),home]);
}
function review(s) {
  main.append(element("h1", "Was I followed today?"));
  const assessment = finding(s);
  assessment.prepend(element("p", "Inconclusive · " + clock(s.trip,s.at) + " UTC", "eyebrow warn"));
  assessment.append(element("p", s.trip.review.limitations), jump("Evidence","Inspect sources"));
  const notes = section("What remains uncertain",
    element("p","Shared travel or borrowed equipment could explain a warning. No camera footage or independent tracker confirmation is available."),
    element("p","Selector evidence unavailable. This replay cannot establish identity or intent."), jump("Patterns","Compare journeys"));
  if (s.synced) notes.append(row("Final rule · " + s.trip.review.rule, s.trip.review.urgency));
  columns([assessment, timeline(s)], [gpsPanel(s), notes]);
}
function patterns(s) {
  main.append(element("h1","Same route, different reports"),
    element("p","Matching intervals ending at " + clock(s.trip,s.at) + " UTC. Both trips use the same GPS trace."));
  const homeHeading = element("h2","Home · previous 30 days");
  if (s.synced) {
    homeHeading.tabIndex = -1;
    main.append(button("Jump to home history ↓", () => {
      homeHeading.focus({preventScroll:true});
      homeHeading.scrollIntoView({block:"start"});
    }));
  }
  const compare = key => {
    const x = snapshot(key,s.at);
    return section(key === "journey" ? "Marked journey" : "Quiet control",
      row("Owner marks", x.marks.length), row("Phone warnings", x.warnings),
      row("GPS covered", duration(x.at - x.missing)), row("GPS missing",duration(x.missing)),
      row("Receiver overflows",x.faults.length),
      button("Review this trip →", () => { scenario.value = key; go("Review"); }));
  };
  const chart = section("Reports along the journey");
  for (const key of ["journey", "control"]) {
    const x = snapshot(key,s.at);
    const track = element("div", undefined, "reportline");
    track.setAttribute("aria-hidden","true");
    for (const r of Object.values(x.trip.review.observations)) {
      if (r.at > s.at) continue;
      const dot = element("span", r.kind === "mark" ? "●" : "◆", r.kind);
      dot.style.left = (r.at * 100 / s.at) + "%";
      track.append(dot);
    }
    const label = key === "journey" ? "Marked journey" : "Quiet control";
    const marks = x.marks.length + (x.marks.length === 1 ? " mark" : " marks");
    const warnings = x.warnings + (x.warnings === 1 ? " warning" : " warnings");
    chart.append(row(label, marks + " · " + warnings),track);
    if (x.marks.length || x.warnings) {
      const times = element("details");
      times.append(element("summary","Report times · UTC"));
      for (const r of Object.values(x.trip.review.observations)) {
        if (r.at <= x.at) times.append(element("p", clock(x.trip, r.at) + " · " + labels[r.kind] + " · segment " + r.segment));
      }
      chart.append(times);
    }
  }
  chart.append(element("p","● Owner mark   ◆ Phone warning · " + clock(s.trip,0) + " – " + clock(s.trip,s.at) + " UTC"));
  main.append(chart);
  columns([compare("journey")],[compare("control")]);
  main.append(section("How to read this comparison", element("p",
    "Practice marks are excluded. Repeated deliveries count once. The control tests the same route without a warning or owner marks. Two simulations cannot establish a historical trend.")));
  if (!s.synced) {
    main.append(section("Home history", element("p","Reconnect to compare past Tuesdays.")));
    return;
  }
  const history = trips.home_baseline;
  main.append(homeHeading,
    element("p",history.span.join(" to ") + " · UTC. Typical vehicle arrivals use the median of at least " +
      history.min_days + " complete Tuesdays at that hour. Incident periods and camera outages exclude the whole hour."));
  const cards = history.hours.map(h => section("Tuesday · " + h.hour + ":00–" + (h.hour + 1) + ":00",
    row("Typical arrivals", h.median === null ? "Insufficient history" : h.median, h.median === null ? "warn" : "accent"),
    row("Usable Tuesdays", h.eligible + " of " + history.possible),
    row("Time used", h.eligible * 60 + " min"),
    row("Hours excluded", h.incidents + " incident · " + h.outages + " outage" + (h.outages === 1 ? "" : "s"))));
  columns([cards[0]], [cards[1]]);
}
function evidence(s) {
  main.append(element("h1","Evidence availability"));
  const marks = section("Incident marks");
  for (const [id, r] of s.marks) {
    const media = s.trip.evidence[id];
    marks.append(row(clock(s.trip,r.at) + " · " + id, "Camera " + media.camera + " / audio " + media.audio));
  }
  for (const r of s.extra) marks.append(row(clock(s.trip,r.at) + " · " + r.id, "Practice only"));
  if (!s.marks.length && !s.extra.length) marks.append(element("p","No marks at this point."));
  const report = {synthetic:true, scenario:scenario.value, start_utc:s.trip.start_utc, elapsed_s:s.at,
    observations:s.events.map(([at,label,source]) => ({at_s:at,label,source})), gps_intervals:s.coverage,
    camera:"missing", audio:"disabled", practice_marks:s.extra};
  const preview = element("details"), link = element("a","Download synthetic JSON");
  link.href = "data:application/json;charset=utf-8," + encodeURIComponent(JSON.stringify(report,null,2));
  link.download = "signalweave-" + scenario.value + "-" + s.at + ".json";
  preview.append(element("summary","Preview export"), element("p",
    "Includes displayed observations, practice marks and GPS coverage through this step. No coordinates or media."), link);
  columns([marks,section("Synthetic snapshot",preview)],[gpsPanel(s)]);
}
function render() {
  $("#confirmreset").hidden = true;
  const s = snapshot(scenario.value, Number(point.value));
  for (const tab of tabs) {
    if (tab.textContent === page) tab.setAttribute("aria-current","page");
    else tab.removeAttribute("aria-current");
  }
  $("#next").disabled = point.selectedIndex === point.length - 1;
  main.replaceChildren();
  if (page === "Now") now(s);
  if (page === "Review") review(s);
  if (page === "Patterns") patterns(s);
  if (page === "Evidence") evidence(s);
  if (page === "System") {
    main.append(element("h1","System health"));
    const drill = section("Storage drill",element("p",
      "Simulate a failed write. Try a mark in Now, restore storage here and retry. Existing marks stay intact."),
      button(storageFull ? "Restore practice storage" : "Simulate full storage", () => {
        storageFull = !storageFull;
        go("System");
        $("#notice").textContent = storageFull ? "Practice storage full." : "Practice storage available.";
      }),jump("Now","Try a mark"));
    columns([health(s),gpsPanel(s)],[drill, section("Replay behavior",element("p",
      "The portable node buffers observations during the outage. The replay restarts from a saved journal and retries delivery after reconnect. Practice marks stay separate.")),
      section("Home",element("p",s.synced ? "Reconnected · " + s.home.length + " gate event received" : "Status unknown while offline"))]);
  }
}

async function start() {
  const embedded = $("#fixture");
  trips = embedded ? JSON.parse(embedded.textContent) : await (await fetch("tactical.json")).json();
  if (![trips.journey,trips.control,trips.home_baseline].every(t => t.provenance.synthetic === true)) throw Error("Invalid fixture");
  for (const [at,name] of [[90,"Departure"],[160,"GPS outage"],[320,"First stop"],[330,"RF overflow"],
    [340,"Restart"],[530,"Second stop"],[560,"After stops"],[1220,"Reconnect"]]) {
    point.add(new Option(duration(at) + " · " + name, at));
  }
  for (const tab of tabs) tab.onclick = () => go(tab.textContent);
  point.onchange = scenario.onchange = () => { $("#notice").textContent = ""; render(); };
  $("#next").onclick = () => { point.selectedIndex++; point.onchange(); };
  $("#reset").onclick = () => {
    const count = practice.journey.length + practice.control.length;
    if (!count) return $("#clear").click();
    $("#resetquestion").textContent = "Clear practice marks across both scenarios (" + count + " total)?";
    $("#confirmreset").hidden = false;
    $("#keep").focus();
  };
  $("#keep").onclick = () => {
    $("#confirmreset").hidden = true;
    $("#reset").focus();
  };
  $("#clear").onclick = () => {
    storageFull = false;
    practice.journey.length = practice.control.length = 0;
    scenario.value = "journey";
    point.selectedIndex = 0;
    go("Now");
    $("#notice").textContent = "Both practice sessions cleared.";
  };
  point.value = "560";
  render();
}
start().catch(() => { main.textContent = "Synthetic rehearsal unavailable. Reload the complete demo."; });
