"use strict";

// A single Overview session. Local civil time sets quiet hours, monotonic time sets reminder cadence.
function alertRules() {
  const last = new Map();
  return function evaluate(report, settings, date, elapsed) {
    const minute = date.getHours() * 60 + date.getMinutes();
    const { start, end, level, cooldown } = settings;
    const quiet = start < end ? minute >= start && minute < end : start > end && (minute >= start || minute < end);
    const groups = new Map(), active = new Set();
    let announce = false;
    for (const group of report.nodes) {
      for (const issue of group.issues) {
        if (issue.ignored || level === "off" || (level === "error" && issue.severity !== "error")) continue;
        if ((report.maintenance || []).some((m) => m.node === group.node && (!m.sensor || m.sensor === issue.sensor))) continue;
        const key = JSON.stringify([group.node, issue.id, issue.severity]);
        if (active.has(key)) continue;
        active.add(key);
        groups.set(group.node, (groups.get(group.node) || 0) + 1);
        if (!quiet && (!last.has(key) || elapsed - last.get(key) >= cooldown * 60000)) {
          last.set(key, elapsed);
          announce = true;
        }
      }
    }
    for (const key of last.keys()) if (!active.has(key)) last.delete(key);
    return { groups, announce, quiet };
  };
}
