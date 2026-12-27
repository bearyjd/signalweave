"use strict";
// What a sensor is, chosen by name from what was prepared on its node (ADR-0031), and the question before it. Like the rest
// of the page: text only, and nothing is kept in the browser. A password or code typed here is sent once and never held.
// `api`, `$`, `el` and the rest come from app.js, which runs after this file.
const sentText = (out) => (out.pushes === "off" ? `Sent (command ${out.seq}), but this node has settings pushes switched off.`
  : `Sent (command ${out.seq}); waiting for the node.`);

function askCode(on) {  // the code of a second step (ADR-0034), beside the password
  const field = $("#askform").elements.code;
  field.value = ""; field.required = !!on; $("#askcoderow").hidden = !on;
  clockNote();
  if (!on) $("#askclock").hidden = true;
}
// Ask, with the password if `secret`, and with a code if the account has a second step. `send` gets what to add to the request; `done` its answer. A refusal keeps the box open.
let asking = 0;
function askFirst(title, text, go, secret, send, done) {
  const mine = ++asking, box = $("#askbox"), pw = $("#askpw"), code = $("#askform").elements.code;
  $("#asktitle").textContent = title; $("#asktext").textContent = text; $("#askgo").textContent = go;
  $("#askerror").textContent = ""; $("#askgo").disabled = false;
  pw.value = ""; pw.required = secret; $("#askpwrow").hidden = !secret;
  askCode(secret && me.second_step);
  $("#askform").onsubmit = async (ev) => {
    ev.preventDefault();
    const more = secret ? { password: pw.value, ...(me.second_step ? { code: code.value } : {}) } : {};
    pw.value = code.value = ""; $("#askgo").disabled = true; $("#askerror").textContent = "";
    try {
      const out = await send(more);
      if (mine === asking) closeAsk();
      done(out);
    } catch (e) {
      if (e instanceof SignedOut) return;  // the sign-in form is already up
      if (e.need === "code" && me && !me.second_step) { me.second_step = true; codeFields(true); }  // turned on elsewhere since
      if (mine === asking) { askCode(secret && me.second_step); $("#askerror").textContent = e.message; $("#askgo").disabled = false; if (secret) pw.focus(); }
    }
  };
  $("#askcancel").onclick = closeAsk;
  box.onclose = () => { if (!box.open) closeAsk(); };  // closed with the Escape key; not if it was opened again since
  if (!box.open) box.showModal();
}
function closeAsk() {
  asking++;
  $("#askpw").value = $("#askform").elements.code.value = "";
  if ($("#askbox").open) $("#askbox").close();
}

async function chooseOption(node, sensor, choice, real) {
  const what = choiceName(choice), none = choice.option === "absent", mine = session, at = tab, n = ++asking;
  let seen = "";
  try { if (!none) seen = await sayOtherSensor(node, sensor); } catch (e) { unlessSignedOut(e); return; }
  if (mine !== session || at !== tab || n !== asking) return;  // somebody went on meanwhile
  askFirst(none ? `No sensor in place of ${sensor}?` : `Use ${what} for ${sensor}?`,
    (real ? `This starts a real sensor on ${node}, as soon as the node receives it. What it observes is stored.`
      : none ? `${node} then stops this simulated sensor. You can choose it again later.`
        : `${node} changes as soon as it receives it.`) + seen,
    none ? "Use no sensor" : real ? "Start the real sensor" : "Use it", real,
    (more) => api(`/api/nodes/${encodeURIComponent(node)}/settings`, { method: "POST",
      body: JSON.stringify({ options: { [sensor]: choice.option }, ...more }) }),
    (out) => {
      $("#optionsmsg").textContent = sentText(out);
      if (tab === "Admin") load("Admin"); else go("Admin");
    });
}

function drawOptions(list) {
  $("#optionscard").hidden = !list.length;
  if (!list.some((s) => s.waiting)) $("#optionsmsg").textContent = "";  // answered: the result is with the other changes
  const head = ["Node", "Sensor", "Now"], admin = me.role === "admin";
  if (admin) head.push("Choose");
  table($("#options"), head, list.map((s) => {
    const now = s.choices.find((o) => o.chosen), failed = s.choices.find((o) => o.fallback), cell = el("td", now ? choiceName(now) : "unknown");
    if (failed) cell.append(el("div", `The node kept crashing with ${choiceName(failed)} and went back to what was installed. Look at the device, then you can choose it again.`, "bad"));
    if (s.waiting) cell.append(el("div", "A change is waiting for the node.", "muted"));
    const row = [s.node_id, s.sensor_id, cell];
    if (admin) {
      const td = el("td");
      if (!s.waiting) td.append(...s.choices.filter((o) => !o.chosen && !o.option.startsWith("scan-")).map((o) => choiceButton(s.node_id, s.sensor_id, o)));
      row.push(td);
    }
    return row;
  }), "");
}
function choiceButton(node, sensor, o, quiet = "quiet") {
  const b = el("button", choiceName(o), quiet); b.type = "button"; b.setAttribute("aria-label", `Use ${choiceName(o)} for ${sensor}`);
  b.onclick = () => chooseOption(node, sensor, o, o.real !== false);
  return b;
}
// The buttons of the setup checklist: only what the node itself offers.
const setupChoices = (c) => c.options.filter((o) => !o.startsWith("scan-")).map((o) => choiceButton(c.node_id, c.sensor_id,
  { option: o, adapter: null, real: o !== "absent" }, ""));

function forgetOptions() {
  closeAsk();
  $("#askform").onsubmit = (ev) => ev.preventDefault();
  ["#asktitle", "#asktext", "#askgo", "#askerror", "#options", "#optionsmsg"].forEach((s) => $(s).replaceChildren());
  $("#optionscard").hidden = true;
}
