"use strict";
// The server's own version, and what the helper on it can do for an admin: a backup, the switch to a version that was
// prepared there, and the way back (ADR-0043). The page only asks; the helper decides. The server stops for a while then, so
// this keeps asking until it answers again. Text only, as everywhere. `askFirst` is in options.js; `api`, `$`, `el` in app.js.
const SERVER_ASKS_MS = 3000, SERVER_LONG_MS = 10 * 60000;
const SERVER_WHY = {
  limit: "the last one was too short a time ago",
  full: "there are too many backups that the helper made. Move or delete some on the server",
  space: "there is not enough free space on the server's disk",
  target: "the server had other versions by then",
  late: "it was asked for too late",
  changed: "the folder or the settings on the server were changed since it was prepared. Prepare it again there",
  other_version: "the server runs another version than the one it was prepared for. Prepare it again there",
  image_gone: "it is not on the server any more. Prepare it again there",
  broker_gone: "a part of it is not on the server. Prepare it again there",
  stopped: "a part of the server is stopped, and this would start it",
  missing: "a part of the server that ran before has no container any more. If it was taken away on purpose, run python3 scripts/server_helper.py install on the server, and it is not expected any more",
  data: "the version before cannot use the data as it is now, or would protect the accounts less. A person at the server can decide that",
  unfinished: "an earlier upgrade did not end well. Somebody has to look at the server",
  failed: "a step did not work. The log on the server says which",
  unhealthy: "the new version did not work",
  interrupted: "the server was cut off or stopped meanwhile",
  unwritten: "it is done, but the server's disk did not take a note of that, so a restart of the machine would undo it. Make room there",
};
const SERVER_BACK_WHY = { ...SERVER_WHY, changed: "the folder or the settings on the server were changed since the switch", image_gone: "that version is not on the server any more" };
const SERVER_DID = { backup: "The backup", upgrade: "The switch to the prepared version", back: "The way back" };
const SERVER_OPEN = { backup: "A backup", upgrade: "An upgrade", rollback: "A way back" };
const SERVER_ENDED = {
  done: ["is done.", "good"], refused: ["was refused", "bad"], not_done: ["was not done, and the server runs as before", "bad"],
  went_back: ["did not work, and the version before runs again", "bad"], needs_person: ["did not end well. Somebody has to look at the server", "bad"],
};
// `serverLost`: since when it is not known whether a request arrived, because no answer came. `serverSeen`: the last request seen before.
const SERVER_LOST_MS = 30000;
let serverTimer = 0, serverGen = 0, serverSince = 0, serverLost = 0, serverSeen = null, serverProject = null;

// Every answer names the page that the server hands out now. After an upgrade an open page is the old one, for every role.
function checkPage(now) {
  if (!now || now === $("meta[name=signalweave-page]").content || !$("#newpage").hidden) return;
  const b = el("button", "Load the new page", "quiet"); b.type = "button"; b.onclick = () => location.reload();
  $("#newpage").append("The server was changed, and this page is the old one. ", b);
  $("#newpage").hidden = false;
}

const serverFlags = (h) => (h && h.project !== "signalweave" ? ` --project ${h.project}` : "");
function serverCommand(before, command) {
  const p = el("p", `${before} `, "muted"); p.append(el("code", command));
  return p;
}
function serverResult(last) {
  const [said, look] = SERVER_ENDED[last.result], why = last.reason && (last.action === "back" ? SERVER_BACK_WHY : SERVER_WHY)[last.reason];
  return el("p", `${SERVER_DID[last.action]} (${when(last.at)}) ${said}${last.result === "done" ? "" : why ? `: ${why}.` : "."}`, look);
}

function askServer(action, target, title, text, label) {
  const send = async (more) => {
    try {
      await api("/api/server/requests", { method: "POST", body: JSON.stringify({ action, target, ...more }) });
      return false;
    } catch (e) {
      if (e instanceof SignedOut || e.status < 500) throw e;
      return true;  // no answer, or not a clear one, so it can have arrived all the same
    }
  };
  askFirst(title, text, label, true, send, (lost) => {
    serverSince = performance.now(); serverLost = lost ? serverSince : 0;
    if (tab === "Admin") loadServer(); else go("Admin");
  });
}
function serverButton(text, action, target, title, about, label) {
  const b = el("button", text, "quiet"); b.type = "button";
  b.onclick = () => askServer(action, target, title, about, label);
  return b;
}

const SERVER_STOPS = "The dashboard is away meanwhile, for some minutes at most. Nodes keep their events and send them afterwards.";
function drawServer(s) {
  const box = $("#server"), h = s.helper, busy = !!s.request && ["waiting", "taken"].includes(s.request.state);
  box.replaceChildren(el("p", `Runs version ${s.version}.`));
  if (h) serverProject = h;
  $("#servermsg").textContent = !busy ? "" : s.request.state === "waiting" ? "Asked for. The helper on the server looks every 15 seconds."
    : "The helper on the server is at work. The dashboard can be away for some minutes; this page waits for it.";
  if (h && h.last) box.append(serverResult(h.last));
  if (h && h.last && h.last.lost) box.append(el("p", "The version before could not use the data of the new one, so the data is that of just before the switch, with the events since added. Deletions, consent, settings and accounts changed since then have to be repeated: helper.log on the server lists them.", "bad"));
  if (s.request && s.request.state === "expired") box.append(el("p", `${SERVER_DID[s.request.action]} was asked for (${when(s.request.asked)}), and there is no answer to it here. The helper does nothing about it any more.`, "bad"));
  if (!s.possible) {
    box.append(el("p", "This server keeps its data in PostgreSQL. The helper that starts, backs up and upgrades a server does not work with that.", "muted"));
    return;
  }
  if (!h) {
    box.append(serverCommand("No helper is installed on the server. One starts the server after a reboot, and lets an admin make a backup and switch to a prepared version here. Once, on the server:",
      "python3 scripts/server_helper.py install --updates"));
    return;
  }
  if (!s.runs) {
    if (!busy) box.append(serverCommand(`The helper on the server was last heard of at ${when(h.at)}. On the server:`, `python3 scripts/server_helper.py status${serverFlags(h)}`));
    return;
  }
  if (h.open) {
    box.append(el("p", `${SERVER_OPEN[h.open]} was begun on the server and did not end, and it needs a person. Nothing can be done here before that.`, "bad"),
      serverCommand("On the server, this names the commands that end it:", `python3 scripts/server_helper.py status${serverFlags(h)}`));
    return;
  }
  if (h.person) {
    box.append(serverCommand("Somebody has to look at the server before anything can be done here. On the server:", `python3 scripts/server_helper.py status${serverFlags(h)}`));
    return;
  }
  const later = (kind) => h.free_from[kind] && Date.parse(h.free_from[kind]) > serverNow() ? `Possible again from ${when(h.free_from[kind])}.` : "";
  const row = (text, button, wait) => {
    const p = el("p", `${text} `);
    if (wait) p.append(el("span", wait, "muted")); else if (button && !busy) p.append(button);
    box.append(p);
  };
  if (!h.offer) box.append(serverCommand("No other version is prepared. On the server, in its folder, after git pull (a server from a bundle: move the folder as docs/INSTALL.md shows, then add --bundle and the bundle's folder):", `python3 scripts/server_upkeep.py prepare${serverFlags(h)}`));
  else if (h.offer.why) row(`Version ${h.offer.version} was prepared, but ${SERVER_WHY[h.offer.why]}.`);
  else row(`Version ${h.offer.version} is prepared.`, serverButton(`Switch to ${h.offer.version}`, "upgrade", h.offer.id, `Switch the server to ${h.offer.version}?`,
    `It runs ${s.version} now. A backup is made first. ${SERVER_STOPS} If the new version does not work, the server goes back by itself.`, "Switch"), later("change"));
  if (h.back && h.back.why) {
    row(`The way back to version ${h.back.version} is not open here now: ${SERVER_BACK_WHY[h.back.why]}.`);
    if (h.back.why === "changed") box.append(serverCommand("It is still possible at the server, with the directory of the backup from just before the switch:", `python3 scripts/server_upkeep.py rollback DIRECTORY${serverFlags(h)}`));
  } else if (h.back) row(`The way back to version ${h.back.version} is open here until ${when(h.back.until)}.`, serverButton(`Go back to ${h.back.version}`, "back", h.back.id,
    `Go back to ${h.back.version}?`, `The server runs ${s.version} now. The data stays as it is. ${SERVER_STOPS}`, "Go back"), later("change"));
  row(`Backups that the helper made and that are still on the server: ${h.backups} of at most ${h.most}. They hold personal data and all keys. It deletes none.`,
    h.backups >= h.most ? null : serverButton("Make a backup", "backup", "", "Make a backup on the server?",
      `It is made on the server's own disk, with the events, the accounts and all keys. ${SERVER_STOPS}`, "Make it"), later("backup"));
}

// Asks until nothing is waited for. No answer is what is expected while the server is stopped, and at any time it can be
// there again a little later.
async function loadServer() {
  if (!me || me.role !== "admin") return;
  const n = ++serverGen, mine = session, still = () => n === serverGen && mine === session && me && tab === "Admin";
  const say = (text) => { $("#servermsg").textContent = text; };
  clearTimeout(serverTimer);
  let again = false;
  try {
    const s = await api("/api/server", { limit: 10000 });
    if (!still()) return;
    drawServer(s);
    again = !!s.request && ["waiting", "taken"].includes(s.request.state);
    if (serverLost && (s.request ? s.request.id : null) !== serverSeen) serverLost = 0;  // it did arrive
    if (serverLost) {
      again = performance.now() - serverLost < SERVER_LOST_MS;
      say(again ? "It is not known whether the server got what you asked for. This page looks again."
        : "The server does not have what you asked for. Nothing was begun, and you can ask again.");
      if (!again) serverLost = 0;
    } else serverSeen = s.request ? s.request.id : null;
    if (!again) serverSince = 0;
    else serverSince ||= performance.now();
  } catch (e) {
    if (e instanceof SignedOut || !still()) return;
    if (e.status === 404) { say("The server runs a version that does not know this. Load the page again."); return; }
    if (!serverSince && e.status) { say(e.message); return; }
    again = true;
    say(serverLost ? "The server does not answer, so it is not known whether it has what you asked for. This page goes on asking."
      : serverSince ? "The server does not answer now. That is expected while the helper is at work. This page waits for it."
        : `${e.message[0].toUpperCase()}${e.message.slice(1)}. This page goes on asking.`);
  }
  if (!again) return;
  if (serverSince && performance.now() - serverSince > SERVER_LONG_MS) $("#servermsg").replaceChildren(
    serverCommand("This takes longer than ten minutes. On the server:", `python3 scripts/server_helper.py status${serverFlags(serverProject)}`));
  serverTimer = setTimeout(loadServer, SERVER_ASKS_MS);
}

function forgetServer() {
  clearTimeout(serverTimer);
  serverGen++; serverSince = serverLost = 0; serverSeen = serverProject = null;
  ["#server", "#servermsg"].forEach((s) => $(s).replaceChildren());
}
