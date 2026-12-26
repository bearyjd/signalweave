"use strict";
// The version of the server and of each node, and the switch to another one that is on the node already (ADR-0037).
// Text only, as everywhere. `askFirst`, `sentText` and `closeAsk` are in options.js; `api`, `$`, `el` and the rest in app.js.
const WENT_BACK = { not_delivered: "the server got no event from it in time", not_started: "it did not start",
  interrupted: "the switch was cut off", refused: "the node's check of it failed, and nothing was changed" };

function switchVersion(n, to) {
  askFirst(`Switch ${n.node_id} to ${to}?`,
    `It runs ${n.active} now. The switch takes some seconds, in which nothing is observed. Events that wait on the node are kept. If the server gets no event from ${to} within five minutes, the node goes back by itself.`,
    "Switch", true,
    (more) => api(`/api/nodes/${encodeURIComponent(n.node_id)}/settings`, { method: "POST",
      body: JSON.stringify({ release: { from: n.active, to }, ...more }) }),
    (out) => {
      $("#versionsmsg").textContent = sentText(out);
      if (tab === "Admin") load("Admin"); else go("Admin");
    });
}

function lastSwitch(n) {
  if (n.waiting) return el("td", "A switch is waiting for the node.", "muted");
  if (n.last_switch === "trying") return el("td", `Switching to ${n.last_to}. The node says so when it is done.`, "muted");
  if (n.last_switch === "done") return el("td", `Switched to ${n.last_to}.`, "good");
  if (n.last_switch === "went_back") return el("td", `Not on ${n.last_to}: ${WENT_BACK[n.reason] || "it did not work"}.`, "bad");
  return el("td", "none", "muted");
}

function drawVersions(list) {
  const busy = (n) => n.waiting || n.last_switch === "trying";
  if (!list.nodes.some((n) => n.waiting)) $("#versionsmsg").textContent = "";
  const head = ["Where", "Runs now", "Before it", "Prepared", "Last switch"], admin = me.role === "admin";
  if (admin) head.push("Switch");
  table($("#versions"), head, [["Server", list.server, "", "", "", ...(admin ? [""] : [])], ...list.nodes.map((n) => {
    if (!n.reported) return [n.node_id, el("td", "does not say", "muted"), "", "", "", ...(admin ? [""] : [])];
    const row = [n.node_id, n.active || "a version with its own name", n.previous || "none", n.staged || "none", lastSwitch(n)];
    if (admin) {
      const td = el("td");
      if (n.switchable && !busy(n)) {
        for (const [to, word] of [[n.staged, "Switch to"], [n.previous === n.staged ? null : n.previous, "Go back to"]]) {
          if (!to) continue;
          const b = el("button", `${word} ${to}`, "quiet"); b.type = "button"; b.setAttribute("aria-label", `${word} ${to} on ${n.node_id}`);
          b.onclick = () => switchVersion(n, to);
          td.append(b);
        }
      }
      row.push(td);
    }
    return row;
  })], "");
}
