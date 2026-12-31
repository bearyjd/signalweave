"""Browser test of a running dashboard. Not collected by pytest: it needs Playwright and Chromium.

    SW_URL=http://localhost:8080 SW_USER=me SW_PASSWORD=... python tests/dashboard_smoke.py

Needs an admin account and data from the last 90 days, vehicle arrivals included: without them the run FAILS and the
checks that need one are listed as "not run". SW_EXPECT_ARRIVALS=0, for a server where none are expected, lists those
checks as "not run" without failing. SW_VIEWER_USER and SW_VIEWER_PASSWORD name a viewer account
and add a check that nothing of the admin's is left for a viewer who signs in next in the same tab.
SW_OPERATOR_USER and SW_OPERATOR_PASSWORD name an operator account and add what an operator is shown. The three
states of a new, a simulated and a real install are in tests/dashboard_states.py, which needs no server.
SW_MASKED_ZONE names a zone that the one camera offering the preview masks (the editor checks that it never shows).
SW_CHROMIUM picks a browser binary other than Playwright's default. SW_IGNORE_TLS=1 accepts a certificate from a
private CA. It only reads and exports, unless SW_WRITE_TESTS=1: that also saves retention settings and DELETES the
exported day, replaces the saved alert rules, makes and revokes API tokens, and turns second steps at sign-in on and
off, so use it on a throwaway copy of the
database only. SW_SHOTS names a directory for screenshots of the
History view and of views that could not load.
"""
from __future__ import annotations

import base64
import contextlib
import csv
import hashlib
import hmac
import json
import os
import re
import sqlite3
import struct
import sys
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

FLAGGED_NONE = "Nothing is currently flagged"  # the empty list says this, never "all clear"
URL = os.environ.get("SW_URL", "http://localhost:8080").rstrip("/")
USER, PASSWORD = os.environ.get("SW_USER", "me"), os.environ["SW_PASSWORD"]
WRITE = os.environ.get("SW_WRITE_TESTS") == "1"
EXPECT_ARRIVALS = os.environ.get("SW_EXPECT_ARRIVALS", "1") != "0"
VIEWER, VIEWER_PASSWORD = os.environ.get("SW_VIEWER_USER"), os.environ.get("SW_VIEWER_PASSWORD")
OPERATOR, OPERATOR_PASSWORD = os.environ.get("SW_OPERATOR_USER"), os.environ.get("SW_OPERATOR_PASSWORD")
MASKED = os.environ.get("SW_MASKED_ZONE")  # a zone the camera masks: it must never be reported, listed, drawn or sent
NOT_REMOVED = ["The latest camera preview frame and its detection boxes are not deleted.", "Backups keep the data."]
SHOTS = os.environ.get("SW_SHOTS")
SITE = ["UTC"]  # the server's time zone, from /api/me after the first sign-in: the page shows times in it
PIXEL = base64.b64decode(  # a 1x1 PNG
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def shown(ts: str) -> str:
    """A server time as the page writes it."""
    if SITE[0] == "UTC":
        return ts[:19].replace("T", " ") + "Z"
    return datetime.fromisoformat(ts).astimezone(ZoneInfo(SITE[0])).isoformat(" ", "seconds")


def snapshot(page, name: str) -> None:
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/{name}.png", full_page=True)


def png(width: int, height: int) -> bytes:
    """A solid grey PNG of this size: frames with different shapes tell the editor's map which one it drew."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


# each tab and something that exists only once its data has been drawn
TABS = {"Overview": "#feed tr td", "Activity": "#coverage:not(:empty)", "History": "#histstatus:not(:empty)",
        "Patterns": "#patternsout h2", "Tactical": "#tacticalout h2",
        "Timeline": "#tlrows > *", "Radio": "#rf > *", "Admin": "#audit tr td"}

results: list[tuple[str, bool, str]] = []
skipped: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    results.append((name, bool(ok), str(detail)))
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  ({detail})" if detail != "" else ""))


def not_run(name: str, why: str = "no arrivals on the server") -> None:
    skipped.append(name)
    print(f"not run  {name}  ({why})")


# what of an earlier user's page is still there: filled boxes, shown restricted cards, the preview, typed dates, a tick
LEFTOVERS = """() => [
  ...["presence", "zones-map", "linesnoroom", "zonecam", "zonelist", "zonemsg", "walklist", "walkmsg", "countplace",
      "linelist", "linesaid", "linestoday", "lines", "lineweeks",
      "countlist", "countmsg", "countnote", "storage", "nodes", "adapters",
      "cmdmsg", "commands", "pushresults", "options", "optionsmsg", "versions",
      "versionsmsg", "server", "servermsg", "asktitle", "asktext", "askgo", "askerror",
      "retention", "retentionmsg", "datamsg", "levelmsg", "consents", "consentmsg", "forgetmsg",
      "chain", "audit", "tokens", "tokenmsg", "tokentext", "tokencurl", "tokencopied",
      "accounts", "accountsmsg", "signinnote", "steptitle", "stepsaid", "stepasktext", "stepkeytext", "stepcodelist",
      "stepmsg", "placessaid", "placestrouble", "placeslist", "placesnobody", "zoneseen",
      "lab", "maintnode", "maintmsg", "nodemsg", "diagnostic", "forgotten",
      "setupcount", "setupsteps", "setupnext",
      "watchgone", "watchmsg", "histwatched", "histtitle", "histstatus", "histnote", "histrows", "histmsg",
      "histtype", "histzone", "histnode", "histsensor", "loaderror", "reportmsg"]
      .filter((id) => document.getElementById(id).textContent),
  ...[...document.querySelectorAll("#presencecard, #zonecard, #zonetools, #zonedraft, #walkbox, #countbox, "
                                   + "#previewcard, #maintenancetools, #setupcard, #optionscard, "
                                   + "#linestodaycard, #linescard, .admin")]
      .filter((n) => !n.hidden).map((n) => "shown " + (n.id || n.textContent.slice(0, 40))),
  // the list belongs to whoever is signed in: empty with nobody signed in, and no admin buttons for a viewer
  ...(!document.getElementById("login").hidden && document.getElementById("attention").textContent
      ? ["attention"] : []),
  ...(!document.getElementById("login").hidden && (location.hash || document.getElementById("histday").value
      || document.getElementById("loadedat").textContent) ? ["address, day or time of the last load"] : []),
  ...(document.querySelector("#whoname").textContent.includes("(viewer)") && document.querySelector("#attention button")
      ? ["attention buttons"] : []),
  ...(document.querySelector("#preview").hasAttribute("src") ? ["preview image"] : []),
  ...[...document.querySelectorAll(
        "#data input, #zonename, #linename, #askform input, #histcover, #reportform input, #tokenform input, "
                                   + "#stepplaces input")]
      .filter((i) => (i.type === "checkbox" ? i.checked !== i.defaultChecked : i.value))
      .map((i) => "typed " + (i.name || i.id))]"""


LOADING: set = set()  # requests started and not yet finished or failed (filled by watch_loading)


def watch_loading(page) -> None:
    page.on("request", lambda r: LOADING.add(r))
    page.on("requestfinished", lambda r: LOADING.discard(r))
    page.on("requestfailed", lambda r: LOADING.discard(r))


def wait_until_not_loading(page, path: str, timeout_ms: int = 15000) -> None:
    """Wait until no request for `path` is still loading, instead of sleeping for a guessed time. Requests of an
    ended session are answered late when the server is busy; the 401 they get is expected, so the flag that allows it
    must stay up until they have been answered."""
    waited = 0
    while any(path in r.url for r in list(LOADING)) and waited < timeout_ms:
        page.wait_for_timeout(50)
        waited += 50
    check(f"{path} requests of the ended session have been answered", waited < timeout_ms, f"{waited} ms")


def sign_in(page, user: str, password: str) -> None:
    page.fill("input[name=username]", user)
    page.fill("input[name=password]", password)
    page.click("#login button")
    expect(page.locator("#whoname")).to_contain_text(user)
    page.wait_for_selector(TABS["Overview"])


ISSUE = {"id": "a" * 16, "node": "edge-1", "sensor": "cam", "cause": "failed", "severity": "error",
         "first_seen": "2026-01-01T00:00:00Z", "text": "<img src=x onerror=window.pwned=1>", "ignored": False,
         "ignored_until": None, "fix": "<b>Restart</b> the edge service."}
OFFLINE = {**ISSUE, "id": "b" * 16, "node": "edge-2", "sensor": None, "cause": "node_offline", "text": "Stopped."}


SERVER = {**ISSUE, "id": "c" * 16, "node": None, "sensor": None, "cause": "ingest_silent",
          "text": "Several nodes stopped.", "fix": "Check that the broker and core are running."}
CHECKING = ("<b>Core was away</b> or its clock changed, so it cannot yet say all is well: 2 nodes not heard from "
            "since. It can say more by 12:15:00Z.")


def overview_again(page, tab) -> None:
    """Leave the Overview and come back, then wait until the page has drawn from every request it makes.

    The Overview draws when the slowest of its requests is back. On a larger database that was /api/sensors; after
    the sensor_status and feed speed-ups it can be the summary or the health feed, so wait for all of them (the
    page's Promise.all), then for the drawing."""
    tab("Activity")
    waits = ["**/api/sensors", "**/api/attention", "**/api/summary?days=1", "**/api/events?type=sensor.health**",
             "**/api/events?prefix=vision.**", "**/api/events?type=audit.privacy_drop**"]
    with contextlib.ExitStack() as stack:
        for pattern in waits:
            stack.enter_context(page.expect_response(pattern))
        tab("Overview")
    page.wait_for_timeout(150)


def made_up(items: list[dict], suppressed: int = 0, empty: bool = False, checking: str | None = None,
            suppressed_on: str | None = "edge-2") -> str:
    nodes = {}
    for i in items:
        nodes.setdefault(i["node"], {"node": i["node"], "suppressed": 0, "issues": []})["issues"].append(i)
    if suppressed:
        nodes[suppressed_on]["suppressed"] = suppressed
    live = [i for i in items if not i["ignored"]]
    return json.dumps({"status": ("attention" if live else "checking" if checking else "ignored" if items else "clear"),
                       "checking": ({"nodes": 2, "until": "2026-01-01T12:15:00Z", "text": checking}
                                    if checking else None),
                       "generated": "2026-01-01T00:00:00Z",
                       "nodes_seen": 0 if empty else 2,
                       "counts": {"error": len(live), "warning": 0, "ignored": len(items) - len(live),
                                  "suppressed": suppressed}, "nodes": list(nodes.values())})


def attention_panel(page, tab, role: str) -> None:
    """The needs-attention panel on the Overview. The server's answer is made up here so that the cases are fixed."""
    answer, posts, failing = [made_up([])], [], [False]

    def on_get(route) -> None:
        if failing[0]:
            route.fulfill(status=500, content_type="application/json", body='{"detail": "broken"}')
        elif route.request.method == "GET":
            route.fulfill(content_type="application/json", body=answer[0])
        else:
            posts.append((route.request.url[len(URL):], route.request.post_data_json, route.request.headers))
            ignoring = route.request.url.endswith("/api/attention/ignore")
            answer[0] = made_up([{**ISSUE, "ignored": ignoring}])
            route.fulfill(content_type="application/json", body=json.dumps({"ignored_until": "2026-01-02T00:00:00Z"}))

    def refresh() -> None:  # leave the Overview and come back: that asks the server again
        overview_again(page, tab)

    page.route("**/api/attention**", on_get)
    refresh()
    box = page.locator("#attention")
    try:
        expect(box).to_contain_text(FLAGGED_NONE, timeout=5000)
    except AssertionError:
        pass
    check(f"{role} attention: the empty list says nothing is flagged", FLAGGED_NONE in box.inner_text(),
          box.inner_text()[:60])
    answer[0] = made_up([], empty=True)
    refresh()
    check(f"{role} attention: no nodes seen is not called all clear",
          "No node has reported" in box.inner_text() and FLAGGED_NONE not in box.inner_text(),
          box.inner_text()[:60])
    answer[0] = made_up([{**ISSUE, "ignored": True}])
    refresh()
    check(f"{role} attention: only ignored items is not called all clear",
          "Nothing new needs attention" in box.inner_text() and FLAGGED_NONE not in box.inner_text(),
          box.inner_text()[:60])
    answer[0] = made_up([], checking=CHECKING)
    refresh()
    check(f"{role} attention: checking after core was away is not called all clear",
          "cannot yet say all is well" in box.inner_text() and FLAGGED_NONE not in box.inner_text()
          and "No node has reported" not in box.inner_text(), box.inner_text()[:80])
    check(f"{role} attention: markup in the checking line stays text",
          box.locator("b").count() == 0 and "<b>Core was away</b>" in box.inner_text()
          and f"can say more by {shown('2026-01-01T12:15:00Z')[11:]}" in box.inner_text(), box.inner_text()[-60:])
    answer[0] = made_up([{**ISSUE, "ignored": True}], checking=CHECKING)
    refresh()
    check(f"{role} attention: only ignored items while checking is not called nothing new",
          "cannot yet say all is well" in box.inner_text() and "Nothing new needs attention" not in box.inner_text()
          and FLAGGED_NONE not in box.inner_text(), box.inner_text()[:80])
    answer[0] = made_up([ISSUE], checking=CHECKING)
    refresh()
    check(f"{role} attention: the items are listed and the checking line stands under them",
          box.locator("li").count() == 1
          and box.inner_text().rstrip().endswith(shown("2026-01-01T12:15:00Z")[11:] + "."),
          box.inner_text()[-60:])
    answer[0] = made_up([SERVER, OFFLINE], suppressed=3, suppressed_on=None)
    refresh()
    check(f"{role} attention: the server item has its own heading and says what is hidden under it",
          box.locator("h3").all_inner_texts()[0] == "Server (core and broker)"
          and "3 items from nodes that went silent at the same time are hidden under this one" in box.inner_text()
          and "hidden while it is offline" not in box.inner_text(), box.inner_text()[:120])
    answer[0] = made_up([ISSUE, OFFLINE], suppressed=3)
    refresh()
    expect(box.locator("li")).to_have_count(2)
    check(f"{role} attention: grouped by node", box.locator("h3").all_inner_texts() == ["edge-1", "edge-2"])
    check(f"{role} attention: markup in a text stays text",
          box.locator("img, b").count() == 0 and "<img" in box.inner_text()
          and page.evaluate("() => window.pwned === undefined"))
    check(f"{role} attention: each item has one fix step", box.locator("li").count() == 2
          and box.inner_text().count("What to do:") == 2)
    check(f"{role} attention: the suppressed count is shown",
          "3 more items on this node are hidden" in box.inner_text())
    status = page.locator("#attentionstatus")
    check(f"{role} attention: the time of the list is shown", status.inner_text().startswith("As of "),
          status.inner_text())
    failing[0] = True
    refresh()
    try:
        expect(status).to_contain_text("Could not refresh", timeout=5000)
    except AssertionError:
        pass
    check(f"{role} attention: a failed refresh says the list may be out of date, and the rest of the Overview stays",
          "out of date" in status.inner_text() and box.locator("li").count() == 2
          and page.locator("#stats").inner_text() != "", status.inner_text())
    failing[0] = False
    refresh()
    expect(status).to_contain_text("As of ")
    buttons = box.locator("button")
    if role != "admin":
        check(f"{role} attention: no ignore button", buttons.count() == 0, buttons.count())
        return
    check("admin attention: an ignore button on every item", buttons.count() == 2, buttons.count())
    failing[0] = True
    buttons.first.click()
    try:
        expect(box).to_contain_text("Could not change that", timeout=5000)
    except AssertionError:
        pass
    check("admin attention: a failed ignore says so and the button works again",
          "Could not change that" in box.inner_text() and buttons.first.is_enabled(), box.inner_text()[:80])
    failing[0] = False
    buttons.first.focus()
    page.keyboard.press("Enter")  # by keyboard alone
    page.wait_for_function("() => document.querySelector('#attention details')")
    check("admin attention: ignoring by keyboard posts the id with the anti-forgery header",
          posts and posts[0][0] == "/api/attention/ignore" and posts[0][1]["id"] == ISSUE["id"]
          and posts[0][2].get("x-signalweave") == "1", posts[:1])
    check("admin attention: an ignored item moves under Ignored", "Ignored (1)" in box.inner_text()
          and "Nothing new needs attention" in box.inner_text() 
          and FLAGGED_NONE not in box.inner_text())
    box.locator("summary").focus()
    page.keyboard.press("Enter")
    box.locator("details button").focus()
    page.keyboard.press("Enter")
    page.wait_for_function("() => !document.querySelector('#attention details')")
    check("admin attention: stop ignoring by keyboard", posts[-1][0] == "/api/attention/unignore", posts[-1][0])
    page.unroute("**/api/attention**")


MAINT = {"node": "edge-1", "sensor": None, "until": "2026-01-01T04:00:00Z", "by": "admin", "held": 2,
         "text": "In maintenance until 2026-01-01T04:00Z."}
MAINT_SENSOR = {**MAINT, "node": "<b>edge-9</b>", "sensor": "<i>cam</i>", "held": 1}


def with_maintenance(answer: str, items: list[dict]) -> str:
    out = json.loads(answer)
    out["maintenance"] = items
    out["counts"]["maintenance"] = len(items)
    return json.dumps(out)


PRIVACY = {"level": "standard", "profile": "production", "levels": ["minimal", "standard", "extended"],
           "consents": [], "items": [
               {"id": "keep-standard", "text": "Standard data is kept for 90 days. <img src=x onerror=window.pwned=1>"},
               {"id": "consent", "text": "Consent for edge-1/gps ends 2026-02-01T00:00:00Z."}]}
CONSENTS = {"days": [30, 90, 365], "consents": [
    {"node_id": "edge-1", "sensor_id": "gps", "state": "active", "ends": "2026-02-01T00:00:00Z",
     "remaining_s": 5, "stopped": False},
    {"node_id": "edge-1", "sensor_id": "wifi", "state": "expired", "ends": "2026-01-01T00:00:00Z",
     "remaining_s": 0, "stopped": True},
    {"node_id": "edge-3", "sensor_id": "ble", "state": "expired", "ends": "2026-01-02T00:00:00Z",
     "remaining_s": 0, "stopped": False, "stop_failed": True}],
    "without_deadline": [{"node_id": "edge-2", "sensor_id": "cam"}]}


COUNTED_AT = "2026-01-05T00:00:00Z"


def privacy_panel(page, tab, role: str) -> None:
    """The privacy statement on the Overview and, for an admin, the controls. The server's answers are made up here."""
    posts, asked, outcome = [], [], ["ok"]

    def on_privacy(route) -> None:
        route.fulfill(content_type="application/json", body=json.dumps(PRIVACY))

    def on_other(route) -> None:
        req = route.request
        asked.append(req.url[len(URL):])
        if req.method == "GET":
            route.fulfill(content_type="application/json", body=json.dumps(CONSENTS))
            return
        body = req.post_data_json
        posts.append((req.url[len(URL):], req.method, body, req.headers))
        if req.url.endswith("/forget"):
            if "confirm" not in body:
                route.fulfill(content_type="application/json", body=json.dumps(
                    {"dry_run": True, "count": 0 if body.get("sensor") == "none" else 5,
                     "by_type": {"sensor.health": 5}, "not_removed": NOT_REMOVED}))
            elif outcome[0] == "changed":
                route.fulfill(status=409, content_type="application/json",
                              body='{"detail": "the data changed since the count: now 6"}')
            else:
                route.fulfill(content_type="application/json", body=json.dumps({"dry_run": False, "removed": 5,
                                                                              "not_removed": NOT_REMOVED}))
        elif req.url.endswith("/level"):
            lowers = body.get("level") == "minimal"  # made up: only the lowest level keeps data for less time
            if body.get("dry_run"):
                route.fulfill(content_type="application/json", body=json.dumps(
                    {"dry_run": True, "level": body["level"], "lowers": lowers, "count": 7 if lowers else 0,
                     "as_of": COUNTED_AT, "by_category": {"standard": 7} if lowers else {}}))
            else:
                route.fulfill(content_type="application/json", body=json.dumps(
                    {"level": body["level"], "applies": "next sweep", "lowers": lowers,
                     "to_delete": body.get("expect", 0)}))
        else:
            route.fulfill(content_type="application/json",
                          body='{"ends": "2026-05-01T00:00:00Z", "level": "minimal", "applies": "next sweep"}')

    page.route("**/api/privacy", on_privacy)
    page.route("**/api/privacy/**", on_other)
    tab("Activity")
    with page.expect_response("**/api/privacy"):
        tab("Overview")
    page.wait_for_timeout(150)
    card = page.locator("#privacycard")
    check(f"{role} privacy: the statement is shown to every role, one sentence per line",
          card.is_visible() and page.locator("#privacy li").count() == 2
          and page.locator("#privacy li").first.inner_text().startswith("Standard data is kept for 90 days"),
          page.locator("#privacy li").all_inner_texts())
    check(f"{role} privacy: markup in the statement stays text",
          page.locator("#privacy img").count() == 0 and page.evaluate("window.pwned") is None)
    if role != "admin":
        asked.clear()
        page.evaluate("() => { location.hash = '#/admin'; }")  # the view is not offered, so ask for it by address
        page.wait_for_timeout(400)
        check(f"{role} privacy: no controls are shown and no admin route is asked",
              not page.locator("#privacycontrols").is_visible() and not any("consents" in a for a in asked), asked)
        page.unroute("**/api/privacy")
        page.unroute("**/api/privacy/**")
        tab("Overview")
        return
    tab("Admin")
    page.wait_for_selector("#consents tr td")
    check("admin privacy: the controls are shown, with the level the server reports",
          page.locator("#privacycontrols").is_visible() and page.input_value("#levelpick") == "standard"
          and page.locator("#levelpick option").count() == 3)
    texts = page.locator("#consents tr:has(td)").all_inner_texts()
    check("admin privacy: each consent says when it ends, or that it ended and the sensor is stopped",
          len(texts) == 4 and f"consent ends {shown('2026-02-01T00:00:00Z')}" in texts[0]
          and f"consent ended {shown('2026-01-01T00:00:00Z')}; stopped" in texts[1]
          and "no deadline" in texts[3], texts)
    check("admin privacy: a stop the node never accepted says what to do, not just waiting",
          "did not accept the stop" in texts[2] and "allow remote settings" in texts[2]
          and "waiting" not in texts[2], texts)
    page.select_option("#levelpick", "minimal")
    n = len(posts)
    page.once("dialog", lambda d: d.dismiss())
    page.click("#levelform button")
    expect(page.locator("#levelmsg")).to_contain_text("Nothing has changed yet")
    page.wait_for_timeout(300)
    check("admin privacy: lowering the level first asks what it would delete, and cancelling changes nothing",
          len(posts) == n + 1 and posts[-1][:3] == ("/api/privacy/level", "PUT", {"level": "minimal", "dry_run": True})
          and "7 stored records would be deleted" in page.locator("#levelmsg").inner_text(), posts[n:])
    page.once("dialog", lambda d: d.accept())
    page.click("#levelform button")
    expect(page.locator("#levelmsg")).to_contain_text("older data is deleted")
    check("admin privacy: a confirmed lower level repeats the counted number and says older data is deleted",
          posts[-1][:3] == ("/api/privacy/level", "PUT", {"level": "minimal", "confirm": "level", "expect": 7,
                                                             "as_of": COUNTED_AT})
          and posts[-1][3]["x-signalweave"] == "1", posts[-1][:3])
    page.select_option("#levelpick", "extended")
    n = len(posts)
    page.click("#levelform button")  # no dialog handler: a confirmation here would be dismissed and send nothing
    expect(page.locator("#levelmsg")).to_contain_text("nothing is deleted by it")
    check("admin privacy: raising the level needs no confirmation",
          len(posts) == n + 2 and posts[-1][2] == {"level": "extended"}, posts[n:])
    page.locator("#consents tr:has(td)").nth(3).locator("select").select_option("90")
    # an Admin reload (the pending-command poll ends with one) while a deadline is chosen must not reset the choice
    page.evaluate("admin()")
    page.wait_for_timeout(1500)
    check("admin privacy: a reload of the Admin view keeps a deadline choice that is being made",
          page.locator("#consents tr:has(td)").nth(3).locator("select").input_value() == "90",
          page.locator("#consents tr:has(td)").nth(3).locator("select").input_value())
    page.locator("#consents tr:has(td)").nth(3).locator("button", has_text="Set deadline").click()
    expect(page.locator("#consentmsg")).to_contain_text("now ends")
    check("admin privacy: setting a deadline sends the node, the sensor and the chosen days",
          posts[-1][:3] == ("/api/privacy/consent", "POST", {"node_id": "edge-2", "sensor_id": "cam", "days": 90}),
          posts[-1][:3])
    check("admin privacy: an expired consent is renewed explicitly, and says it does not switch on",
          "does not switch on" in page.locator("#consents tr:has(td)").nth(1).inner_text())
    asks: list = []
    page.once("dialog", lambda d: (asks.append(d.message), d.dismiss()))
    page.locator("#consents tr:has(td)").first.locator("button", has_text="Remove deadline").click()
    check("admin privacy: removing a deadline names the sensor and its node", asks and "gps on edge-1" in asks[0], asks)
    # forget: count first, nothing deleted until a confirmed second request
    check("admin forget: the Forget button is off until a count has been made", page.locator("#forgetgo").is_disabled())
    page.fill("#forgetform input[name=sensor]", "cam1")
    page.click("#forgetcount")
    expect(page.locator("#forgetmsg")).to_contain_text("5 events match")
    check("admin forget: the count says what a deletion leaves behind",
          "preview" in page.locator("#forgetmsg").inner_text())
    check("admin forget: the count request carries no confirmation and enables Forget",
          posts[-1][1:3] == ("POST", {"sensor": "cam1"}) and page.locator("#forgetgo").is_enabled(), posts[-1][2])
    n = len(posts)
    page.once("dialog", lambda d: d.dismiss())
    page.click("#forgetgo")
    page.wait_for_timeout(300)
    check("admin forget: cancelling the confirmation deletes nothing", len(posts) == n)
    page.fill("#forgetform input[name=zone]", "yard")
    check("admin forget: changing the filter switches Forget off again", page.locator("#forgetgo").is_disabled())
    page.click("#forgetcount")
    expect(page.locator("#forgetmsg")).to_contain_text("5 events match")
    page.once("dialog", lambda d: d.accept())
    page.click("#forgetgo")
    expect(page.locator("#forgetmsg")).to_contain_text("Deleted 5 events.")
    check("admin forget: the result says what it did not remove",
          "Not removed:" in page.locator("#forgetmsg").inner_text()
          and "Backups" in page.locator("#forgetmsg").inner_text(), page.locator("#forgetmsg").inner_text())
    check("admin forget: the confirmed request repeats the filter and the counted number",
          posts[-1][2] == {"sensor": "cam1", "zone": "yard", "confirm": "forget", "expect": 5}, posts[-1][2])
    check("admin forget: Forget is off again after a deletion", page.locator("#forgetgo").is_disabled())
    outcome[0] = "changed"
    page.click("#forgetcount")
    expect(page.locator("#forgetmsg")).to_contain_text("5 events match")
    page.once("dialog", lambda d: d.accept())
    page.click("#forgetgo")
    expect(page.locator("#forgetmsg")).to_contain_text("data changed since the count")
    page.fill("#forgetform input[name=sensor]", "none")
    page.fill("#forgetform input[name=zone]", "")
    page.click("#forgetcount")
    expect(page.locator("#forgetmsg")).to_contain_text("0 events match")
    check("admin forget: nothing to delete leaves Forget off", page.locator("#forgetgo").is_disabled())
    forget_period(page, posts)
    page.unroute("**/api/privacy")
    page.unroute("**/api/privacy/**")
    tab("Overview")


def forget_period(page, posts: list) -> None:
    """Forget deletes the period the form shows: a count made in another time zone is not good for it."""
    form, go, message = "#forgetform input[name=%s]", page.locator("#forgetgo"), page.locator("#forgetmsg")
    page.fill(form % "sensor", "")
    page.fill(form % "forget_since", "2026-01-10")
    page.fill(form % "forget_until", "2026-01-11")

    def count() -> dict:
        page.click("#forgetcount")
        expect(message).to_contain_text("5 events match")
        return posts[-1][2]

    def confirmation() -> str:
        said = []
        page.once("dialog", lambda d: (said.append(d.message), d.dismiss()))
        go.click()
        return said[0]

    local, said = count(), confirmation()
    check("admin forget: the confirmation names the period",
          f"from {shown(local['since'])} up to {shown(local['until'])}" in said
          and shown(local["since"]).startswith("2026-01-10 00:00"), said)
    if page.locator("#tzbox").is_visible():
        page.select_option("#tzpick", "UTC")
        check("admin forget: another time zone switches Forget off and clears the count",
              go.is_disabled() and message.inner_text() == "", message.inner_text())
        asked = count()
        check("admin forget: a new count is for the period in the zone now shown",
              (asked["since"], asked["until"]) == ("2026-01-10T00:00:00Z", "2026-01-11T00:00:00Z") and asked != local
              and "from 2026-01-10 00:00:00Z up to 2026-01-11 00:00:00Z" in confirmation(), asked)
        held = []
        page.route("**/api/range?**", held.append)
        page.click("#forgetcount")
        while not held:
            page.wait_for_timeout(50)
        page.select_option("#tzpick", "")
        held[0].continue_()
        page.wait_for_timeout(700)
        page.unroute("**/api/range?**")
        check("admin forget: a count still running when the time zone changes does not switch Forget on",
              go.is_disabled() and message.inner_text() == "", message.inner_text())
    else:
        not_run("admin forget: another time zone switches Forget off", "the site's time zone is UTC")
    page.fill(form % "forget_since", "")
    page.fill(form % "forget_until", "")


def maintenance_panel(page, tab, role: str) -> None:
    """Maintenance rows in the needs-attention panel, and the admin's control. The server's answer is made up here."""
    answer, posts, failing = [with_maintenance(made_up([OFFLINE]), [MAINT, MAINT_SENSOR])], [], [False]

    def on_route(route) -> None:
        if route.request.method == "GET":
            route.fulfill(content_type="application/json", body=answer[0])
        elif failing[0]:
            route.fulfill(status=500, content_type="application/json", body='{"detail": "broken"}')
        else:
            posts.append((route.request.url[len(URL):], route.request.post_data_json, route.request.headers))
            ending = route.request.url.endswith("/end")
            answer[0] = with_maintenance(made_up([OFFLINE]), [] if ending else [MAINT])
            route.fulfill(content_type="application/json", body=json.dumps({"until": "2026-01-01T04:00:00Z"}))

    def refresh() -> None:
        overview_again(page, tab)

    page.route("**/api/attention**", on_route)
    refresh()
    box = page.locator("#attention")
    expect(box.locator("h3", has_text="In maintenance")).to_have_count(1)
    rows = box.locator("h3", has_text="In maintenance").locator("xpath=following-sibling::ul[1]/li")
    texts = rows.all_inner_texts()
    ends = "2026-01-01T04:00Z" if SITE[0] == "UTC" else shown("2026-01-01T04:00:00Z")
    check(f"{role} maintenance: each target is a row with its fixed end time and what it holds back",
          len(texts) == 2 and f"edge-1: In maintenance until {ends}. (2 items held back)" in texts[0]
          and "(1 item held back)" in texts[1], texts)
    check(f"{role} maintenance: markup in a node or sensor name stays text",
          "<b>edge-9</b> / <i>cam</i>" in texts[1] and box.locator("b, i").count() == 0, texts[-1:])
    check(f"{role} maintenance: other items are still listed and the target is not called a problem",
          box.locator("h3").all_inner_texts() == ["edge-2", "In maintenance"] and "Stopped." in box.inner_text()
          and "Problem" not in texts[0], box.locator("h3").all_inner_texts())
    tools = page.locator("#maintnode")
    if role != "admin":
        check(f"{role} maintenance: no end button and no control", box.locator("button").count() == 0
              and not page.locator("#maintstart").is_visible(), box.locator("button").count())
        page.unroute("**/api/attention**")
        return
    check("admin maintenance: the control is shown with the real nodes and sensors, and the 4 hour default",
          page.locator("#maintstart").is_visible() and tools.locator("option").count() >= 2
          and page.locator("#maintminutes").input_value() == "240"
          and "(whole node)" in tools.locator("option").first.inner_text(), tools.locator("option").count())
    check("admin maintenance: the control says what maintenance does not hold back",
          "never held back" in page.locator("#maintstart").locator("xpath=../following-sibling::p[2]").inner_text())
    failing[0] = True
    page.click("#maintstart")
    try:
        expect(page.locator("#maintmsg")).to_contain_text("Could not change that", timeout=5000)
    except AssertionError:
        pass
    msg = page.locator("#maintmsg").inner_text()
    check("admin maintenance: a failed start says so", "Could not change that" in msg, msg)
    failing[0] = False
    answer[0] = with_maintenance(made_up([OFFLINE]), [])
    refresh()
    page.select_option("#maintminutes", "60")
    page.locator("#maintstart").focus()
    page.keyboard.press("Enter")  # by keyboard alone
    page.wait_for_function("() => document.querySelector('#attention').innerText.includes('In maintenance until')")
    node, sensor = json.loads(tools.input_value())
    check("admin maintenance: starting posts the target and minutes with the anti-forgery header",
          posts and posts[0][0] == "/api/attention/maintenance"
          and posts[0][1] == {"node": node, "sensor": sensor, "minutes": 60}
          and posts[0][2].get("x-signalweave") == "1", posts[:1])
    ender = box.locator("button", has_text="End maintenance")
    check("admin maintenance: the row has an End button with a name", ender.count() == 1
          and "edge-1" in (ender.first.get_attribute("aria-label") or ""), ender.count())
    ender.first.focus()
    page.keyboard.press("Enter")
    page.wait_for_function("() => !document.querySelector('#attention').innerText.includes('In maintenance')")
    check("admin maintenance: ending posts the target", posts[-1][0] == "/api/attention/maintenance/end"
          and posts[-1][1] == {"node": "edge-1", "sensor": None}, posts[-1])
    page.unroute("**/api/attention**")


ADVISORIES = [
    {"id": "d" * 16, "node": "<b>edge-3</b>", "sensor": None, "cause": "restart_loop", "severity": "warning",
     "text": "This node has been started again after a crash 3 times in the last 30 minutes and now waits 40 seconds "
             "before it starts <img src=x onerror=window.pwned=1>.", "fix": "Read the edge service's log once."},
    {"id": "e" * 16, "node": None, "sensor": None, "cause": "baseline_drift", "severity": "warning",
     "experimental": True, "direction": "higher", "text": "The usual-hours baseline may be out of date: 12 against 3.",
     "fix": "Check that the camera still sees the same scene."}]


SERVER_STORAGE = {
    "id": "f" * 16, "node": None, "sensor": None, "cause": "server_storage", "severity": "error",
    "text": "The server cannot write to its database, so nothing new is being stored. The list above is from before "
            "that. The nodes keep their events and send them again.", "fix": "On the server, free space (df -h)."}


def storage_table(page, tab) -> None:
    """The sizes are made up here; the rest of the Admin view is the server's own."""
    mb = 1_000_000
    sizes = {"database_bytes": 3000 * mb, "used_bytes": 2500 * mb, "reusable_bytes": 500 * mb, "warn_bytes": 2048 * mb,
             "free_disk_bytes": 700 * mb, "free_warn_bytes": 1024 * mb, "events_by_type": {"weather.observation": 7}}
    page.route("**/api/storage", lambda route: route.fulfill(content_type="application/json", body=json.dumps(sizes)))

    def load(first: str) -> str:
        tab("Overview")
        tab("Admin")
        expect(page.locator("#storage")).to_contain_text(first)
        return page.locator("#storage").inner_text()

    text = load("in use2500.0 MB")
    check("storage: use, freed space, file and free disk are apart, and both warnings show",
          all(t in text for t in ("500.0 MB", "3000.0 MB", "700.0 MB (low)", "Over the 2048 MB warning size")), text)
    for width in (390, 1100):
        page.set_viewport_size({"width": width, "height": 900})
        snapshot(page, f"admin-storage-{width}")
    sizes.update(used_bytes=100 * mb, reusable_bytes=2900 * mb, free_disk_bytes=9000 * mb)
    text = load("in use100.0 MB")
    check("storage: the size warning goes after deleting, though the file is as large",
          "3000.0 MB" in text and "warning size" not in text and "(low)" not in text, text)
    sizes.update(reusable_bytes=None, free_disk_bytes=None, used_bytes=3000 * mb)
    text = load("in use3000.0 MB")
    check("storage: a store that cannot tell shows only its size",
          "Freed" not in text and "Free on" not in text and "null" not in text and "NaN" not in text, text)
    page.unroute("**/api/storage")


def node_care(page, tab, role: str) -> None:
    """The sensor strips are the server's own. The node list and the forgotten list are made up here and the two
    writes are answered here, so nothing is changed on the server; the diagnostic is the server's own."""
    tab("Overview")
    server = page.request.get(URL + "/api/sensors/timeline").json()["sensors"]
    expect(page.locator("#timeline .striprow")).to_have_count(len(server))
    strip = page.locator("#timeline .strip").first
    check(f"{role} node care: one strip per sensor with 96 cells and its states in words",
          len(server) >= 1 and strip.locator(".cell").count() == 96
          and "last 24 hours:" in (strip.get_attribute("aria-label") or ""), strip.get_attribute("aria-label"))
    simulated = sum(s["synthetic"] for s in server)
    badges = page.locator("#timeline .simbadge")
    clipped = page.evaluate("() => [...document.querySelectorAll('#timeline .stripname, #timeline .stripname *')]"
                            ".filter((n) => n.scrollWidth > n.clientWidth + 1 && n.clientWidth > 0).length")
    check(f"{role} node care: every simulated strip is labelled and no name or label is cut off",
          badges.count() == simulated and clipped == 0 and all(badges.nth(i).is_visible() for i in range(simulated)),
          (badges.count(), simulated, clipped))
    if role != "admin":
        return
    real = page.request.get(URL + "/api/nodes").json()
    silent = {**real[0], "node_id": "care-silent", "stale": True, "reported": None}
    fresh = {**real[0], "node_id": "care-fresh", "stale": False}
    gone: list = []
    posts: list = []

    def on_nodes(route) -> None:
        route.fulfill(content_type="application/json",
                      body=json.dumps([fresh] if gone else [fresh, silent, real[0]]))

    def on_forgotten(route) -> None:
        rows = [{"node": "care-silent", "by": "admin", "since": "2026-01-01T00:00:00Z"}] if gone else []
        route.fulfill(content_type="application/json", body=json.dumps(rows))

    def on_write(route) -> None:
        req = route.request
        posts.append((req.url[len(URL):], req.post_data_json, req.headers.get("x-signalweave")))
        gone[:] = [] if req.url.endswith("restore") else [1]
        route.fulfill(content_type="application/json", body="{}")

    page.route("**/api/nodes", on_nodes)
    page.route("**/api/nodes/forgotten", on_forgotten)
    page.route("**/api/nodes/forget", on_write)
    page.route("**/api/nodes/restore", on_write)
    tab("Admin")
    table = page.locator("#nodes")
    expect(table.locator("button[aria-label='Forget care-silent']")).to_have_count(1)
    check("node care: a node that is reporting has no Forget button",
          table.locator("button[aria-label='Forget care-fresh']").count() == 0)
    asked: list = []
    page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    table.locator("button[aria-label='Forget care-silent']").click()
    page.wait_for_timeout(300)
    check("node care: forgetting asks first, says the login still works, and cancel sends nothing",
          not posts and asked and "broker login still works" in asked[0] and "--revoke care-silent" in asked[0], asked)
    page.once("dialog", lambda d: d.accept())
    table.locator("button[aria-label='Forget care-silent']").click()
    expect(page.locator("#forgotten button")).to_have_count(1)
    check("node care: forget posts the node with the anti-forgery header and lists it as forgotten",
          posts == [("/api/nodes/forget", {"node": "care-silent"}, "1")]
          and page.locator("#forgottenbox").is_visible(), posts)
    page.locator("#forgotten button").click()
    expect(page.locator("#forgottenbox")).to_be_hidden()
    check("node care: List again posts the node",
          posts[-1][:2] == ("/api/nodes/restore", {"node": "care-silent"}), posts)
    name = real[0]["node_id"]
    table.locator(f"button[aria-label='What can I see about {name}']").click()
    expect(page.locator("#diagnostic li").first).to_be_visible()
    lines = page.locator("#diagnostic li").all_inner_texts()
    check("node care: the diagnostic lists what core has and says what it cannot see",
          len(lines) >= 2 and lines[-1].startswith("Core cannot see the node or the network."), lines)
    for pattern in ("**/api/nodes", "**/api/nodes/forgotten", "**/api/nodes/forget", "**/api/nodes/restore"):
        page.unroute(pattern)
    tab("Overview")


def advisory_panel(page, tab, role: str) -> None:
    """Advisories beside the needs-attention list: fixed wording from the server, text only, no ignore button."""
    answer = [json.dumps({**json.loads(made_up([])), "advisories": ADVISORIES})]

    def on_route(route) -> None:
        route.fulfill(content_type="application/json", body=answer[0])

    def refresh() -> None:
        overview_again(page, tab)

    page.route("**/api/attention**", on_route)
    refresh()
    box = page.locator("#attention")
    expect(box.locator("h3", has_text="Worth a look")).to_have_count(1)
    rows = box.locator("ul.advisories > li")
    texts = rows.all_inner_texts()
    check(f"{role} advisories: each advisory is a row with its fixed text and one fix step",
          len(texts) == 2 and "Advisory" in texts[0] and texts[0].count("What to do:") == 1
          and "(restart_loop)" in texts[0] and "(baseline_drift, experimental)" in texts[1], texts)
    check(f"{role} advisories: markup in a node name or text stays text",
          "<b>edge-3</b>" in texts[0] and "<img" in texts[0] and box.locator("img, b").count() == 0
          and page.evaluate("() => window.pwned === undefined"), texts[:1])
    check(f"{role} advisories: no problem is flagged, not 'nothing is flagged', and no ignore button",
          "No problem is flagged, but there are advisories below." in box.inner_text()
          and FLAGGED_NONE not in box.inner_text() and box.locator("p.ok").count() == 0
          and box.locator("button").count() == 0,
          box.inner_text()[:80])
    answer[0] = json.dumps({**json.loads(made_up([])), "advisories": [SERVER_STORAGE, ADVISORIES[0]]})
    refresh()
    expect(rows.first).to_contain_text("(server_storage)")
    check(f"{role} advisories: a server that cannot store is a problem, said first",
          "The server has a problem" in box.locator("p").first.inner_text() and "Problem" in rows.first.inner_text()
          and "No problem is flagged" not in box.inner_text() and FLAGGED_NONE not in box.inner_text(),
          box.inner_text()[:120])
    for width in (390, 1100):
        page.set_viewport_size({"width": width, "height": 900})
        check(f"{role} advisories: no sideways scrolling at {width} px", page.evaluate(
            "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"))
        snapshot(page, f"{role}-server-storage-{width}")
    answer[0] = made_up([])
    refresh()
    check(f"{role} advisories: gone with the data", box.locator("h3", has_text="Worth a look").count() == 0)
    page.unroute("**/api/attention**")


def logout_failure(page, tab, bad_responses: list[tuple[int, str]]) -> None:
    """Sign out while the server answers 500, then while it cannot be reached: the page is cleared all the same."""
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url[len(URL):]))
    for how, fail in (("a 500", lambda route: route.fulfill(status=500, body="broken")),
                      ("no connection", lambda route: route.abort())):
        sign_in(page, USER, PASSWORD)
        tab("Admin")
        tab("Overview")
        before = page.evaluate(LEFTOVERS)
        check(f"logout with {how}: the page is filled before signing out",
              {"zones-map", "storage", "audit"} <= set(before), len(before))
        page.route("**/api/logout", fail)
        page.click("#logout")
        expect(page.locator("#login")).to_be_visible()
        left = page.evaluate(LEFTOVERS)
        check(f"logout with {how}: the page is cleared",
              not left and page.locator("#tabs").is_hidden() and page.locator("#who").is_hidden(), left or "")
        expect(page.locator("#loginerror")).to_contain_text("could not end the session")
        check(f"logout with {how}: it says the session was not ended", True)
        page.unroute("**/api/logout")
    count = len(requests)
    page.wait_for_timeout(11000)  # longer than the refresh interval
    check("failed logout: no refresh timer survives", len(requests) == count, requests[count:] or "")
    # the one failed answer was made up here; any other 500 still fails the run
    check("failed logout: the made-up 500 was seen", (500, "/api/logout") in bad_responses)
    if (500, "/api/logout") in bad_responses:
        bad_responses.remove((500, "/api/logout"))


def revert_push_check(page, tab):
    """A push the node applied (seeded straight into core's database, SW_CORE_DB: no node is connected here) can be
    reverted from the dashboard, as a new command."""
    db, py = os.environ.get("SW_CORE_DB"), os.environ.get("SW_CORE_PYTHON")
    if not (db and py):
        not_run("write: an applied push is reverted from the dashboard", "SW_CORE_DB and SW_CORE_PYTHON are not set")
        return
    adapters = page.request.get(URL + "/api/adapters").json()
    node, sensor = adapters[0]["node_id"], adapters[0]["sensor_id"]
    seed = """
import json, sys
from datetime import datetime, timezone
from signalweave_core import CoreService
from signalweave_events import make_event
db, node, sensor = sys.argv[1:]
core, when = CoreService(db), datetime.now(timezone.utc)
seq = core.queue_command(node, {"adapters": {sensor: {"enabled": False}}}, when, "seed",
                         previous={"adapters": {sensor: {"enabled": True}}})
reply = make_event(sensor_id=node + "-supervisor", node_id=node, event_type="node.command", when=when,
                   adapter="synthetic", synthetic=True, event_id="smoke-%d" % seq, retention_category="long",
                   metadata={"seq": seq, "result": "applied"})
assert core.ingest(json.dumps(reply.to_dict()), when) == "accepted"
print(seq)
"""
    import subprocess

    seq = int(subprocess.run([py, "-c", seed, db, node, sensor], check=True, capture_output=True, text=True).stdout)
    tab("Overview")
    tab("Admin")
    row = page.locator("#commands tr", has_text="seed")
    check("write: an applied push shows Applied and a Revert button",
          "Applied" in row.inner_text() and row.locator("button:has-text('Revert')").count() == 1, row.inner_text())
    page.once("dialog", lambda d: d.accept())
    row.locator("button:has-text('Revert')").click()
    expect(page.locator("#cmdmsg")).to_contain_text("Revert sent")
    expect(page.locator("#commands")).to_contain_text(f"revert of {seq}")
    check("write: after the revert the old row has no Revert button and the per-node result is pending",
          page.locator("#commands tr", has_text="seed").locator("button:has-text('Revert')").count() == 0
          and "No answer yet" in page.inner_text("#pushresults"), page.inner_text("#pushresults"))
    # the revert is pending (no node answers): the 3 s poll asks for the commands, pushes and nodes only, not the
    # storage, adapters, privacy and audit that a full reload reads, and the tables keep their rows
    for _ in range(100):  # until the full reload that the revert click started is over (its requests go out in turn)
        page.wait_for_timeout(300)
        if not any("/api/" in r.url for r in list(LOADING)):
            page.wait_for_timeout(300)
            if not any("/api/" in r.url for r in list(LOADING)):
                break
    seen: list[str] = []
    note = lambda r: seen.append(r.url[len(URL):].split("?")[0])  # noqa: E731
    page.on("request", note)
    page.wait_for_timeout(7000)
    page.remove_listener("request", note)
    api_calls = [u for u in seen if u.startswith("/api/")]
    check("write: a pending command polls the commands, pushes and nodes",
          all(u in api_calls for u in ("/api/commands", "/api/pushes", "/api/nodes")), api_calls)
    heavy = [u for u in api_calls if u in ("/api/storage", "/api/audit", "/api/adapters", "/api/privacy",
                                           "/api/retention")]
    check("write: the pending poll does not reload the rest of the Admin tab", not heavy, heavy)
    check("write: the pending poll keeps both tables filled", page.locator("#commands tr", has_text="seed").count() == 1
          and "No answer yet" in page.inner_text("#pushresults"), page.inner_text("#pushresults"))


ALERTS_LEFT = """() => ["alertbanners", "alertsummary", "alertlist", "alertmsg", "alertquietnow", "alertpast",
  "alertpastnote", "alertsite", "alertzone", "alerttype",
  "deliverystate", "deliveryrules", "deliverymsg"].filter((id) => document.getElementById(id).textContent)"""


def banner_texts(page) -> list[str]:
    return [" ".join(t.split()) for t in page.locator("#alertbanners p").all_inner_texts()]


def add_rule(page, **fields) -> None:
    """Add a rule with the form. `days`: the numbers of the days to tick."""
    page.click("#alertadd")
    expect(page.locator("#alertform")).to_be_visible()
    days = fields.pop("days", None)
    if days is not None:
        for n in range(7):
            page.locator(f"#alertdays input[value='{n}']").set_checked(n in days)
    for name, value in fields.items():
        field = page.locator(f"#alert{name}")
        if field.evaluate("n => n.tagName") == "SELECT":
            field.select_option(value)
        else:
            field.fill(value)
    page.click("#alertsave")
    expect(page.locator("#alertform")).to_be_hidden()


def saved_alerts(page, tab, arrivals: int) -> None:
    """Rules made in the page, matched by the server against its own data. Writes: the last ones stay for the handover
    check, which sees them cleared at sign-out, and `alert_cleanup` deletes them."""
    tab("Overview")
    check("alerts: the page asked the server and says how many rules there are",
          page.text_content("#alertsummary").startswith("("), page.text_content("#alertsummary"))
    page.click("#alertbox > summary")
    expect(page.locator("#alertpastnote")).not_to_have_text("Loading…")
    for rule in answers(page, "/api/alerts")["rules"]:
        page.request.delete(f"{URL}/api/alerts/rules/{rule['id']}", headers={"x-signalweave": "1"})
    tab("Radio")
    tab("Overview")
    expect(page.locator("#alertlist")).to_contain_text("No rules yet", timeout=15000)
    check("alerts: with no rules it says so, shows no banner and has nothing in the history",
          not banner_texts(page) and page.locator("#alertpast tr").count() == 0)
    zone = answers(page, "/api/alerts/choices")["zones"][0]
    day = date.fromisoformat(shown(answers(page, "/api/alerts")["generated"])[:10]).weekday()
    add_rule(page, type="vision.vehicle.entered", zone=f"={zone}", start="22:00", end="06:00", days=[0, 1, 2, 3, 4])
    expect(page.locator("#alertlist")).to_contain_text(f"Vehicle arrived in {zone}, 22:00 to 06:00, weekdays.")
    page.reload()
    page.wait_for_selector(TABS["Overview"])
    expect(page.locator("#alertlist li")).to_contain_text(f"Vehicle arrived in {zone}, 22:00 to 06:00, weekdays.")
    check("alerts: a rule is still there after a reload", page.locator("#alertlist li").count() == 1)
    page.click("#alertbox > summary")
    page.click("#alertlist button:text-is('Edit')")
    expect(page.locator("#alertform")).to_be_visible()
    check("alerts: the form shows the rule that is changed",
          (page.input_value("#alertzone"), page.input_value("#alertstart"), page.input_value("#alertend"),
           page.locator("#alertdays input:checked").count()) == (f"={zone}", "22:00", "06:00", 5))
    for n in range(7):
        page.locator(f"#alertdays input[value='{n}']").set_checked(False)
    page.click("#alertsave")
    check("alerts: a rule without a day is not sent", "at least one day" in page.inner_text("#alertmsg"))
    page.click("#alertcancel")
    page.click("#alertlist button:text-is('Switch off')")
    expect(page.locator("#alertlist li")).to_contain_text("Switched off")
    page.once("dialog", lambda d: d.accept())
    page.click("#alertlist button:text-is('Delete')")
    expect(page.locator("#alertlist")).to_contain_text("No rules yet")

    if not arrivals:
        for name in ("a matching rule shows one banner on every view", "the history lists what matched"):
            not_run("alerts: " + name)
        return
    # the last day of the data, whatever its hours: these rules match what the server has stored
    add_rule(page, type="vision.vehicle.entered", start="00:00", end="00:00", cooldown="1440")
    expect(page.locator("#alertbanners .alertbanner")).to_have_count(1)
    [rule] = answers(page, "/api/alerts")["rules"]
    match = answers(page, "/api/alerts")["alerts"][0]
    text = banner_texts(page)[0]
    check("alerts: one banner for all matches, with the count and time of the server's answer",
          f"{match['count']} match" in text and shown(match["latest"]) in text, text)
    check("alerts: a banner of simulated events says SIMULATED",
          ("SIMULATED" in text) == bool(match["simulated"]), text)
    add_rule(page, type="vision.vehicle.entered", start="00:00", end="00:00", cooldown="1440",
             source="real" if match["simulated"] == match["count"] else "simulated")
    add_rule(page, type="vision.vehicle.entered", start="00:00", end="00:00", cooldown="1440", days=[(day + 3) % 7])
    page.wait_for_timeout(500)
    check("alerts: a rule for the other kind of data, or for another day, shows none", len(banner_texts(page)) == 1,
          banner_texts(page))
    for name in TABS:
        tab(name)
        check(f"alerts: the banner is on {name}", banner_texts(page) and page.locator("#alertbanners").is_visible()
              and page.locator("#alertbanners").bounding_box()["y"] >= 0)
        snapshot(page, f"alerts-{name.lower()}")
    page.set_viewport_size({"width": 390, "height": 800})
    over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
    check("alerts: the banner fits 390px", over <= 0, over)
    snapshot(page, "alerts-banner-390")
    page.set_viewport_size({"width": 1100, "height": 900})
    page.click("#tabs button:text-is('Overview')")
    page.wait_for_selector(TABS["Overview"])
    page.locator("#alertbanners button:text-is('Show events')").click()
    page.wait_for_selector("#histrows td")
    check("alerts: a banner leads to its events", page.input_value("#histtype") == "vision.vehicle.entered"
          and shown(match["latest"]) in page.inner_text("#histrows"))
    page.locator("#alertbanners button:text-is('Dismiss')").click()
    with page.expect_response("**/api/alerts", timeout=15000):
        pass
    page.wait_for_timeout(200)
    check("alerts: a dismissed banner stays away at the next refresh", not banner_texts(page), banner_texts(page))

    tab("Overview")
    page.click("#alertpastrange button")
    expect(page.locator("#alertpast td").first).to_be_visible()
    past = [e for e in answers(page, "/api/alerts/history?days=7")["entries"] if e["rule"] == rule["id"]]
    listed = page.locator("#alertpast").inner_text()
    since = answers(page, "/api/alerts/history?days=7")["problems_since"]
    check("alerts: the history says if earlier system problems cannot be told, as the server answers",
          ("no longer stored" in page.locator("#alertpastnote").inner_text()) == bool(since), since)
    check("alerts: the history lists every match in site time with its rule",
          past and all(shown(e["first"]) in listed for e in past) and "Vehicle arrived, all day, every day" in listed,
          len(past))
    if past[0]["simulated"]:
        check("alerts: simulated matches in the history say SIMULATED",
              page.locator("#alertpast .simbadge").count() >= len(past))
    for width in (1100, 390):
        page.set_viewport_size({"width": width, "height": 800})
        page.click("#alertadd")
        expect(page.locator("#alertform")).to_be_visible()
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"alerts: rules, form and history fit {width}px", over <= 0, over)
        snapshot(page, f"alerts-rules-{width}")
        page.click("#alertcancel")
    page.set_viewport_size({"width": 1100, "height": 900})

    delivery_settings(page)
    mail_settings(page)
    failing = [500]
    page.route("**/api/alerts", lambda route: route.fulfill(status=failing[0], content_type="application/json",
                                                            body='{"detail": "broken"}'))
    try:
        expect(page.locator("#alertbanners .error")).to_contain_text("Alerts could not be checked", timeout=15000)
    except AssertionError:
        pass
    said = " ".join(banner_texts(page))
    check("alerts: a failed check says so, and since when", "They were last checked at" in said, said)
    page.unroute("**/api/alerts")
    expect(page.locator("#alertbanners .error")).to_have_count(0, timeout=15000)
    new_match(page, tab)
    page.click("#alertbox > summary")


def delivery_settings(page) -> None:
    """The address is made up and sending stays off, so nothing is sent from here."""
    if answers(page, "/api/alerts/delivery")["configured"]:
        not_run("sending alerts: the settings", "this server has an address already")
        return
    state = page.locator("#deliverystate")
    expect(state).to_contain_text("No alert is sent to an address", timeout=15000)
    check("sending alerts: without an address there is nothing to choose, test or remove",
          page.locator("#deliveryrules label").count() == 0 and page.locator("#deliverytest").is_hidden()
          and page.locator("#deliveryremove").is_hidden())
    page.fill("#deliveryaddress", "http://8.8.8.8/hook")
    page.click("#deliverysave")
    expect(page.locator("#deliverymsg")).to_contain_text("Not done")
    check("sending alerts: an address on the internet is refused, and what was typed stays",
          "own network" in page.inner_text("#deliverymsg") and page.input_value("#deliveryaddress") == "http://8.8.8.8/hook")
    page.fill("#deliveryaddress", "http://192.168.77.77:8123/api/webhook/smokesecret")
    page.fill("#deliverytoken", "smoketoken")
    page.click("#deliverysave")
    expect(state).to_contain_text("Switched off: nothing is sent to http://192.168.77.77:8123.")
    fields = page.input_value("#deliveryaddress") + page.input_value("#deliverytoken")
    check("sending alerts: the path and the token are not shown again",
          fields == "" and "smokesecret" not in page.content() and "smoketoken" not in page.content(), fields)
    with page.expect_response(lambda r: "/api/alerts/delivery" in r.url and r.request.method != "GET"):
        page.locator("#deliveryrules input").first.check()
    expect(page.locator("#deliveryrules input").first).to_be_checked()
    check("sending alerts: a chosen rule is stored", len(answers(page, "/api/alerts/delivery")["rules"]) == 1)
    for width in (1100, 390):
        page.set_viewport_size({"width": width, "height": 800})
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"sending alerts: it fits {width}px", over <= 0, over)
        snapshot(page, f"alerts-delivery-{width}")
    page.set_viewport_size({"width": 1100, "height": 900})
    page.fill("#deliverytoken", "meant-for-the-first")
    page.check("#deliveryon")
    status = page.evaluate("""async () => (await api("/api/alerts/delivery", { method: "PUT", body: JSON.stringify({
      address: "http://192.168.77.78:8123/other", token: null, format: "json", enabled: false,
      version: (await api("/api/alerts/delivery")).version }) })).configured""")
    expect(state).to_contain_text("http://192.168.77.78:8123", timeout=30000)
    check("sending alerts: what was entered for one address is not kept when another admin sets a different one",
          status and page.input_value("#deliverytoken") == "" and not page.is_checked("#deliveryon")
          and "cleared" in page.inner_text("#deliverymsg"), page.inner_text("#deliverymsg"))
    page.once("dialog", lambda d: d.accept())
    page.click("#deliveryremove")
    expect(state).to_contain_text("No alert is sent to an address")
    check("sending alerts: the address can be removed", not answers(page, "/api/alerts/delivery")["configured"])


def mail_settings(page) -> None:
    """The mail server is made up and mail stays off, so nothing is sent from here."""
    if answers(page, "/api/alerts/mail")["configured"]:
        not_run("mailing alerts: the settings", "this server has a mail server already")
        return
    state = page.locator("#mailstate")
    expect(state).to_contain_text("No alert is sent by mail", timeout=15000)
    check("mailing alerts: without a mail server there is nothing to choose, test or remove",
          page.locator("#mailrules label").count() == 0 and page.locator("#mailtest").is_hidden()
          and page.locator("#mailremove").is_hidden())
    page.fill("#mailhost", "8.8.8.8")
    page.fill("#mailsender", "signalweave@site.example")
    page.fill("#mailrecipients", "guard@site.example, night@site.example")
    page.click("#mailsave")
    expect(page.locator("#mailmsg")).to_contain_text("Not done")
    check("mailing alerts: a server on the internet is refused, and what was typed stays",
          "own network" in page.inner_text("#mailmsg") and page.input_value("#mailhost") == "8.8.8.8")
    page.fill("#mailhost", "192.168.77.79")
    page.fill("#mailuser", "smoke")
    page.fill("#mailpassword", "smokemailpassword")
    page.click("#mailsave")
    expect(state).to_contain_text("Switched off: nothing is mailed to 2 recipients through 192.168.77.79:587.")
    check("mailing alerts: the password is not shown again, the rest is for the admin to edit",
          page.input_value("#mailpassword") == "" and "smokemailpassword" not in page.content()
          and page.input_value("#mailrecipients") == "guard@site.example, night@site.example")
    page.fill("#mailhost", "192.168.77.80")
    page.click("#mailsave")
    expect(page.locator("#mailmsg")).to_contain_text("enter the password")
    check("mailing alerts: another server needs the password again",
          answers(page, "/api/alerts/mail")["host"] == "192.168.77.79")
    page.fill("#mailhost", "192.168.77.79")
    with page.expect_response(lambda r: "/api/alerts/mail" in r.url and r.request.method != "GET"):
        page.locator("#mailrules input").first.check()
    expect(page.locator("#mailrules input").first).to_be_checked()
    check("mailing alerts: a chosen rule is stored", len(answers(page, "/api/alerts/mail")["rules"]) == 1)
    for width in (1100, 390):
        page.set_viewport_size({"width": width, "height": 800})
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"mailing alerts: it fits {width}px", over <= 0, over)
        snapshot(page, f"alerts-mail-{width}")
    page.set_viewport_size({"width": 1100, "height": 900})
    page.once("dialog", lambda d: d.accept())
    page.click("#mailremove")
    expect(state).to_contain_text("No alert is sent by mail")
    check("mailing alerts: the mail server can be removed, and the form is empty again",
          not answers(page, "/api/alerts/mail")["configured"] and page.input_value("#mailrecipients") == "")


def new_match(page, tab) -> None:
    """An event is stored (straight into core's database, SW_CORE_DB) while another view is open."""
    db, py = os.environ.get("SW_CORE_DB"), os.environ.get("SW_CORE_PYTHON")
    name = "alerts: a banner appears on another view within a refresh period of the event"
    if not (db and py):
        not_run(name, "SW_CORE_DB and SW_CORE_PYTHON are not set")
        return
    import subprocess

    tab("Overview")
    add_rule(page, type="vision.animal.entered", start="00:00", end="00:00", source="simulated")
    tab("Radio")
    page.wait_for_timeout(300)
    before = banner_texts(page)
    subprocess.run([py, "-c", """
import json, sys
from datetime import datetime, timezone
from signalweave_core import CoreService
from signalweave_events import make_event
when = datetime.now(timezone.utc)
e = make_event(sensor_id="smoke-animal", node_id=sys.argv[2], event_type="vision.animal.entered", when=when,
               adapter="synthetic", synthetic=True, metadata={"track_id": "smoke", "category": "cat"})
assert CoreService(sys.argv[1]).ingest(json.dumps(e.to_dict()), when) == "accepted"
""", db, answers(page, "/api/nodes")[0]["node_id"]], check=True)
    try:
        expect(page.locator("#alertbanners")).to_contain_text("Animal arrived", timeout=12000)
    except AssertionError:
        pass
    got = [t for t in banner_texts(page) if "Animal arrived" in t]
    check(name, not any("Animal" in t for t in before) and len(got) == 1 and "1 match SIMULATED" in got[0], got)
    tab("Overview")


def alert_cleanup(page) -> None:
    for rule in answers(page, "/api/alerts")["rules"]:
        page.request.delete(f"{URL}/api/alerts/rules/{rule['id']}", headers={"x-signalweave": "1"})


def answers(page, path: str) -> dict:
    return page.request.get(URL + path).json()


def listed_times(page) -> list[str]:
    return page.locator("#histrows td[data-label=Time]").all_inner_texts()


def all_of(page, query: str) -> list[dict]:
    """Every event of a selection, by the API's own paging."""
    out, cursor = [], ""
    while True:
        got = answers(page, f"/api/history?{query}&limit=1000{cursor}")
        out += got["events"]
        if not got["more"]:
            return out
        cursor = f"&cursor={got['next']}"


def event_history(page, tab, role: str, bad_responses: list[tuple[int, str]]) -> None:
    """History: a past day and a zone, paging, the clock choice, addresses, and (admin) the export."""
    today = shown(datetime.now(timezone.utc).isoformat())[:10]
    # the newest past day that has a zone to filter by
    for back in range(1, 90):
        day = (date.fromisoformat(today) - timedelta(back)).isoformat()
        zones = answers(page, f"/api/history/choices?day={day}")["zones"]
        if zones:
            break
    else:
        not_run(f"{role} history", "no past day has an event with a zone")
        return
    tab("History")
    check(f"{role} history: it opens on today", page.input_value("#histday") == today, page.input_value("#histday"))
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 900})
        page.fill("#histday", day)
        page.select_option("#histzone", "")
        page.wait_for_function("(z) => [...document.querySelector('#histzone').options].some((o) => o.value === z)",
                               arg=zones[0])
        with page.expect_response("**/api/history?**"):
            page.select_option("#histzone", zones[0])
        want = all_of(page, urlencode({"day": day, "zone": zones[0]}))
        expect(page.locator("#histstatus")).to_contain_text(f"{len(want)} event")
        while page.inner_text("#histmore") == "Load more":
            before = page.locator("#histrows td[data-label=Time]").count()
            page.click("#histmore")
            page.wait_for_function("(n) => document.querySelectorAll('#histrows td[data-label=Time]').length > n",
                                   arg=before)
        times = listed_times(page)
        in_zone = page.locator("#histrows td[data-label='Zone or line']").all_inner_texts()
        check(f"{role} history {width}px: a past day and a zone list only that day's events there, in site time",
              times == [shown(e["timestamp"]) for e in want] and all(t.startswith(day) for t in times)
              and set(in_zone) == {zones[0]} and len(want) > 0, f"{len(times)} events of {day} in {zones[0]}")
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"{role} history {width}px: the page does not scroll sideways", over <= 0, over)
        snapshot(page, f"history-{role}-{width}")
    page.set_viewport_size({"width": 1280, "height": 900})
    listed = page.locator("#histrows tr").count()
    page.click("#histmore")
    expect(page.locator("#histmsg")).to_contain_text("Nothing new as of")
    check(f"{role} history: asking for later arrivals keeps the list", page.locator("#histrows tr").count() == listed)

    address = page.evaluate("location.hash")
    check(f"{role} history: the address names the day and the zone", f"day={day}" in address and "zone=" in address,
          address)
    page.reload()
    page.wait_for_selector(TABS["History"])
    check(f"{role} history: a reload returns to the same selection",
          page.evaluate("location.hash") == address and page.input_value("#histday") == day
          and page.input_value("#histzone") == zones[0] and page.locator("#histrows tr").count() > 1)
    page.click("#histprev")
    page.wait_for_function("(d) => document.querySelector('#histday').value !== d", arg=day)
    page.wait_for_selector(TABS["History"])
    page.go_back()
    page.wait_for_function("(d) => document.querySelector('#histday').value === d", arg=day)
    page.wait_for_selector(TABS["History"])
    check(f"{role} history: back returns to the day before the step", page.evaluate("location.hash") == address)

    if page.locator("#tzbox").is_visible():
        with page.expect_response("**/api/history?**tz=UTC**"):
            page.select_option("#tzpick", "UTC")
        expect(page.locator("#histtitle")).to_contain_text("(UTC)")
        page.wait_for_selector(TABS["History"])
        times = listed_times(page)
        check(f"{role} history: in UTC the same date is the UTC day, in UTC times",
              all(t.startswith(day) and t.endswith("Z") for t in times), times[:1])
        page.select_option("#tzpick", "")
        expect(page.locator("#histtitle")).not_to_contain_text("(UTC)")
    else:
        not_run(f"{role} history: times in UTC", "the site's time zone is UTC")

    # the types a viewer may not see: not offered, and a made-up address for one lists nothing and offers nothing
    hidden = ("presence.", "sensor.zones", "sensor.lines", "sensor.adapter", "sensor.option", "sensor.view", "node.")
    offered = page.locator("#histtype option").evaluate_all("(o) => o.map((x) => x.value)")
    if role != "admin":
        check(f"{role} history: no operator-only kind is offered", len(offered) > 1
              and not any(o.startswith(hidden) for o in offered),
              offered)
        page.evaluate("(d) => { location.hash = `#/history?day=${d}&type=node.status`; }", day)
        expect(page.locator("#histstatus")).to_contain_text("match the filters.")
        check(f"{role} history: asking for an operator-only kind by address lists nothing",
              page.locator("#histrows td").count() == 0 and page.locator("#histexport").is_hidden())
        tab("Overview")
        return
    # export: the selection, not only the page listed; a refusal stays on the page
    page.click("#histclear")
    expect(page.locator("#histzone")).to_have_value("")
    page.wait_for_selector(TABS["History"])
    want = all_of(page, f"day={day}")
    if page.inner_text("#histmore") == "Load more":
        first = page.locator("#histrows td[data-label=Time]").count()
        page.click("#histmore")
        page.wait_for_function("(n) => document.querySelectorAll('#histrows td[data-label=Time]').length > n",
                               arg=first)
        kinds = page.locator("#histrows td[data-label=Event] .code").all_inner_texts()
        got = list(zip(listed_times(page), kinds, strict=True))
        check("history: Load more adds the next events of the day after the first ones, none twice",
              got == [(shown(e["timestamp"]), e["event_type"]) for e in want[:len(got)]] and len(got) > first,
              f"{first}, then {len(got)} of {len(want)}")
    else:
        not_run("history: Load more", "the day fits on one page")
    check("history: an export begins with the rows about coverage unless the box is unticked",
          page.is_checked("#histcover"))
    for fmt, box in (("csv", True), ("jsonl", True), ("csv", False), ("jsonl", False)):
        page.set_checked("#histcover", box)
        with page.expect_download() as info:
            page.click(f"#hist{fmt}")
        text = Path(info.value.path()).read_text()
        rows = list(csv.reader(text.splitlines())) if fmt == "csv" else [json.loads(x) for x in text.splitlines()]
        both = [(r[2], r[0]) for r in rows[1:]] if fmt == "csv" else [(r["event_type"], r["timestamp"]) for r in rows]
        cover = [kind for kind, _ in both if kind.startswith("coverage.")]
        check(f"history: {fmt} export with the box {'on' if box else 'off'}: "
              + ("what was watched stands first, the period before the rest" if box else "only events"),
              cover[:1] == ["coverage.summary"] and [k for k, _ in both[:len(cover)]] == cover if box else not cover,
              cover[:4])
        stamps = [at for _, at in both[len(cover):]]
        expect(page.locator("#histmsg")).to_contain_text(f"Exported to signalweave-{day}.{fmt}: {len(want)} event")
        check(f"history: {fmt} export (box {'on' if box else 'off'}) holds every event of the selection, oldest first",
              stamps == [e["timestamp"] for e in want] and info.value.suggested_filename == f"signalweave-{day}.{fmt}",
              f"{len(stamps)} of {len(want)}, {info.value.suggested_filename}")
    page.set_checked("#histcover", True)
    mark = len(bad_responses)
    page.route("**/api/export**", lambda r: r.fulfill(status=500, content_type="application/json",
                                                      body='{"detail": "disk trouble"}'))
    page.click("#histcsv")
    expect(page.locator("#histmsg")).to_contain_text("The export failed, no file was saved: disk trouble.")
    check("history: a failed export says why and leaves the page in place",
          page.locator("#histrows td").count() > 0 and page.evaluate("location.pathname") == "/"
          and page.locator("#histcsv").is_enabled())
    page.unroute("**/api/export**")
    page.wait_for_timeout(100)
    del bad_responses[mark:]
    tab("Overview")


def arrivals_open_a_day(page, tab, arrivals: int) -> None:
    if not arrivals:
        not_run("activity: a click on a day of the arrivals chart opens it")
        return
    tab("Activity")
    days = page.locator("#arrivals .day")
    index = page.evaluate("() => [...document.querySelectorAll('#arrivals .day')]"
                          ".findIndex((d) => Number(d.dataset.count) > 0)")
    day = days.nth(index).get_attribute("data-day")
    days.nth(index).click()
    expect(page.locator("#histday")).to_have_value(day)
    expect(page.locator("#histtype")).to_have_value("vision.vehicle.entered")
    page.wait_for_selector(TABS["History"])
    times = listed_times(page)
    check("activity: a click on a day of the arrivals chart opens that day's arrivals in History",
          times and all(t.startswith(day) for t in times), f"{len(times)} listed for {day}")
    page.go_back()
    page.wait_for_selector(TABS["Activity"])
    check("activity: back returns to the chart", page.locator("#arrivals").is_visible()
          and page.evaluate("location.hash").startswith("#/activity"))
    page.locator("#arrivals .day[tabindex='0']").focus()
    page.keyboard.press("Home")
    first = page.evaluate("document.activeElement.dataset.day")
    page.keyboard.press("Enter")
    expect(page.locator("#histday")).to_have_value(first)
    check("activity: a day can be opened with the keyboard", first == days.first.get_attribute("data-day"), first)
    tab("Overview")


def failed_loads(page, tab, bad_responses: list[tuple[int, str]], page_errors: list[str]) -> None:
    """No server, and a summary that answers 500: every view says so, with the time of its last good load and a retry,
    and marks its old figures; one that never loaded shows no empty cards."""
    state, retry = page.locator("#loaderror"), page.locator("#reload")
    mark, errors = len(bad_responses), len(page_errors)
    for name in TABS:
        tab(name)
        expect(page.locator("#loadedat")).to_contain_text("Updated ")

    def old_marks(name: str) -> list[str]:
        """What a reader sees after each card title: the words, not only the colour."""
        return page.evaluate("""(n) => [...document.querySelectorAll(
            `section[data-tab=${n}] .card:not(.ownstate) h2, section[data-tab=${n}] .stats .card > .muted`)]
            .filter((h) => h.getClientRects().length).map((h) => getComputedStyle(h, "::after").content)""", name)

    page.route("**/api/**", lambda r: r.abort())
    for name in TABS:
        page.click(f"#tabs button:text-is('{name}')")
        expect(state).to_contain_text("Could not load this view: the server could not be reached.")
        marks = old_marks(name)
        check(f"no server: {name} says so, when it was last updated, and offers a retry",
              "it was last updated 20" in state.inner_text() and retry.inner_text() == "Retry"
              and page.locator("#loadedat").inner_text() == "", state.inner_text())
        check(f"no server: {name} marks every old figure", marks and all("out of date" in m for m in marks), len(marks))
        snapshot(page, f"no-server-{name}")
    # another day of the history is not shown under the rows of the last one
    tab_was = page.input_value("#histday")
    page.click("#tabs button:text-is('History')")
    page.click("#histprev")
    expect(page.locator("#histday")).not_to_have_value(tab_was)
    expect(state).to_contain_text("has not been loaded yet")
    check("no server: a day that could not be loaded shows no rows of another day",
          page.locator("#histrows td").count() == 0 and page.locator("#histcard").is_hidden())
    page.unroute("**/api/**")
    retry.click()
    expect(state).to_be_empty()
    expect(page.locator("#loadedat")).to_contain_text("Updated ")
    check("a retry that works clears the message", page.locator("#histcard").is_visible())

    page.route("**/api/summary**", lambda r: r.fulfill(status=500, content_type="application/json",
                                                      body='{"detail": "broken"}'))
    for name in ("Overview", "Activity"):
        page.click(f"#tabs button:text-is('{name}')")
        expect(state).to_contain_text("Could not load this view: broken.")
        marks = old_marks(name)
        check(f"summary 500: {name} says so, with the last good load, and marks old figures",
              "it was last updated 20" in state.inner_text() and marks and all("out of date" in m for m in marks),
              len(marks))
    for name in ("History", "Radio", "Admin"):  # these do not use it
        tab(name)
        expect(page.locator("#loadedat")).to_contain_text("Updated ")
    page.reload()  # nothing has ever loaded on this page now
    page.wait_for_selector(TABS["Admin"])
    page.click("#tabs button:text-is('Activity')")
    expect(state).to_contain_text("has not been loaded yet")
    check("summary 500: an Activity that never loaded shows the message and no blank cards",
          page.locator("section[data-tab=Activity] .card:not(.ownstate):visible").count() == 0 and retry.is_visible())
    snapshot(page, "never-loaded-Activity")
    page.click("#tabs button:text-is('Overview')")
    expect(state).to_contain_text("has not been loaded yet")
    check("summary 500: an Overview that never loaded still shows what needs attention",
          page.locator("#attentioncard").is_visible() and page.locator("#attention").inner_text() != ""
          and page.locator("section[data-tab=Overview] .card:visible").count() == 1)
    page.unroute("**/api/summary**")
    retry.click()
    expect(state).to_be_empty()
    page.wait_for_timeout(200)
    made_up = [b for b in bad_responses[mark:] if b[0] == 500 and b[1].startswith("/api/summary")]
    bad_responses[mark:] = [b for b in bad_responses[mark:] if b not in made_up]  # the rest is judged at the end
    check("failed loads: the summary was refused here", len(made_up) >= 3, len(made_up))
    check("failed loads: no uncaught error in the console", len(page_errors) == errors, page_errors[errors:])
    tab("Overview")


def overtaken_loads(page, tab) -> None:
    """A load that a newer one overtook draws nothing, so it must not count as the last good one."""
    held, at, state = [], page.locator("#loadedat"), page.locator("#loaderror")

    def wait_for(n: int) -> None:
        for _ in range(200):
            if len(held) >= n:
                return
            page.wait_for_timeout(50)
        raise AssertionError(f"{len(held)} of {n} requests came")

    def answer_first(path: str) -> None:
        with page.expect_response(path):
            held[0].continue_()
        page.wait_for_timeout(500)

    tab("History")
    expect(at).to_contain_text("Updated ")
    page.route("**/api/history?**", held.append)
    page.click("#histprev")
    page.click("#histprev")
    wait_for(2)
    answer_first("**/api/history?**")
    check("overtaken: a History request for a day already left is not a good load of the next",
          at.inner_text() == "Loading…" and page.locator("#histrows td").count() == 0, at.inner_text())
    held[1].abort()
    expect(state).to_contain_text("Could not load this view")
    check("overtaken: when that day then fails, no earlier load is claimed",
          "has not been loaded yet" in state.inner_text() and page.locator("#histcard").is_hidden(), state.inner_text())
    page.unroute("**/api/history?**")
    page.click("#reload")
    expect(at).to_contain_text("Updated ")

    for name, path in (("Activity", "**/api/digest?**"), ("Radio", "**/api/rf?**")):
        tab(name)
        # the time of an earlier visit is shown at once, while the load that this click starts is still running: wait
        # for that load, or its end would look like the overtaken one's
        page.wait_for_function("() => { const v = loadState(tab); return v.started === v.done; }")
        expect(at).to_contain_text("Updated ")
        before = at.inner_text()
        page.wait_for_timeout(1100)  # the time is shown to the second
        held.clear()
        page.route(path, held.append)
        page.click("#reload")
        wait_for(1)  # each load asks for the summary first: begun together, the second can get here before the first
        page.click("#reload")
        wait_for(2)
        answer_first(path)
        if name == "Radio":  # it may ask twice, once per kind of data: answer those of the first load
            for extra in held[2:]:
                extra.continue_()
            page.wait_for_timeout(500)
        check(f"overtaken: {name} keeps the time of the figures it shows", at.inner_text() == before,
              f"{before} / {at.inner_text()}")
        held[1].abort()
        expect(state).to_contain_text(f"it was last updated {before.removeprefix('Updated ')}")
        page.unroute(path)
        page.click("#reload")
        expect(state).to_be_empty()
        expect(at).to_contain_text("Updated ")

    # the Overview draws its list of problems before the rest: the answer of an older load must not replace a newer one
    tab("Overview")
    expect(at).to_contain_text("Updated ")
    held.clear()
    page.route("**/api/attention", held.append)
    page.click("#reload")
    page.click("#reload")
    wait_for(2)
    said = {**json.loads(made_up([])), "advisories": ADVISORIES}
    held[1].fulfill(content_type="application/json", body=json.dumps(said))
    expect(page.locator("#attention h3", has_text="Worth a look")).to_have_count(1)
    held[0].fulfill(content_type="application/json", body=made_up([]))
    page.wait_for_timeout(500)
    check("overtaken: the Overview keeps the newer list of problems when an older answer comes late",
          page.locator("#attention h3", has_text="Worth a look").count() == 1)
    page.unroute("**/api/attention")
    page.click("#reload")
    expect(page.locator("#attention h3", has_text="Worth a look")).to_have_count(0)

    # and its figures: the time of the last update is the newer load's
    real = {**answers(page, "/api/summary?days=1"), "source": "all"}
    real["provenance"] = {**real["provenance"], "mixed": False}
    held.clear()
    page.route("**/api/summary?days=1", held.append)
    page.click("#reload")
    page.click("#reload")
    wait_for(2)
    held[1].fulfill(content_type="application/json", body=json.dumps({**real, "arrivals_by_day": {"2026-01-01": 2222}}))
    expect(page.locator("#stats")).to_contain_text("2222")
    held[0].fulfill(content_type="application/json", body=json.dumps({**real, "arrivals_by_day": {"2026-01-01": 1111}}))
    page.wait_for_timeout(700)
    check("overtaken: the Overview keeps the newer figures when an older answer comes late",
          "2222" in page.inner_text("#stats"), " ".join(page.inner_text("#stats").split()))
    page.unroute("**/api/summary?days=1")
    for route in held[2:]:
        route.continue_()
    page.click("#reload")
    expect(page.locator("#stats")).not_to_contain_text("2222")


def reload_without_an_answer(page, tab, bad_responses: list[tuple[int, str]]) -> None:
    """/api/me fails once while the page reloads: the user is still signed in, so the address is kept."""
    mark, address = len(bad_responses), "#/history?day=2026-01-04"
    tab("History")
    page.evaluate("(a) => { location.hash = a; }", address)
    page.wait_for_function("() => document.querySelector('#histday').value === '2026-01-04'")
    page.wait_for_selector(TABS["History"])
    page.route("**/api/me", lambda r: r.fulfill(status=500, content_type="application/json",
                                                body='{"detail": "busy"}'))
    page.reload()
    expect(page.locator("#loginerror")).to_contain_text("Could not tell whether you are signed in: busy.")
    check("address: a reload that could not ask who is signed in keeps the address",
          page.evaluate("location.hash") == address and page.locator("#tabs").is_hidden(),
          page.evaluate("location.hash"))
    page.unroute("**/api/me")
    page.reload()
    page.wait_for_selector("#whoname:not(:empty)")
    page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')")
    check("address: the next reload returns to the view", page.input_value("#histday") == "2026-01-04"
          and page.evaluate("location.hash") == address, page.evaluate("location.hash"))
    bad_responses[mark:] = [b for b in bad_responses[mark:] if b != (500, "/api/me")]
    tab("Overview")


def addresses(page, tab) -> None:
    """Reload and back on every view."""
    for name in TABS:
        tab(name)
        page.reload()
        page.wait_for_selector(TABS[name])
        check(f"address: a reload on {name} returns to it",
              page.locator(f"section[data-tab={name}]").is_visible()
              and page.locator("#tabs button[aria-current=page]").inner_text() == name, page.evaluate("location.hash"))
    names = list(TABS)
    for name in names[-2::-1]:
        page.go_back()
        page.wait_for_selector(TABS[name])
        check(f"address: back returns to {name}", page.locator(f"section[data-tab={name}]").is_visible())
    tab("Overview")


def another_user_goes_back(page, tab, signed_out: list[bool]) -> None:
    """An admin looks at one day and zone and signs out; a viewer signs in and presses back."""
    sign_in(page, USER, PASSWORD)
    page.evaluate("() => { location.hash = '#/history?day=2026-01-02&zone=Secret+garden&node=first-user-node'; }")
    page.wait_for_selector(TABS["History"])
    tab("Admin")
    page.click("#tabs button:text-is('History')")
    page.wait_for_selector(TABS["History"])
    check("handover: the first user's filter is in the address", "Secret" in page.evaluate("location.hash"))
    page.uncheck("#histcover")
    page.evaluate("() => { drawLines('#watchday', ['Secret garden']); drawLines('#histwatched', ['Secret garden']); }")
    signed_out[0] = True
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    check("handover: signing out clears the address, the title and the list",
          page.evaluate("location.hash") == "" and page.title() == "SignalWeave" and not page.evaluate(LEFTOVERS),
          page.evaluate(LEFTOVERS))
    check("handover: no sentence about what was watched is left, not even in an attribute",
          "Secret garden" not in page.content())
    page.go_back()  # while nobody is signed in
    page.wait_for_timeout(300)
    check("handover: back with nobody signed in shows nothing of it",
          page.evaluate("location.hash") == "" and page.locator("#login").is_visible())
    sign_in(page, VIEWER, VIEWER_PASSWORD)
    signed_out[0] = False
    seen = []
    for _ in range(3):
        page.go_back()
        page.wait_for_timeout(500)
        seen.append(page.evaluate("() => location.hash + ' ' + document.querySelector('#histform').innerText "
                                  "+ document.querySelector('#histday').value"))
    check("handover: back after another user's sign-in shows none of the first user's choices",
          not any("Secret" in s or "first-user" in s or "2026-01-02" in s for s in seen)
          and page.locator("section[data-tab=Overview]").is_visible(), [s.split(" ")[0] for s in seen])
    # the same when the page could not ask who is signed in, and someone else then uses the sign-in form
    tab("History")
    page.evaluate("() => { location.hash = '#/history?day=2026-01-02&zone=Secret+garden'; }")
    page.wait_for_function("() => document.querySelector('#histday').value === '2026-01-02'")
    page.wait_for_selector(TABS["History"])
    page.route("**/api/me", lambda r: r.abort())
    page.reload()
    expect(page.locator("#loginerror")).to_contain_text("Could not tell whether you are signed in")
    page.unroute("**/api/me")
    sign_in(page, USER, PASSWORD)
    check("handover: an address kept over a failed start is not followed for another user",
          page.locator("section[data-tab=Overview]").is_visible() and "Secret" not in page.evaluate("location.hash"),
          page.evaluate("location.hash"))
    page.goto(URL + "/#/history?day=2026-01-03")  # typed, or a bookmark: followed
    page.reload()
    page.wait_for_selector(TABS["History"])
    check("address: a bookmark is followed", page.input_value("#histday") == "2026-01-03")
    signed_out[0] = True
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()


def role_handover(page, tab, signed_out: list[bool]) -> None:
    """An admin signs out with a refresh still loading, then a viewer signs in without reloading the page."""
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url[len(URL):]))
    loading: set = set()  # API requests the page has sent and not had an answer to
    page.on("request", lambda r: loading.add(r) if "/api/" in r.url else None)
    for done in ("requestfinished", "requestfailed"):
        page.on(done, lambda r: loading.discard(r))
    # the presence and preview answers are made up here, so those two cards have something to lose
    presence = json.dumps([{"ref": "lab-device", "present": True, "since": "2026-01-01T00:00:00Z"}])
    hold, held = [False], []

    def on_presence(route) -> None:
        if hold[0]:
            held.append(route)
        else:
            route.fulfill(content_type="application/json", body=presence)

    page.route("**/api/presence", on_presence)
    previews = [0]  # preview requests since sign-in: one per refresh (the preview is the last thing a refresh asks for)

    def on_preview(route) -> None:
        previews[0] += 1
        route.fulfill(content_type="image/png", body=PIXEL)

    page.route("**/api/preview", on_preview)

    # the viewer's sign-out just before: a first-run refresh still queued on the server answers 401 after it, so the
    # flag stays up until this sign-in has completed
    sign_in(page, USER, PASSWORD)
    # first-run refreshes of the viewer's ended session are answered a little after this sign-in (the server answers
    # one at a time and a sign-in takes a moment to hash): wait until they have been answered, so they are not taken
    # for faults
    wait_until_not_loading(page, "/api/first-run")
    signed_out[0] = False
    tab("Admin")
    page.fill("#data input[name=since]", "2026-01-01")
    page.check("input[name=simulated]")
    tab("Overview")
    expect(page.locator("#preview")).to_be_visible()
    expect(page.locator("#presence")).to_contain_text("lab-device")
    # tab() and the two checks above are satisfied by what an earlier refresh drew, while this one is still loading
    # (zones, presence, preview come one after the other): a request it sends after the hold below would be a third.
    # The Admin tab fetches no preview and no timer has fired yet, so the sign-in refresh and the click's refresh
    # are the only two preview requests: wait for both, then for nothing to be loading. A refresh sends nothing
    # after its preview, so the order is then fixed.
    for _ in range(100):
        if previews[0] >= 2:
            break
        page.wait_for_timeout(100)
    check("handover: the sign-in refresh and the Overview click's refresh both asked for a preview",
          previews[0] == 2, previews[0])
    for _ in range(50):
        if not loading:
            break
        page.wait_for_timeout(100)
    check("handover: no refresh is still loading before the hold", not loading, [r.url[len(URL):] for r in loading])
    page.click("#zoneedit")
    page.locator("#zones-map svg.editing").click(position={"x": 80, "y": 80})
    page.click("#zoneadd")  # no name yet, so this leaves a message
    for box in ("cmdmsg", "retentionmsg", "datamsg"):
        page.evaluate("id => document.getElementById(id).textContent = 'left'", box)
    # the rules that `saved_alerts` left on the server, and one that only operators may know of
    alerts_on = WRITE and bool(answers(page, "/api/alerts")["alerts"])
    if alerts_on:
        page.click("#alertbox > summary")
        add_rule(page, type="presence.enrolled_device")
        expect(page.locator("#alertpast td").first).to_be_visible()
        expect(page.locator("#alertlist")).to_contain_text("Household presence")
        page.click("#alertadd")
        expect(page.locator("#alertform")).to_be_visible()
        expect(page.locator("#alertbanners .alertbanner").first).to_be_visible(timeout=15000)
        check("handover: the admin's banners, rules, form and alert history are filled from the server",
              {"alertbanners", "alertlist", "alertpast", "alertzone"} <= set(page.evaluate(ALERTS_LEFT)),
              page.evaluate(ALERTS_LEFT))
    else:
        not_run("handover: alerts are cleared", "needs SW_WRITE_TESTS=1 and arrivals in the last day")
    before = page.evaluate(LEFTOVERS)
    check("handover: the admin's page is filled before signing out",
          {"presence", "zones-map", "zonemsg", "storage", "audit", "preview image"} <= set(before), len(before))

    hold[0] = True
    # two refreshes at once: each must neither repaint later nor leave a timer behind. The second starts when the first
    # is held: one that is overtaken before it asks never asks.
    for count in (1, 2):
        page.click("#tabs button:text-is('Overview')")
        for _ in range(150):
            if len(held) >= count:
                break
            page.wait_for_timeout(100)
    check("handover: two refreshes are still loading at sign-out", len(held) == 2, len(held))
    signed_out[0] = True
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    left = page.evaluate(ALERTS_LEFT)
    check("handover: signing out clears banners, rules and alert history", not left
          and page.locator("#alertform").is_hidden() and page.locator("#alertbox").get_attribute("open") is None, left)
    hold[0] = False
    sign_in(page, VIEWER, VIEWER_PASSWORD)
    signed_out[0] = False
    check("handover: the second user is a viewer", page.inner_text("#whoname") == f"{VIEWER} (viewer)")

    left = page.evaluate(LEFTOVERS)
    check("handover: nothing of the admin's is left for a viewer", not left, left or "")
    for route in held:
        route.fulfill(content_type="application/json", body=presence)
    page.wait_for_timeout(1000)
    left = page.evaluate(LEFTOVERS)
    check("handover: the admin's late answers are not drawn", not left, left or "")
    # the two held refreshes had not reached their preview request: they must not send it once answered after sign-out
    check("handover: the admin's late answers start no further request", previews[0] == 2, previews[0])
    if alerts_on:
        expect(page.locator("#alertlist li").first).to_be_attached()
        page.click("#alertbox > summary")
        expect(page.locator("#alertpast td").first).to_be_visible()
        seen = page.inner_text("#alertbox") + page.inner_text("#alertbanners")
        check("handover: a viewer sees the shared rules and matches, no way to change them, no operator-only rule",
              "Vehicle arrived" in seen and "Household presence" not in seen and "presence" not in seen
              and page.locator("#alertlist button, #alertadd:visible, #alertquiet:visible").count() == 0, seen[:200])
        snapshot(page, "alerts-viewer")
        page.click("#alertbox > summary")
    attention_panel(page, tab, "viewer")
    maintenance_panel(page, tab, "viewer")
    privacy_panel(page, tab, "viewer")
    advisory_panel(page, tab, "viewer")

    signed_out[0] = True
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    count = len(requests)
    page.wait_for_timeout(11000)  # longer than the refresh interval
    check("handover: no refresh timer survives sign-out", len(requests) == count, requests[count:] or "")
    page.unroute("**/api/presence")
    page.unroute("**/api/preview")
    if alerts_on:
        sign_in(page, USER, PASSWORD)
        alert_cleanup(page)
        page.click("#logout")
        expect(page.locator("#login")).to_be_visible()


def settle(page, condition: str) -> None:
    """Wait up to 15 s for a condition that a slow refresh makes true; a check that follows reports if it never was."""
    try:
        page.wait_for_function(f"() => {condition}", timeout=15000)
    except Exception:  # noqa: BLE001 - the check after this call fails with its own message
        pass


LINE = {"node_id": "n", "sensor_id": "s", "line": "Gate", "described": "2026-01-01T00:00:00Z",
        "points": [[0.2, 0.5], [0.8, 0.5]]}


LINE_WORDS = """({kind, count, editing}) => {
  let seed = 11;
  const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647,
      pick = (l) => l[Math.floor(random() * l.length)];
  const low = () => pick([0, 1, random() * 0.06, 1 - random() * 0.06]), r = () => Math.round(random() * 1000) / 1000;
  const made = [() => [[r(), r()], [r(), r()]], () => { const x = r(); return [[x, r()], [x, r()]]; },
    () => { const y = r(); return [[r(), y], [r(), y]]; },
    () => { const x = r(); return [[x, r()], [Math.min(1, x + random() * 0.1), r()]]; },
    () => (random() < 0.5 ? [[low(), r()], [low(), r()]] : [[r(), low()], [r(), low()]])];
  const names = ["G", "Gate", "Front gate", "Front garden gate by the road 12", "M".repeat(10), "W".repeat(32),
    "\u524d\u5ead\u306e\u9580", "\u0628\u0648\u0627\u0628\u0629", "\u0412\u043e\u0440\u043e\u0442\u0430"];
  const long = ([a, b]) => Math.hypot(a[0] - b[0], a[1] - b[1]) >= 0.05;
  const line = () => { for (;;) { const p = pick(made)(); if (long(p)) return p; } };
  const turn = (p) => (random() < 0.5 ? p : [p[1], p[0]]), within = (v) => Math.min(1, Math.max(0, v));
  // side by side, 2 to 20% of the picture apart, each in either direction: level, upright and at a slant
  const rows = (n) => {
    const [x, y] = [0.1 + random() * 0.4, 0.1 + random() * 0.5], wide = 0.15 + random() * 0.3;
    const way = pick(["y", "x", "both"]);
    let off = 0;
    return [...Array(n)].map(() => {
      const at = way === "y" ? [[x, y + off], [x + wide, y + off]] : way === "x" ? [[x + off, y], [x + off, y + wide]]
        : [[x + off, y], [x + off + wide, y + wide]];
      off += 0.02 + random() * 0.18;
      return turn(at.map((p) => p.map(within)));
    }).filter(long);
  };
  const cross = () => {
    const [x, y] = [0.2 + random() * 0.6, 0.2 + random() * 0.6], [a, b] = [random() * 3.14, random() * 3.14];
    const part = (d) => 0.1 + random() * 0.3 * d;
    return [a, b].map((t) => turn([[x - Math.cos(t) * part(1), y - Math.sin(t) * part(1)],
      [x + Math.cos(t) * part(1), y + Math.sin(t) * part(1)]].map((p) => p.map(within))));
  };
  // two cameras that see one path from both sides, and the line that each begins with
  const facing = () => {
    const y = 0.45 + pick([0, 0.01, 0.05, 0.1, 0.2]), two = [[[0.3, 0.45], [0.7, 0.45]], [[0.7, y], [0.3, y]]];
    return random() < 0.5 ? two : two.map(([a, b]) => [b, a]);
  };
  const sets = { one: () => [line()], pair: () => rows(2), more: () => rows(3 + Math.floor(random() * 2)),
    cross, facing,
    any: () => [...Array(2 + Math.floor(random() * 3))].map(line) };
  const zone = () => {
    const [x, y] = [r() * 0.7, r() * 0.7];
    return [[x, y], [x + 0.3, y], [x + 0.3, y + 0.3], [x, y + 0.3]];
  };
  const kept = [mapLines, zoneDraft, mapZones, mapCamera], bad = {};
  mapCamera = "n/s";
  const seen = { lines: 0, told: 0, out: 0, names: 0, whole: 0, zones: 0 };  // told: with its arrow and its "in"
  const fault = (what, say) => { bad[what] = [(bad[what]?.[0] ?? 0) + 1, bad[what]?.[1] ?? say]; };
  const shown = (n) => n.getAttribute("visibility") !== "hidden" && n.textContent;
  const box = (n) => { const b = n.getBBox(); return [b.x, b.y, b.x + b.width, b.y + b.height]; };
  const meet = (a, b) => a[0] < b[2] && b[0] < a[2] && a[1] < b[3] && b[1] < a[3];
  const off = (b, [x, y]) => Math.hypot(Math.max(b[0] - x, 0, x - b[2]), Math.max(b[1] - y, 0, y - b[3]));
  const from = ([x, y], [a, b]) => {  // a point and a stretch
    const [dx, dy] = [b[0] - a[0], b[1] - a[1]];
    const t = within(((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy));
    return Math.hypot(x - a[0] - dx * t, y - a[1] - dy * t);
  };
  for (let n = 0; n < count; n++) {
    const lines = sets[kind]().map((points, i) => ({ node_id: "n", sensor_id: "s",
      line: names[(n + i) % names.length], points, ...(n % 7 ? {} : { uncertain: true }) }));
    const zones = n % 3 ? [] : [{ node_id: "n", sensor_id: "s", zone: pick(names), polygon: zone() }];
    if (editing) zoneDraft = { node: "n", sensor: "s", points: [], pen: [0.5, 0.5], zones, lines,
                               others: [], can: "yes" };
    else { [mapLines, mapZones] = [lines, zones]; drawMap(); }
    if (editing) drawZones();
    const s = document.querySelector("#zones-map svg"), say = JSON.stringify([lines, zones]);
    const words = [...s.querySelectorAll(".lineword")], named = [...s.querySelectorAll(".linename")];
    const texts = [...words, ...named].filter(shown);
    const label = [...s.querySelectorAll("svg > text")].filter(shown).map((t) => {
      const [a, b, c, d] = box(t), down = new DOMMatrix(getComputedStyle(t).transform).f;
      return [a, b + down, c, d + down];
    });
    seen.zones += label.length;
    if (s.querySelectorAll("svg > text").length !== zones.length) fault("a zone without a label", say);
    const ends = lines.map((l) => l.points.map(([x, y]) => [x * 640, y * 360]));
    const arrows = [...s.querySelectorAll(".arrow")].map((a) => {  // as points along it; the second place is its head
      if (!a.getAttribute("d")) return null;
      const all = [];
      for (let at = 0, end = a.getTotalLength(); at <= end; at += 1) {
        const p = a.getPointAtLength(at); all.push([p.x, p.y]);
      }
      return { all, head: a.getAttribute("d").split("L")[1].split("M")[0].split(",").map(Number) };
    });
    const boxes = words.map((w) => (shown(w) ? box(w) : null));
    const below = document.querySelector("#linesnoroom"), told = below && !below.hidden ? below.textContent : "";
    lines.forEach(({ line: name }, i) => {
      const [[ax, ay], [bx, by]] = ends[i], arrow = arrows[i];
      seen.lines++; seen.told += !!(arrow && boxes[2 * i]); seen.out += !!boxes[2 * i + 1];
      seen.names += !!shown(named[i]); seen.whole += !!shown(named[i]) && named[i].textContent.startsWith(name);
      [0, 1].filter((w) => boxes[2 * i + w]).forEach((w) => {
        if (words[2 * i + w].textContent !== ["in", "out"][w]) fault("text", say);
        const [l, t, r, d] = boxes[2 * i + w];
        for (const [x, y] of [[l, t], [r, t], [l, d], [r, d]]) {
          if (((bx - ax) * (y - ay) - (by - ay) * (x - ax)) * (w ? -1 : 1) <= 0) { fault("wrong side", say); break; }
        }
        const far = arrows.map((a) => (a ? Math.min(...a.all.map((p) => off(boxes[2 * i + w], p))) : Infinity));
        if (far.some((f, k) => k !== i && f <= far[i])) fault("nearer to another arrow", say);
      });
      if (!!arrow !== !!boxes[2 * i]) fault("an arrow or an in without the other", say);
      if (boxes[2 * i + 1] && !boxes[2 * i]) fault("out without in", say);
      const silent = `${name}${n % 7 ? "" : " (not certain)"}: in is towards`;
      if ((!arrow || !boxes[2 * i]) !== told.includes(silent)) fault("nothing said below", say);
      if (!arrow) return;
      if (ends.some((e, k) => k !== i && arrow.all.some((p) => from(p, e) < 5))) fault("an arrow at another line", say);
      const near = boxes.map((b) => (b ? off(b, arrow.head) : Infinity));
      if (near.some((f, k) => k !== 2 * i && f <= near[2 * i])) fault("the head is nearer to another word", say);
    });
    texts.forEach((t, k) => {
      const b = box(t);
      if (b[0] < 0 || b[1] < 0 || b[2] > 640 || b[3] > 360) fault("outside", say);
      texts.slice(0, k).forEach((o) => { if (meet(b, box(o))) fault("two texts", say); });
      if (label.some((o) => meet(b, o))) fault("on the name of a zone", say);
      if (arrows.some((a) => a?.all.some((p) => off(b, p) === 0))) fault("on an arrow", say);
    });
    const top = s.querySelector(".linetop");
    if (s.lastElementChild !== top || top.querySelector(".linename")) fault("order", say);
  }
  [mapLines, zoneDraft, mapZones, mapCamera] = kept;
  drawMap();
  return { bad, seen };
}"""


def line_words(page, tab) -> None:
    """The arrows and words of all lines of the map together, measured in the browser: each word with its whole box on
    its side of its line, inside the picture and over nothing; the word nearest to the head of an arrow is its own "in";
    and what has no arrow is said below. The lines are made up; nothing is sent."""
    least = {"one": 0.85, "any": 0.6, "cross": 0.6, "pair": 0.5, "more": 0.3, "facing": 0.25}
    for width in (1100, 390):
        page.set_viewport_size({"width": width, "height": 800})
        tab("Overview")
        page.evaluate("document.querySelector('#zonecard').hidden = false")
        for kind, share in least.items():
            for editing, count in ((False, 1000), (True, 150)):
                got = page.evaluate(LINE_WORDS, {"kind": kind, "count": count, "editing": editing})
                seen, where = got["seen"], "in the editor" if editing else "on the map"
                check(f"line words: {kind}, {width} px, {where}: nothing says what is not so",
                      not got["bad"] and seen["zones"] > 0, got["bad"] or seen)
                check(f"line words: {kind}, {width} px, {where}: most have their arrow",
                      seen["told"] >= share * seen["lines"], seen)
    # what was drawn while the map was not shown, or had another width, is laid out anew, and not drawn anew
    page.set_viewport_size({"width": 1100, "height": 900})
    node, sensor = page.input_value("#zonecam").split("/")  # the map shows only what this one has
    line = {**LINE, "node_id": node, "sensor_id": sensor, "points": [[0.5, 0.2], [0.5, 0.9]],
            "line": "Front garden gate by the road 12"}
    page.route("**/api/lines", lambda r: r.fulfill(content_type="application/json", body=json.dumps([line])))
    asked = """() => { const [a, b] = [...document.querySelectorAll('#zones-map .lineword')].map((t) => t.getBBox());
      const now = document.querySelector('#zones-map').clientWidth;
      return !!a?.width && mapDrawn.sizes.startsWith(`${now} `)
        && [now, a.height, a.x + a.width < 320 && b.x > 320]; }"""
    for _ in range(5):  # a refresh of the page can draw it anew in just that moment
        same = page.evaluate("""async (line) => { const box = document.querySelector('#zones-map');
          box.style.display = 'none'; mapLines = [line]; mapZones = []; drawMap();
          const first = box.firstChild, before = parseInt(mapDrawn.sizes);
          const frames = async () => { for (let n = 0; n < 3; n++) await new Promise(requestAnimationFrame); };
          await frames(); box.style.display = ''; await frames();
          return [before, parseInt(mapDrawn.sizes) > 0, first.isConnected]; }""", line)
        if same[2]:
            break
        page.wait_for_timeout(500)
    wide = page.wait_for_function(asked).json_value()
    check("line words: laid out once the map is shown", same == [0, True, True] and wide[2], (same, wide))
    page.set_viewport_size({"width": 390, "height": 800})
    page.wait_for_function("(was) => document.querySelector('#zones-map').clientWidth < was", arg=wide[0])
    small = page.wait_for_function(asked).json_value()
    check("line words: laid out again when the letters get another size", small[1] > wide[1] and small[2],
          (wide, small))
    sizes = []
    for width in (650, 631):  # in one jump: the letters change at 640, while the map can stay as wide as it was
        page.set_viewport_size({"width": width, "height": 800})
        page.wait_for_timeout(300)
        sizes.append(page.evaluate("[mapDrawn.sizes === mapSizes(), mapDrawn.sizes]"))
    check("line words: laid out again where only the letters change", sizes[0][0] and sizes[1][0]
          and sizes[0][1].split()[1] != sizes[1][1].split()[1], sizes)
    page.unroute("**/api/lines")
    page.set_viewport_size({"width": 1100, "height": 900})
    tab("Radio")
    tab("Overview")


def line_editor(page, tab) -> None:
    """A line is added, moved by mouse and by keyboard, turned round, taken away and sent, also on a phone. The answers
    about lines and the push are made up here, so nothing is written to the server."""
    tab("Overview")
    node, sensor = page.evaluate("document.querySelector('#zonecam').value").split("/")
    lines, can, sent, answer = [], ["older"], [], [200]

    def on_push(route) -> None:
        sent.append(json.loads(route.request.post_data))
        n = 100 + len(sent)
        body = {"seq": n, "state": "pending"} if answer[0] == 200 else {"detail": f"made up {n}"}
        route.fulfill(status=answer[0], content_type="application/json", body=json.dumps(body))

    def on_cameras(route) -> None:
        body = [] if can[0] is None else [{"node_id": node, "sensor_id": sensor, "can": can[0]}]
        route.fulfill(content_type="application/json", body=json.dumps(body))

    page.route("**/api/nodes/*/settings", on_push)
    page.route("**/api/lines", lambda r: r.fulfill(content_type="application/json", body=json.dumps(lines)))
    page.route("**/api/lines/cameras", on_cameras)

    def on_drawn(route) -> None:  # as the server puts it together
        here = [x for x in lines if (x["node_id"], x["sensor_id"]) == (node, sensor)]
        unknown = {} if can[0] == "yes" else {"lines": "unsaid"}
        if why[0]:
            unknown = dict.fromkeys(("zones", "lines"), why[0])
        shape = {"name": "Yard", "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.4]]}
        body = {"zones": [] if bare[0] else [shape],
                "lines": [{"name": x["line"], "points": x["points"]} for x in here],
                "sent": [], "unknown": unknown, "stamps": {k: k for k in ("zones", "lines") if k not in unknown}}
        route.fulfill(content_type="application/json", body=json.dumps(body))

    why, bare = [""], [True]
    page.route("**/api/zones/drawn*", on_drawn)
    message, listed, said = page.locator("#zonemsg"), page.locator("#linelist li"), page.locator("#linesaid")
    start, end = page.locator('[data-end="0/0"]'), page.locator('[data-end="0/1"]')

    def edit() -> None:
        page.select_option("#zonecam", f"{node}/{sensor}")
        page.click("#zoneedit")
        expect(page.locator("#zonedraft")).to_be_visible()

    def send(status: int = 200) -> dict:
        """What was sent; waits for the message with the number of this answer."""
        answer[0] = status
        n = len(sent)
        page.click("#zonesend")
        expect(message).to_contain_text(f"{'(command ' if status == 200 else 'made up '}{101 + n}")
        return sent[-1]["lines"][sensor] if sent[-1].keys() == {"lines", "started_from"} else sent[-1]

    # a simulated camera with neither a zone nor a line: the setup list does not name it, and it can still get its first
    can[0] = "yes"
    page.route("**/api/zones", lambda r: r.fulfill(content_type="application/json", body="[]"))
    tab("Radio")
    with page.expect_response("**/api/lines/cameras"):
        tab("Overview")
    expect(page.locator("#zonesnone")).to_be_visible()
    edit()
    check("lines: a camera with neither zones nor lines can get its first line", page.locator("#lineadd").is_visible())
    page.click("#zonecancel")
    page.unroute("**/api/zones")
    bare[0] = False

    for answered, words in (("older", "too old"), ("motion", "only sees motion"), (None, "too old")):
        can[0] = answered
        edit()
        expect(page.locator("#linecannot")).to_contain_text(words)
        check(f"lines: a camera that cannot ({answered}) says so and is offered none",
              page.locator("#linetools").is_hidden() and page.locator("#lineadd").is_hidden())
        page.click("#zonecancel")

    can[0] = "yes"
    edit()
    check("lines: a camera that can has the tools", page.locator("#lineadd").is_visible()
          and page.locator("#linecannot").is_hidden() and "experimental" in page.inner_text("#zonedraft"))
    page.fill("#linename", "1 bad")
    page.click("#lineadd")
    expect(message).to_contain_text("A name:")
    page.fill("#linename", "Gate")
    page.click("#lineadd")
    expect(listed).to_have_count(1)
    expect(listed).to_contain_text("Gate: in is towards the bottom of the picture.")
    def focused(which: str) -> bool:
        """Asked in one step: a refresh draws the map anew at any moment, and gives the new end the keyboard."""
        return page.evaluate("document.activeElement?.dataset?.end ?? null") == which

    check("lines: a new one is placed, with the keyboard on its start", focused("0/0"))
    check("lines: without a picture it says that the place is a guess", "by guess" in page.inner_text("#lineguess"))
    check("lines: its name and the words in and out are on the map",
          page.locator("#zones-map .linenames text, #zones-map .linetop text").all_text_contents()
          == ["Gate", "in", "out"])
    page.fill("#linename", "Gate")
    page.click("#lineadd")
    expect(message).to_have_text("That name is already used.")

    start.focus()
    for key in ("ArrowRight", "Shift+ArrowUp"):
        page.keyboard.press(key)
    check("lines: the arrow keys move an end by 1 and by 5 percent, and the place is said",
          start.get_attribute("aria-valuetext") == "31% from the left, 40% from the top"
          and start.get_attribute("aria-label") == "Start of Gate"
          and focused("0/0"), start.get_attribute("aria-valuetext"))
    page.keyboard.press("Tab")
    check("lines: Tab goes on to the other end", focused("0/1"))
    for _ in range(4):
        page.keyboard.press("Shift+ArrowDown")
    page.click("#linelist button:text-is('Swap in and out')")
    expect(said).to_contain_text("Gate: in is towards the top")
    check("lines: turned round, and the keyboard's place is kept",
          "towards the top" in listed.inner_text()
          and page.evaluate("document.activeElement.textContent") == "Swap in and out",
          listed.inner_text())
    got = send(409)
    check("lines: only the line is sent, turned round",
          got == [{"name": "Gate", "points": [[0.7, 0.65], [0.31, 0.4]]}], got)
    page.click("#zonesend")
    expect(message).to_contain_text("press Cancel first")
    check("lines: a refused draft is not sent again", len(sent) == 1, len(sent))
    page.click("#zonecancel")

    def drag(which, right: int, down: int, touch: bool = False) -> None:
        page.evaluate("document.querySelector('#zones-map').scrollIntoView({block: 'center'})")
        while not (box := which.locator(".grip").bounding_box()):  # a refresh drew the map anew just then
            page.wait_for_timeout(50)
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        if touch:
            cdp = page.context.new_cdp_session(page)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
            for n in range(1, 6):
                cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
                    {"x": x + right * n / 5, "y": y + down * n / 5}]})
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            cdp.detach()
            return
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + right, y + down, steps=5)
        page.mouse.up()

    lines.append({**LINE, "node_id": node, "sensor_id": sensor})
    lines.append({**LINE, "node_id": "other", "sensor_id": "cam"})
    for width, touch in ((1100, False), (390, True)):
        page.set_viewport_size({"width": width, "height": 800})
        edit()
        expect(listed).to_have_count(1)
        check(f"lines: at {width} px nothing is left of the draft before", not said.text_content()
              and page.input_value("#linename") == "", said.text_content())
        size = page.locator("#zones-map svg").bounding_box()
        before = page.locator("#zones-map circle:not(.grip, .dot)").count()
        grip = end.locator(".grip").bounding_box()
        check(f"lines: at {width} px an end is at least 44 px wide to a finger",
              min(grip["width"], grip["height"]) >= 44, grip)
        drag(end, round(-size["width"] / 4), round(size["height"] / 4), touch)
        check(f"lines: at {width} px another camera's line of the same name is told", "added up" in listed.inner_text())
        x, y = json.loads(page.evaluate("JSON.stringify(zoneDraft.lines[0].points[1])"))
        by = "touch" if touch else "mouse"
        check(f"lines: at {width} px an end is dragged by {by}, and no corner is placed",
              abs(x - 0.55) < 0.02 and abs(y - 0.75) < 0.02 and before == 0
              and page.locator("#zones-map circle:not(.grip, .dot)").count() == 0, (x, y))
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"lines: the editor fits {width} px", over <= 0, over)
        snapshot(page, f"lines-{width}")
        got = send()
        check(f"lines: at {width} px it is sent, and what to do next is said",
              got == [{"name": "Gate", "points": [[0.2, 0.5], [x, y]]}]
              and "1 in and 1 out" in message.inner_text(), got)
        expect(page.locator("#zonedraft")).to_be_hidden()
    page.set_viewport_size({"width": 1100, "height": 900})

    edit()
    page.click("#linelist button:text-is('Remove')")
    expect(listed).to_have_count(0)
    got = send()
    check("lines: the last one can be taken away, without a word about walking", got == []
          and "Walk over" not in message.inner_text(), got)

    lines.clear()  # nothing is shown of such a camera, and the editor must not take that for "it has none"
    bare[0] = True
    for reason, words in (("uncertain", "It is not certain which zones and lines"), ("silent", "it is not known which"),
                          ("waiting", "Somebody else's change")):
        why[0] = reason
        page.click("#zoneedit")
        expect(message).to_contain_text(words)
        check(f"lines: a camera of which it is not known what it has ({reason}) is not edited",
              page.locator("#zonedraft").is_hidden())
    for pattern in ("**/api/nodes/*/settings", "**/api/lines", "**/api/lines/cameras", "**/api/zones/drawn*"):
        page.unroute(pattern)


def line_figures(page, tab, role: str) -> None:
    """The tables of lines, from an answer made up of the server's own with lines added to it."""
    ways = ["people_in", "people_out", "vehicles_in", "vehicles_out", "animals_in", "animals_out"]
    share = {"state": "partly", "length_s": 7200, "watched_s": 3600, "some_s": 3600, "not_watched_s": 3600,
             "unknown_s": 0}
    shown_line, setup, kinds = [True], role != "viewer", [{"real": 0, "simulated": 0}]

    def on_summary(route) -> None:
        answer = route.fetch()
        body = answer.json()
        if shown_line[0]:
            body["lines"] = {"Gate": {"total": dict(zip(ways, (7, 5, 0, 0, None, None), strict=True)),
                                      "today": dict(zip(ways, (3, 2, 0, 1, None, None), strict=True)), "by_day": {},
                                      **({"watched_today": share} if setup else {})}}
            if setup:
                body["coverage"]["lines"] = {"Gate": share}
            body["provenance"] = {"real": 0, "simulated": 0, "passages": kinds[0], "mixed": all(kinds[0].values())}
        else:
            body.pop("lines", None)
            body["coverage"].pop("lines", None)
        route.fulfill(response=answer, json=body)

    page.route("**/api/summary?**", on_summary)
    for view, table, numbers in (("Overview", "linestoday", ["3 in, 2 out", "0 in, 1 out", "–"]),
                                 ("Activity", "lines", ["7 in, 5 out", "0 in, 0 out", "–"])):
        tab("Radio")
        tab(view)
        card = page.locator(f"#{table}card")
        expect(card).to_be_visible(timeout=15000)
        cells = page.locator(f"#{table} td").all_inner_texts()
        check(f"lines: {role} reads each way in {view}, and what is not known is no 0", cells[1:4] == numbers, cells)
        check(f"lines: {role} {'reads' if setup else 'is not told'} how long it was watched in {view}",
              ("1 h of 2 h" in cells) == setup, cells)
    check(f"lines: {role} reads that in minus out is not the number inside",
          "not the number inside" in page.inner_text("#linescard"))
    for kinds[0], words, badges in (({"real": 0, "simulated": 2}, "Lines today", 1),
                                    ({"real": 2, "simulated": 2}, "Lines today (real only)", 0),
                                    ({"real": 2, "simulated": 0}, "Lines today", 0)):
        tab("Radio")
        with page.expect_response("**/api/summary?days=1&source=real" if all(kinds[0].values())
                                  else "**/api/summary?days=1"):
            tab("Overview")
        heading = page.locator("#linestodaycard h2")
        expect(heading).to_have_text(words + (" SIMULATED" if badges else ""), timeout=15000)
        check(f"lines: {role} is told of which kind the passages of today are {kinds[0]}",
              heading.locator(".simbadge").count() == badges, heading.inner_text())
    kinds[0] = {"real": 2, "simulated": 2}
    tab("Activity")
    expect(page.locator("#sourcebar")).to_be_visible(timeout=15000)
    check(f"lines: {role} can choose between real and simulated passages, also without a visit",
          "2 real and 2 simulated passages" in page.inner_text("#sourcenote"), page.inner_text("#sourcenote"))
    shown_line[0] = False
    for view, table in (("Overview", "linestoday"), ("Activity", "lines")):
        tab("Radio")
        tab(view)
        expect(page.locator(f"#{table}card")).to_be_hidden(timeout=15000)
    page.unroute("**/api/summary?**")


def today_in_the_zone_shown(page) -> None:
    """"Lines today" begins at midnight of the zone that the page shows."""
    def on_me(route) -> None:
        answer = route.fetch()
        route.fulfill(response=answer, json={**answer.json(), "timezone": "America/New_York"})

    page.route("**/api/me", on_me)
    page.goto(URL)
    page.reload()
    page.wait_for_selector(TABS["Overview"])
    with page.expect_request(lambda r: "/api/summary?days=1" in r.url) as asked:
        page.select_option("#tzpick", "UTC")
    check("lines: with the dashboard in UTC, today is asked for in UTC", "tz=UTC" in asked.value.url, asked.value.url)
    with page.expect_request(lambda r: "/api/summary?days=1" in r.url) as asked:
        page.select_option("#tzpick", "")
    check("lines: else in the time of the site", "tz=" not in asked.value.url, asked.value.url)
    page.unroute("**/api/me")
    page.reload()
    page.wait_for_selector(TABS["Overview"])


def camera_says(db: str, py: str, camera: str, extra: str = "") -> None:
    """The last report of this camera comes again, now (straight into core's database), with or without another zone."""
    import subprocess

    subprocess.run([py, "-c", """
import json, sys
from datetime import datetime, timezone
from signalweave_core import CoreService
from signalweave_events import make_event
db, node, sensor, extra = sys.argv[1:]
core, when = CoreService(db), datetime.now(timezone.utc)
rows = [json.loads(b) for (b,) in core.db.execute("SELECT body FROM events WHERE node_id=? AND sensor_id=? AND "
        "event_type IN ('sensor.adapter', 'sensor.zones', 'sensor.lines') ORDER BY rowid DESC LIMIT 200",
        (node, sensor))]
said = [(e["event_type"], e.get("zone"), e["metadata"]) for e in rows[::-1] if e["timestamp"] == rows[0]["timestamp"]
        and e.get("zone") != "Just added" and "zones" not in e["metadata"]]  # without how many zones: it changes here
if extra:
    said.append(("sensor.zones", extra, {"polygon": [0.1, 0.1, 0.3, 0.1, 0.3, 0.3]}))
said.append(("sensor.lines", None, {"zones": sum(kind == "sensor.zones" for kind, _, _ in said)}))
for kind, zone, metadata in [*said, ("sensor.health", None, {"state": "ok"})]:
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   zone=zone, retention_category="standard", metadata=metadata)
    assert core.ingest(json.dumps(e.to_dict()), when) == "accepted", kind
""", db, *camera.split("/"), extra], check=True)


def stale_draft(page, tab) -> None:
    """The server itself refuses a draft that was begun from other zones than the camera has. No command is written."""
    db, py = os.environ.get("SW_CORE_DB"), os.environ.get("SW_CORE_PYTHON")
    tab("Overview")
    commands = len(page.request.get(URL + "/api/commands").json())

    def draw(name: str) -> None:
        page.click("#zoneedit")
        expect(page.locator("#zonedraft")).to_be_visible()
        for x, y in ((80, 80), (240, 80), (160, 200)):
            page.locator("#zones-map svg.editing").click(position={"x": x, "y": y})
        page.fill("#zonename", name)
        page.click("#zoneadd")

    def largest(route) -> None:  # to the server as it is, but for the stamp: so it is refused for that, or for its size
        said = json.loads(route.request.post_data)
        [zones] = said["zones"].values()
        sizes.append((len(route.request.post_data), [len(z["polygon"]) for z in zones]))
        said["started_from"]["zones"] = {s: "0" * len(v) for s, v in said["started_from"]["zones"].items()}
        route.continue_(post_data=json.dumps(said, separators=(",", ":")))

    sizes: list = []
    page.route("**/api/nodes/*/settings", largest)
    draw("my new zone")
    page.evaluate("""() => {
      const corners = (n) => [...Array(32).keys()].map(
        (i) => [+(0.1234 + n / 100).toFixed(4), +(0.9876 - i / 100).toFixed(4)]);
      zoneDraft.zones = [...Array(16).keys()].map((n) => ({ zone: `A long name of a zone ${n}`, polygon: corners(n) }));
      showDraft(); }""")
    page.click("#zonesend")
    expect(page.locator("#zonemsg")).to_contain_text("were changed after you opened them")
    check("editor: the largest zones that a camera can have are not too large to send",
          len(sizes) == 1 and sizes[0][1] == [32] * 16, sizes)
    page.unroute("**/api/nodes/*/settings")
    page.click("#zonecancel")

    if db and py:
        camera = page.input_value("#zonecam")
        draw("my new zone")
        camera_says(db, py, camera, "Just added")
        page.click("#zonesend")
        expect(page.locator("#zonemsg")).to_contain_text("were changed after you opened them")
        check("editor: a draft begun from older zones is refused, said in plain words, and stays on the page",
              "nothing was sent" in page.inner_text("#zonemsg") and "my new zone" in page.inner_text("#zonelist")
              and "Just added" not in page.inner_text("#zonelist"), page.inner_text("#zonemsg"))
        page.click("#zonecancel")
        page.click("#zoneedit")
        expect(page.locator("#zonelist")).to_contain_text("Just added")
        check("editor: opened again, it starts from what the camera has now",
              "my new zone" not in page.inner_text("#zonelist"))
        page.click("#zonecancel")
        camera_says(db, py, camera)
    else:
        not_run("editor: a draft begun from older zones is refused", "SW_CORE_DB and SW_CORE_PYTHON are not set")
    check("editor: no refused draft became a command",
          len(page.request.get(URL + "/api/commands").json()) == commands)


def preview_editor(page, tab, signed_out: list[bool]) -> None:
    """The zone editor drawn over the preview: overlapping refreshes, failed frames, saving, reload, sign-out.
    The preview and the settings push are answered here, so nothing is written to the server."""
    wide, tall = png(64, 32), png(32, 64)  # maps of 640x320 and 640x1280
    mode, held, sent = ["ok"], [], []

    def on_preview(route) -> None:
        if mode[0] == "hold":
            held.append(route)
        elif mode[0] == "abort":
            route.abort()
        elif mode[0] == "garbage":
            route.fulfill(content_type="image/png", body=b"this is not an image")
        else:
            route.fulfill(content_type="image/png", body=wide)

    def on_push(route) -> None:
        sent.append(json.loads(route.request.post_data))
        route.fulfill(content_type="application/json", body=json.dumps({"seq": 7, "state": "pending"}))

    page.route("**/api/preview", on_preview)
    page.route("**/api/nodes/*/settings", on_push)
    svg, backdrop = page.locator("#zones-map svg"), page.locator("#zones-map image.backdrop")

    def refresh() -> None:
        page.click("#tabs button:text-is('Overview')")

    def view_box() -> str:
        return svg.get_attribute("viewBox")

    tab("Admin")
    tab("Overview")
    expect(page.locator("#preview")).to_be_visible()
    page.click("#zoneedit")
    if page.locator("#zonecam option").count() != 1:
        not_run("preview editor: all checks", "more than one camera: the preview is offered for one only")
        page.click("#zonecancel")
        page.unroute("**/api/preview")
        page.unroute("**/api/nodes/*/settings")
        return
    page.check("#zoneoverlay")
    expect(backdrop).to_have_count(1)
    check("preview editor: the map takes the first frame's shape", view_box() == "0 0 640 320", view_box())

    # two refreshes at once, the newer one's frame arriving first: the older frame must not replace it
    mode[0] = "hold"
    # one after the other: a refresh that is overtaken before it asks for its frame never asks (see `Superseded`)
    for count in (1, 2):
        refresh()
        for _ in range(150):  # up to 15 s, as in `settle`
            if len(held) >= count:
                break
            page.wait_for_timeout(100)
    # (a third is the 10 s timer's refresh, if it fired meanwhile: the last request is still the newest)
    check("preview editor: two preview requests are in flight", len(held) >= 2, len(held))
    if len(held) >= 2:
        pending = list(held)  # one snapshot: the timer's refresh may add a request while these are answered
        pending[-1].fulfill(content_type="image/png", body=tall)
        page.wait_for_timeout(300)
        for route in pending[:-1]:
            route.fulfill(content_type="image/png", body=wide)
        page.wait_for_timeout(800)
    check("preview editor: an older refresh answered last does not replace the newer frame",
          view_box() == "0 0 640 1280", view_box())
    shape = page.evaluate(
        "() => { const i = document.getElementById('preview'); return [i.naturalWidth, i.naturalHeight]; }")
    check("preview editor: the visible preview image is still the newer (tall) frame", shape == [32, 64], shape)
    mode[0] = "ok"

    # a request that fails, and a frame that cannot be drawn, leave no old frame behind
    mode[0] = "abort"
    refresh()
    settle(page, "document.getElementById('previewcard').hidden")  # a slow refresh (much data) is waited for
    page.wait_for_timeout(800)
    gone = (page.locator("#preview").get_attribute("src") is None and backdrop.count() == 0
            and page.locator("#zoneoverlayrow").is_hidden() and page.locator("#previewcard").is_hidden())
    check("preview editor: no stale frame after a failed request", gone)
    mode[0] = "ok"
    refresh()
    expect(page.locator("#zoneoverlayrow")).to_be_visible()
    mode[0] = "garbage"
    refresh()
    settle(page, "document.getElementById('zoneoverlayrow').hidden")
    page.wait_for_timeout(800)
    check("preview editor: no stale frame after a frame that cannot be drawn",
          backdrop.count() == 0 and page.locator("#zoneoverlayrow").is_hidden())
    mode[0] = "ok"
    refresh()
    expect(page.locator("#zoneoverlayrow")).to_be_visible()
    page.check("#zoneoverlay")
    expect(backdrop).to_have_count(1)

    # a click on a map that has no size (its tab is hidden) places no corner
    page.evaluate("""() => {
      const box = document.getElementById("zones-map"), s = box.querySelector("svg");
      box.style.display = "none";
      s.dispatchEvent(new MouseEvent("click", { clientX: 5, clientY: 5, bubbles: true }));
      box.style.display = "";
    }""")
    nan = page.evaluate("document.querySelector('#zones-map svg').outerHTML.includes('NaN')")
    check("preview editor: a click on a map with no size places no corner",
          page.locator("#zones-map circle").count() == 0 and not nan, page.locator("#zones-map circle").count())

    # draw a zone over the frame and save it by the settings push
    box = svg.bounding_box()
    for fx, fy in ((0.2, 0.2), (0.8, 0.2), (0.5, 0.8)):
        svg.click(position={"x": box["width"] * fx, "y": box["height"] * fy})
    page.fill("#zonename", "porch")
    page.click("#zoneadd")
    page.click("#zonesend")
    expect(page.locator("#zonemsg")).to_contain_text("Sent")
    zones = sent[0]["zones"] if sent else {}
    drawn = [z for cam in zones.values() for z in cam]
    numbers = [v for z in drawn for pt in z["polygon"] for v in pt]
    names = sorted(z["name"] for z in drawn)
    # the old one kept, the new one added, no repeats, and a masked zone (SW_MASKED_ZONE) is never among them. (The
    # simulated camera also has an unmasked walkway zone, so the list is not exactly driveway and porch.)
    names_ok = ("driveway" in names and "porch" in names and len(names) == len(set(names))
                and not (MASKED and MASKED in names))
    check("preview editor: saving pushes the new zone with the old ones, all corners numbers inside the image",
          names_ok and numbers and all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in numbers),
          json.dumps(sent)[:200])
    if MASKED:
        check("preview editor: the masked zone is not in what is sent", MASKED not in json.dumps(sent))
    else:
        not_run("preview editor: the masked zone is not in what is sent", "SW_MASKED_ZONE is not set")

    page.reload()
    page.wait_for_selector(TABS["Overview"])
    expect(page.locator("#preview")).to_be_visible()
    check("preview editor: after a reload the editor is closed and shows no frame behind the map",
          page.locator("#zonedraft").is_hidden() and not page.locator("#zoneoverlay").is_checked()
          and page.locator("#zones-map image.backdrop").count() == 0)
    if MASKED:  # the camera edited here: another camera may have a zone of the same name that is not masked
        cam = page.locator("#zonecam").input_value()
        mine = [z for z in page.request.get(URL + "/api/zones").json() if f"{z['node_id']}/{z['sensor_id']}" == cam]
        page.click("#zoneedit")
        listed = page.inner_text("#zonelist") + page.inner_text("#zones-map")
        check("preview editor: after a reload the masked zone is not reported, listed or drawn for that camera",
              mine and MASKED not in json.dumps(mine) and MASKED not in listed, [z["zone"] for z in mine])
        page.click("#zonecancel")
    else:
        not_run("preview editor: after a reload the masked zone is not reported, listed or drawn",
                "SW_MASKED_ZONE is not set")

    # signing out with the editor open over a frame drops the frame; the next sign-in starts clean
    page.click("#zoneedit")
    page.check("#zoneoverlay")
    expect(backdrop).to_have_count(1)
    href = backdrop.get_attribute("href")
    signed_out[0] = True
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    # an image, not fetch(): the page's CSP refuses fetch() of a blob whether or not it is still alive
    alive = page.evaluate("""href => new Promise((done) => {
      const img = new Image();
      img.onload = () => done("alive"); img.onerror = () => done("revoked"); img.src = href;
    })""", href)
    left = page.evaluate(LEFTOVERS)
    check("preview editor: sign-out drops the frame and the blob behind the map",
          alive == "revoked" and not left and backdrop.count() == 0, f"{alive} {left}")
    sign_in(page, USER, PASSWORD)
    signed_out[0] = False
    expect(page.locator("#preview")).to_be_visible()
    check("preview editor: the next sign-in has no editor and no frame behind the map",
          page.locator("#zonedraft").is_hidden() and not page.locator("#zoneoverlay").is_checked()
          and page.locator("#zones-map image.backdrop").count() == 0)
    page.unroute("**/api/preview")
    page.unroute("**/api/nodes/*/settings")


SHOWN_EXTRAS = """() => [document.querySelectorAll('#zones-map rect.detbox').length,
  document.querySelectorAll('#zones-map polygon.suggestion').length, document.querySelector('#zoneboxes').checked,
  document.querySelectorAll('#zonesuggestlist li').length, document.querySelector('#zonesuggestnote').textContent]"""


def texts(page, selector: str) -> list[str]:
    """The text of SVG elements (they have no innerText)."""
    return page.locator(selector).evaluate_all("els => els.map((e) => e.textContent)")


def expected_404(page, bad_responses: list[tuple[int, str]], path: str) -> None:
    """The 404s this test made up on purpose (the page may ask more than once) are not unexpected failed requests."""
    page.wait_for_timeout(800)  # not time.sleep: the page's responses are only delivered while Playwright waits
    bad_responses[:] = [r for r in bad_responses if r != (404, path)]


def overlay_and_suggestions(page, tab, signed_out: list[bool], bad_responses: list[tuple[int, str]]) -> None:
    """Live overlay and suggested zones (experimental, W10). The frame, the boxes and the suggestions are made up here,
    so nothing is read from a camera and nothing is written to the server."""
    boxes_in, sugg_in, sent, calls = ["ok"], ["ok"], [], {"boxes": 0, "sugg": 0}
    held: list = []
    NOTE = "Experimental, a suggestion, check it. A rough guess from where activity started, stopped or paused."
    GOOD = {"kind": "person", "box": [0.25, 0.25, 0.75, 0.5]}
    answers = {"ok": {"note": "Experimental. Boxes of the latest detections.", "boxes": [
        GOOD, {"kind": "vehicle", "box": [0.1, 0.6, 0.3, 0.9]},
        {"kind": "face", "box": [0.1, 0.1, 0.2, 0.2]}, {"kind": "<b>x</b>", "box": [0.1, 0.1, 0.2, 0.2]},
        {"kind": "person", "box": [0.1, 0.1, 1.5, 0.2]}, {"kind": "person", "box": [0.1, 0.1, 0.2]},
        {"kind": "animal", "box": ["0.1", 0.1, 0.2, 0.2]}]}}

    def on_boxes(route) -> None:
        calls["boxes"] += 1
        if boxes_in[0] == "hold":
            held.append(route)
        elif boxes_in[0] == "missing":
            route.fulfill(status=404, body="no detections available")
        else:
            route.fulfill(content_type="application/json", body=json.dumps(answers["ok"]))

    sug = [{"polygon": [[0.5, 0.1], [0.75, 0.1], [0.75, 0.4], [0.5, 0.4]], "reason": "Tracks often start or end here.",
            "share": 0.6},
           {"polygon": [[0.1, 0.5], [0.3, 0.5], [0.3, 0.9], [0.1, 0.9]], "reason": "Things often stay still here.",
            "share": 0.3},
           {"polygon": [[0.1, 0.5], [2.0, 0.5], [0.3, 0.9]], "reason": "out of range", "share": 0.1}]

    def on_sugg(route) -> None:
        calls["sugg"] += 1
        if sugg_in[0] == "missing":
            route.fulfill(status=404, body="no detections available")
        elif sugg_in[0] == "empty":
            route.fulfill(content_type="application/json",
                          body=json.dumps({"note": NOTE, "window_hours": 72, "suggestions": []}))
        else:
            route.fulfill(content_type="application/json",
                          body=json.dumps({"note": NOTE, "window_hours": 72, "suggestions": sug}))

    def on_push(route) -> None:
        sent.append(json.loads(route.request.post_data))
        route.fulfill(content_type="application/json", body=json.dumps({"seq": 9, "state": "pending"}))

    page.route("**/api/preview", lambda route: route.fulfill(content_type="image/png", body=png(64, 32)))
    page.route("**/api/preview/detections", on_boxes)
    page.route("**/api/zones/suggestions", on_sugg)
    page.route("**/api/nodes/*/settings", on_push)

    def done() -> None:
        for pat in ("**/api/preview", "**/api/preview/detections", "**/api/zones/suggestions",
                    "**/api/nodes/*/settings"):
            page.unroute(pat)

    tab("Admin")
    tab("Overview")
    expect(page.locator("#preview")).to_be_visible()
    page.click("#zoneedit")
    if page.locator("#zonecam option").count() != 1:
        not_run("overlay and suggestions: all checks", "more than one camera: the preview is offered for one only")
        page.click("#zonecancel")
        done()
        return
    check("boxes: the option is not offered until the preview is drawn behind the map",
          page.locator("#zoneboxrow").is_hidden() and calls["boxes"] == 0)
    page.check("#zoneoverlay")
    expect(page.locator("#zoneboxrow")).to_be_visible()
    check("boxes: off by default, and nothing is asked for while it is off",
          not page.locator("#zoneboxes").is_checked() and calls["boxes"] == 0
          and page.locator("#zones-map rect.detbox").count() == 0)
    page.check("#zoneboxes")
    expect(page.locator("#zones-map rect.detbox")).to_have_count(2)
    labels = texts(page, "#zones-map text.detlabel")
    check("boxes: only valid boxes with a class from the closed list are drawn",
          labels == ["person", "vehicle"], labels)
    first = page.locator("#zones-map rect.detbox").first
    got = [float(first.get_attribute(a)) for a in ("x", "y", "width", "height")]
    check("boxes: the box is placed by its normalised numbers on the frame's map (640x320)",
          got == [160.0, 80.0, 320.0, 80.0], got)
    check("boxes: the answer's note is shown, as text", "Experimental" in page.inner_text("#zoneboxmsg")
          and page.locator("#zoneboxmsg b").count() == 0 and page.locator("#zones-map b").count() == 0)
    page.uncheck("#zoneboxes")
    asked = calls["boxes"]
    check("boxes: unticking removes them", page.locator("#zones-map rect.detbox").count() == 0)
    page.click("#tabs button:text-is('Admin')")
    tab("Overview")
    page.wait_for_timeout(500)
    check("boxes: nothing is asked for again while the option is off", calls["boxes"] == asked, (calls["boxes"], asked))

    boxes_in[0] = "missing"
    page.check("#zoneboxes")
    expect(page.locator("#zoneboxmsg")).to_contain_text("No detections available")
    expected_404(page, bad_responses, "/api/preview/detections")
    check("boxes: no detections available draws nothing and says so",
          page.locator("#zones-map rect.detbox").count() == 0)
    page.uncheck("#zoneboxes")

    # two requests in flight, the newer answered first: the older answer must not replace it
    boxes_in[0] = "hold"
    held.clear()
    page.check("#zoneboxes")
    page.uncheck("#zoneboxes")
    page.check("#zoneboxes")
    for _ in range(50):
        if len(held) >= 2:
            break
        page.wait_for_timeout(100)
    check("boxes: two requests are in flight", len(held) >= 2, len(held))
    if len(held) >= 2:
        one = {"note": "n", "boxes": [{"kind": "animal", "box": [0.1, 0.1, 0.2, 0.2]}]}
        three = {"note": "n", "boxes": [{"kind": "person", "box": [0.1, 0.1, 0.2, 0.2]}] * 3}
        held[-1].fulfill(content_type="application/json", body=json.dumps(one))
        page.wait_for_timeout(200)
        held[0].fulfill(content_type="application/json", body=json.dumps(three))
        page.wait_for_timeout(300)
        check("boxes: an older answer arriving last does not replace the newer one",
              page.locator("#zones-map rect.detbox").count() == 1
              and texts(page, "#zones-map text.detlabel") == ["animal"],
              page.locator("#zones-map rect.detbox").count())
        for r in held[1:-1]:  # any extra request: answered too, so none stays open
            try:
                r.fulfill(content_type="application/json", body=json.dumps(one))
            except Exception:  # noqa: BLE001 - the page may have dropped it already
                pass
    held.clear()
    boxes_in[0] = "ok"
    page.uncheck("#zoneboxes")

    # suggestions
    check("suggestions: nothing is asked for until the button is pressed", calls["sugg"] == 0
          and page.locator("#zones-map polygon.suggestion").count() == 0)
    check("suggestions: the button says experimental", "experimental" in page.inner_text("#zonesuggest"))
    page.click("#zonesuggest")
    expect(page.locator("#zones-map polygon.suggestion")).to_have_count(2)
    dashes = page.locator("#zones-map polygon.suggestion").first.evaluate("e => getComputedStyle(e).strokeDasharray")
    check("suggestions: drawn dashed, the out-of-range one left out", dashes != "none" and calls["sugg"] == 1, dashes)
    listed = page.locator("#zonesuggestlist li").all_inner_texts()
    check("suggestions: every suggestion says it is experimental, a suggestion, to check",
          len(listed) == 2 and all("Experimental, a suggestion, check it" in t for t in listed)
          and NOTE in page.inner_text("#zonesuggestnote")
          and all("experimental" in t for t in texts(page, "#zones-map text.suggestlabel")), listed)
    page.locator("#zonesuggestlist li").nth(1).locator("button:text-is('Discard')").click()
    before = page.locator("#zonelist li").count()
    check("suggestions: discarding removes it and adds no zone",
          page.locator("#zones-map polygon.suggestion").count() == 1
          and "Suggested" not in page.inner_text("#zonelist"))
    page.locator("#zonesuggestlist li").first.locator("button:text-is('Accept into the editor')").click()
    check("suggestions: accepting adds a named zone to the editor and removes the suggestion",
          page.locator("#zonelist li").count() == before + 1 and "Suggested 1" in page.inner_text("#zonelist")
          and page.locator("#zones-map polygon.suggestion").count() == 0
          and page.locator("#zonesuggestlist li").count() == 0)
    page.click("#zonesend")
    page.wait_for_timeout(300)
    new = [z for zs in (sent[-1]["zones"].values() if sent else []) for z in zs if z["name"] == "Suggested 1"]
    check("suggestions: nothing is sent until Send, then the zone goes with its four corners as numbers",
          len(sent) == 1 and len(new) == 1 and new[0]["polygon"] == sug[0]["polygon"], sent)

    page.click("#zoneedit")
    sugg_in[0] = "missing"
    page.click("#zonesuggest")
    expect(page.locator("#zonesuggestmsg")).to_contain_text("No suggestions available")
    expected_404(page, bad_responses, "/api/zones/suggestions")
    check("suggestions: an error draws nothing and says so", page.locator("#zones-map polygon.suggestion").count() == 0)
    sugg_in[0] = "empty"
    page.click("#zonesuggest")
    expect(page.locator("#zonesuggestmsg")).to_contain_text("Nothing to suggest yet")
    sugg_in[0] = "ok"
    page.click("#zonesuggest")
    expect(page.locator("#zones-map polygon.suggestion")).to_have_count(2)
    page.check("#zoneboxes")
    expect(page.locator("#zones-map rect.detbox")).to_have_count(2)
    page.click("#zonecancel")
    expect(page.locator("#zonedraft")).to_be_hidden()
    page.click("#zoneedit")
    expect(page.locator("#zonedraft")).to_be_visible()
    check("closing the editor drops the boxes, the ticked option and the suggestions",
          page.locator("#zones-map rect.detbox").count() == 0
          and page.locator("#zones-map polygon.suggestion").count() == 0
          and not page.locator("#zoneboxes").is_checked() and page.locator("#zonesuggestlist li").count() == 0
          and page.inner_text("#zonesuggestnote") == "",
          page.evaluate(SHOWN_EXTRAS))
    page.check("#zoneoverlay")
    page.click("#zonesuggest")
    expect(page.locator("#zones-map polygon.suggestion")).to_have_count(2)
    page.check("#zoneboxes")
    expect(page.locator("#zones-map rect.detbox")).to_have_count(2)
    signed_out[0] = True  # editor left open on purpose: signing out must clear it
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    left = page.evaluate(LEFTOVERS)
    check("sign-out leaves no boxes or suggestions behind", not left and page.locator("#zones-map rect").count() == 0
          and page.locator("#zones-map polygon").count() == 0
          and page.locator("#zonesuggestlist li").count() == 0, left)
    sign_in(page, USER, PASSWORD)
    signed_out[0] = False
    expect(page.locator("#preview")).to_be_visible()
    page.click("#zoneedit")
    check("the next sign-in starts with the option off and no suggestions", not page.locator("#zoneboxes").is_checked()
          and page.locator("#zones-map polygon.suggestion").count() == 0)
    page.click("#zonecancel")
    done()


BADGED = "document.querySelector('section[data-tab=Activity] h2 .simbadge')"
CHART_TOTAL = "[...document.querySelectorAll('#arrivals .day')].reduce((a, d) => a + Number(d.dataset.count), 0)"


WALK_CAM = {"node_id": "edge-1", "sensor_id": "cam"}
WALK_SEEN = {"zone": "Porch", "seen": True, "count": 2, "text": "Seen"}
WALK_NOT = {"zone": "Driveway", "seen": False, "count": 0, "text": "Not seen yet"}
WALK_NOTE = "A setup aid, experimental: it shows whether the camera produced events in each zone during this one walk."
WALK_WHAT, WALK_FIX = "This sensor has gone quiet.", "Check that its device is connected."


def walk_answer(state: str, zones: list[dict]) -> str:
    return json.dumps({"note": WALK_NOTE, "walk_seconds": 300, "tests": [
        {**WALK_CAM, "state": state, "started": "2026-01-01T00:00:00Z", "by": "me",
         "seconds_left": 120 if state == "running" else 0, "zones": zones, "simulated": True,
         "note": WALK_NOTE, "experimental": True}]})


def zone_presets_and_walk_test(page, tab, role: str) -> None:
    """Zone presets in the editor (the server's list) and the walk test panel (the server's answer is made up here,
    so nothing is written; with SW_WRITE_TESTS the real start and stop run as well)."""
    if role != "admin":
        # a viewer: no walk box, no request for one, and the server refuses the routes
        refused = [page.request.get(URL + p).status for p in ("/api/walktests", "/api/zones/presets")]
        refused.append(page.request.post(URL + "/api/walktests", data={"node": "n", "sensor": "s"},
                                         headers={"x-signalweave": "1"}).status)
        check(f"walk test ({role}): the routes are refused", refused == [403, 403, 403], refused)
        check(f"walk test ({role}): no walk box and no preset controls are shown",
              page.locator("#walkbox").is_hidden() and page.locator("#zonetools").is_hidden()
              and page.locator("#walklist").inner_text() == "")
        return
    answer, posts = [walk_answer("running", [WALK_NOT, WALK_SEEN])], []

    def on_route(route) -> None:
        if route.request.method == "GET":
            route.fulfill(content_type="application/json", body=answer[0])
        else:
            posts.append((route.request.url[len(URL):], route.request.post_data_json, route.request.headers))
            if route.request.url.endswith("/stop"):
                bad = {**WALK_NOT, "what": WALK_WHAT, "fix": WALK_FIX}
                answer[0] = walk_answer("finished", [bad, WALK_SEEN])
                route.fulfill(content_type="application/json", body='{"stopped": true}')
            else:
                route.fulfill(content_type="application/json", body=answer[0])

    page.route("**/api/walktests**", on_route)
    tab("Activity")
    with page.expect_response("**/api/walktests"):
        tab("Overview")
    box = page.locator("#walklist")
    expect(box).to_contain_text("Driveway: Not seen yet")
    text = box.inner_text()
    check("walk test: running, each zone says seen or not seen yet, with a count",
          "running" in text and "Porch: Seen (2)" in text and "Driveway: Not seen yet" in text
          and page.locator("#walknote").inner_text() == WALK_NOTE, text)
    check("walk test: labelled experimental, a setup aid and no accuracy claim",
          "experimental" in page.inner_text("#walkbox h3").lower() and "setup aid" in page.inner_text("#walknote")
          and "accura" not in page.inner_text("#walkbox").lower())
    page.click("#walkstart")
    page.wait_for_timeout(300)
    check("walk test: the start button posts the chosen camera",
          posts and posts[0][0] == "/api/walktests" and set(posts[0][1]) == {"node", "sensor"}
          and posts[0][2].get("x-signalweave") == "1", posts[:1])
    page.click("#walklist button:has-text('Stop')")
    expect(page.locator("#walklist")).to_contain_text("finished")
    done = box.inner_text()
    check("walk test: finished, the zone nothing was seen in gets the needs-attention wording",
          WALK_WHAT in done and WALK_FIX in done and "Stop walk test" not in done
          and any(p[0] == "/api/walktests/stop" for p in posts), done)
    answer[0] = walk_answer("running", [{**WALK_NOT, "zone": "<img src=x onerror=window.pwned=1>"}])
    tab("Activity")
    with page.expect_response("**/api/walktests"):
        tab("Overview")
    expect(page.locator("#walklist")).to_contain_text("onerror")
    check("walk test: text from the server is shown as text",
          page.locator("#walklist img").count() == 0 and not page.evaluate("window.pwned"))
    page.unroute("**/api/walktests**")
    tab("Activity")
    tab("Overview")

    # presets: the server's closed list, placed as the corners being drawn, then adjusted by hand
    page.click("#zoneedit")
    expect(page.locator("#zonepreset option")).to_have_count(6)
    names = page.locator("#zonepreset option").all_inner_texts()
    check("presets: the closed list is offered",
          names[1:] == ["Driveway", "Porch", "Yard", "Street edge", "Gate"], names)
    page.select_option("#zonepreset", "Street edge")
    page.click("#zonepresetplace")
    check("presets: placing one fills the name and draws its corners",
          page.input_value("#zonename") == "Street edge" and page.locator("#zones-map circle").count() == 4,
          page.locator("#zones-map circle").count())
    page.click("#zoneundo")
    check("presets: a corner can be undone to adjust it", page.locator("#zones-map circle").count() == 3)
    page.click("#zoneclear")
    check("presets: clear corners", page.locator("#zones-map circle").count() == 0)
    page.select_option("#zonepreset", "Gate")
    page.click("#zonepresetplace")
    page.click("#zoneadd")
    check("presets: a placed preset is added as a zone", "Gate" in page.inner_text("#zonelist"),
          page.inner_text("#zonelist"))
    page.click("#zonecancel")
    if WRITE:
        cam = page.locator("#zonecam").input_value().split("/")
        started = page.request.post(URL + "/api/walktests", data={"node": cam[0], "sensor": cam[1]},
                                    headers={"x-signalweave": "1"})
        got = page.request.get(URL + "/api/walktests").json()["tests"]
        mine = [t for t in got if (t["node_id"], t["sensor_id"]) == tuple(cam)]
        check("walk test: a real start shows a running test with every zone not seen yet",
              started.status == 200 and mine and mine[0]["state"] == "running"
              and all(not z["seen"] for z in mine[0]["zones"]) and mine[0]["zones"], started.status)
        stopped = page.request.post(URL + "/api/walktests/stop", data={"node": cam[0], "sensor": cam[1]},
                                    headers={"x-signalweave": "1"}).json()
        check("walk test: a real stop ends it", stopped == {"stopped": True})
    else:
        not_run("walk test: a real start and stop", "SW_WRITE_TESTS is not set (it writes an audit record)")


COUNT_DONE = {"id": "aa", "node_id": "edge-1", "sensor_id": "cam", "zone": "Porch", "kind": "person", "by": "me",
              "started": "2026-12-24T14:00:00Z", "ended": "2026-12-24T14:20:00Z", "state": "done", "reason": None,
              "passes": 20, "hits": 18, "misses": 2, "false": 1, "not_judged": 0, "close": 0, "range": [69, 98],
              "watched_s": 1200, "redrawn": None, "software": None, "simulated": False, "rule": 1, "experimental": True}


def count_check(page, tab, role: str) -> None:
    """The count check (ADR-0030). The results are made up here. With SW_WRITE_TESTS a whole check is made on the
    server at phone width, from the start to the deletion; only core can work its result out, so that part is in
    tests/dashboard_states.py."""
    if role != "admin":
        refused = [page.request.get(URL + "/api/countchecks").status,
                   page.request.post(URL + "/api/countchecks", data={}, headers={"x-signalweave": "1"}).status]
        check(f"count check ({role}): refused and not shown", refused == [403, 403]
              and page.locator("#countbox").is_hidden(), refused)
        return
    bad = "<img src=x onerror=window.pwned=1>"
    void = {**{k: v for k, v in COUNT_DONE.items() if k not in ("hits", "misses", "false", "range")},
            "id": "bb", "state": "void", "reason": "clock", "zone": bad, "by": bad}
    more = [{**COUNT_DONE, "id": f"c{i}"} for i in range(5)]
    page.route("**/api/countchecks", lambda r: r.fulfill(content_type="application/json", body=json.dumps(
        {"checks": [COUNT_DONE, void, *more], "note": "Experimental. A note."})))
    tab("Activity")
    with page.expect_response("**/api/countchecks"):
        tab("Overview")
    box = page.locator("#countlist")
    expect(box).to_contain_text("18 of 20 passes counted, 2 missed, 1 false count in 20 min.")
    said = box.inner_text()
    check("count check: a result is passes, a range in words and its limits, never a percentage",
          "between about 69 and 98 of 100" in said and "One place, one time" in said and "%" not in said, said[:400])
    check("count check: without a result the reason is told, and text from the server is shown as text",
          "No result: the clocks of the server and the node" in said and page.locator("#countlist img").count() == 0
          and not page.evaluate("window.pwned"))
    check("count check: the older ones are folded away", page.locator("#countlist details .countcheck").count() == 2
          and page.locator("#countlist summary").inner_text() == "2 older")
    check("count check: labelled experimental", "experimental" in page.inner_text("#countbox h3").lower())
    page.unroute("**/api/countchecks")
    if not WRITE:
        not_run("count check: a whole one on a phone", "SW_WRITE_TESTS is not set (it writes an audit record)")
        return
    size = page.viewport_size
    page.set_viewport_size({"width": 390, "height": 844})
    tab("Activity")
    with page.expect_response("**/api/countchecks"):
        tab("Overview")
    page.click("#countstart")
    page.wait_for_selector(".tallytap")
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url[len(URL):]))
    for _ in range(3):
        page.click(".tallytap")
    page.click(".tallyrow button:text-is('Undo last')")
    page.keyboard.press("Space")
    expect(page.locator(".tallycount")).to_have_text("3 tapped")
    snapshot(page, "count-tapping")
    with page.expect_response(lambda r: r.url.endswith("/taps")) as sent:
        pass
    while not sent.value.json()["passes"]:  # the first one goes out at once, before a tap
        with page.expect_response(lambda r: r.url.endswith("/taps")) as sent:
            pass
    check("count check: the server has every tap once", sent.value.json() == {
        "state": "running", "taken": True, "passes": 3}, sent.value.text())
    others = [a for a in asked if not a.startswith("/api/countchecks/")]
    check("count check: the page asks for nothing else meanwhile", not others, others)
    page.click(".tallyrow button:text-is('Stop')")
    expect(page.locator("#countmsg")).to_contain_text("Stopped with 3 passes.")
    expect(box).to_contain_text("3 passes tapped. Waiting for what the camera counted")
    over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
    check("count check: the card fits a phone", over <= 0, over)
    page.locator("#countbox").scroll_into_view_if_needed()
    snapshot(page, "count-card")
    page.once("dialog", lambda d: d.accept())
    page.locator("#countlist button:text-is('Delete')").first.click()
    expect(box).not_to_contain_text("3 passes tapped")
    check("count check: it can be deleted", True)
    page.set_viewport_size(size)
    tab("Activity")
    tab("Overview")


def analytics_cards(page, tab, role: str) -> None:
    """The 24-hour digest card and the 7x24 baseline grid say what the API says, for each data source the page offers;
    the grid is readable without colour (a number or ? in every cell) and walks with the arrow keys."""

    def get(path: str):
        return page.request.get(URL + path).json()

    tab("Activity")
    offered = ["real", "simulated", "all"] if page.locator("#sourcebar").is_visible() else [None]
    for source in offered:
        if source:
            page.select_option("#sourcepick", source)
        else:
            source = "all"
        s, d = get(f"/api/summary?days=90&source={source}"), get(f"/api/digest?source={source}")
        b = s["baseline_hour_of_week"]
        measured = b.get("measured") is not False
        want = [("n/a" if not measured else "?" if v is None else (str(int(v)) if v == int(v) else f"{v:.1f}")
                 + ("*" if b["outage_hours"]["all"][r][h] else ""))
                for r, row in enumerate(b["all"]) for h, v in enumerate(row)]
        page.wait_for_function(
            "(w) => [...document.querySelectorAll('#baseline td')].map((t) => t.textContent).join('|') === w",
            arg="|".join(want))
        page.wait_for_function(
            "(w) => [...document.querySelectorAll('#digest li')].map((t) => t.textContent).join('|') === w",
            arg="|".join(d["lines"]))
        cells = page.locator("#baseline td")
        tag = f"{role} analytics ({source})"
        labels = cells.evaluate_all("(c) => c.map((x) => x.getAttribute('aria-label') || '')")
        check(f"{tag}: the grid has 7 rows of 24 cells, each with a text and an aria-label",
              page.locator("#baseline tr").count() == 8 and cells.count() == 168 and all(want)
              and all(a.strip() for a in labels))
        if not measured:  # a motion-only camera: nothing is a zero, nothing is learning
            check(f"{tag}: not measured says so in every cell and in the digest, and shows no zero count",
                  all(t == "n/a" for t in want) and all("not measured" in a for a in labels)
                  and d["needs_detector"] and d["arrivals"] is None
                  and not any(ln.startswith("Arrivals: 0") or ln == "Unusual hours: none." for ln in d["lines"])
                  and all("not measured" in ln for ln in d["lines"]), d["lines"])
            continue
        learning = [i for i, v in enumerate(want) if v == "?"]
        check(f"{tag}: a learning cell says '?' and 'still learning'; a ready cell says its typical value",
              all("still learning" in labels[i] for i in learning)
              and all("typical" in labels[i] for i in range(168) if i not in learning),
              f"{len(learning)} cells learning")
        check(f"{tag}: the digest card lists the server's sentences",
              page.locator("#digest li").all_inner_texts() == d["lines"], page.inner_text("#digest"))
        listed = page.locator("#digestunusual tr:has(td)").count()
        check(f"{tag}: the digest names the outage rule and the unusual hours the server found",
              page.inner_text("#digestrule") == d["rule"]
              and (page.locator("#digestunusual").is_hidden() if not d["unusual"] else listed == len(d["unusual"])),
              len(d["unusual"]))
        check(f"{tag}: the digest never calls an hour with missing camera data unusual",
              all(h["status"] != "incomplete" for h in d["unusual"]) and d["counts"]["incomplete"]
              == sum(h["status"] == "incomplete" for h in d["hours"]))
    first = page.locator("#baseline td").first
    check(f"{role} analytics: one cell is in the tab order", page.locator("#baseline td[tabindex='0']").count() == 1)
    first.focus()
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowDown")
    at = page.evaluate("() => [document.activeElement.dataset.row, document.activeElement.dataset.col]")
    check(f"{role} analytics: arrow keys move between cells", at == ["1", "1"], at)
    page.evaluate("() => activity()")  # force the same redraw as a periodic refresh
    check(f"{role} analytics: a refresh keeps keyboard focus and a single tab stop",
          page.evaluate("""() =>
                           document.activeElement.matches('#baseline td[data-row="1"][data-col="1"][tabindex="0"]')
                           && document.querySelectorAll('#baseline td[tabindex="0"]').length === 1"""))
    page.keyboard.press("End")
    page.keyboard.press("ArrowRight")  # at the edge: stays
    check(f"{role} analytics: the grid stops at its edge",
          page.evaluate("() => document.activeElement.dataset.col") == "23")


def reports(page, tab, role: str, bad_responses: list[tuple[int, str]]) -> None:
    """The report card saves a file of the last 7 days or 4 weeks, whose counts are those of the charts above it."""
    tab("Activity")
    form = page.locator("#reportform")
    since, until = (date.fromisoformat(form.locator(f"[name={n}]").input_value()) for n in ("since", "until"))
    check(f"{role} report: it begins with the last 7 days", until - since == timedelta(days=7), (since, until))
    check(f"{role} report: only a viewer reads what the figures leave out",
          page.locator("#reportcard .viewersread").is_visible() == (role == "viewer"))
    for source in ("real", "simulated"):
        for by, word, keys in (("day", "daily", "arrivals_by_day"), ("week", "weekly", "arrivals_by_week")):
            form.locator("[name=by]").select_option(by)
            form.locator("[name=source]").select_option(source)
            since, until = (form.locator(f"[name={n}]").input_value() for n in ("since", "until"))
            with page.expect_download() as info:
                form.locator("button").click()
            last = date.fromisoformat(until) - timedelta(days=1)
            named = [since, str(last)] if by == "day" else ["{}-W{:02}".format(*d.isocalendar()[:2])
                                                            for d in (date.fromisoformat(since), last)]
            name = f"signalweave-{word}-{'-to-'.join(named)}.csv"
            expect(page.locator("#reportmsg")).to_have_text(
                f"Saved {name}. The columns state and reasons say when nobody was watching.")
            rows = list(csv.DictReader(Path(info.value.path()).read_text().splitlines()))
            site = {r["period"]: r for r in rows if r["area"] == "site"}
            charts = page.request.get(f"{URL}/api/summary?days=90&source={source}").json()[keys]
            same = {k: (int(r["vehicles"] or 0), charts.get(k, 0)) for k, r in site.items()}
            check(f"{role} report: the {word} file of {source} data has the counts of the chart",
                  info.value.suggested_filename == name and len(site) == (7 if by == "day" else 4)
                  and all(a == b for a, b in same.values()) and {r["data"] for r in rows} == {source}, same)
    snapshot(page, f"report-{role}")
    mark = len(bad_responses)
    form.locator("[name=until]").fill(form.locator("[name=since]").input_value())
    form.locator("button").click()
    expect(page.locator("#reportmsg")).to_contain_text("The report failed, no file was saved: until must be")
    form.locator("[name=since]").fill("2099-01-01")
    form.locator("[name=until]").fill("2099-01-02")
    form.locator("button").click()
    expect(page.locator("#reportmsg")).to_have_text("No file was saved: none of these days has begun yet.")
    del bad_responses[mark:]
    page.evaluate("() => activity()")  # a periodic refresh
    check(f"{role} report: a refresh keeps the dates that were picked",
          form.locator("[name=since]").input_value() == "2099-01-01")


def report_left_waiting(page, tab, signed_out: list[bool]) -> None:
    """A report that the server never answers does not take the button from whoever signs in next."""
    held: list = []
    page.route("**/api/report**", held.append)
    sign_in(page, USER, PASSWORD)
    signed_out[0] = False
    tab("Activity")
    button = page.locator("#reportform button")
    button.click()
    expect(page.locator("#reportmsg")).to_have_text("Making the report…")
    check("report: the button waits for the answer", button.is_disabled())
    signed_out[0] = True
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    sign_in(page, VIEWER, VIEWER_PASSWORD)
    signed_out[0] = False
    tab("Activity")
    check("report: the next user can ask for one while the last user's still waits", button.is_enabled())
    button.click()
    held[0].abort()
    page.wait_for_timeout(300)
    check("report: the end of the last user's leaves the next user's alone",
          button.is_disabled() and page.inner_text("#reportmsg") == "Making the report…", page.inner_text("#reportmsg"))
    held[1].continue_()
    expect(page.locator("#reportmsg")).to_contain_text("Saved ")
    page.unroute("**/api/report**")
    # signed out while the report is on its way, and the server is slow to say so
    leaving, files = [], []
    page.on("download", files.append)
    page.route("**/api/logout", leaving.append)
    page.route("**/api/report**", held.append)
    button.click()
    settle_list(page, held, 3)
    signed_out[0] = True
    page.click("#logout")
    settle_list(page, leaving, 1)
    held[2].fulfill(status=200, content_type="text/csv", body="period,zone\r\n2026-01-05,Secret\r\n")
    page.click("#logout")  # an impatient second click
    button.click(force=True)
    page.wait_for_timeout(500)
    check("report: nothing is saved once somebody signs out", not files, len(files))
    check("report: nothing more is asked for once somebody signs out", len(held) == 3 and len(leaving) == 1,
          (len(held), len(leaving)))
    leaving[0].continue_()
    page.unroute("**/api/logout")
    page.unroute("**/api/report**")
    page.remove_listener("download", files.append)
    expect(page.locator("#login")).to_be_visible()


def settle_list(page, seen: list, count: int) -> None:
    for _ in range(50):
        if len(seen) >= count:
            return
        page.wait_for_timeout(100)


def first_run(page, tab, role: str) -> None:
    """Simulated data is labelled wherever it is shown, the banner cannot be dismissed, and the Activity charts never
    add real and simulated data together unless asked. Compares the page with what the API says, on any data the server
    has: with no simulated sensor reporting, only the absence of the banner is checked."""

    def get(path: str):
        return page.request.get(URL + path).json()

    fr, sensors, summary = get("/api/first-run"), get("/api/sensors"), get("/api/summary?days=90")
    simulated = fr["state"] in ("simulated", "mixed")
    banner = page.locator("#simbanner")
    hidden = {"Admin", "Patterns", "Tactical"} | ({"Timeline"} if role == "viewer" else set())
    for name in (n for n in TABS if role == "admin" or n not in hidden):
        tab(name)
        shown = banner.is_visible()
        check(f"{role} first run: the banner is {'shown' if simulated else 'not shown'} on {name}", shown == simulated,
              fr["state"])
    if not simulated:
        for name in ("sensors list", "charts", "nodes table", "learning progress"):
            not_run(f"{role} first run: {name} labelled", f"state is {fr['state']}: no simulated sensor is reporting")
    else:
        text = banner.inner_text()
        if fr["state"] == "simulated":
            check(f"{role} first run: the banner says to enable real sensors, with the command only for an admin",
                  text.startswith("Showing simulated data: enable your real sensors.") and "Next step:" in text
                  and "sensor use" in text if role == "admin"
                  else text == "Showing simulated data. An admin can switch the sensors to real ones.", text)
        else:
            check(f"{role} first run: the banner says both kinds are shown",
                  "simulated and real data together" in text, text)
        check(f"{role} first run: the banner is a status message with nothing to dismiss",
              banner.get_attribute("role") == "status" and banner.locator("button, a, input").count() == 0)
        banner.click()
        page.keyboard.press("Escape")
        check(f"{role} first run: clicking it or pressing Escape does not remove it", banner.is_visible())
        tab("Overview")
        check(f"{role} first run: Overview has the SIMULATED line", "SIMULATED" in page.inner_text("#overview-source"))
        want = sum(v["synthetic"] for v in sensors.values())
        check(f"{role} first run: each simulated sensor row has a SIMULATED badge, no real one has",
              page.locator("#sensors .simbadge").count() == want and want >= 1,
              f"{page.locator('#sensors .simbadge').count()} of {want}")
        real = len(sensors) - want
        check(f"{role} first run: each real sensor row says real",
              page.locator("#sensors td:text-is('real')").count() == real, real)
        mixed = summary["provenance"]["mixed"]  # what the page decides on: vehicle events of both kinds, not sensors
        stats = page.locator("#stats .simbadge").count()
        # Overview's figures are labelled by the one-day summary's flag, which must cover every span they use
        # (`vehicles_present` looks back a week): a week of both kinds with a day of one must still say "real only"
        day = get("/api/summary?days=1")
        day_mixed = day["provenance"]["mixed"]
        present = get("/api/summary?days=1&source=real" if day_mixed else "/api/summary?days=1")["vehicles_present"]
        shown = page.locator("#stats .card:has-text('Vehicles present')").inner_text()
        if day_mixed:
            check(f"{role} first run: with both kinds the figures are the real data's and say so",
                  stats == 0 and "(real only)" in page.inner_text("#stats"), page.inner_text("#stats"))
        else:
            check(f"{role} first run: each summary card carries the badge",
                  stats == (4 if day["provenance"]["simulated"] > 0 else 0), stats)
        check(f"{role} first run: Vehicles present is the labelled source's count ({present}), never an unlabelled mix",
              str(present) in shown and ("(real only)" in shown) == day_mixed, shown)
        kinds = {e["provenance"]["synthetic"] for e in get("/api/events?prefix=vision.&limit=40")}
        check(f"{role} first run: the live events carry a badge or 'real' for each row",
              page.locator("#feed .simbadge").count() >= (True in kinds)
              and (False not in kinds or page.locator("#feed td:text-is('real')").count() >= 1))

        tab("Activity")
        sums = {}
        for src in ("real", "simulated", "all"):
            sums[src] = sum(get(f"/api/summary?days=90&source={src}")["arrivals_by_day"].values())

        def total() -> int:  # what the arrivals chart adds up to
            return page.evaluate(f"() => {CHART_TOTAL}")

        check(f"{role} first run: the source choice is offered only when both kinds exist",
              page.locator("#sourcebar").is_visible() == mixed, summary["provenance"])
        badges = page.locator("section[data-tab=Activity] h2 .simbadge").count()
        check(f"{role} first run: the heading badges are shown unless only real data is drawn",
              (badges > 0) == (not mixed and summary["provenance"]["simulated"] > 0), badges)
        if mixed:
            check(f"{role} first run: it starts on real data", page.input_value("#sourcepick") == "real"
                  and total() == sums["real"], (page.input_value("#sourcepick"), total(), sums["real"]))
            page.focus("#sourcepick")
            check(f"{role} first run: the choice can be focused",
                  page.evaluate("document.activeElement.id") == "sourcepick")
            page.keyboard.press("ArrowDown")  # real -> simulated, with the keyboard only
            page.wait_for_function("() => document.querySelector('#sourcepick').value === 'simulated'")
            page.wait_for_function(f"() => {BADGED}")
            page.wait_for_function(f"() => {CHART_TOTAL} === {sums['simulated']}")
            check(f"{role} first run: simulated only draws the simulated arrivals, badged",
                  total() == sums["simulated"] and page.locator("section[data-tab=Activity] h2 .simbadge").count() > 0,
                  (total(), sums["simulated"]))
            page.select_option("#sourcepick", "all")
            page.wait_for_function(f"() => {CHART_TOTAL} === {sums['all']}")
            check(f"{role} first run: 'together' is real plus simulated, and says SIMULATED",
                  sums["all"] == sums["real"] + sums["simulated"]
                  and page.locator("section[data-tab=Activity] h2 .simbadge").count() > 0, sums)
            page.select_option("#sourcepick", "real")
            page.wait_for_function(f"() => !{BADGED}")
            page.wait_for_function(f"() => {CHART_TOTAL} === {sums['real']}")
            check(f"{role} first run: back to real removes the badges",
                  total() == sums["real"] and page.locator("section[data-tab=Activity] h2 .simbadge").count() == 0)
        source = page.input_value("#sourcepick") if mixed else "all"
        progress = get(f"/api/progress?days=90&source={source}")["features"]
        items = page.locator("#progress li")
        check(f"{role} first run: a learning-progress line per feature, with the server's fixed text",
              items.count() == 3 and [t.strip() for t in page.locator("#progress li span").all_inner_texts()]
              == [f["text"] for f in progress], page.locator("#progress").inner_text())
        check(f"{role} first run: each line has a progress bar named by its text",
              page.locator("#progress li progress[aria-label]").count() == 3)
        check(f"{role} first run: the opaque wording is gone", "needs 3 earlier" not in page.inner_text("body"))

        tab("Radio")
        rf = get("/api/rf?hours=24")["provenance"]
        rf_mixed = rf["real"] > 0 and rf["simulated"] > 0  # then the page starts on the real measurements
        check(f"{role} first run: Radio is labelled when its data includes simulated measurements",
              page.locator("#rf-source").is_visible() == (rf["simulated"] > 0)
              and (rf["simulated"] == 0 or (page.locator("#rf h2 .simbadge").count() >= 1) != rf_mixed), rf)
        check(f"{role} first run: Radio offers the source choice only with both kinds, starting on real",
              page.locator("#rfbar").is_visible() == rf_mixed
              and (not rf_mixed or page.input_value("#rfpick") == "real"), rf)
        if role == "admin":
            tab("Admin")
            adapters, nodes = get("/api/adapters"), get("/api/nodes")
            sim_nodes = {a["node_id"] for a in adapters if a["synthetic"]}
            check(f"{role} first run: each adapter row says SIMULATED or real",
                  page.locator("#adapters .simbadge").count() == sum(a["synthetic"] for a in adapters),
                  page.locator("#adapters .simbadge").count())
            check(f"{role} first run: the nodes table badges the nodes that have a simulated sensor",
                  page.locator("#nodes .simbadge").count() == len(sim_nodes & {n["node_id"] for n in nodes}),
                  (page.locator("#nodes .simbadge").count(), sorted(sim_nodes)))
    tab("Overview")


def views(page) -> list[str]:
    return page.locator("#tabs button").evaluate_all(
        "(b) => b.filter((x) => x.checkVisibility()).map((x) => x.textContent)")


# cards that are shown and have nothing in them but their heading
EMPTY_CARDS = """() => [...document.querySelectorAll(".card")].filter((c) => c.checkVisibility()).filter((c) => {
  const copy = c.innerText.trim(), heading = [...c.querySelectorAll("h2, h3")].map((h) => h.innerText.trim()).join("");
  return copy.replace(/\\s+/g, "") === heading.replace(/\\s+/g, "")
    && !c.querySelector("svg, img, canvas, input, button");
}).map((c) => c.innerText)"""
COMMAND = re.compile(r"firstrun|pi_deploy|podman|journalctl|python -m|scripts/|--\w")
# every control that changes something on the server or a node: an admin's
ADMIN_CONTROLS = ("#maintenancetools, #zonetools, #setupcard, #attention button, #adapters button, #commands button, "
                  "#options button, #versions button, #server button, #retention input, #retention button, "
                  "#nodes button[aria-label^=Forget], "
                  "#forgotten button, #privacycontrols, #data, #audit, #histexport")


def shown_to(page, tab, role: str) -> None:
    """Each role is offered the views it has something in, and in them no empty card, no command and no control that
    it cannot use."""
    offered = views(page)
    check(f"{role} shown: the Admin view is offered to those who have something in it",
          offered == [t for t in TABS if (t not in ("Admin", "Timeline") or role != "viewer")
                      and (t not in ("Patterns", "Tactical") or role == "admin")], offered)
    for name in offered:
        if name == "Admin" and role != "admin":
            page.click("#tabs button:text-is('Admin')")
            page.wait_for_selector("#storage tr td")
            page.wait_for_selector("#retention p")
        else:
            tab(name)
        page.wait_for_timeout(200)
        empty = page.evaluate(EMPTY_CARDS)
        check(f"{role} shown: no empty card on {name}", not empty, empty or "")
        if role != "admin":
            said = sorted(set(COMMAND.findall(page.inner_text("body"))))
            controls = page.locator(ADMIN_CONTROLS).evaluate_all(
                "(n) => n.filter((x) => x.checkVisibility()).map((x) => x.id || x.outerHTML.slice(0, 80))")
            check(f"{role} shown: no command and no control for an admin on {name}", not said and not controls,
                  (said, controls))
    if role == "viewer":
        page.evaluate("() => { location.hash = '#/admin'; }")
        page.wait_for_timeout(300)
        check("viewer shown: the address of the Admin view shows the Overview instead",
              page.locator("section[data-tab=Overview]").is_visible()
              and page.locator("section[data-tab=Admin]").is_hidden(), page.evaluate("location.hash"))
    tab("Overview")


def reading_order(page, tab) -> None:
    """The Overview answers first and sets up later; the checklist says what the server says."""
    tab("Overview")
    order = page.evaluate("""() => ["attentioncard", "stats", "feed", "sensors", "setupcard", "maintenancetools",
        "zonecard", "privacycard"].map((id) => document.getElementById(id))
        .every((n, i, all) => !i || all[i - 1].compareDocumentPosition(n) & Node.DOCUMENT_POSITION_FOLLOWING)""")
    check("overview: attention, figures and events come before setup, maintenance, zones and storage", order)
    listed = page.request.get(URL + "/api/setup").json()
    if listed["complete"]:
        check("overview: a finished setup shows no checklist", page.locator("#setupcard").is_hidden())
        return
    rows = page.locator("#setupsteps li").all_inner_texts()
    check("overview: the checklist says done or not done for each step, and the next command",
          len(rows) == len(listed["steps"])
          and all(r.startswith("Done" if s["done"] else "Not done") and s["title"] in r
                  for r, s in zip(rows, listed["steps"], strict=True))
          and page.locator("#setupnext pre").all_inner_texts() == [c for c in [listed["next"]["command"]] if c], rows)


# On a phone: the buttons of every table that is shown, the ones that cannot be brought into view by scrolling down
UNREACHABLE = """() => [...document.querySelectorAll("table button, table select")].filter((b) => b.checkVisibility())
  .filter((b) => { b.scrollIntoView({ block: "center", inline: "nearest" });
    for (let n = b.parentElement; n; n = n.parentElement) if (n.scrollLeft) return true;  // needed a sideways scroll
    const r = b.getBoundingClientRect();
    return r.left < 0 || r.right > innerWidth
      || !b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); })
  .map((b) => b.getAttribute("aria-label") || b.textContent)"""
# tables wider than their box without a word about it
HIDDEN_SIDEWAYS = """() => [...document.querySelectorAll(".scroll")].filter((n) => n.checkVisibility())
  .filter((n) => n.scrollWidth > n.clientWidth && !n.previousElementSibling?.matches(".swipe"))
  .map((n) => n.firstElementChild.id)"""
AXES = """(id) => [...document.querySelectorAll(id + " .axis span")].map((n) => ({
  text: n.textContent, size: parseFloat(getComputedStyle(n).fontSize), high: n.getBoundingClientRect().height,
  drawn: !!n.closest("svg") }))"""


def phone(page, tab, role: str) -> None:
    """390x844: nothing is wider than the page, no column or button is out of sight without a word about it, chart
    labels can be read."""
    page.set_viewport_size({"width": 390, "height": 844})
    buttons = 0
    for name in views(page):
        if name == "Admin" and role != "admin":
            page.click("#tabs button:text-is('Admin')")
            page.wait_for_selector("#storage tr td")
        else:
            tab(name)
        page.wait_for_timeout(200)
        over, cut = page.evaluate("document.documentElement.scrollWidth - innerWidth"), page.evaluate(HIDDEN_SIDEWAYS)
        check(f"{role} phone: {name} fits, and what scrolls sideways says so", over <= 0 and not cut, (over, cut))
        away = page.evaluate(UNREACHABLE)
        buttons += page.locator("table button").count()
        check(f"{role} phone: every button in a table on {name} is reached without scrolling sideways", not away, away)
        chart = {"Activity": "#arrivals", "Radio": "#rf"}.get(name)
        if chart and page.locator(f"{chart} svg").count():
            axes = page.evaluate(AXES, chart)
            check(f"{role} phone: the labels of the {name} charts are 11 px or larger and not squashed",
                  len(axes) >= 3 and page.locator(f"{chart} svg text").count() == 0
                  and all(a["size"] >= 11 and a["high"] >= 11 and not a["drawn"] for a in axes), axes[:4])
        elif chart:
            not_run(f"{role} phone: the labels of the {name} charts", "nothing to draw")
        if name == "Overview":
            wide = page.evaluate("""() => { const box = document.querySelector("#timeline").clientWidth;
                return [...document.querySelectorAll("#timeline .strip")].map((s) => s.clientWidth / box); }""")
            check(f"{role} phone: each 24-hour strip is as wide as its card", wide and min(wide) > 0.97, wide)
        if role == "admin":
            snapshot(page, f"phone-{name}")
    if role == "admin":
        check("admin phone: there were buttons in tables to reach", buttons >= 2, buttons)
    page.set_viewport_size({"width": 1100, "height": 900})
    tab("Overview")


def sensor_choices(page, tab, role: str, bad_responses: list[tuple[int, str]]) -> None:
    """What a sensor is, chosen by name (ADR-0031), on a phone. The server's answers are made up here."""
    def choice(option, adapter, synthetic, chosen=False, fallback=False) -> dict:
        return {"option": option, "adapter": adapter, "synthetic": synthetic, "chosen": chosen, "fallback": fallback,
                "real": not synthetic}
    listed = [{"node_id": "porch", "sensor_id": "porch-cam", "waiting": False, "choices": [
                  choice("front", "camera", False, fallback=True),
                  choice("installed", "sim-vision", True, chosen=True)]},
              {"node_id": "porch", "sensor_id": "porch-wx", "waiting": False, "choices": [
                  choice("absent", None, True), choice("installed", "sim-weather", True, chosen=True)]},
              {"node_id": "porch", "sensor_id": "porch-gps", "waiting": True, "choices": [
                  choice("<b>roof</b>", "gpsd", False), choice("installed", "sim-gps", True, chosen=True)]}]
    refusal, posts = "Not confirmed. Enter the password of your account to start a real sensor.", []
    code_wanted = [False]
    page.route("**/api/sensor-options",
               lambda r: r.fulfill(content_type="application/json", body=json.dumps(listed)))

    def push(route) -> None:
        posts.append(route.request.post_data_json)
        real = "front" in posts[-1].get("options", {}).values()
        if real and posts[-1].get("password") == "right" and code_wanted[0] and posts[-1].get("code") != "123456":
            route.fulfill(status=403, content_type="application/json",
                          body=json.dumps({"detail": "Enter a code as well.", "need": "code"}))
        elif real and posts[-1].get("password") != "right":
            route.fulfill(status=403, content_type="application/json", body=json.dumps({"detail": refusal}))
        else:
            route.fulfill(content_type="application/json", body=json.dumps({"seq": 7, "state": "pending"}))
    page.route("**/api/nodes/porch/settings", push)
    setup = {"complete": False, "cameras": [],
             "steps": [{"id": "real_sensor", "title": "A real sensor", "done": False}],
             "next": {"step": "real_sensor", "text": "Choose the real one here.", "command": None, "view": None,
                      "choose": {"node_id": "porch", "sensor_id": "porch-cam", "options": ["front"]}}}
    page.route("**/api/setup**", lambda r: r.fulfill(content_type="application/json", body=json.dumps(setup)))
    # one that a person switched off, and one that the node switched off because it had lost what was set
    off = [{"node_id": "porch", "sensor_id": sensor, "adapter": "camera", "version": "1", "synthetic": False,
            "requires_hardware": True, "state": "disabled", "enabled": False, "left_off": left_off}
           for sensor, left_off in (("porch-cam", False), ("porch-side", True))]
    page.route("**/api/adapters", lambda r: r.fulfill(content_type="application/json", body=json.dumps(off)))
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#tabs button:text-is('Admin')")
    card, box = page.locator("#optionscard"), page.locator("#askbox")
    expect(card).to_be_visible()
    expect(card).to_contain_text("as installed (simulated camera)")
    said, buttons = card.inner_text(), card.locator("button")
    check(f"{role} choices: what is in use, what was given up and what waits are said, and a name stays text",
          "kept crashing with front (real camera)" in said and "waiting for the node" in said
          and card.locator("b").count() == 0, said[:300])
    if role != "admin":
        check(f"{role} choices: no button", buttons.count() == 0, buttons.count())
    else:
        check("admin choices: a button for each other choice, and none while a change waits",
              buttons.all_inner_texts() == ["front (real camera)", "no sensor"], buttons.all_inner_texts())
        check("admin choices phone: the card fits", page.evaluate(
            "document.documentElement.scrollWidth - innerWidth") <= 0 and not page.evaluate(UNREACHABLE))
        card.scroll_into_view_if_needed()
        snapshot(page, "phone-choices")
        buttons.first.click()
        expect(box).to_be_visible()
        edges = box.bounding_box()
        check("admin choices phone: the question is on the screen and asks for the password",
              edges["x"] >= 0 and edges["x"] + edges["width"] <= 390 and page.locator("#askpw").is_visible()
              and "starts a real sensor on porch" in box.inner_text(), edges)
        snapshot(page, "phone-choices-question")
        page.click("#askgo")
        check("admin choices: nothing is sent without a password", not posts, posts)
        page.fill("#askpw", "wrong")
        page.click("#askgo")
        expect(page.locator("#askerror")).to_have_text(refusal)
        check("admin choices: a refusal keeps the question open, the password box empty and the session",
              box.is_visible() and page.input_value("#askpw") == "" and page.locator("#login").is_hidden())
        page.fill("#askpw", "typed")
        page.keyboard.press("Escape")
        expect(box).to_be_hidden()
        page.wait_for_function("() => document.querySelector('#askpw').value === ''")
        check("admin choices: Escape sends nothing and forgets what was typed", len(posts) == 1, len(posts))
        buttons.first.click()
        page.fill("#askpw", "right")
        page.click("#askgo")
        expect(page.locator("#optionsmsg")).to_contain_text("Sent (command 7)")
        check("admin choices: only a name and the password are sent", box.is_hidden()
              and posts[-1] == {"options": {"porch-cam": "front"}, "password": "right"}, posts[-1].get("options"))
        code_wanted[0] = True  # a second step that was turned on elsewhere since this page was loaded
        code = page.locator("#askform input[name=code]")
        buttons.first.click()
        check("admin choices: no code is asked without a second step", code.is_hidden())
        page.fill("#askpw", "right")
        page.click("#askgo")
        expect(page.locator("#askerror")).to_have_text("Enter a code as well.")
        check("admin choices: a code that is needed is asked for in the same question", code.is_visible()
              and page.input_value("#askpw") == "" and page.locator("#login").is_hidden())
        snapshot(page, "phone-choices-code")
        edges, sent_before = box.bounding_box(), len(posts)
        page.fill("#askpw", "right")
        page.click("#askgo")
        check("admin choices phone: it fits with the code, and nothing is sent without one", len(posts) == sent_before
              and edges["x"] >= 0 and edges["x"] + edges["width"] <= 390, edges)
        code.fill("123456")
        page.click("#askgo")
        expect(box).to_be_hidden()
        check("admin choices: the password and the code are sent, and neither stays", posts[-1] == {
              "options": {"porch-cam": "front"}, "password": "right", "code": "123456"}
              and page.locator("#askform input").evaluate_all("(n) => n.every((i) => !i.value)"))
        buttons.first.click()
        expect(box).to_be_visible()  # who sees this sensor is asked first
        check("admin choices: the next question asks for both at once", code.is_visible())
        page.click("#askcancel")
        page.locator("#options button", has_text="no sensor").click()
        check("admin choices: a simulated or absent sensor asks no code", code.is_hidden()
              and page.locator("#askclock").is_hidden())
        page.click("#askcancel")
        page.evaluate("() => { me.second_step = false; codeFields(false); }")
        page.locator("#options button", has_text="no sensor").click()
        check("admin choices: a simulated or absent sensor asks no password", page.locator("#askpw").is_hidden())
        page.click("#askgo")
        expect(box).to_be_hidden()
        check("admin choices: and none is sent", posts[-1] == {"options": {"porch-wx": "absent"}}, posts[-1])
        # two changes wait, of two nodes: when one is answered, the card shows it although the other still waits
        def waits(node: str) -> dict:
            return {"seq": 7, "node_id": node, "settings": {"options": {"porch-cam": "front"}}, "actor": "me",
                    "issued": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "state": "pending", "reason": None,
                    "result": "no_answer", "result_text": "No answer yet", "waiting_s": 1, "revertable": False}
        commands = [waits("porch"), waits("yard")]
        page.route("**/api/commands", lambda r: r.fulfill(content_type="application/json", body=json.dumps(commands)))
        page.click("#tabs button:text-is('Admin')")
        expect(page.locator("#commands td", has_text="No answer yet")).to_have_count(2)
        keep = page.locator("#adapters button", has_text="Keep off")
        check("admin choices: only what the node switched off by itself can be kept off", keep.count() == 1
              and "porch-side" in page.locator("#adapters tr", has_text="Keep off").inner_text())
        keep.click()
        expect(page.locator("#cmdmsg")).to_contain_text("Sent (command 7)")
        check("admin choices: keeping it off sends an off",
              posts[-1] == {"adapters": {"porch-side": {"enabled": False}}}, posts[-1])
        page.wait_for_timeout(1000)
        commands[0] = {**commands[0], "state": "applied", "result": "applied", "result_text": "Applied"}
        listed[0]["choices"][0].update(chosen=True, fallback=False)
        listed[0]["choices"][1]["chosen"] = False
        expect(card.locator("tr", has_text="porch-cam").locator("td").nth(2)).to_have_text(
            "front (real camera)", timeout=15000)
        check("admin choices: an answered change shows although another node has not answered", True)
        page.unroute("**/api/commands")
        tab("Overview")
        step = page.locator("#setupnext")
        expect(step.locator("button")).to_have_text("front (real)")
        check("admin choices: the checklist has the button and no command", step.locator("pre").count() == 0)
        step.scroll_into_view_if_needed()
        snapshot(page, "phone-choices-checklist")
        step.locator("button").click()
        expect(box).to_be_visible()
        check("admin choices: the checklist asks the same question", page.locator("#askpw").is_visible())
        page.click("#askcancel")
        expect(box).to_be_hidden()
        page.wait_for_timeout(300)
        bad_responses[:] = [r for r in bad_responses if r != (403, "/api/nodes/porch/settings")]
    for path in ("**/api/sensor-options", "**/api/nodes/porch/settings", "**/api/setup**", "**/api/adapters"):
        page.unroute(path)
    page.set_viewport_size({"width": 1100, "height": 900})
    page.click("#tabs button:text-is('Admin')")
    page.wait_for_timeout(500)
    tab("Overview")


def node_versions(page, tab, role: str, bad_responses: list[tuple[int, str]]) -> None:
    """The versions of the nodes and the switch to another one (ADR-0037), on a phone. The answers are made up here."""
    old, new, third = "src-0000000000aa", "src-0000000000bb", "src-0000000000cc"

    def node(name: str, **said) -> dict:
        return {"node_id": name, "reported": "2026-12-01T12:00:00Z", "active": old, "previous": None, "staged": None,
                "switchable": True, "last_switch": "none", "last_to": None, "reason": None, "waiting": False, **said}
    silent = dict.fromkeys(("reported", "active", "switchable", "last_switch"))
    listed = [node("porch", previous=third, staged=new), node("yard", staged=new, last_switch="trying", last_to=new),
              node("shed", previous=third, last_switch="went_back", last_to=third, reason="not_delivered"),
              node("gate", staged=new, waiting=True), node("attic", staged=new, switchable=False),
              node("<b>barn</b>", **silent)]
    asked, posts = [], []

    def versions(route) -> None:
        asked.append(1)
        route.fulfill(content_type="application/json", body=json.dumps({"server": "1.2.3", "nodes": listed}))

    def push(route) -> None:
        posts.append(route.request.post_data_json)
        if posts[-1].get("password") != "right":
            route.fulfill(status=403, content_type="application/json", body=json.dumps({"detail": "Not confirmed."}))
        elif code_wanted[0] and posts[-1].get("code") != "123456":
            route.fulfill(status=403, content_type="application/json",
                          body=json.dumps({"detail": "Enter a code as well.", "need": "code"}))
        else:
            route.fulfill(content_type="application/json", body=json.dumps({"seq": 9, "state": "pending"}))
    code_wanted = [False]
    sent = {"node_id": "porch", "issued": "2026-12-01T12:00:00Z", "expires": "2026-12-01T12:15:00Z", "actor": "ann",
            "state": "applied", "reason": None, "result": "applied", "result_text": "Applied", "reverts": None,
            "revertable": False, "waiting_s": 0}
    history = [{**sent, "seq": 8, "settings": {"release": {"from": third, "to": old}}, "no_previous": False},
               {**sent, "seq": 7, "settings": {"lines": {"porch-cam": []}}, "no_previous": True}]
    page.route("**/api/commands", lambda route: route.fulfill(content_type="application/json",
                                                              body=json.dumps(history)))
    page.route("**/api/nodes/software", versions)
    page.route("**/api/nodes/porch/settings", push)
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#tabs button:text-is('Admin')")
    table, box = page.locator("#versions"), page.locator("#askbox")
    expect(table).to_contain_text("1.2.3")
    text = {name: table.locator("tr", has_text=name).inner_text() for name in ("porch", "yard", "shed", "gate", "barn")}
    check(f"{role} versions: what runs, how the last switch ended and who says nothing are told, and a name stays text",
          old in text["porch"] and f"Switching to {new}" in text["yard"] and "waiting for the node" in text["gate"]
          and f"Not on {third}: the server got no event from it in time" in text["shed"]
          and "does not say" in text["barn"] and table.locator("b").count() == 0, text)
    rows = page.locator("#commands tr")
    switched = rows.filter(has_text=f"version {third} to {old}").inner_text()
    drew = rows.filter(has_text="porch-cam: no lines").inner_text()
    check(f"{role} versions: the history sends to Versions for the way back, and only for a switch",
          ("under Versions" in switched, "No Revert" in switched, "under Versions" in drew, "No Revert" in drew)
          == (role == "admin", False, False, role == "admin"), (switched, drew))
    buttons = table.locator("button")
    if role != "admin":
        check(f"{role} versions: no button", buttons.count() == 0, buttons.count())
    else:
        check("admin versions: a button for each version that is there, and none while a switch runs or waits",
              buttons.all_inner_texts() == [f"Switch to {new}", f"Go back to {third}", f"Go back to {third}"],
              buttons.all_inner_texts())
        check("admin versions phone: the card fits", page.evaluate(
            "document.documentElement.scrollWidth - innerWidth") <= 0 and not page.evaluate(UNREACHABLE)
            and not page.evaluate(HIDDEN_SIDEWAYS))
        table.scroll_into_view_if_needed()
        snapshot(page, "phone-versions")
        buttons.first.click()
        expect(box).to_be_visible()
        edges = box.bounding_box()
        check("admin versions phone: the question is on the screen, names both versions and asks for the password",
              edges["x"] >= 0 and edges["x"] + edges["width"] <= 390 and page.locator("#askpw").is_visible()
              and old in box.inner_text() and new in box.inner_text(), edges)
        snapshot(page, "phone-versions-question")
        page.click("#askgo")
        check("admin versions: nothing is sent without a password", not posts, posts)
        page.fill("#askpw", "wrong")
        page.click("#askgo")
        expect(page.locator("#askerror")).to_have_text("Not confirmed.")
        check("admin versions: a refusal keeps the question open", box.is_visible())
        code_wanted[0] = True  # a second step that was turned on elsewhere since this page was loaded
        code = page.locator("#askform input[name=code]")
        check("admin versions: no code is asked without a second step", code.is_hidden())
        page.fill("#askpw", "right")
        page.click("#askgo")
        expect(page.locator("#askerror")).to_have_text("Enter a code as well.")
        edges, before = box.bounding_box(), len(posts)
        page.fill("#askpw", "right")
        page.click("#askgo")
        check("admin versions phone: a code that is needed is asked for in the same question, which fits, and nothing "
              "is sent without one", code.is_visible() and len(posts) == before and edges["x"] >= 0
              and edges["x"] + edges["width"] <= 390, edges)
        snapshot(page, "phone-versions-code")
        code.fill("123456")
        page.click("#askgo")
        expect(box).to_be_hidden()
        check("admin versions: the password and the code are sent, and neither stays", posts[-1] == {
              "release": {"from": old, "to": new}, "password": "right", "code": "123456"}
              and page.locator("#askform input").evaluate_all("(n) => n.every((i) => !i.value)"))
        buttons.first.click()
        check("admin versions: the next question asks for both at once", code.is_visible())
        page.click("#askcancel")
        code_wanted[0] = False
        page.evaluate("() => { me.second_step = false; codeFields(false); }")
        buttons.first.click()
        listed[0]["waiting"] = True
        page.fill("#askpw", "right")
        page.click("#askgo")
        expect(box).to_be_hidden()  # the message below may still be the one of the switch before
        expect(page.locator("#versionsmsg")).to_contain_text("Sent (command 9)")
        check("admin versions: only the two versions and the password are sent",
              posts[-1] == {"release": {"from": old, "to": new}, "password": "right"}, sorted(posts[-1]))
        # it began, and then it is done: the card shows that by itself
        listed[0].update(waiting=False, active=new, previous=old, staged=None, last_switch="done", last_to=new)
        listed[3].update(waiting=False)
        listed[1].update(active=new, previous=old, staged=None, last_switch="done", last_to=new)
        expect(table.locator("tr", has_text="yard")).to_contain_text(f"Switched to {new}", timeout=15000)
        check("admin versions: the end of a switch shows without a reload", True)
        page.wait_for_timeout(300)
        before = len(asked)
        page.wait_for_timeout(4000)
        check("admin versions: and then nobody asks any more", len(asked) == before, (before, len(asked)))
        bad_responses[:] = [r for r in bad_responses if r != (403, "/api/nodes/porch/settings")]
    for path in ("**/api/commands", "**/api/nodes/software", "**/api/nodes/porch/settings"):
        page.unroute(path)
    page.set_viewport_size({"width": 1100, "height": 900})
    page.click("#tabs button:text-is('Admin')")
    page.wait_for_timeout(500)
    tab("Overview")


def shorten_retention(page) -> None:
    """The form counts and asks before any data is kept for less time, and not when it is kept for longer."""
    def stored() -> dict:
        return page.request.get(URL + "/api/retention").json()

    was, asked = stored(), []
    page.fill("#retention input[name=short]", "5")
    page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    page.click("#retention button")
    expect(page.locator("#retentionmsg")).to_contain_text("Nothing has changed yet", timeout=20000)
    page.wait_for_timeout(300)
    check("write: keeping data for less time asks first with a count, and cancelling changes nothing",
          stored() == was and len(asked) == 1 and re.search(r"\d+ records now", asked[0]), asked)
    page.once("dialog", lambda d: d.accept())
    page.click("#retention button")
    expect(page.locator("#retentionmsg")).to_contain_text("At the next sweep older data is deleted (", timeout=20000)
    check("write: the confirmed change is saved, and only that", stored() == {**was, "short": 5}, stored())
    expect(page.locator("#retention input[name=short]")).to_have_value("5")
    check("write: the confirmation and the result name the days", "Short-term data: 5 days" in asked[0]
          and "Short-term data: 5 days" in page.inner_text("#retentionmsg"), asked[0])
    page.fill("#retention input[name=short]", "6")
    page.click("#retention button")  # no dialog handler: a confirmation here would be dismissed and save nothing
    expect(page.locator("#retentionmsg")).to_contain_text("Nothing is deleted by this", timeout=20000)
    check("write: keeping data for longer needs no confirmation", stored()["short"] == 6)
    refused = page.request.put(URL + "/api/retention", data=json.dumps({"short": 4}),
                               headers={"x-signalweave": "1", "content-type": "application/json"})
    check("write: the server refuses to shorten without the confirmed count", refused.status == 409
          and stored()["short"] == 6, refused.status)


def api_tokens(page, tab) -> str:
    """An admin makes API tokens and revokes them. The last one is still on the page at the end: signing out must take
    it away. Returns it."""
    box, text, said = page.locator("#tokennew"), page.locator("#tokentext"), page.locator("#tokenmsg")
    tool = page.context.browser.new_context(ignore_https_errors=os.environ.get("SW_IGNORE_TLS") == "1")  # no cookie

    def ask(token: str, path: str) -> int:
        return tool.request.get(URL + path, headers={"authorization": f"Bearer {token}"}).status

    def fill(name: str, password: str = PASSWORD) -> None:
        page.fill("#tokenform input[name=name]", name)
        page.fill("#tokenform input[name=password]", password)

    tab("Admin")
    expect(page.locator("#tokens")).to_contain_text("There is no token.")
    page.set_viewport_size({"width": 390, "height": 844})
    page.focus("#tokenform input[name=name]")  # by keyboard alone, on a narrow page
    page.keyboard.type("smoke tool")
    for _ in range(5):  # view, duration, single events, limited places, password
        page.keyboard.press("Tab")
    expect(page.locator("#tokenform input[name=password]")).to_be_focused()
    page.keyboard.type(PASSWORD + "-wrong")
    page.keyboard.press("Enter")
    expect(said).to_contain_text("Not confirmed")
    check("tokens: a wrong password makes none and is not kept in the page", box.is_hidden()
          and page.input_value("#tokenform input[name=password]") == ""
          and page.input_value("#tokenform input[name=name]") == "smoke tool", said.inner_text())
    page.focus("#tokenform input[name=password]")
    page.keyboard.type(PASSWORD)
    page.keyboard.press("Enter")
    expect(box).to_be_visible()
    token = text.inner_text()
    check("tokens: the new one is shown, and the keyboard is there",
          re.fullmatch(r"swr_[0-9a-f]{8}_[A-Za-z0-9_-]{43}", token)
          and page.evaluate("() => document.activeElement.id") == "tokennew")
    curl = page.inner_text("#tokencurl")
    check("tokens: the example reads it from a file",
          token not in curl and "-H @token-header" in curl and URL in curl, curl)
    over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
    away = page.evaluate(UNREACHABLE)
    cut = page.locator("#tokencard :is(button, input, select)").evaluate_all(
        "(n) => n.map((x) => x.getBoundingClientRect()).filter((r) => r.left < 0 || r.right > innerWidth).length")
    check("tokens: the card fits 390 px with every button in reach", over <= 0 and not away and not cut,
          (over, away, cut))
    if SHOTS:
        page.locator("#tokencard").screenshot(path=f"{SHOTS}/tokens-phone.png")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    expect(page.locator("#tokencopied")).not_to_be_empty()
    check("tokens: the copy button says what it did", True, page.inner_text("#tokencopied"))
    page.set_viewport_size({"width": 1100, "height": 900})
    got = {path: ask(token, path) for path in ("/api/summary", "/api/events", "/api/nodes", "/api/audit", "/api/me")}
    check("tokens: it reads figures and nothing else", list(got.values()) == [200, 403, 403, 401, 401], got)
    tab("Overview")
    check("tokens: gone from the page once the view is left", token not in page.content() and box.is_hidden()
          and text.text_content() == "" and page.input_value("#tokenform input[name=name]") == "")
    tab("Admin")
    row = page.locator("#tokens tr", has_text="smoke tool")
    expect(row).to_contain_text(" from ")  # the list from before stands until the new one is here
    check("tokens: the list says what it sees and when it was used, not the token", "figures only" in row.inner_text()
          and token not in page.content(), " ".join(row.inner_text().split()))
    page.once("dialog", lambda d: d.dismiss())
    row.locator("button").click()
    check("tokens: a revocation that is not confirmed changes nothing", ask(token, "/api/summary") == 200)
    page.once("dialog", lambda d: d.accept())
    row.locator("button").focus()
    page.keyboard.press("Enter")
    expect(said).to_contain_text("is revoked")
    check("tokens: a revoked one stops at once and stays in the list", ask(token, "/api/summary") == 401
          and "revoked" in row.inner_text() and row.locator("button").count() == 0)

    held: list = []
    page.route("**/api/tokens",
               lambda route: held.append(route) if route.request.method == "POST" else route.continue_())
    fill("made while away")
    page.click("#tokenform button")
    while not held:
        page.wait_for_timeout(50)
    tab("Overview")
    tab("Admin")
    answer = held[0].fetch()
    late = answer.json()["token"]
    held[0].fulfill(response=answer)
    expect(said).to_contain_text("made while you were away")
    check("tokens: one that arrives after the view was left is not shown", late not in page.content()
          and box.is_hidden(), said.inner_text())
    page.unroute("**/api/tokens")

    def lost(route) -> None:
        if route.request.method == "POST":
            route.fetch()
            route.abort()
        else:
            route.continue_()
    page.route("**/api/tokens", lost)
    fill("lost on the way")
    page.click("#tokenform button")
    expect(said).to_contain_text("lost on the way")
    check("tokens: an answer that was lost is not taken for a refusal, and the list shows what was made",
          "Not known whether" in said.inner_text() and "revoke it" in said.inner_text()
          and page.locator("#tokens tr", has_text="lost on the way").locator("button").count() == 1, said.inner_text())
    page.unroute("**/api/tokens")

    fill("left on the page")
    page.check("#tokenform input[name=events]")
    page.select_option("#tokenform select[name=view]", "operator")
    page.click("#tokenform button")
    expect(box).to_be_visible()
    last = text.inner_text()
    check("tokens: with both choices it reads the events of an operator", ask(last, "/api/events") == 200
          and ask(last, "/api/nodes") == 200 and ask(last, "/api/presence") == 401)
    page.once("dialog", lambda d: d.accept())
    page.locator("#tokens tr", has_text="lost on the way").locator("button").click()
    expect(said).to_contain_text("lost on the way is revoked")
    check("tokens: revoking another one leaves the new one on the page", text.inner_text() == last)
    fill("typed", "typed as well")
    tool.close()
    return last


class Phone:
    """An authenticator app of our own, for want of a real one. It never gives a code twice."""

    def __init__(self, key: str):
        self.key, self.given = base64.b32decode(key.replace(" ", "")), set()

    def at(self, step: int) -> str:
        digest = hmac.new(self.key, struct.pack(">Q", step), hashlib.sha1).digest()
        at = digest[-1] & 15
        return f"{(struct.unpack('>I', digest[at:at + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"

    def code(self) -> str:
        while True:
            now = int(time.time() // 30)
            for step in (now, now + 1):
                if step not in self.given:
                    self.given.add(step)
                    return self.at(step)
            time.sleep(1)

    def wrong(self) -> str:
        now = int(time.time() // 30)
        return next(c for c in map(self.at, range(now + 9, now + 99)) if c not in map(self.at, range(now - 2, now + 4)))


def set_up_second_step(page, who: str) -> tuple[Phone, list[str]]:
    """From the window with the new key to the one after the recovery codes."""
    key, codes, said = page.locator("#stepkeytext"), page.locator("#stepcodelist li"), page.locator("#stepmsg")
    expect(key).to_be_visible()
    shown_key = key.inner_text()
    link = page.get_attribute("#steplink", "href")
    check(f"second step, {who}: a key to type, and a link that has the same one",
          re.fullmatch(r"([A-Z2-7]{4} ){7}[A-Z2-7]{4}", shown_key) and link.startswith("otpauth://totp/SignalWeave:")
          and shown_key.replace(" ", "") in link)
    fits_phone(page, f"second step, {who}: the key", "key")
    phone_app = Phone(shown_key)
    page.fill("#stepkey input[name=code]", phone_app.wrong())
    page.keyboard.press("Enter")
    expect(said).to_contain_text("does not fit")
    check(f"second step, {who}: a wrong code turns nothing on, and the key stays", key.inner_text() == shown_key
          and page.input_value("#stepkey input[name=code]") == "", said.inner_text())
    page.fill("#stepkey input[name=code]", phone_app.code())
    page.keyboard.press("Enter")
    expect(codes).to_have_count(8)
    listed = codes.all_inner_texts()
    page.keyboard.press("Escape")
    check(f"second step, {who}: the recovery codes stay until they are ticked off, and the key is gone",
          page.locator("#stepcodes").is_visible() and page.locator("#stepdone").is_disabled()
          and page.locator("#stepclose").is_hidden() and shown_key not in page.content()
          and page.get_attribute("#steplink", "href") is None)
    fits_phone(page, f"second step, {who}: the recovery codes", "codes")
    page.check("#stepkept")
    page.click("#stepdone")
    return phone_app, listed


def server_card(page, tab, bad_responses: list[tuple[int, str]]) -> None:
    """The server's own version and what its helper can do (ADR-0043), on a phone. The answers are made up here."""
    first, second, asked_id = "1" * 32, "2" * 32, "3" * 32
    idle = {"at": "2026-12-01T12:00:00Z", "project": "signalweave", "person": False, "open": None,
            "doing": None, "offer": {"id": first, "version": "1.3", "why": None},
            "back": {"id": second, "version": "1.1", "until": "2026-12-08T12:00:00Z", "why": None},
            "free_from": {"backup": "2099-01-01T00:00:00Z", "change": None}, "backups": 2, "most": 8, "last": None}
    says = {"version": "1.2", "possible": True, "runs": False, "helper": None, "request": None}
    away, asked, posts = [False], [], []

    def state(route) -> None:
        asked.append(1)
        if away[0]:
            route.abort()
        else:
            route.fulfill(content_type="application/json", body=json.dumps(says))

    def write(route) -> None:
        posts.append(route.request.post_data_json)
        if posts[-1].get("password") != "right":
            route.fulfill(status=403, content_type="application/json", body=json.dumps({"detail": "Not confirmed."}))
            return
        says["request"] = {"id": asked_id, "action": posts[-1]["action"], "asked": "2026-12-01T12:00:00Z",
                           "state": "waiting"}
        route.fulfill(content_type="application/json", body=json.dumps({"id": asked_id}))

    def again() -> None:
        before = len(asked)
        tab("Overview")
        tab("Admin")
        for _ in range(100):
            if len(asked) > before:
                break
            page.wait_for_timeout(100)
        page.wait_for_timeout(200)
    page.route("**/api/server", state)
    page.route("**/api/server/requests", write)
    page.set_viewport_size({"width": 390, "height": 844})
    card, said, buttons = page.locator("#server"), page.locator("#servermsg"), page.locator("#server button")
    again()
    check("server card: without a helper it says which command installs one, and offers nothing",
          "server_helper.py install --updates" in card.inner_text() and "Runs version 1.2" in card.inner_text()
          and not buttons.count(), card.inner_text())
    wide = "document.documentElement.scrollWidth - innerWidth"
    check("server card phone: the command fits", page.evaluate(wide) <= 0)
    before = len(asked)
    page.wait_for_timeout(4000)
    check("server card: with nothing asked for it does not go on asking", len(asked) == before, len(asked) - before)
    says.update(runs=True, helper=idle | {"offer": idle["offer"] | {"why": "changed"}, "person": True})
    again()
    check("server card: after an upgrade that ended badly it offers nothing", not buttons.count()
          and "server_helper.py status" in card.inner_text(), card.inner_text())
    says["helper"] = idle | {"open": "upgrade", "person": True}
    again()
    check("server card: a command that did not end at the server is named, with the command that says how to end it",
          not buttons.count() and "An upgrade was begun on the server and did not end" in card.inner_text()
          and "server_helper.py status" in card.inner_text(), card.inner_text())
    says["helper"] = idle | {"offer": idle["offer"] | {"why": "changed"}, "back": None}
    again()
    check("server card: a prepared version that does not fit any more is told and not offered", not buttons.count()
          and "changed since it was prepared" in card.inner_text(), card.inner_text())
    says["helper"] = idle | {"offer": None, "project": "porch", "back": idle["back"] | {"why": "changed"}}
    again()
    check("server card: a way back that is not open any more has no button, and names the command for the server",
          not buttons.count() and "changed since the switch" in card.inner_text()
          and "server_upkeep.py rollback DIRECTORY --project porch" in card.inner_text(), card.inner_text())
    says["possible"] = False
    again()
    check("server card: with PostgreSQL it tells nobody to install a helper", "PostgreSQL" in card.inner_text()
          and "install" not in card.inner_text(), card.inner_text())
    says.update(possible=True, helper=idle)
    again()
    check("server card: what is possible has a button, and what is not yet says from when",
          buttons.all_inner_texts() == ["Switch to 1.3", "Go back to 1.1"] and "Possible again" in card.inner_text(),
          (buttons.all_inner_texts(), card.inner_text()))
    check("server card phone: it fits", page.evaluate(wide) <= 0)
    card.scroll_into_view_if_needed()
    snapshot(page, "phone-server")
    buttons.first.click()
    box = page.locator("#askbox")
    expect(box).to_be_visible()
    check("server card: the question names both versions and asks for the password", "1.2" in box.inner_text()
          and "1.3" in box.inner_text() and page.locator("#askpw").is_visible(), box.inner_text())
    snapshot(page, "phone-server-question")
    page.fill("#askpw", "wrong")
    page.click("#askgo")
    expect(page.locator("#askerror")).to_have_text("Not confirmed.")
    page.fill("#askpw", "right")
    page.click("#askgo")
    expect(box).to_be_hidden()
    expect(said).to_contain_text("Asked for")
    check("server card: only the action, the number and the password are sent, and then no second one is offered",
          posts[-1] == {"action": "upgrade", "target": first, "password": "right"} and not buttons.count(), posts[-1:])
    says["request"]["state"] = "taken"
    says["helper"] = idle | {"doing": {"id": asked_id, "action": "upgrade"}}
    expect(said).to_contain_text("at work", timeout=8000)
    away[0] = True
    expect(said).to_contain_text("does not answer now", timeout=8000)
    check("server card: while the server is away the page stays and waits", card.is_visible()
          and page.locator("#login").is_hidden())
    away[0] = False
    says["request"]["state"] = "answered"
    says.update(version="1.3", helper=idle | {"offer": None, "last": {
        "id": asked_id, "action": "upgrade", "result": "done", "reason": None, "at": "2026-12-01T12:03:00Z",
        "lost": False}})
    expect(card).to_contain_text("The switch to the prepared version", timeout=8000)
    check("server card: when the server is back it shows the result and the new version",
          "is done." in card.inner_text() and "Runs version 1.3" in card.inner_text() and not said.inner_text(),
          card.inner_text())
    says["helper"]["last"].update(result="went_back", reason="unhealthy")
    again()
    check("server card: an upgrade that went back says so", "the version before runs again" in card.inner_text(),
          card.inner_text())
    away[0] = True
    again()
    expect(said).to_contain_text("could not be reached")
    away[0] = False
    says["version"] = "1.4"
    expect(card).to_contain_text("Runs version 1.4", timeout=8000)
    check("server card: opened while the server was away, it shows the server when that is back", not said.inner_text(),
          said.inner_text())
    note = page.locator("#newpage")
    check("a page that the server still hands out says nothing", note.is_hidden())
    page.route("**/api/server", lambda route: route.fulfill(
        content_type="application/json", headers={"x-signalweave-page": "0" * 16}, body=json.dumps(says)))
    again_after(page, tab)
    check("an old page says so, with a button to load the new one", note.is_visible()
          and note.locator("button").inner_text() == "Load the new page" and page.evaluate(wide) <= 0,
          note.inner_text())
    page.evaluate("$('#newpage').replaceChildren(); $('#newpage').hidden = true")
    for path in ("**/api/server", "**/api/server/requests"):
        page.unroute(path)
    bad_responses[:] = [r for r in bad_responses if r != (403, "/api/server/requests")]
    page.set_viewport_size({"width": 1100, "height": 900})
    page.evaluate("forgetServer()")
    tab("Overview")
    tab("Admin")
    tab("Overview")


def again_after(page, tab) -> None:
    tab("Overview")
    tab("Admin")
    page.wait_for_timeout(500)


def server_requests(page, tab, bad_responses: list[tuple[int, str]]) -> None:
    """The same card with the real routes: a request goes into core's database, and what the helper would write there is
    written here (SW_CORE_DB). Once the answer to the request is lost on the way back, and once the request itself."""
    db = os.environ.get("SW_CORE_DB")
    if not db or not WRITE:
        not_run("server card: with the real routes", "SW_CORE_DB is not set, or not SW_WRITE_TESTS=1")
        return
    offer = {"id": "4" * 32, "version": "9.9", "why": None}

    def row(key: str) -> dict:
        with contextlib.closing(sqlite3.connect(db, timeout=20)) as c:
            got = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(got[0]) if got else {}

    def helper_says(**change) -> None:
        said = {"v": 1, "at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "project": "porch", "person": False,
                "open": None, "doing": None, "offer": offer, "back": None,
                "free_from": {"backup": None, "change": None}, "backups": 0, "most": 8, "last": None} | change
        with contextlib.closing(sqlite3.connect(db, timeout=20)) as c, c:
            c.execute("INSERT OR REPLACE INTO settings VALUES ('server_helper', ?)", (json.dumps(said),))

    def ask(button: str) -> None:
        page.locator("#server button", has_text=button).click()
        page.fill("#askpw", PASSWORD)
        page.click("#askgo")
        expect(page.locator("#askbox")).to_be_hidden(timeout=15000)
    card, said = page.locator("#server"), page.locator("#servermsg")
    helper_says()
    again_after(page, tab)
    ask("Switch to 9.9")
    expect(said).to_contain_text("Asked for")
    first = row("server_request")
    check("server requests: the server wrote down the action and the number, and nothing of the password",
          set(first) == {"id", "action", "target", "asked"} and first["action"] == "upgrade"
          and first["target"] == offer["id"], first)
    helper_says(doing={"id": first["id"], "action": "upgrade"})
    expect(said).to_contain_text("at work", timeout=8000)
    last = {"id": first["id"], "action": "upgrade", "result": "went_back", "reason": "unhealthy", "at": first["asked"],
            "lost": True}
    helper_says(last=last)
    expect(card).to_contain_text("the version before runs again: the new version did not work", timeout=8000)
    check("server requests: then it offers again what is possible", card.locator("button").count() == 2
          and not said.inner_text(), card.inner_text())
    check("server requests: and it is told that the data is that of the snapshot, and what has to be repeated",
          "have to be repeated" in card.inner_text(), card.inner_text())

    def answer_lost(route) -> None:
        route.fetch()
        route.abort()
    page.route("**/api/server/requests", answer_lost)
    ask("Make a backup")
    expect(said).to_contain_text("Asked for", timeout=8000)
    second = row("server_request")
    check("server requests: an answer that was lost does not hide that the request arrived",
          second["action"] == "backup" and second["id"] != first["id"], second)
    helper_says(last={"id": second["id"], "action": "backup", "result": "done", "reason": None, "at": second["asked"],
                      "lost": False})
    expect(card).to_contain_text("The backup", timeout=8000)
    check("server requests: and its result is shown", "is done." in card.inner_text(), card.inner_text())
    page.unroute("**/api/server/requests")
    page.route("**/api/server/requests", lambda route: route.abort())
    ask("Make a backup")
    expect(said).to_contain_text("not known whether", timeout=8000)
    expect(said).to_contain_text("does not have what you asked for", timeout=45000)
    check("server requests: one that never arrived is told too", row("server_request") == second, row("server_request"))
    page.unroute("**/api/server/requests")
    with contextlib.closing(sqlite3.connect(db, timeout=20)) as c, c:
        c.execute("DELETE FROM settings WHERE key IN ('server_helper', 'server_request')")
    page.evaluate("forgetServer()")
    again_after(page, tab)
    check("server requests: without a helper the card says how to get one", "install --updates" in card.inner_text())
    tab("Overview")


def fits_phone(page, what: str, name: str, width: int = 390) -> None:
    size = page.viewport_size
    page.set_viewport_size({"width": width, "height": 700})
    over = page.locator("#stepbox").evaluate("(b) => b.scrollWidth - b.clientWidth")
    cut = page.locator("#stepbox :is(button, input, pre, a, li)").evaluate_all(
        "(n) => n.filter((x) => x.offsetParent).map((x) => x.getBoundingClientRect())"
        ".filter((r) => r.left < 0 || r.right > innerWidth).length")
    check(f"{what}: fits {width} px", over <= 0 and not cut, (over, cut))
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/second-step-{name}.png")
    page.set_viewport_size(size)


def switch_with_a_code(page, tab, app: Phone, bad_responses: list[tuple[int, str]]) -> None:
    """A real command to a node whose version can be switched, if the server knows one (ADR-0037)."""
    name = "second step: a switch of a version needs a code that is right"
    nodes = [n for n in page.request.get(URL + "/api/nodes/software").json()["nodes"]
             if n["switchable"] and n["staged"] and not n["waiting"] and n["last_switch"] != "trying"]
    if not nodes:
        not_run(name, "no node has a version prepared")
        return
    node, box = nodes[0], page.locator("#askbox")
    tab("Overview")
    tab("Admin")
    page.click(f"#versions button[aria-label='Switch to {node['staged']} on {node['node_id']}']")

    def answer(code: str) -> None:
        page.fill("#askpw", PASSWORD)
        page.fill("#askform input[name=code]", code)
        page.click("#askgo")

    def waits() -> bool:
        listed = page.request.get(URL + "/api/nodes/software").json()["nodes"]
        return next(n["waiting"] for n in listed if n["node_id"] == node["node_id"])
    answer(app.wrong())
    expect(page.locator("#askerror")).to_contain_text("not right")
    refused = box.is_visible() and not waits()
    answer(app.code())
    expect(page.locator("#versionsmsg")).to_contain_text("Sent (command")
    check(name, refused and waits())
    path = f"/api/nodes/{node['node_id']}/settings"
    bad_responses[:] = [r for r in bad_responses if r != (403, path)]


def second_step(page, tab, signed_out: list[bool], bad_responses: list[tuple[int, str]]) -> None:
    """An admin turns a second step on, signs in with it, asks it of everyone, lets a viewer in again, and turns it
    off."""
    window, said, error = page.locator("#stepbox"), page.locator("#stepmsg"), page.locator("#loginerror")

    def answer(password: str, code: str | None = None) -> None:
        page.fill("#stepask input[name=password]", password)
        if code is not None:
            page.fill("#stepask input[name=code]", code)
        page.click("#stepgo")

    def sign_out() -> None:
        signed_out[0] = True
        page.click("#logout")
        expect(page.locator("#login")).to_be_visible()

    def begin_sign_in() -> None:
        page.fill("#login input[name=username]", USER)
        page.fill("#login input[name=password]", PASSWORD)
        page.keyboard.press("Enter")
        expect(page.locator("#logincode")).to_be_visible()

    page.click("#mysignin")
    expect(page.locator("#stepsaid")).to_contain_text("off")
    check("second step: off until somebody turns it on", page.locator("#stepon").is_visible()
          and page.locator("#stepoff").is_hidden() and page.locator("#tokenform .codefield").is_hidden())
    fits_phone(page, "second step: the first page", "home")
    page.click("#stepon")
    answer(PASSWORD + "-wrong")
    expect(said).to_contain_text("Not confirmed")
    check("second step: a wrong password gets no key and is not kept", page.locator("#stepkey").is_hidden()
          and page.input_value("#stepask input[name=password]") == "", said.inner_text())
    answer(PASSWORD)
    app, codes = set_up_second_step(page, "admin")
    expect(page.locator("#stepsaid")).to_contain_text("8 recovery codes are left")
    check("second step: on, and the codes are gone from the page", not [c for c in codes if c in page.content()]
          and page.locator("#stepoff").is_visible(), page.inner_text("#stepsaid"))
    page.click("#stepclose")
    expect(window).to_be_hidden()

    tab("Admin")
    page.fill("#tokenform input[name=name]", "never made")
    page.fill("#tokenform input[name=password]", PASSWORD)
    page.fill("#tokenform input[name=code]", app.wrong())
    page.click("#tokenform button")
    expect(page.locator("#tokenmsg")).to_contain_text("No token was made")
    check("second step: a token needs a code too", "not right" in page.inner_text("#tokenmsg")
          and page.input_value("#tokenform input[name=code]") == "", page.inner_text("#tokenmsg"))
    switch_with_a_code(page, tab, app, bad_responses)

    sign_out()
    begin_sign_in()
    check("second step: signing in asks for the code after the password, and the keyboard is there",
          page.evaluate("() => document.activeElement.name") == "code" and error.inner_text() == ""
          and page.locator("#tabs").is_hidden())
    if SHOTS:
        page.locator("#login").screenshot(path=f"{SHOTS}/second-step-sign-in.png")
    page.keyboard.type(app.wrong())
    page.keyboard.press("Enter")
    expect(error).to_contain_text("not right")
    check("second step: a wrong code does not sign in", page.locator("#tabs").is_hidden(), error.inner_text())
    page.click("#loginagain")
    check("second step: starting again forgets what was typed", page.locator("#logincode").is_hidden()
          and page.input_value("#login input[name=password]") == "")
    begin_sign_in()
    page.keyboard.type(app.code())
    page.keyboard.press("Enter")
    page.wait_for_selector(TABS["Overview"])
    signed_out[0] = False
    check("second step: a right code signs in, and nothing is left in the form",
          page.locator("#signinnote").is_hidden() and page.locator("#logincode").is_hidden()
          and page.locator("#login input").evaluate_all("(n) => n.every((i) => !i.value)"))
    sign_out()
    begin_sign_in()
    page.keyboard.type(codes[0].lower())
    page.keyboard.press("Enter")
    page.wait_for_selector(TABS["Overview"])
    signed_out[0] = False
    expect(page.locator("#signinnote")).to_contain_text("7 recovery codes are left")
    check("second step: a recovery code signs in too, and the page says how many are left", True)
    page.click("#signinnote button:text-is('Hide')")

    def account(**more) -> None:
        body = {"name": USER, "on": True, "since": "2026-01-01T00:00:00Z", "required": False, "codes_left": 8,
                "wrong_codes": 0, **more}
        page.route("**/api/account", lambda r: r.fulfill(content_type="application/json", body=json.dumps(body)))
    for left, text in ((0, "ask another admin"), (1, "Use it now for New recovery codes"),
                       (2, "Make new recovery codes now"), (8, "If you do not have them on paper")):
        account(codes_left=left)
        page.click("#mysignin")
        expect(page.locator("#stepsaid")).to_contain_text(text)
        page.click("#stepclose")
        page.unroute("**/api/account")
    said_of = page.evaluate("""() => {
        const own = me.role, out = {};
        for (const role of ["admin", "operator", "viewer"]) { me.role = role; out[role] = [0, 1, 2, 3].map(codesLeft); }
        me.role = own;
        return out;
    }""")
    check("second step: with few codes left the page says once how many, and what still works",
          all(len(re.findall(r"recovery codes? (?:is|are) left", text)) == 1
              for texts in said_of.values() for text in texts)
          and all("without the phone" in texts[1] for texts in said_of.values()), said_of["admin"])
    check("second step: only an admin is sent to another admin and to the server",
          "another admin" in said_of["admin"][0] and "DEPLOYMENT.md" in said_of["admin"][0]
          and all("ask an admin" in said_of[r][0] and "only an admin" in said_of[r][1]
                  and not re.search("another admin|server|docs/", " ".join(said_of[r]))
                  for r in ("operator", "viewer")))
    page.evaluate("() => { me.second_step = false; codeFields(false); }")  # as if turned on in another tab
    page.click("#mysignin")
    expect(page.locator("#stepoff")).to_be_visible()
    check("second step: opening the window learns what another tab changed", page.evaluate("me.second_step") is True)
    # turned off, and then the page about it cannot be loaded (both made up)
    page.route("**/api/account/second-step/off", lambda r: r.fulfill(content_type="application/json",
                                                                     body='{"on": false}'))
    page.route("**/api/account", lambda r: r.fulfill(status=500, content_type="application/json",
                                                     body='{"detail": "made up"}'))
    page.click("#stepoff")
    answer(PASSWORD, "123456")
    expect(said).to_contain_text("could not be loaded")
    check("second step: a page that does not load after the change does not hide the change",
          "The second step is off." in said.inner_text() and page.locator("#stepask").is_hidden()
          and page.locator("#stepclose").is_enabled(), said.inner_text())
    page.click("#stepclose")
    page.unroute("**/api/account/second-step/off")
    page.unroute("**/api/account")
    page.reload()
    page.wait_for_selector(TABS["Overview"])
    page.wait_for_function("() => Math.abs(clockSkew) < 30000")
    page.evaluate("() => { clockSkew = 7200000; clockAsked = Infinity; document.querySelector('#mysignin').click(); }")
    expect(page.locator("#stepoff")).to_be_visible()
    page.click("#stepoff")
    check("second step: clocks that are apart are named beside the code",
          "120 minutes apart" in page.inner_text("#stepask .clocknote"), page.inner_text("#stepask .clocknote"))
    page.click("#stepclose")
    page.reload()
    page.wait_for_selector(TABS["Overview"])

    if VIEWER and VIEWER_PASSWORD:
        tab("Admin")
        expect(page.locator("#accounts")).to_contain_text(VIEWER)
        page.select_option("#ruleform select", "everyone")
        page.click("#ruleform button")
        expect(window).to_be_visible()
        text = page.inner_text("#stepasktext")
        check("second step: before it is asked of everyone, the page names who has none", VIEWER in text, text)
        answer(PASSWORD, codes[1])
        expect(said).to_contain_text("not a recovery code")
        answer(PASSWORD, app.code())
        expect(page.locator("#accountsmsg")).to_contain_text("everyone")

        other = page.context.browser.new_context(viewport={"width": 390, "height": 700},
                                                 ignore_https_errors=os.environ.get("SW_IGNORE_TLS") == "1")
        phone_page = other.new_page()
        errors: list[str] = []
        phone_page.on("pageerror", lambda e: errors.append(str(e)))
        phone_page.goto(URL + "/")
        phone_page.fill("#login input[name=username]", VIEWER)
        phone_page.fill("#login input[name=password]", VIEWER_PASSWORD)
        phone_page.click("#login button")
        theirs, _ = set_up_second_step(phone_page, "viewer at the sign-in")
        expect(phone_page.locator("#whoname")).to_contain_text(VIEWER)
        phone_page.click("#mysignin")
        expect(phone_page.locator("#stepsaid")).to_contain_text("cannot be turned off")
        check("second step: a viewer who has to have one signs in with it, and cannot turn it off",
              phone_page.locator("#stepoff").is_hidden() and not errors, errors or "")
        phone_page.click("#stepclose")

        tab("Overview")
        tab("Admin")
        reset = page.locator("#accounts tr", has_text=VIEWER).locator("button:text-is('Reset')")
        reset.click()
        answer(PASSWORD, codes[2])
        expect(page.locator("#accountsmsg")).to_contain_text("is reset")
        phone_page.reload()
        expect(phone_page.locator("#login")).to_be_visible()
        check("second step: after a reset the lost phone is signed out", phone_page.locator("#tabs").is_hidden()
              and page.locator("#accounts tr", has_text=VIEWER).locator("button:text-is('Reset')").count() == 0)
        phone_page.fill("#login input[name=username]", VIEWER)
        phone_page.fill("#login input[name=password]", VIEWER_PASSWORD)
        phone_page.evaluate("() => askLoginCode(true)")  # as it was: the form still asks for a code of the lost phone
        phone_page.fill("#logincode input", "123456")
        phone_page.click("#login button")
        expect(phone_page.locator("#loginerror")).to_contain_text("Start again")
        check("second step: a sign-in form from before the reset stops asking for a code",
              phone_page.locator("#logincode").is_hidden())
        phone_page.click("#login button")
        expect(phone_page.locator("#stepkeytext")).to_be_visible()
        check("second step: and sets up a new one", Phone(phone_page.inner_text("#stepkeytext")).key != theirs.key)
        other.close()
        given_password_and_rule(page, codes[5], codes[6])
        page.select_option("#ruleform select", "nobody")
        page.click("#ruleform button")
        answer(PASSWORD, codes[3])
        expect(page.locator("#accountsmsg")).to_contain_text("nobody")
    else:
        not_run("second step: asked of everyone", "SW_VIEWER_USER and SW_VIEWER_PASSWORD are not set")
    page.click("#mysignin")
    expect(page.locator("#stepoff")).to_be_visible()
    page.click("#stepoff")
    answer(PASSWORD, codes[4])
    expect(page.locator("#stepsaid")).to_contain_text("off")
    page.click("#stepclose")
    check("second step: off again, and a token takes the password alone",
          page.locator("#tokenform .codefield").is_hidden() and answers(page, "/api/me")["second_step"] is False)
    page.reload()  # what was typed for a token
    page.wait_for_selector(TABS["Admin"])


def limited_account(page, tab) -> None:
    """An admin limits the viewer to a place, who signs in and sees only that; the editor warns before it is drawn
    again; the limit is changed, which ends the session, and taken away in the end."""
    places = [p for p in answers(page, "/api/accounts/places")["places"] if not p.get("line")]
    if not places:
        not_run("places: a viewer is limited, signs in and is let go", "no zone is shown to viewers")
        return
    node, sensor, zone = places[0]["node_id"], places[0]["sensor_id"], places[0]["place"]
    window, form, said = page.locator("#stepbox"), page.locator("#stepplaces"), page.locator("#accountsmsg")
    row, opener = page.locator("#accounts tr", has_text=VIEWER), f"[aria-label='Places of {VIEWER}']"
    first = page.locator("#placeslist label", has_text=re.compile(f"^ ?{re.escape(zone)}")).first.locator("input")

    def open_window() -> None:
        tab("Overview")
        tab("Admin")
        page.click(opener)
        expect(form).to_be_visible()

    def answer(password: str = PASSWORD) -> None:
        page.fill("#stepask input[name=password]", password)
        page.click("#stepgo")

    def focused() -> str:
        return page.evaluate("document.activeElement?.getAttribute('aria-label')")

    open_window()
    check("places: an ordinary viewer has none ticked, and it says that it sees everything",
          page.locator("#placeslist input:checked").count() == 0 and "sees everything" in form.inner_text()
          and page.locator("#placeslift").is_hidden() and f"{node}/{sensor}" in form.inner_text())
    page.click("#stepplaces > details > summary")
    check("places: what is not promised", "Whoever has the server" in form.inner_text())
    fits_phone(page, "places: the window", "places")
    page.click("#stepclose")
    expect(window).to_be_hidden()
    check("places: closing gives the keyboard back to its button", focused() == f"Places of {VIEWER}", focused())
    page.keyboard.press("Enter")
    expect(form).to_be_visible()
    first.focus()
    page.keyboard.press("Space")
    check("places: ticked with the keyboard, and counted", first.is_checked()
          and "1 of" in page.locator("#placeslist summary").first.inner_text())
    page.click("#placesgo")
    text = page.inner_text("#stepasktext")
    check("places: before the password it says what changes", f"will see only {zone}" in text
          and "signed out" in text, text)
    page.click("#stepback")
    check("places: back to the list, with what was ticked", first.is_checked())
    page.click("#placesgo")
    answer(PASSWORD + "-wrong")
    expect(page.locator("#stepmsg")).to_contain_text("Not confirmed")
    answer()
    expect(said).to_contain_text("now has 1 place")
    check("places: the list of accounts says it", "viewer, 1 place" in row.inner_text(), row.inner_text())
    check("places: the keyboard is at the button again, in the new list", focused() == f"Places of {VIEWER}", focused())

    other = page.context.browser.new_context(viewport={"width": 390, "height": 700},
                                             ignore_https_errors=os.environ.get("SW_IGNORE_TLS") == "1")
    theirs = other.new_page()
    errors: list[str] = []
    theirs.on("pageerror", lambda e: errors.append(str(e)))
    theirs.goto(URL + "/")
    theirs.fill("#login input[name=username]", VIEWER)
    theirs.fill("#login input[name=password]", VIEWER_PASSWORD)
    theirs.click("#login button")
    expect(theirs.locator("#placesnote")).to_contain_text(zone)
    zones = answers(theirs, "/api/history/choices?since=2020-01-01T00:00:00Z&until=2099-01-01T00:00:00Z")["zones"]
    check("places: the viewer signs in and has only that place", set(zones) <= {zone}
          and theirs.locator("#tabs button:visible").all_inner_texts() == ["Overview", "Activity", "History"]
          and theirs.request.get(URL + "/api/sensors").status == 403 and not errors, (zones, errors))

    theirs.click("#tabs button:text-is('Overview')")
    theirs.click("#placealerts #alertbox > summary")
    expect(theirs.locator("#alertpastnote")).not_to_have_text("Loading…")
    check("places: it has the saved alerts, and nothing to change or send them with",
          theirs.locator("#alertbox").is_visible() and theirs.locator("#attentioncard").is_hidden()
          and theirs.locator("#alertadd, #alertquiet, #delivery, #mail, #alertlist button").locator("visible=true")
          .count() == 0 and "could not" not in theirs.inner_text("#alertbox") and not errors,
          (theirs.inner_text("#alertbox"), errors))

    redrawn(page, tab, node, sensor, zone)

    open_window()
    check("places: what it has is ticked", first.is_checked() and "sees only the places" in form.inner_text())
    seen: list[str] = []

    def stale(route) -> None:  # as if another admin had changed it meanwhile: the server compares
        body = json.loads(route.request.post_data)
        seen.append(body["seen"])
        route.continue_(post_data=json.dumps({**body, "seen": "0" * 32}))
    page.route("**/api/accounts/places", lambda r: stale(r) if r.request.method == "PUT" else r.continue_())
    everything = page.locator("#placeslist button:visible")
    if everything.count():
        everything.first.click()
        shown_now = page.locator("#placeslist details").first.locator("input")
        check("places: all of a camera at once", shown_now.evaluate_all("(n) => n.every((i) => i.checked)"))
    else:
        first.uncheck()
    page.click("#placesgo")
    answer()
    expect(page.locator("#stepmsg")).to_contain_text("open it again")
    check("places: a change by another admin meanwhile is not overwritten", bool(seen) and "viewer, 1 place"
          in row.inner_text(), page.inner_text("#stepmsg"))
    page.unroute("**/api/accounts/places")
    answer()
    expect(said).to_contain_text("is signed out")
    theirs.reload()
    expect(theirs.locator("#login")).to_be_visible()
    check("places: after a change the viewer's page is signed out", theirs.locator("#tabs").is_hidden())

    open_window()
    page.click("#placeslift")
    text = page.inner_text("#stepasktext")
    check("places: taking the limit away says what is seen then", "every zone and line of every camera" in text, text)
    answer()
    expect(said).to_contain_text("sees all that every viewer sees")
    theirs.fill("#login input[name=username]", VIEWER)
    theirs.fill("#login input[name=password]", VIEWER_PASSWORD)
    theirs.click("#login button")
    expect(theirs.locator("#whoname")).to_contain_text(VIEWER)
    check("places: and the viewer is an ordinary one again", theirs.request.get(URL + "/api/sensors").status == 200
          and theirs.locator("#placesnote").is_hidden() and not errors, errors)
    no_answer(page, first, answer)
    if os.environ.get("SW_CORE_DB"):  # made for this run: nothing on the page deletes an account
        page.click("#accountnew")
        expect(form).to_be_visible()
        page.fill("#placesname", "smoke guest")
        page.fill("#placespassword", PASSWORD + "2")
        first.check()
        fits_phone(page, "places: a new account", "places-new")
        page.click("#placesgo")
        page.click("#stepback")
        check("places: back to the new account, with what was typed", page.input_value("#placesname") == "smoke guest"
              and page.input_value("#placespassword") == PASSWORD + "2" and first.is_checked())
        page.click("#placesgo")
        answer()
        expect(said).to_contain_text("The account smoke guest is made")
        theirs.context.clear_cookies()
        theirs.reload()
        theirs.fill("#login input[name=username]", "smoke guest")
        theirs.fill("#login input[name=password]", PASSWORD + "2")
        theirs.click("#login button")
        theirs.fill("#login input[name=new_password]", PASSWORD + "4")
        theirs.fill("#loginnewagain", PASSWORD + "4")
        theirs.click("#login button")
        expect(theirs.locator("#placesnote")).to_contain_text(zone)
        check("places: a new account is limited at its first sign-in",
              theirs.request.get(URL + "/api/sensors").status == 403
              and not page.locator("input").evaluate_all(
                  "(n, typed) => n.some((i) => i.value === typed)", PASSWORD + "2"))
    else:
        not_run("places: a new account is limited at its first sign-in", "SW_CORE_DB is not set")
    other.close()


def sign_in_with(theirs, name: str, password: str, new: str = "", again: str = "") -> None:
    theirs.fill("#login input[name=username]", name)
    theirs.fill("#login input[name=password]", password)
    theirs.click("#login button:text-is('Sign in')")
    if new:
        expect(theirs.locator("#loginnew")).to_be_visible()
        theirs.fill("#login input[name=new_password]", new)
        theirs.fill("#loginnewagain", again or new)
        theirs.click("#login button:text-is('Sign in')")


def given_password_and_rule(page, make: str, end: str) -> None:
    """While everyone needs a second step: the first sign-in with a password that an admin gave asks for one's own and
    sets up the second step, and saves both together. `make`, `end`: codes of the admin, to make and delete it."""
    name, given, own = "smoke both", PASSWORD + " given", PASSWORD + " own"

    def ask(path: str, code: str, **body):
        r = page.request.post(URL + path, headers={"x-signalweave": "1"},
                              data={**body, "password": PASSWORD, "code": code})
        assert r.ok, r.text()
    ask("/api/accounts", make, name=name, role="viewer", new_password=given)
    other = page.context.browser.new_context(viewport={"width": 360, "height": 700},
                                             ignore_https_errors=os.environ.get("SW_IGNORE_TLS") == "1")
    theirs = other.new_page()
    theirs.goto(URL + "/")
    sign_in_with(theirs, name, given, own)
    expect(theirs.locator("#stepkey")).to_be_visible()
    theirs.route("**/api/login", lambda r: r.abort())
    theirs.fill("#stepkey input[name=code]", "000000")
    theirs.keyboard.press("Enter")
    said = theirs.locator("#stepmsg")
    expect(said).to_contain_text("whether your new password was saved")
    check("accounts: password and second step together, the answer lost: the page says what may be on, and what to do",
          "If a code is asked for" in said.inner_text() and "new recovery codes" in said.inner_text())
    theirs.unroute("**/api/login")
    set_up_second_step(theirs, "with a password of one's own")
    expect(theirs.locator("#whoname")).to_contain_text(name)
    check("accounts: a given password and the rule for a second step: both are replaced and set up in one sign-in",
          theirs.request.get(URL + "/api/me").status == 200)
    other.close()
    seen = next(a["seen"] for a in answers(page, "/api/accounts")["accounts"] if a["name"] == name)
    ask("/api/accounts/delete", end, name=name, seen=seen)


def audit_pages(page, tab) -> None:
    """Older records, and only those of accounts and sign-ins: with 3 records at a time in place of 100."""
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "/api/audit" in r.url else None)
    page.evaluate("() => { auditStep = 3; auditRows = []; }")
    rows, msg = page.locator("#audit tbody tr, #audit tr:not(.head)"), page.locator("#auditmsg")
    tab("Overview")
    tab("Admin")
    expect(msg).to_contain_text("3 records listed, and there are older ones")
    page.click("#auditolder")
    expect(msg).to_contain_text("6 records listed")
    check("audit: older records come below the newest", rows.count() == 6 and "before=" in asked[-1], asked[-1])
    page.evaluate("load('Admin')")  # as it does by itself when a node has answered
    expect(msg).to_contain_text("6 records listed")
    check("audit: loading the view again keeps as many as are listed", rows.count() == 6 and "limit=6" in asked[-1])
    held: list = []
    page.route("**/api/audit?*", held.append)
    page.select_option("#auditabout", "accounts")
    page.wait_for_timeout(300)
    check("audit: while another choice is loaded there is no button for older ones of the one before",
          len(held) == 1 and page.locator("#auditolder").is_hidden())
    held[0].abort()
    expect(msg).to_contain_text("could not be loaded")
    check("audit: a choice that could not be loaded is taken back", page.input_value("#auditabout") == ""
          and page.locator("#auditolder").is_visible() and rows.count() == 6)
    page.unroute("**/api/audit?*")
    page.select_option("#auditabout", "changes")
    expect(msg).to_contain_text("3 records listed")
    page.check("#auditraw")
    want = [json.dumps(d, separators=(",", ":"), ensure_ascii=False) for _, _, d in
            answers(page, "/api/audit?limit=3&about=changes")["records"]]
    check("audit: only changes of accounts", page.locator("#audit .raw").all_inner_texts() == want, want)
    page.uncheck("#auditraw")
    page.select_option("#auditabout", "accounts")
    expect(msg).to_contain_text("3 records listed")
    page.click("#auditolder")
    expect(msg).to_contain_text("6 records listed")
    page.check("#auditraw")
    want = [json.dumps(d, separators=(",", ":"), ensure_ascii=False) for _, _, d in
            answers(page, "/api/audit?limit=6&about=accounts")["records"]]
    shown = page.locator("#audit .raw").all_inner_texts()
    check("audit: only accounts and sign-ins, page after page", shown == want and "about=accounts" in asked[-1],
          (shown, want))
    fits = page.viewport_size
    page.set_viewport_size({"width": 360, "height": 700})
    wide = page.evaluate("document.documentElement.scrollWidth")
    check("audit: fits 360 px", wide <= 360, wide)
    page.set_viewport_size(fits)
    page.route("**/api/audit?*", lambda r: r.abort())
    page.click("#auditolder")
    expect(msg).to_contain_text("could not be loaded")
    check("audit: older ones that do not come are said, and what is listed stays", rows.count() == 6, msg.inner_text())
    page.unroute("**/api/audit?*")
    page.uncheck("#auditraw")
    page.evaluate("() => { auditStep = 100; }")
    page.select_option("#auditabout", "")
    expect(msg).to_contain_text("listed")


def manage_accounts(page, tab) -> None:
    """An admin makes an account, whose owner chooses a password; changes its role, gives it a new password, signs
    it out and deletes it. Everything on a page of 360 px too."""
    name, given, own = "smoke person", PASSWORD + " given", PASSWORD + " own"
    window, error, said = page.locator("#stepbox"), page.locator("#stepmsg"), page.locator("#accountsmsg")
    row, form = page.locator("#accounts tr", has_text=name), page.locator("#stepask")
    tab("Overview")
    tab("Admin")

    def go(password: str = PASSWORD) -> None:
        form.locator("input[name=password]").fill(password)
        page.click("#stepgo")

    def change(button: str) -> None:
        page.click(f"[aria-label='Change {name}']")
        expect(page.locator("#stepaccount")).to_be_visible()
        page.click(button)
        expect(form).to_be_visible()

    check("accounts: nobody changes the own one here", page.locator(f"[aria-label='Change {USER}']").count() == 0)
    page.click("#accountmake")
    expect(form).to_be_visible()
    check("accounts: the keyboard is at the name", page.evaluate("document.activeElement.name") == "name")
    page.keyboard.type(USER.upper())
    form.locator("select").select_option("operator")
    check("accounts: what the role sees", "An operator also sees" in form.inner_text())
    form.locator("input[name=new_password]").fill(given)
    page.check("#stepaskshow")
    check("accounts: the new password can be shown", page.get_attribute("#stepask input[name=new_password]", "type")
          == "text" and page.get_attribute("#stepask input[name=password]", "type") == "password")
    fits_phone(page, "accounts: a new one", "account-new", 360)
    go()
    expect(error).to_contain_text("could be taken for the other")
    form.locator("input[name=name]").fill(name)
    go()
    expect(said).to_contain_text(f"The account {name} is made")
    expect(row).to_contain_text("operator. Has not chosen a password yet")
    check("accounts: nothing of a password is left in the page", not page.locator("input").evaluate_all(
        "(n, typed) => n.some((i) => typed.includes(i.value) && i.value)", [given, PASSWORD])
        and page.get_attribute("#stepask input[name=new_password]", "type") == "password")

    other = page.context.browser.new_context(viewport={"width": 360, "height": 700},
                                             ignore_https_errors=os.environ.get("SW_IGNORE_TLS") == "1")
    theirs = other.new_page()
    errors: list[str] = []
    theirs.on("pageerror", lambda e: errors.append(str(e)))
    theirs.goto(URL + "/")

    def sign_in_there(password: str, new: str = "", again: str = "") -> None:
        sign_in_with(theirs, name, password, new, again)

    def new_fields() -> tuple[bool, list[str]]:
        return theirs.locator("#loginnew").is_visible(), theirs.locator("#loginnew input").evaluate_all(
            "(n) => n.map((i) => i.value).filter(Boolean)")
    sign_in_there(given, own, own + "x")
    expect(theirs.locator("#loginerror")).to_contain_text("not the same")
    theirs.locator("#login input[name=username]").press("End")
    theirs.keyboard.type("x")
    check("accounts: another name takes the question for a new password away", new_fields() == (False, []))
    sign_in_there(given, own, own + "x")
    expect(theirs.locator("#loginerror")).to_contain_text("not the same")
    theirs.evaluate("resetSecondStep()")  # as every sign-out does
    check("accounts: so does a sign-out", new_fields() == (False, []))
    # a server that does not answer: the page waits 30 s, here half a second
    theirs.evaluate("() => { window.wait = AbortSignal.timeout; "
                    "AbortSignal.timeout = () => wait.call(AbortSignal, 500); }")
    theirs.route("**/api/login", lambda r: None)
    sign_in_there(given)
    expect(theirs.locator("#loginerror")).to_contain_text("did not answer in time")
    theirs.unroute("**/api/login")
    theirs.evaluate("() => { AbortSignal.timeout = window.wait; }")
    sign_in_there(given, own, own + "x")
    expect(theirs.locator("#loginerror")).to_contain_text("not the same")
    wide = theirs.evaluate("document.documentElement.scrollWidth")
    check("accounts: the first sign-in asks for a password of one's own, twice, at 360 px",
          wide <= 360 and theirs.locator("#tabs").is_hidden(), wide)
    theirs.fill("#login input[name=new_password]", given)
    theirs.fill("#loginnewagain", given)
    theirs.click("#login button:text-is('Sign in')")
    expect(theirs.locator("#loginerror")).to_contain_text("another password")
    theirs.fill("#login input[name=new_password]", own)
    theirs.fill("#loginnewagain", own)
    theirs.click("#login button:text-is('Sign in')")
    expect(theirs.locator("#whoname")).to_contain_text(f"{name} (operator)")
    check("accounts: and then signs in", theirs.locator("#loginnew").is_hidden() and not theirs.locator(
        "#login input").evaluate_all("(n) => n.some((i) => i.value)"))

    page.click(f"[aria-label='Change {name}']")
    fits_phone(page, "accounts: what can be changed", "account", 360)
    page.click("#accountrole")
    form.locator("select").select_option("viewer")
    page.click("#stepback")
    expect(page.locator("#stepaccount")).to_be_visible()
    page.click("#accountrole")
    form.locator("select").select_option("viewer")
    fits_phone(page, "accounts: another role", "account-role", 360)
    page.route("**/api/accounts/role", lambda r: r.continue_(post_data=json.dumps(
        {**json.loads(r.request.post_data), "seen": "0" * 64})))  # as if another admin had changed it meanwhile
    go()
    expect(error).to_contain_text("open it again")
    page.unroute("**/api/accounts/role")
    page.click("#stepclose")
    expect(row).to_contain_text("operator")
    change("#accountrole")
    form.locator("select").select_option("viewer")
    go()
    expect(said).to_contain_text(f"{name} is a viewer now")
    expect(row).to_contain_text("viewer")
    theirs.reload()
    expect(theirs.locator("#login")).to_be_visible()
    check("accounts: another role signs it out, and the keyboard is at its button again", page.evaluate(
        "document.activeElement.getAttribute('aria-label')") == f"Change {name}")

    kinds = "(n) => n.filter((i) => i.offsetParent && i.autocomplete).map((i) => [i.autocomplete, i.value])"
    change("#accountpassword")
    got = page.locator("#stepask input").evaluate_all(kinds)
    check("accounts: a password manager is not told that somebody else's new password is one's own",
          got == [["off", ""], ["current-password", ""]], got)
    form.locator("input[name=new_password]").fill(given)
    go()
    expect(said).to_contain_text("has a new password")
    sign_in_there(given, own)
    expect(theirs.locator("#whoname")).to_contain_text(f"{name} (viewer)")
    theirs.click("#mysignin")
    theirs.click("#stepownpassword")
    ask = theirs.locator("#stepask")
    got = ask.locator("input").evaluate_all(kinds)
    check("accounts: for one's own it is told the name, the new and the present one", got == [
        ["username", name], ["new-password", ""], ["new-password", ""], ["current-password", ""]]
        and theirs.evaluate("document.activeElement.name") == "new_password", got)

    def change_own(present: str, new: str, again: str = "") -> None:
        ask.locator("input[name=new_password]").fill(new)
        ask.locator("input[name=again]").fill(again or new)
        ask.locator("input[name=password]").fill(present)
        theirs.click("#stepgo")
    change_own(own, own + "2", own)
    expect(theirs.locator("#stepmsg")).to_contain_text("not the same")
    fits_phone(theirs, "accounts: the own password", "own-password", 360)
    before = other.cookies()
    theirs.route("**/api/account/password", lambda r: (r.fetch(), r.abort()))
    change_own(own, own + "2")
    expect(theirs.locator("#stepmsg")).to_contain_text("Try the new one")
    theirs.unroute("**/api/account/password")
    other.add_cookies(before)  # as if the cookie of the new session had been lost with the answer
    theirs.evaluate("api('/api/me').catch(() => {})")
    expect(theirs.locator("#login")).to_be_visible()
    expect(theirs.locator("#loginerror")).to_contain_text("Try the new one")
    sign_in_there(own + "2")
    expect(theirs.locator("#whoname")).to_contain_text(name)

    # a request that had the cookie from before is asked again with the new one, and does not end at the sign-in
    held: list = []

    def hold() -> None:
        held.clear()
        theirs.route("**/api/account/password", lambda r: held.append((r, r.fetch())))

    def release() -> None:
        for _ in range(200):
            if held:
                break
            theirs.wait_for_timeout(50)
        assert held, "the new password was not sent"
        held[0][0].fulfill(response=held[0][1])
        theirs.unroute("**/api/account/password")
    old = [True]

    def me_once(route) -> None:
        if old:
            old.pop()
            route.fulfill(status=401, content_type="application/json", body='{"detail": "sign in"}')
        else:
            route.continue_()
    theirs.click("#mysignin")
    theirs.click("#stepownpassword")
    hold()
    theirs.route("**/api/me", me_once)
    change_own(own + "2", own + "3")
    theirs.evaluate("() => { api('/api/me').then((m) => { window.toldMe = m.name; }); }")
    theirs.wait_for_timeout(300)
    waits = theirs.evaluate("window.toldMe === undefined") and theirs.locator("#login").is_hidden()
    release()
    theirs.wait_for_function("() => window.toldMe !== undefined")
    expect(theirs.locator("#stepmsg")).to_contain_text("Your password is changed")
    theirs.unroute("**/api/me")
    check("accounts: the own password is changed, and this page stays signed in with a new session",
          waits and theirs.evaluate("window.toldMe") == name and theirs.request.get(URL + "/api/me").status == 200
          and not errors, errors)
    # another tab, whose request came between the end of the old session and the new cookie
    second = other.new_page()
    second.goto(URL + "/")
    expect(second.locator("#whoname")).to_contain_text(name)
    refuse = {"status": 401, "content_type": "application/json", "body": '{"detail": "sign in"}'}
    second.route("**/api/events?limit=1", lambda r: r.fulfill(**refuse), times=1)
    ask_again = "() => api('/api/events?limit=1').then(() => 'answered', () => 'signed out')"
    check("accounts: another tab looks once more before it shows the sign-in", second.evaluate(ask_again) == "answered"
          and second.locator("#login").is_hidden())
    second.route("**/api/events?limit=1", lambda r: r.fulfill(**refuse), times=1)
    second.route("**/api/me", lambda r: r.fulfill(content_type="application/json", body=json.dumps(
        {"name": "somebody else", "role": "viewer"})))
    check("accounts: but not if somebody else is signed in there by now", second.evaluate(ask_again) == "signed out"
          and second.locator("#login").is_visible())
    second.close()
    # the window closed before the answer: what came of it is said all the same
    note = theirs.locator("#signinnote")
    for present, new, says in ((own + "2", own + "4", "was not changed"), (own + "3", own + "2", "is changed")):
        theirs.click("#stepownpassword")
        hold()
        change_own(present, new)
        theirs.keyboard.press("Escape")
        expect(theirs.locator("#stepbox")).to_be_hidden()
        release()
        expect(note).to_contain_text(says)
        theirs.click("#mysignin")
    check("accounts: a window closed before the answer: the page says whether the own password was changed", True)

    # a second step beside a given password: the question for the code keeps the new password
    theirs.click("#stepon")
    ask.locator("input[name=password]").fill(own + "2")
    theirs.click("#stepgo")
    app, _ = set_up_second_step(theirs, "of an account that gets a password")
    expect(theirs.locator("#stepoff")).to_be_visible()
    tab("Overview")
    tab("Admin")
    expect(row.locator("td.good")).to_have_text("on")  # the list as it is now
    change("#accountpassword")
    check("accounts: the question says that the second step stays", "It keeps its second step" in form.inner_text())
    form.locator("input[name=new_password]").fill(given)
    go()
    expect(said).to_contain_text("has a new password")
    theirs.reload()
    expect(theirs.locator("#login")).to_be_visible()
    sign_in_there(given, own + "3")
    expect(theirs.locator("#logincode")).to_be_visible()
    theirs.fill("#logincode input", app.wrong())
    theirs.click("#login button:text-is('Sign in')")
    expect(theirs.locator("#loginerror")).to_contain_text("not right")
    theirs.fill("#logincode input", app.code())
    theirs.click("#login button:text-is('Sign in')")
    expect(theirs.locator("#whoname")).to_contain_text(name)
    check("accounts: a given password and a second step: one sign-in asks for both, and a wrong code loses nothing",
          theirs.locator("#loginnew").is_hidden() and not errors, errors)

    change("#accountsignout")
    go()
    expect(said).to_contain_text("signed out on every device")
    theirs.reload()
    expect(theirs.locator("#login")).to_be_visible()
    sign_in_there(own + "3")
    theirs.fill("#logincode input", app.code())
    theirs.click("#login button:text-is('Sign in')")
    expect(theirs.locator("#whoname")).to_contain_text(name)
    change("#accountdelete")
    check("accounts: before it is deleted the page says what that means", "cannot be undone" in form.inner_text())
    about = page.get_attribute("#stepbox", "aria-describedby")
    check("accounts: and a screen reader is pointed at it", "cannot be undone" in page.inner_text(f"#{about}"), about)
    fits_phone(page, "accounts: deleting", "account-delete", 360)
    go()
    expect(said).to_contain_text(f"The account {name} is deleted")
    expect(page.locator("#accounts")).to_contain_text(USER)
    theirs.reload()
    expect(theirs.locator("#login")).to_be_visible()
    check("accounts: deleted, signed out, and the keyboard has a place", row.count() == 0 and page.evaluate(
        "document.activeElement.id") == "accountmake", page.evaluate("document.activeElement.id"))
    check("accounts: the closed window keeps nothing about the account", name not in page.locator(
        "#stepbox").evaluate("(b) => b.textContent"))
    other.close()

    # the admin's own, and back
    for present, new in ((PASSWORD, own), (own, PASSWORD)):
        page.click("#mysignin")
        page.click("#stepownpassword")
        form.locator("input[name=new_password]").fill(new)
        form.locator("input[name=again]").fill(new)
        check("accounts: an admin is told that the own tokens end", "API tokens that you made end" in form.inner_text())
        go(present)
        expect(error).to_contain_text("Your password is changed")
        page.click("#stepclose")
        expect(window).to_be_hidden()
    size = page.viewport_size
    page.set_viewport_size({"width": 360, "height": 700})
    wide = page.evaluate("document.documentElement.scrollWidth")
    check("accounts: the Admin view with its buttons fits 360 px", wide <= 360, wide)
    snapshot(page, "accounts-360")
    page.set_viewport_size(size)


def no_answer(page, first, answer) -> None:
    """The window is closed before the answer comes, and an answer is lost: the list must not go on saying what was."""
    row, said, listed = page.locator("#accounts tr", has_text=VIEWER), page.locator("#accountsmsg"), "#accounts"
    held: list = []
    page.route("**/api/accounts/places", lambda r: (r.fetch(), r.abort()) if r.request.method == "PUT"
               else r.continue_())
    page.click(f"[aria-label='Places of {VIEWER}']")
    first.check()
    page.click("#placesgo")
    answer()
    expect(page.locator("#stepmsg")).to_contain_text("Not known whether")
    expect(row).to_contain_text("viewer, 1 place")
    page.click("#stepclose")
    check("places: after a lost answer the list is loaded again, and says that it is not known",
          "not known whether this was done" in said.inner_text(), said.inner_text())
    page.unroute("**/api/accounts/places")
    page.click(f"[aria-label='Places of {VIEWER}']")
    page.click("#placeslift")
    page.route("**/api/accounts/unlimited", lambda r: held.append((r, r.fetch())))
    answer()
    expect(page.locator(listed)).to_contain_text("Not known now")
    page.keyboard.press("Escape")
    expect(page.locator("#stepbox")).to_be_hidden()
    while not held:
        page.wait_for_timeout(50)
    check("places: while a change is under way the list does not say what was", "1 place"
          not in page.inner_text(listed))
    held[0][0].fulfill(response=held[0][1])
    expect(said).to_contain_text("sees all that every viewer sees")
    expect(row).to_contain_text("Places...")
    check("places: a window closed before the answer: the list and the outcome are told all the same",
          "1 place" not in row.inner_text(), row.inner_text())
    page.unroute("**/api/accounts/unlimited")
    page.route("**/api/accounts", lambda r: r.abort())
    page.evaluate("() => { accountsSay(); accountsSent(); accountsAnswered({}, 'made up', 'unknown'); }")
    expect(page.locator(listed)).to_contain_text("could not be loaded again")
    check("places: a list that cannot be loaded says so, and nothing else says that it is as of now",
          row.count() == 0 and said.inner_text() == "made up", said.inner_text())
    page.unroute("**/api/accounts")
    page.evaluate("loadAccounts()")
    expect(row).to_contain_text("viewer")
    check("places: what is said of the list comes with the list", "The list is as of now" in said.inner_text(),
          said.inner_text())

    # two changes under way: neither outcome takes the other away
    waiting: list = []
    page.route("**/api/accounts/unlimited", lambda r: waiting.append(r))
    ask = ("(n) => askPerson({ title: `Let ${n} see everything`, text: '', go: 'Go', path: '/api/accounts/unlimited', "
           "said: `${n} sees all.` })")
    page.evaluate("accountsSay()")
    for n, name in enumerate(("ann", "ben", "cat"), 1):
        page.evaluate(ask, name)
        answer()
        while len(waiting) < n:
            page.wait_for_timeout(50)
        page.keyboard.press("Escape")
        expect(page.locator("#stepbox")).to_be_hidden()
    waiting[0].fulfill(status=409, content_type="application/json", body='{"detail": "It was changed."}')
    expect(said).to_contain_text("ann")
    waiting[1].abort()
    expect(said).to_contain_text("ben")
    waiting[2].fulfill(content_type="application/json", body="{}")
    expect(said).to_contain_text("cat sees all.")
    expect(row).to_contain_text("viewer")
    lines = said.locator("span").all_inner_texts()
    check("places: of changes under way at once each outcome stays", len(lines) == 4
          and "ann see everything: nothing was changed" in lines[0]
          and "ben see everything: it is not known" in lines[1] and "as of now" in lines[3], lines)

    # what was refused is no longer said once the same went through, asked in a new window
    def ask_again(name: str, **answered) -> None:
        page.evaluate(ask, name)
        answer()
        while not waiting:
            page.wait_for_timeout(50)
        waiting.pop().fulfill(content_type="application/json", **answered)
    waiting.clear()
    page.evaluate("accountsSay()")
    for name in ("eve", "fay"):
        ask_again(name, status=403, body='{"detail": "Wrong password."}')
        expect(said).to_contain_text(name)
        page.click("#stepclose")
    refused = said.locator("span").all_inner_texts()
    ask_again("eve", body="{}")
    expect(said).to_contain_text("eve sees all.")
    lines = said.locator("span").all_inner_texts()
    check("places: a refusal goes when the same is done after all, and that of another account stays",
          len(refused) == 2 and len(lines) == 2 and "fay see everything: nothing was changed" in lines[0]
          and lines[1] == "eve sees all.", [refused, lines])

    # a window that is closed and opened again at once: the browser tells of the closing only afterwards
    page.evaluate(ask, "gil")
    page.evaluate("(n) => { closeStep(); (" + ask + ")(n); }", "hal")
    page.wait_for_timeout(200)
    check("places: a window opened again at once stays open, and still knows what it asks",
          page.evaluate("$('#stepbox').open && !!step?.ask") and "hal" in page.inner_text("#steptitle"))
    page.click("#stepclose")

    # no answer at all: the time limit, made short here
    page.evaluate("""() => { const real = AbortSignal.timeout.bind(AbortSignal); window.limits = [];
        AbortSignal.timeout = (ms) => { window.limits.push(ms); return real(ms === 30000 ? 300 : ms); }; }""")
    page.evaluate("accountsSay()")
    page.evaluate(ask, "dan")
    answer()
    expect(page.locator("#stepmsg")).to_contain_text("did not answer in time")
    page.click("#stepclose")
    check("places: a change that hangs is given up after 30 s, and told as not known",
          page.evaluate("window.limits.includes(30000)") and "dan see everything: it is not known" in said.inner_text(),
          said.inner_text())
    page.unroute("**/api/accounts/unlimited")

    # a name of 64 letters on a small phone
    name, size = "W" * 64, page.viewport_size
    page.set_viewport_size({"width": 360, "height": 700})
    page.evaluate("""(name) => { picking = { account: { name, role: "viewer", places: [], trouble: name }, had: [],
        first: false, cameras: [], ticked: new Set(), nobody: name, name: "", password: "" }; showPlaces(); }""", name)
    over = page.locator("#stepbox").evaluate("(b) => [b, ...b.querySelectorAll('h2, p')].filter((n) => n.offsetParent "
                                             "|| n === b).map((n) => n.scrollWidth - n.clientWidth)")
    check("places: the window for a long name fits 360 px", max(over) <= 0, over)
    page.click("#stepclose")
    page.evaluate("""(name) => { accountsSay(`${name} now has 1 place`); $("#zoneseen").textContent = name;
        $("#whoname").textContent = name; }""", name)
    wide = page.evaluate("document.documentElement.scrollWidth")
    check("places: a long name does not make the page wider than 360 px", wide <= 360, wide)
    page.set_viewport_size(size)
    page.reload()
    page.wait_for_selector("#tabs button")
    page.click("#tabs button:text-is('Admin')")
    expect(row).to_contain_text("viewer")


def redrawn(page, tab, node: str, sensor: str, zone: str) -> None:
    """The place of the limited account is drawn in another way. What is sent goes no further than here."""
    tab("Overview")
    sent: list[dict] = []

    def on_push(route) -> None:
        sent.append(json.loads(route.request.post_data))
        route.fulfill(content_type="application/json", body='{"seq": 77, "state": "pending"}')
    shape = {"zones": [{"name": zone, "polygon": [[0.1, 0.1], [0.4, 0.1], [0.4, 0.4]]}], "lines": [], "sent": [],
             "unknown": {"lines": "unsaid"}, "stamps": {"zones": "z"}}
    page.route("**/api/zones/drawn*", lambda r: r.fulfill(content_type="application/json", body=json.dumps(shape)))
    page.route("**/api/nodes/*/settings", on_push)
    page.select_option("#zonecam", f"{node}/{sensor}")
    page.click("#zoneedit")
    expect(page.locator("#zonedraft")).to_be_visible()
    warning = page.locator("#zoneseen")
    check("places: the editor says nothing before something is drawn", warning.is_hidden())
    page.click("#zonelist button")
    check("places: nor when the zone is only taken away", warning.is_hidden())
    page.select_option("#zonepreset", index=1)
    page.click("#zonepresetplace")
    page.fill("#zonename", zone)
    page.click("#zoneadd")
    expect(warning).to_contain_text(f"{zone} is among the places of {VIEWER}")
    snapshot(page, "places-redrawn")
    asked: list[str] = []

    def refuse(dialog) -> None:
        asked.append(dialog.message)
        dialog.dismiss()
    page.once("dialog", refuse)
    page.click("#zonesend")
    expect(page.locator("#zonemsg")).to_have_text("Not sent.")
    check("places: drawing it again asks first, and names the account", len(asked) == 1 and VIEWER in asked[0]
          and not sent, asked)
    page.once("dialog", lambda d: d.accept())
    page.click("#zonesend")
    expect(page.locator("#zonemsg")).to_contain_text("(command 77)")
    check("places: and is sent when that is meant", len(sent) == 1 and page.locator("#zonedraft").is_hidden())

    def edit() -> None:
        page.click("#zoneedit")
        expect(page.locator("#zonedraft")).to_be_visible()

    def add(name: str) -> None:
        page.select_option("#zonepreset", index=1)
        page.click("#zonepresetplace")
        page.fill("#zonename", name)
        page.click("#zoneadd")
    edit()
    page.click("#zonelist button")
    add(zone)
    add("Another")
    held: list = []
    page.route("**/api/accounts/places", lambda r: held.append(r))
    page.locator("#zonesend").dblclick()
    while not held:
        page.wait_for_timeout(50)
    page.locator("#zonelist li", has_text=zone).locator("button").click()
    page.wait_for_timeout(200)
    asks = len(held)
    page.unroute("**/api/accounts/places")
    for r in held:
        r.continue_()
    expect(page.locator("#zonemsg")).to_contain_text("(command 77)")
    page.wait_for_timeout(300)
    names = [z["name"] for z in sent[-1]["zones"][sensor]]
    check("places: what is taken away while it is checked is not sent", names == ["Another"], names)
    check("places: a double click sends once", (asks, len(sent)) == (1, 2), (asks, len(sent)))

    shape.update(lines=[{"name": zone, "points": [[0.2, 0.5], [0.8, 0.5]]}], zones=[], unknown={},
                 stamps={"zones": "z", "lines": "l"})
    edit()
    page.locator('[data-end="0/0"]').focus()
    page.keyboard.press("ArrowRight")
    check("places: a line moved with the keyboard is warned of at once", VIEWER in (warning.text_content() or ""))
    page.evaluate("forget()")
    check("places: signing out takes a standing warning away", not page.evaluate(
        "document.querySelector('#zoneseen').textContent"))
    page.reload()
    page.wait_for_selector(TABS["Overview"])
    place = {"node_id": node, "sensor_id": sensor}
    page.evaluate("(p) => { chooseOption(p.node_id, p.sensor_id, { option: 'other', adapter: 'camera' }, false); }",
                  place)
    expect(page.locator("#askbox")).to_be_visible()
    check("places: another sensor in this place names the account", f"{zone} ({VIEWER})" in page.inner_text("#asktext"),
          page.inner_text("#asktext"))
    page.click("#askcancel")
    back = page.evaluate("(p) => sayPutBack({ node_id: p.node_id, settings: { options: { [p.sensor_id]: 'other' } } })",
                         place)
    check("places: and so does putting back a choice", VIEWER in back and zone in back, back)

    # a picture that is renewed while somebody draws
    shape.update(lines=[])
    page.route("**/api/preview", lambda r: r.fulfill(content_type="image/png", body=png(64, 36)))
    page.route("**/api/preview/detections", lambda r: r.fulfill(content_type="application/json",
                                                                body='{"boxes": [], "note": ""}'))
    page.evaluate("load('Overview')")
    expect(page.locator("#preview")).to_be_visible()
    page.select_option("#zonecam", f"{node}/{sensor}")
    edit()

    def refresh() -> None:
        page.evaluate("async () => { const old = previewUrl; await load('Overview'); "
                      "while (previewUrl === old) await new Promise((r) => setTimeout(r, 20)); }")
        page.wait_for_timeout(200)
    page.evaluate("document.querySelector('#zones-map').scrollIntoView({block: 'center'})")
    for n, (x, y) in enumerate(((0.3, 0.3), (0.6, 0.4))):
        box = page.locator("#zones-map svg").bounding_box()
        page.mouse.move(box["x"] + box["width"] * x, box["y"] + box["height"] * y)
        page.mouse.down()
        refresh()
        page.mouse.up()
        page.wait_for_timeout(200)
        check(f"places: corner {n + 1}, held over a refresh, is placed",
              page.evaluate("zoneDraft.points.length") == n + 1)
    page.evaluate("() => { window.wasMap = document.querySelector('#zones-map svg'); }")
    refresh()
    check("places: a refresh leaves the map alone while a zone is half drawn",
          page.evaluate("window.wasMap === document.querySelector('#zones-map svg')"))

    # with the picture and the boxes on it
    seen = {"x": 0.1, "frame": True}

    def boxes(r) -> None:
        there = [] if seen["x"] is None else [{"kind": "person", "box": [seen["x"], 0.2, seen["x"] + 0.1, 0.6]}]
        r.fulfill(content_type="application/json", body=json.dumps({"boxes": there, "note": ""}))
    page.unroute("**/api/preview")
    page.unroute("**/api/preview/detections")
    page.route("**/api/preview", lambda r: r.fulfill(content_type="image/png", body=png(64, 36)) if seen["frame"]
               else r.fulfill(status=404, body=""))
    page.route("**/api/preview/detections", boxes)
    page.check("#zoneoverlay")
    page.check("#zoneboxes")
    box, picture = page.locator("#zones-map .detbox"), page.locator("#zones-map image.backdrop")
    expect(box).to_have_count(1)
    page.evaluate("() => { window.wasMap = document.querySelector('#zones-map svg'); }")
    seen["x"] = 0.6
    refresh()
    expect(box).to_have_attribute("x", "384")  # there is none until the new answer is there
    check("places: with a zone half drawn the box moves with the picture", box.get_attribute("x") == "384",
          box.get_attribute("x"))
    late: list = []
    page.unroute("**/api/preview/detections")
    page.route("**/api/preview/detections", late.append)
    refresh()
    check("places: a new picture does not wear the boxes of the one before", late and box.count() == 0
          and picture.count() == 1, (len(late), box.count()))
    page.unroute("**/api/preview/detections")
    page.route("**/api/preview/detections", boxes)
    for held in late:  # the page may have asked by itself too, and only the newest answer counts
        boxes(held)
    expect(box).to_have_count(1)
    page.evaluate("document.querySelector('#zones-map').scrollIntoView({block: 'center'})")
    at = page.locator("#zones-map svg").bounding_box()  # the pointer goes down on its edge, and it goes meanwhile
    page.mouse.move(at["x"] + at["width"] * 0.6, at["y"] + at["height"] * 0.4)
    page.mouse.down()
    seen["x"] = None
    refresh()
    expect(page.locator("#zoneboxmsg")).to_contain_text("Nothing detected")  # the answer has come, not only the picture
    check("places: and goes when nobody is there", box.count() == 0 and picture.count() == 1)
    page.mouse.up()
    page.wait_for_timeout(200)
    check("places: the click held meanwhile is a corner", page.evaluate("zoneDraft.points.length") == 3)
    seen["frame"] = False
    page.evaluate("load('Overview')")
    expect(picture).to_have_count(0)
    seen.update(frame=True, x=0.3)
    refresh()
    page.wait_for_timeout(200)
    check("places: a picture that comes back is drawn before the next corner", picture.count() == 1)
    page.check("#zoneboxes")
    expect(box).to_have_count(1)
    page.evaluate("() => { window.wasMap = document.querySelector('#zones-map svg'); }")
    seen["frame"] = False
    page.evaluate("load('Overview')")
    expect(picture).to_have_count(0)
    check("places: a picture that goes takes its boxes along", box.count() == 0 and page.evaluate(
        "window.wasMap === document.querySelector('#zones-map svg') && zoneDraft.points.length === 3"))
    page.click("#zonecancel")
    page.unroute("**/api/preview")
    page.unroute("**/api/preview/detections")

    page.set_viewport_size({"width": 360, "height": 700})
    page.evaluate("() => askPerson({ title: `Places of ${'W'.repeat(64)}`, text: 'W'.repeat(64), go: 'Go', "
                  "path: '/' })")
    over = page.locator("#stepbox").evaluate("(b) => [b, ...b.querySelectorAll('h2, p')].filter((n) => n.offsetParent "
                                             "|| n === b).map((n) => n.scrollWidth - n.clientWidth)")
    check("places: a long name without spaces fits 360 px", max(over) <= 0, over)
    page.click("#stepclose")
    page.evaluate("""() => { me.places = { given: 313, shown: Array.from({ length: 313 }, (_, n) =>
        ({ node_id: "n", sensor_id: "s", place: `Place number ${n}` })) }; drawPlaces(); }""")
    note = page.inner_text("#placesnote")
    check("places: a long list is not all above the page", len(note) < 300 and "and 305 more" in note
          and not page.locator("#placeslisted").is_visible(), len(note))
    page.click("#placesall summary")
    check("places: and can be opened", "Place number 312" in page.inner_text("#placeslisted"))
    page.set_viewport_size({"width": 1100, "height": 900})
    page.reload()
    page.wait_for_selector(TABS["Overview"])
    page.unroute("**/api/zones/drawn*")
    page.unroute("**/api/nodes/*/settings")


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("SW_CHROMIUM") or None)
        context = browser.new_context(viewport={"width": 1100, "height": 900}, accept_downloads=True,
                                      ignore_https_errors=os.environ.get("SW_IGNORE_TLS") == "1")
        page = context.new_page()
        page_errors: list[str] = []
        bad_responses: list[tuple[int, str]] = []
        external: list[str] = []
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        signed_out = [False]

        def on_response(r) -> None:
            # a refresh that was already loading when the user signed out gets a 401: expected, not a fault
            if r.status >= 400 and not (r.status == 401 and signed_out[0]):
                bad_responses.append((r.status, r.url[len(URL):]))

        page.on("response", on_response)
        watch_loading(page)
        page.on("request", lambda r: r.url.startswith((URL, "blob:", "data:")) or external.append(r.url))

        def tab(name: str) -> None:
            page.click(f"#tabs button:text-is('{name}')")
            page.wait_for_selector(TABS[name])

        def rows(selector: str) -> int:  # not the row that says that there is nothing
            return page.locator(f"{selector} tr:has(td:not(.empty))").count()

        for path in ("/api/summary", "/api/events", "/api/audit", "/api/export"):
            status = page.request.get(URL + path).status
            check(f"signed out: {path} is refused", status in (401, 422), status)

        page.goto(URL + "/")
        page.fill("input[name=username]", USER)
        page.fill("input[name=password]", PASSWORD + "-wrong")
        page.click("#login button")
        expect(page.locator("#loginerror")).not_to_be_empty()
        check("wrong password is refused", page.locator("#tabs").is_hidden(), page.inner_text("#loginerror"))

        page.fill("input[name=password]", PASSWORD)
        page.click("#login button")
        page.wait_for_selector(TABS["Overview"])
        check("sign in", page.inner_text("#whoname") == f"{USER} (admin)", page.inner_text("#whoname"))
        SITE[0] = answers(page, "/api/me")["timezone"]
        page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')")
        cookie = next(c for c in page.context.cookies() if c["httpOnly"])
        check("session cookie is HttpOnly and SameSite=Strict", cookie["sameSite"] == "Strict")

        # nothing to draw, total or export without one: say so here instead of passing on the rows that say so
        arrivals = sum(page.request.get(URL + "/api/summary?days=90").json()["arrivals_by_day"].values())
        if not arrivals and EXPECT_ARRIVALS:
            check("arrivals: the server has some in the last 90 days", False,
                  "none; seed data, or set SW_EXPECT_ARRIVALS=0 if none are expected")

        panel = page.locator("#attention").inner_text()
        check("overview: the needs-attention panel is shown first",
              page.locator("#attentiontitle").inner_text() == "Needs attention"
              and page.evaluate("() => !!document.querySelector('#attentioncard + #placealerts[hidden] + #stats')")
              and (FLAGGED_NONE in panel or panel.count("What to do:") >= 1), panel[:80])
        attention_panel(page, tab, "admin")
        maintenance_panel(page, tab, "admin")
        privacy_panel(page, tab, "admin")
        advisory_panel(page, tab, "admin")
        node_care(page, tab, "admin")

        stats = page.locator("#stats .card")
        check("overview: four summary cards", stats.count() == 4,
              "; ".join(" ".join(t.split()) for t in stats.all_inner_texts()))
        check("overview: sensors listed", rows("#sensors") >= 1, rows("#sensors"))
        check("overview: events listed", rows("#feed") >= 1, rows("#feed"))
        zones = page.locator("#zones-map polygon")
        check("overview: property zones drawn from the camera's report",
              zones.count() >= 1 and page.locator("#zonecard").is_visible(), zones.count())
        check("overview: sensors show how long a poll takes", "ms" in page.inner_text("#sensors"))
        check("overview: an admin gets the zone editor", page.locator("#zonetools").is_visible())
        page.click("#zoneedit")
        for x, y in ((80, 80), (240, 80), (160, 200)):
            page.locator("#zones-map svg.editing").click(position={"x": x, "y": y})
        check("overview: clicking the map places corners", page.locator("#zones-map circle").count() == 3,
              page.locator("#zones-map circle").count())
        page.click("#zonecancel")
        check("overview: cancelling leaves the editor", not page.locator("#zonedraft").is_visible())

        # the zone editor can draw over the masked preview frame (a 1x1 PNG here, so the map turns square)
        frame = [PIXEL]
        page.route("**/api/preview", lambda route: route.fulfill(content_type="image/png", body=frame[0])
                   if frame[0] else route.fulfill(status=404, body="no preview available"))
        tab("Admin")
        tab("Overview")
        expect(page.locator("#preview")).to_be_visible()
        page.click("#zoneedit")
        cameras = page.locator("#zonecam option").count()
        if cameras == 1:
            expect(page.locator("#zoneoverlayrow")).to_be_visible()
            check("overlay: off until ticked", page.locator("#zones-map image.backdrop").count() == 0)
            page.check("#zoneoverlay")
            expect(page.locator("#zones-map image.backdrop")).to_have_count(1)
            view_box = page.locator("#zones-map svg").get_attribute("viewBox")
            check("overlay: the map takes the frame's shape", view_box == "0 0 640 640", view_box)
            box = page.locator("#zones-map svg").bounding_box()
            page.locator("#zones-map svg.editing").click(position={"x": box["width"] / 2, "y": box["height"] / 4})
            place = page.evaluate("document.querySelector('#zones-map circle').getAttribute('cy') / 640")
            check("overlay: corners stay normalised on a square map", abs(place - 0.25) < 0.02, place)
            frame[0] = None  # the camera closed and deleted its frame
            page.click("#zonecancel")
            expect(page.locator("#previewcard")).to_be_hidden()
            page.click("#zoneedit")
            check("overlay: no stale frame once the preview is gone", page.locator("#zoneoverlayrow").is_hidden()
                  and page.locator("#zones-map image.backdrop").count() == 0)
        else:
            not_run("overlay: draws behind the editor", f"{cameras} cameras: the preview is offered for one only")
        page.click("#zonecancel")
        page.unroute("**/api/preview")

        preview_editor(page, tab, signed_out)
        overlay_and_suggestions(page, tab, signed_out, bad_responses)
        zone_presets_and_walk_test(page, tab, "admin")
        line_words(page, tab)
        line_editor(page, tab)
        line_figures(page, tab, "admin")
        today_in_the_zone_shown(page)
        stale_draft(page, tab)
        count_check(page, tab, "admin")

        tab("Activity")
        if arrivals:
            bars = page.locator("#arrivals rect").count()
            check("activity: arrivals chart has a bar per day", bars >= 1, f"{bars} bars")
        else:
            not_run("activity: arrivals chart has a bar per day")
        check("activity: heat map covers seven days", page.locator("#heatmap tr").count() == 8)
        check("activity: coverage note shown", page.inner_text("#coverage") != "", page.inner_text("#coverage"))

        if arrivals:
            check("activity: weekly totals", rows("#weeks") >= 1, rows("#weeks"))
        else:
            not_run("activity: weekly totals")
        check("activity: wet and dry comparison", rows("#weather") == 2, page.inner_text("#weathernote"))
        if arrivals:
            check("activity: visits by zone", rows("#zones") >= 1, rows("#zones"))
        else:
            not_run("activity: visits by zone")

        first_run(page, tab, "admin")
        reading_order(page, tab)
        shown_to(page, tab, "admin")
        phone(page, tab, "admin")
        sensor_choices(page, tab, "admin", bad_responses)
        node_versions(page, tab, "admin", bad_responses)
        server_card(page, tab, bad_responses)
        server_requests(page, tab, bad_responses)
        analytics_cards(page, tab, "admin")
        reports(page, tab, "admin", bad_responses)
        event_history(page, tab, "admin", bad_responses)
        arrivals_open_a_day(page, tab, arrivals)
        addresses(page, tab)
        reload_without_an_answer(page, tab, bad_responses)
        overtaken_loads(page, tab)
        failed_loads(page, tab, bad_responses, page_errors)

        tab("Radio")
        paths = page.locator("#rf svg path").count()
        waterfalls = page.locator("#rf canvas").count()
        check("radio: a power chart per band", paths >= 1, f"{paths} charts, {waterfalls} waterfalls")
        check("radio: a waterfall per band", waterfalls == paths, f"{waterfalls} of {paths}")

        tab("Admin")
        check("admin: storage listed", rows("#storage") >= 2, rows("#storage"))
        storage_table(page, tab)
        tab("Overview")
        tab("Admin")
        # an empty table still has a row that says so: look for the nodes the server names
        nodes = [n["node_id"] for n in page.request.get(URL + "/api/nodes").json()]
        listed = page.locator("#nodes tr td:first-child").all_inner_texts()
        check("admin: nodes listed", nodes and all(any(t.startswith(n) for t in listed) for n in nodes), listed)
        check("admin: audit chain intact", page.inner_text("#chain") == "Hash chain intact.", page.inner_text("#chain"))
        check("admin: adapters listed", rows("#adapters") >= 1, rows("#adapters"))
        check("admin: an admin can switch adapters", page.locator("#adapters button").count() >= 1,
              page.locator("#adapters button").count())
        check("admin: the settings history is shown", page.locator("#commands").is_visible())
        check("admin: audit records listed", rows("#audit") >= 1, rows("#audit"))

        # export the oldest day that has arrivals
        day = until = None
        if arrivals:
            summary = page.request.get(URL + "/api/summary?days=90").json()
            day = min(d for d, n in summary["arrivals_by_day"].items() if n)
            until = page.evaluate("d => new Date(Date.parse(d) + 86400000).toISOString().slice(0, 10)", day)
            page.fill("#data input[name=since]", day)
            page.fill("#data input[name=until]", until)
            with page.expect_download() as info:
                page.click("#export")
            lines = [x for x in Path(info.value.path()).read_text().splitlines()
                     if not json.loads(x)["event_type"].startswith("coverage.")]
            inside = all(shown(json.loads(x)["timestamp"])[:10] == day for x in lines)
            check("admin: export gives JSON lines for the chosen day only", lines and inside,
                  f"{len(lines)} events from {day}")
        else:
            not_run("admin: export gives JSON lines for the chosen day only")

        for width in (1100, 390):
            page.set_viewport_size({"width": width, "height": 800})
            for name in TABS:
                tab(name)
                over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
                check(f"layout: {name} fits {width}px", over <= 0, f"overflow {over}px" if over > 0 else "")
        page.set_viewport_size({"width": 1100, "height": 900})

        if WRITE:
            saved_alerts(page, tab, arrivals)
            tab("Admin")
            shorten_retention(page)
            if day:  # never press delete without a chosen day
                page.fill("#data input[name=since]", day)  # saved_alerts reloaded the page, which emptied the form
                page.fill("#data input[name=until]", until)
                page.once("dialog", lambda d: d.dismiss())
                page.click("#delete")
                page.wait_for_timeout(1000)
                check("write: cancelling the delete keeps the data", page.inner_text("#datamsg") == "")
                page.once("dialog", lambda d: d.accept())
                page.click("#delete")
                # a delete waits for readers of the database, up to its 10 s busy timeout: wait longer than that
                expect(page.locator("#datamsg")).to_contain_text("Deleted", timeout=20000)
                gone = page.request.get(f"{URL}/api/export?day={day}").text()
                check("write: confirmed delete removes that day", gone.strip() == "", page.inner_text("#datamsg"))
            else:
                not_run("write: cancelling the delete keeps the data")
                not_run("write: confirmed delete removes that day")

        if WRITE:  # pushes settings: they stay pending here, because no node is connected
            tab("Admin")
            page.click("#adapters button:has-text('Disable')")
            expect(page.locator("#cmdmsg")).to_contain_text("Sent")
            expect(page.locator("#commands")).to_contain_text("No answer yet")
            tab("Overview")
            page.click("#zoneedit")
            for x, y in ((80, 80), (240, 80), (160, 200)):
                page.locator("#zones-map svg.editing").click(position={"x": x, "y": y})
            page.fill("#zonename", "smoke zone")
            page.click("#zoneadd")
            page.click("#zonesend")
            expect(page.locator("#zonemsg")).to_contain_text("Sent")
            sent = [c for c in page.request.get(URL + "/api/commands").json() if c["actor"] != "seed"]
            # a line, to the server itself: what the camera of the simulator says must be enough to be offered one
            page.click("#zoneedit")
            expect(page.locator("#linetools")).to_be_visible()
            page.fill("#linename", "smoke line")
            page.click("#lineadd")
            page.click("#zonesend")
            expect(page.locator("#zonemsg")).to_contain_text("walk over the line once each way", ignore_case=True)
            newest = max(page.request.get(URL + "/api/commands").json(), key=lambda c: c["seq"])
            check("write: a line is sent on its own", newest["settings"].keys() == {"lines"}, newest["settings"])
            tab("Admin")
            expect(page.locator("#commands")).to_contain_text("lines smoke line")
            expect(page.locator("#pushresults")).to_contain_text("No answer yet")
            check("write: the per-node result of an unanswered push says no answer yet",
                  "No answer yet" in page.inner_text("#pushresults") and "Revert" not in page.inner_text("#commands"),
                  page.inner_text("#pushresults"))
            kinds = sorted(k for c in sent for k in c["settings"])
            check("write: switching an adapter and sending zones queue two commands",
                  kinds == ["adapters", "zones"] and all(c["state"] == "pending" for c in sent), kinds)
            node = sent[0]["node_id"]
            r = page.request.post(f"{URL}/api/nodes/{node}/settings/revert", data=json.dumps({"seq": sent[0]["seq"]}),
                                  headers={"x-signalweave": "1", "content-type": "application/json"})
            check("write: a push the node has not applied cannot be reverted (409, fixed text)",
                  r.status == 409 and "Only a change the node applied" in r.json().get("detail", ""), r.status)
            revert_push_check(page, tab)

        if WRITE:
            second_step(page, tab, signed_out, bad_responses)
        else:
            not_run("second step: turned on, used and turned off", "SW_WRITE_TESTS is not 1")
        if WRITE and VIEWER and VIEWER_PASSWORD:
            limited_account(page, tab)
        else:
            not_run("places: a viewer is limited, signs in and is let go", "no SW_WRITE_TESTS or no viewer")
        if WRITE and os.environ.get("SW_CORE_DB"):  # on a server made for this run
            manage_accounts(page, tab)
            audit_pages(page, tab)
        else:
            not_run("accounts: made, changed and deleted", "SW_WRITE_TESTS is not 1 or SW_CORE_DB is not set")
        token = api_tokens(page, tab) if WRITE else not_run("tokens: made, used and revoked", "SW_WRITE_TESTS is not 1")
        signed_out[0] = True
        page.click("#logout")
        expect(page.locator("#login")).to_be_visible()
        if token:
            left = page.evaluate(LEFTOVERS)
            check("tokens: signing out takes one that is still shown away",
                  token not in page.content() and not left, left)
        status = page.evaluate("() => fetch('/api/me').then((r) => r.status)")
        check("sign out ends the session", status == 401, status)
        sign_in(page, USER, PASSWORD)
        other = p.request.new_context(base_url=URL, ignore_https_errors=os.environ.get("SW_IGNORE_TLS") == "1")
        other.post("/api/login", headers={"x-signalweave": "1"}, data={"username": USER, "password": PASSWORD})
        check("another device is signed in", other.get("/api/me").status == 200)
        page.once("dialog", lambda d: d.accept())
        page.click("#logouteverywhere")
        expect(page.locator("#loginerror")).to_have_text("Signed out on every device.")
        check("sign out everywhere ends the sessions here and on the other device", other.get("/api/me").status == 401
              and page.request.get(URL + "/api/me").status == 401)
        other.dispose()

        logout_failure(page, tab, bad_responses)

        if OPERATOR and OPERATOR_PASSWORD:
            sign_in(page, OPERATOR, OPERATOR_PASSWORD)
            signed_out[0] = False
            shown_to(page, tab, "operator")
            phone(page, tab, "operator")
            sensor_choices(page, tab, "operator", bad_responses)
            node_versions(page, tab, "operator", bad_responses)
            privacy_panel(page, tab, "operator")
            signed_out[0] = True
            page.click("#logout")
            expect(page.locator("#login")).to_be_visible()
        else:
            not_run("operator: what an operator is shown", "SW_OPERATOR_USER and SW_OPERATOR_PASSWORD are not set")

        if VIEWER and VIEWER_PASSWORD:
            sign_in(page, VIEWER, VIEWER_PASSWORD)
            shown_to(page, tab, "viewer")
            phone(page, tab, "viewer")
            first_run(page, tab, "viewer")
            analytics_cards(page, tab, "viewer")
            reports(page, tab, "viewer", bad_responses)
            zone_presets_and_walk_test(page, tab, "viewer")
            line_figures(page, tab, "viewer")
            node_care(page, tab, "viewer")
            event_history(page, tab, "viewer", bad_responses)
            signed_out[0] = True  # a refresh loading at sign-out gets a 401: not a fault, as at the other sign-outs
            page.click("#logout")
            expect(page.locator("#login")).to_be_visible()
            role_handover(page, tab, signed_out)
            another_user_goes_back(page, tab, signed_out)
            report_left_waiting(page, tab, signed_out)
        else:
            print("skip handover to a viewer: SW_VIEWER_USER and SW_VIEWER_PASSWORD are not set")

        # expected: the signed-out probe, the wrong password, and no camera preview
        # (the two 500s of the attention panel are made up by attention_panel to see its failure messages)
        expected = {(401, "/api/me"), (401, "/api/login"), (404, "/api/preview"),
                    (500, "/api/attention"), (500, "/api/attention/ignore"),
                    (403, "/api/tokens"),  # the wrong password that api_tokens sees refused
                    (403, "/api/account/second-step"), (403, "/api/account/second-step/confirm"),  # by second_step
                    (409, "/api/accounts/second-step-rule"), (500, "/api/account"),
                    (403, "/api/accounts/places"), (409, "/api/accounts/places"),  # by limited_account
                    (409, "/api/accounts/unlimited"), (403, "/api/accounts/unlimited"),
                    (409, "/api/accounts"), (409, "/api/accounts/role"),  # by manage_accounts
                    (500, "/api/alerts"),  # made up by saved_alerts
                    *(b for b in bad_responses if b[0] == 409 and b[1].endswith("/settings")),  # made up by line_editor
                    (422, "/api/alerts/delivery"),  # the address that delivery_settings sees refused
                    (422, "/api/alerts/mail"),  # the server and the missing password that mail_settings sees refused
                    (500, "/api/attention/maintenance"), (409, "/api/privacy/forget"),
                    (404, "/api/preview/detections")}  # made up by the boxes check; a slow machine sees a late repeat
        unexpected = sorted(set(bad_responses) - expected)
        check("no unexpected failed requests", not unexpected, unexpected or "")
        check("no script errors", not page_errors, page_errors or "")
        check("nothing loaded from outside the server", not external, external or "")
        browser.close()

    if report := os.environ.get("SW_REPORT"):
        Path(report).write_text(json.dumps(
            [{"name": n, "status": "passed" if ok else "failed", "message": d} for n, ok, d in results]
            + [{"name": n, "status": "skipped", "message": "no arrivals"} for n in skipped]))
    failed = sum(not ok for _, ok, _ in results)
    if skipped:
        print(f"{len(skipped)} not run")
    print(f"{len(results) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
