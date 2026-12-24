"use strict";
// API tokens (ADR-0033, experimental): the card on the Admin view. Loaded before app.js, whose helpers (api, el, $) it uses
// only once that has run. A new token is in the page only until it is hidden, the view is left or somebody signs out.
const TOKEN_STATE = { active: "active", ended: "ended", revoked: "revoked", maker_changed: "ended: its maker's account was changed",
  ahead: "refused: made later than the server's clock says it is. Check that clock first. If it is right now, revoke the token and make another" };
const tokenSees = (t) => `${t.view === "operator" ? "an operator's view" : "a viewer's view"}, ${t.events ? "with single events" : "figures only"}`;
let tokensGen = 0, tokenShown = null;  // the id of the new one that is in the page

function hideToken() {
  ["#tokentext", "#tokencurl", "#tokencopied"].forEach((s) => $(s).replaceChildren());
  $("#tokennew").hidden = true;
  tokenShown = null;
}
function leaveTokens() {  // the view is left, or somebody signed out
  hideToken();
  $("#tokenform").reset(); $("#tokenmsg").textContent = "";
}
function resetTokens() {
  leaveTokens(); tokensGen++;
  $("#tokenform button").disabled = false;
  $("#tokens").replaceChildren();
}

async function loadTokens() {
  const n = ++tokensGen, { tokens } = await api("/api/tokens");
  if (n !== tokensGen) return;  // asked for again since
  table($("#tokens"), ["Name", "Sees", "Made by", "Ends", "Last used", "State", ""], tokens.map((t) => {
    const td = el("td");
    if (["active", "ahead"].includes(t.state)) {
      const b = el("button", "Revoke", "quiet"); b.type = "button"; b.setAttribute("aria-label", `Revoke ${t.name}`);
      b.onclick = () => revokeToken(t);
      td.append(b);
    }
    return [t.name, tokenSees(t), t.by, when(t.ends), t.used ? `${when(t.used)} from ${t.used_from}` : "never",
      el("td", TOKEN_STATE[t.state] ?? t.state, t.state === "active" ? "good" : "muted"), td];
  }), "There is no token.");
}
async function revokeToken(t) {
  if (!confirm(`Revoke the token ${t.name}? Whatever uses it stops at once. This cannot be undone.`)) return;
  let said = `${t.name} is revoked.`;
  try {
    const { recorded } = await api(`/api/tokens/${t.id}/revoke`, { method: "POST" });
    if (t.id === tokenShown) hideToken();  // another new one may still have to be copied
    if (!recorded) said += " The audit log could not be written; the server tries again within an hour.";
  } catch (e) {
    if (e instanceof SignedOut) return;
    said = e.status < 500 ? `Could not revoke ${t.name}: ${e.message}`
      : `Not known whether ${t.name} was revoked: ${e.message}. The list shows its state.`;
  }
  await tokensChanged(said);
}
async function tokensChanged(said) {
  try { await loadTokens(); } catch (e) { if (e instanceof SignedOut) return; said += ` The list could not be loaded again: ${e.message}. Reload the page to see it.`; }
  if (tab === "Admin") $("#tokenmsg").textContent = said;
}

function setUpTokens() {
  $("#tokenform").onsubmit = async (ev) => {
    ev.preventDefault();
    const f = ev.target, button = f.querySelector("button"), mine = shown;
    const body = { name: f.name.value, view: f.view.value, days: Number(f.days.value), events: f.events.checked, password: f.password.value };
    f.password.value = "";
    hideToken();
    button.disabled = true;
    $("#tokenmsg").textContent = "";
    let said = "";
    try {
      const { id, token } = await api("/api/tokens", { method: "POST", body: JSON.stringify(body) });
      if (mine !== shown) said = `The token ${body.name} was made while you were away, so it was not shown. Revoke it and make another.`;
      else {
        f.reset();
        $("#tokentext").textContent = token;
        tokenShown = id;
        $("#tokencurl").textContent = `curl ${location.protocol === "https:" ? "--cacert ca.crt " : ""}-H @token-header ${location.origin}/api/summary`;
        $("#tokennew").hidden = false;
        $("#tokennew").focus();
        said = `The token ${body.name} is made.`;
      }
    } catch (e) {
      if (e instanceof SignedOut) return;
      said = e.status < 500 ? `No token was made: ${e.message}`  // else its answer may be lost, and the token with it
        : `Not known whether the token ${body.name} was made: ${e.message}. If it is in the list, revoke it and make another.`;
    }
    button.disabled = false;
    await tokensChanged(said);
  };
  $("#tokencopy").onclick = async () => {
    let said = "Copied.";
    try { await navigator.clipboard.writeText($("#tokentext").textContent); }
    catch {  // a browser offers this only over https, and may ask first
      getSelection().selectAllChildren($("#tokentext"));
      said = "It is selected: copy it with your keyboard or the menu.";
    }
    if (!$("#tokennew").hidden) $("#tokencopied").textContent = said;
  };
  $("#tokendone").onclick = () => { hideToken(); $("#tokenform").elements.name.focus(); };
  addEventListener("pagehide", leaveTokens);  // the browser may keep the page, to go back to
}
