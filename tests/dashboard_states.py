"""Browser test of the dashboard on a new, a simulated and a real install. Not collected by pytest: it needs Playwright.

    python tests/dashboard_states.py

It makes its own databases in a temporary directory and serves each on a port of this machine, so it needs no running
server and touches no data. All of it is made up: the events of the "real" install are marked as real because that is
what the page has to tell apart. Playwright may live in another environment than the project: SW_CORE_PYTHON names the
Python that has the project (default: this one). SW_CHROMIUM picks a browser binary, SW_SHOTS a directory for
screenshots.
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from email.utils import formatdate
from pathlib import Path

PASSWORD = "correct horse battery"
KINDS = ("empty", "simulated", "real")
DAYS = 35


def seed(kind: str, db: str) -> None:
    """Runs with the project's Python."""
    from datetime import datetime, timedelta, timezone

    from signalweave_api.auth import AuthStore
    from signalweave_core import CoreService
    from signalweave_core.walktest import WALK_SECONDS, WalkTests
    from signalweave_events import make_event

    store = AuthStore(db + ".auth")
    for role in ("admin", "operator", "viewer"):
        store.set_user(role, PASSWORD, role)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if kind == "simulated":
        from signalweave_sim import Scenario, run_scenario
        run_scenario(Scenario(days=1, start=now - timedelta(days=1), end=now, tick_s=600, period_s=600,
                              db_path=db)).core.close()
        return
    core = CoreService(db)
    if kind == "real":
        n = [0]

        def put(at, event_type, metadata, zone=None, sensor="porch-cam"):
            n[0] += 1
            e = make_event(sensor_id=sensor, node_id="porch", event_type=event_type, when=at, adapter="camera",
                           synthetic=sensor != "porch-cam", event_id=f"states-{n[0]:08d}", metadata=metadata, zone=zone)
            assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"

        noon = now.replace(hour=0, minute=0, second=0)
        for back in range(DAYS, 0, -1):  # the same three arrivals on every past day: nothing unusual
            for i in range(3):
                at = noon - timedelta(days=back) + timedelta(hours=10 + i)
                put(at, "vision.vehicle.entered", {"track_id": f"t{back}x{i}", "category": "car"}, "Drive")
        start = now - timedelta(minutes=5)
        # a simulated sensor that was removed, on the day of the set-up
        put(now - timedelta(minutes=40), "weather.observation", {"temp_c": 4.0}, sensor="porch-wx")
        put(start, "sensor.adapter", {"adapter": "camera", "version": "1.0", "synthetic": False,
                                      "requires_hardware": True, "vision_events": True, "vehicle_events": True})
        put(start, "sensor.zones", {"polygon": [0.1, 0.5, 0.9, 0.5, 0.9, 0.9, 0.1, 0.9]}, "Drive")
        put(now, "sensor.health", {"state": "ok"})
        WalkTests(core).start("porch", "porch-cam", ["Drive"], now - timedelta(seconds=WALK_SECONDS + 5), "admin")
    core.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


failed: list[str] = []
passed = [0]


def check(name: str, ok: object, detail: object = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  ({detail})" if detail != "" else ""))
    if ok:
        passed[0] += 1
    else:
        failed.append(name)


def sign_in(page, url: str, role: str) -> None:
    page.goto(url + "/")
    page.fill("input[name=username]", role)
    page.fill("input[name=password]", PASSWORD)
    page.click("#login button")
    page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')")


def text(page, selector: str) -> str:
    return " ".join((page.locator(selector).text_content() or "").split())


def tab(page, name: str, ready: str) -> None:
    page.click(f"#tabs button:text-is('{name}')")
    page.wait_for_selector(ready)


def steps(page) -> list[bool]:
    page.wait_for_selector("#setupsteps li")
    return [t.startswith("Done") for t in page.locator("#setupsteps li").all_inner_texts()]


def with_banners(page, how_many: int) -> None:
    """From the next poll on, this many activity rules and one for system problems match."""
    asked = page.request.get(page.url.split("#")[0] + "api/alerts").json()
    rules = [{"id": f"r{i}", "kind": "activity", "type": "vision.vehicle.entered", "zone": None, "days": [i % 7],
              "start": 0, "end": 0, "source": "all", "cooldown": 30, "enabled": True} for i in range(how_many)]
    alerts = [{"rule": r["id"], "count": 1, "simulated": 1, "keys": ["k"], "zones": ["Drive"],
               "latest": asked["generated"]} for r in rules]
    rules.append({"id": "sys", "kind": "system", "level": "all", "cooldown": 30, "enabled": True})
    alerts.append({"rule": "sys", "count": 1, "simulated": 0, "keys": ["k"], "nodes": [{"node": "porch", "count": 1}]})
    body = json.dumps({**asked, "rules": rules, "alerts": alerts, "quiet": None, "quiet_now": False})
    page.route("**/api/alerts", lambda route: route.fulfill(content_type="application/json", body=body))
    page.wait_for_function("(n) => document.querySelectorAll('.alertbanner').length === n", arg=how_many + 1,
                           timeout=15000)


COVERED = """(id) => [document.querySelector("#alertbanners").getBoundingClientRect().bottom,
  document.querySelector(id).closest(".card").getBoundingClientRect().top].map(Math.round)"""


def scrolled_to(page, target: str) -> tuple[int, int]:
    """Where the banners end and the target's card begins, once the page has scrolled. That comes after the view
    has read its data, however long that takes; if the card never gets there, the two places after 15 s."""
    for _ in range(150):
        bottom, top = page.evaluate(COVERED, target)
        if abs(top - bottom) <= 1:
            page.wait_for_timeout(300)  # and it stays there
            break
        page.wait_for_timeout(100)
    return tuple(page.evaluate(COVERED, target))


def below_banners(page) -> None:
    for width, height, how_many in ((1280, 900, 3), (390, 844, 5), (390, 844, 0)):
        page.set_viewport_size({"width": width, "height": height})
        with_banners(page, how_many)
        tab(page, "Activity", "#anomalies td")
        page.click("#alertbanners button:text-is('Show problems')")
        page.wait_for_function("() => document.querySelector('section[data-tab=Overview]').checkVisibility()")
        bottom, top = scrolled_to(page, "#attention")
        check(f"{width}px, {how_many + 1} banners: Show problems puts the list in view below them",
              bottom > 20 and abs(top - bottom) <= 1, (bottom, top))
        page.unroute("**/api/alerts")
    page.set_viewport_size({"width": 1100, "height": 900})
    page.wait_for_function("() => !document.querySelector('.alertbanner')", timeout=15000)


def quiet_form(page) -> None:
    """Someone else changes the quiet hours while this page is open."""
    page.click("#tabs button:text-is('Overview')")
    page.click("#alertbox > summary")
    fields = """() => [document.querySelector("#alertquieton").checked,
        document.querySelector("#alertquietstart").value,
        document.querySelector("#alertquietend").value]"""

    def other(quiet, said: str) -> None:
        r = page.request.put(page.url.split("#")[0] + "api/alerts/quiet", headers={"x-signalweave": "1"},
                             data={"quiet": quiet})
        assert r.ok, r.text()
        page.wait_for_function("(t) => document.querySelector('#alertquietnow').textContent.includes(t)", arg=said,
                               timeout=15000)

    other({"start": 60, "end": 120}, "from 01:00 to 02:00")
    check("quiet hours: a form nobody touched follows a change by someone else",
          page.evaluate(fields) == [True, "01:00", "02:00"], page.evaluate(fields))
    page.fill("#alertquietend", "03:30")
    other({"start": 60, "end": 180}, "from 01:00 to 03:00")
    check("quiet hours: a change that is being made is left alone, and the page says that saving replaces the other",
          page.evaluate(fields) == [True, "01:00", "03:30"] and "saving it replaces" in text(page, "#alertquietnow"),
          text(page, "#alertquietnow"))
    page.click("#alertquietsave")
    page.wait_for_function("() => document.querySelector('#alertquietnow').textContent.includes('to 03:30')")
    check("quiet hours: once saved, nothing is said about an unsaved change",
          "not saved" not in text(page, "#alertquietnow"), text(page, "#alertquietnow"))
    other(None, "No quiet hours.")
    check("quiet hours: after a save the form follows again", page.evaluate(fields)[0] is False, page.evaluate(fields))
    page.click("#alertbox > summary")


def hold(page, pattern: str, method: str = "GET") -> list:
    """The requests of this kind from now on, unanswered until the test answers them. `page.unroute` ends it."""
    held: list = []
    page.route(pattern, lambda r: held.append(r) if r.request.method == method else r.fallback())
    return held


def came(page, held: list, n: int = 1) -> None:
    for _ in range(300):
        if len(held) >= n:
            return
        page.wait_for_timeout(50)
    raise AssertionError(f"{len(held)} of {n} requests came")


def answer(route, body: object) -> None:
    route.fulfill(content_type="application/json", body=json.dumps(body))


def get(page, path: str):
    return page.request.get(page.url.split("#")[0] + path).json()


def alert_form(page) -> None:
    """Edit is clicked on one rule while the form still shows another."""
    api, own = page.url.split("#")[0] + "api/alerts/rules", {"x-signalweave": "1"}
    every = {"kind": "activity", "type": "vision.person.entered", "zone": None, "days": [0], "start": 0, "end": 60,
             "source": "real", "cooldown": 30, "enabled": True}
    for rule in (every, {"kind": "system", "level": "error", "cooldown": 30, "enabled": True}):
        r = page.request.post(api, headers=own, data=rule)
        assert r.ok, r.text()
    ids = {r["kind"]: r["id"] for r in get(page, "api/alerts")["rules"]}
    page.evaluate("() => pollAlerts()")
    page.click("#alertbox > summary")
    sent: list = []
    page.on("request", lambda r: r.method == "PUT" and sent.append((r.url.rsplit("/", 1)[1], r.post_data_json)))
    first, second = (page.locator("#alertlist li", has_text=t) for t in ("Person arrived", "System problems"))

    def edit(rule) -> None:
        rule.locator("button:text-is('Edit')").click()

    def save() -> tuple[str, dict]:
        n = len(sent)
        with page.expect_response(lambda r: r.request.method == "PUT"):
            page.click("#alertsave")
        page.wait_for_timeout(300)
        return sent[n]

    edit(first)
    page.wait_for_function("() => document.querySelector('#alertform').checkVisibility()")
    held = hold(page, "**/api/alerts/choices")
    edit(second)
    came(page, held)
    to, body = save()
    check("alert form: Save goes to the rule the form shows while another is being opened",
          to == ids["activity"] and body["kind"] == "activity", (to == ids["activity"], body["kind"]))
    held[0].continue_()
    page.wait_for_function("() => document.querySelector('#alertkind').value === 'system'")
    check("alert form: the other rule then opens", page.locator("#alertform").is_visible())

    slow = hold(page, "**/api/alerts/rules/*", "PUT")
    page.click("#alertsave")
    came(page, slow)
    edit(first)
    came(page, held, 2)
    held[1].continue_()
    page.wait_for_function("() => document.querySelector('#alertkind').value === 'activity'")
    with page.expect_response(lambda r: r.request.method == "PUT"):
        slow[0].continue_()
    page.wait_for_timeout(400)
    check("alert form: the end of a save does not close the form of another rule",
          page.locator("#alertform").is_visible())
    page.unroute("**/api/alerts/rules/*")

    edit(second)
    came(page, held, 3)
    held[2].abort()
    page.wait_for_function("() => document.querySelector('#alertmsg').textContent.includes('could not be loaded')")
    n = len(sent)
    page.click("#alertsave")
    page.wait_for_timeout(500)
    check("alert form: when another rule cannot be opened, the form is still for the rule it shows",
          [s[0] for s in sent[n:]] == [ids["activity"]] and len(get(page, "api/alerts")["rules"]) == 2, sent[n:])
    page.unroute("**/api/alerts/choices")

    edit(first)
    page.wait_for_function("() => document.querySelector('#alertform').checkVisibility()")
    first.locator("button:text-is('Switch off')").click()
    first.locator("text=Switched off").wait_for()
    save()
    check("alert form: Save does not switch a rule on again that was switched off in the list",
          [r["enabled"] for r in get(page, "api/alerts")["rules"] if r["kind"] == "activity"] == [False])

    first.locator("button:text-is('Switch on')").click()
    first.locator("button:text-is('Switch off')").wait_for()
    edit(first)
    page.wait_for_function("() => document.querySelector('#alertform').checkVisibility()")
    lists = hold(page, "**/api/alerts")
    first.locator("button:text-is('Switch off')").click()
    page.wait_for_timeout(300)
    n = len(sent)
    page.click("#alertsave")
    page.wait_for_timeout(300)
    for r in lists:
        r.continue_()
    page.unroute("**/api/alerts")
    page.wait_for_function("() => !document.querySelector('#alertform').checkVisibility()")
    check("alert form: nor when the list that shows the switch is still on its way", len(sent) == n + 1
          and [r["enabled"] for r in get(page, "api/alerts")["rules"] if r["kind"] == "activity"] == [False], sent[n:])

    first.locator("button:text-is('Switch on')").click()
    first.locator("button:text-is('Switch off')").wait_for()
    edit(first)
    page.wait_for_function("() => document.querySelector('#alertform').checkVisibility()")
    slow = hold(page, f"**/api/alerts/rules/{ids['activity']}", "PUT")
    first.locator("button:text-is('Switch off')").click()
    came(page, slow)
    second.locator("button:text-is('Switch off')").click()
    page.wait_for_timeout(300)
    page.click("#alertsave")
    page.wait_for_timeout(300)
    early = len(slow) > 1  # sent before the switch was answered
    slow[0].continue_()
    came(page, slow, 2)
    slow[1].continue_()
    page.unroute(f"**/api/alerts/rules/{ids['activity']}")
    page.wait_for_function("() => !document.querySelector('#alertform').checkVisibility()")
    check("alert form: nor when another rule was changed since", not early
          and [r["enabled"] for r in get(page, "api/alerts")["rules"] if r["kind"] == "activity"] == [False], early)
    second.locator("text=Switched off").wait_for()

    edit(second)
    page.wait_for_function("() => document.querySelector('#alertkind').value === 'system'")
    page.select_option("#alertlevel", "all")
    slow = hold(page, f"**/api/alerts/rules/{ids['system']}", "PUT")
    page.click("#alertsave")
    came(page, slow)
    second.locator("button:text-is('Switch on')").click()
    page.wait_for_timeout(300)
    early = len(slow) > 1
    slow[0].continue_()
    came(page, slow, 2)
    slow[1].continue_()
    page.unroute(f"**/api/alerts/rules/{ids['system']}")
    page.wait_for_timeout(800)
    now = next(r for r in get(page, "api/alerts")["rules"] if r["kind"] == "system")
    check("alert form: a switch does not undo an edit that is still being saved", not early
          and (now["level"], now["enabled"]) == ("all", True), (early, now))

    asked: list = []
    page.on("request", lambda r: "/api/alerts/history" in r.url and asked.append(r.url))
    report = get(page, "api/alerts")
    page.route("**/api/alerts", lambda r: answer(r, {**report, "rules": report["rules"][1:], "alerts": []}))
    page.evaluate("() => pollAlerts()")
    page.wait_for_timeout(300)
    n = len(asked)
    page.evaluate("() => pollAlerts()")
    page.wait_for_timeout(300)
    check("alerts: the open history is read again when a rule is no longer shown, and only then",
          (n, len(asked)) == (1, 1), (n, len(asked)))
    page.unroute("**/api/alerts")
    page.evaluate("() => pollAlerts()")

    edit(first)
    page.wait_for_function("() => document.querySelector('#alertkind').value === 'activity'")
    page.select_option("#alertkind", "system")
    page.route("**/api/alerts", lambda r: r.abort())
    save()
    page.evaluate("(id) => switchRule({ id, enabled: false }, document.createElement('button'))", ids["activity"])
    page.wait_for_timeout(500)
    page.unroute("**/api/alerts")
    now = next(r for r in get(page, "api/alerts")["rules"] if r["id"] == ids["activity"])
    check("alert form: a rule of a new kind can be switched on when the list could not be loaded after its change",
          (now["kind"], now["enabled"]) == ("system", True), now)
    for rule in get(page, "api/alerts")["rules"]:
        page.request.delete(f"{api}/{rule['id']}", headers=own)
    page.evaluate("() => pollAlerts()")
    page.click("#alertbox > summary")


def old_report(page) -> None:
    """A banner is due from a check that worked, not from the last report while the server cannot be asked."""
    asked = get(page, "api/alerts")
    rule = {"id": "sys", "kind": "system", "level": "all", "cooldown": 0.02, "enabled": True}  # 1.2 seconds
    match = {"rule": "sys", "count": 1, "simulated": 0, "keys": ["k"], "nodes": [{"node": "porch", "count": 1}]}
    body = {**asked, "rules": [rule], "alerts": [match], "quiet": None, "quiet_now": False}
    page.route("**/api/alerts", lambda r: answer(r, body))
    page.evaluate("() => pollAlerts()")
    page.click(".alertbanner button:text-is('Dismiss')")
    page.unroute("**/api/alerts")
    page.route("**/api/alerts", lambda r: r.abort())
    page.wait_for_timeout(1500)
    page.evaluate("() => pollAlerts()")
    error = "#alertbanners .error"
    check("alerts: a failed check does not bring back a dismissed banner from the old report",
          page.locator(error).count() == 1 and page.locator(".alertbanner").count() == 0, text(page, "#alertbanners"))
    page.evaluate("() => alertsRezoned()")
    check("alerts: another time zone does not hide that they could not be checked", page.locator(error).count() == 1
          and page.locator(".alertbanner").count() == 0, text(page, "#alertbanners"))
    page.unroute("**/api/alerts")
    page.route("**/api/alerts", lambda r: answer(r, body))
    page.evaluate("() => pollAlerts()")
    check("alerts: a check that works shows the problem again when it still stands",
          page.locator(error).count() == 0 and page.locator(".alertbanner").count() == 1)
    page.unroute("**/api/alerts")
    changed = {**rule, "kind": "activity", "type": "vision.person.entered", "zone": None, "days": [0], "start": 0,
               "end": 0, "source": "all"}
    event = {**match, "keys": ["e"], "zones": [], "latest": "2026-01-01T00:00:00Z"}
    page.route("**/api/alerts", lambda r: answer(r, {**body, "rules": [changed], "alerts": [event]}))
    page.evaluate("() => pollAlerts()")
    button = page.locator(".alertbanner button").first
    check("alerts: the button of a banner follows a rule that changed its kind", button.inner_text() == "Show events"
          and button.get_attribute("aria-label").startswith("Show events"), button.get_attribute("aria-label"))
    page.unroute("**/api/alerts")
    page.evaluate("() => pollAlerts()")


def zone_editor(page) -> None:
    """Two cameras (made up): what is drawn is for, and goes to, the camera that the form names."""
    shape = [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5]]
    zones = [{"node_id": n, "sensor_id": "cam", "zone": z, "polygon": shape} for n, z in (("one", "A"), ("two", "B"))]
    page.route("**/api/zones", lambda r: answer(r, zones))
    pushes = hold(page, "**/api/nodes/*/settings", "POST")
    page.click("#reload")
    page.wait_for_function("() => [...document.querySelector('#zonecam').options].some((o) => o.value === 'two/cam')")
    pick = page.locator("#zonecam")
    pick.select_option("one/cam")
    page.unroute("**/api/zones")
    held = hold(page, "**/api/zones")
    page.click("#zoneedit")
    came(page, held)
    pick.select_option("two/cam")
    for r in held:
        answer(r, zones)
    page.wait_for_selector("#zonedraft:not([hidden])")
    listed = text(page, "#zonelist li")
    check("zone editor: it names the camera whose zones it shows, and that cannot be changed while they are edited",
          listed.startswith("A") and pick.input_value() == "one/cam" and pick.is_disabled(),
          (listed, pick.input_value(), pick.is_disabled()))
    page.unroute("**/api/zones")
    page.route("**/api/zones", lambda r: answer(r, zones))
    page.click("#zonesend")
    came(page, pushes)
    page.click("#zonelist button")
    answer(pushes[0], {"seq": 7})
    page.wait_for_function("() => document.querySelector('#zonemsg').textContent.startsWith('Sent')")
    said = text(page, "#zonemsg")
    check("zone editor: the answer names the camera, and a change made meanwhile is not taken for sent",
          "one/cam" in said and "not sent" in said and page.locator("#zonedraft").is_visible(), said)
    page.click("#zonecancel")
    check("zone editor: closing it frees the choice of the camera", pick.is_enabled())
    page.unroute("**/api/zones")
    page.route("**/api/zones", lambda r: answer(r, [{**zones[0], "uncertain": True}, zones[1]]))
    page.click("#reload")
    page.wait_for_function("() => document.querySelector('#zones-map').textContent.includes('A (not certain)')")
    pick.select_option("one/cam")
    page.click("#zoneedit")
    page.wait_for_function("() => document.querySelector('#zonemsg').textContent.includes('not certain')")
    check("zone editor: it does not open on zones that are not certain, and says what to do",
          page.locator("#zonedraft").is_hidden() and "Wait for its next report" in text(page, "#zonemsg"))
    pick.select_option("two/cam")
    page.click("#zoneedit")
    page.wait_for_selector("#zonedraft:not([hidden])")
    check("zone editor: it opens for the other camera", text(page, "#zonelist li").startswith("B"))
    pushes.clear()
    page.click("#zonesend")
    came(page, pushes)
    pushes.pop().fulfill(status=409, json={"detail": "It is not certain."})
    page.wait_for_function("() => document.querySelector('#zonemsg').textContent.startsWith('It is not certain.')")
    page.evaluate("() => { document.querySelector('#zonemsg').textContent = ''; }")
    page.click("#zonesend")
    page.wait_for_timeout(300)
    check("zone editor: a draft that was refused because the zones are not certain is not sent again",
          not pushes and "press Cancel" in text(page, "#zonemsg"), len(pushes))
    page.click("#zonecancel")
    for pattern in ("**/api/zones", "**/api/nodes/*/settings"):
        page.unroute(pattern)


def admin_forms(page) -> None:
    """What is confirmed is what the form held at the click, by name, whatever happens to the form meanwhile."""
    tab(page, "Admin", "#audit td")
    asked: list[str] = []
    page.fill("#data input[name=since]", "2020-01-01")
    page.fill("#data input[name=until]", "2020-01-02")
    page.check("#data input[name=simulated]")
    held = hold(page, "**/api/range?**")
    page.click("#delete")
    came(page, held)
    page.uncheck("#data input[name=simulated]")
    page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    held[0].continue_()
    page.wait_for_timeout(500)
    check("delete: a box changed after the click does not make it a deletion of real events",
          len(asked) == 1 and "simulated events" in asked[0] and "Real events are kept" in asked[0], asked)
    page.unroute("**/api/range?**")

    asked.clear()
    field = "#retention input[name=short]"
    was = get(page, "api/retention")
    page.fill(field, "3")
    held = hold(page, "**/api/retention", "PUT")
    page.click("#retention button")
    came(page, held)
    page.fill(field, "5")
    page.once("dialog", lambda d: (asked.append(d.message), d.accept()))
    held[0].continue_()
    came(page, held, 2)
    sent = held[1].request.post_data_json
    held[1].continue_()
    page.wait_for_function("() => document.querySelector('#retentionmsg').textContent.startsWith('Saved')")
    page.wait_for_function("(f) => document.querySelector(f)?.value === '3'", arg=field)
    check("retention: the confirmation names the days that are then saved, not what the form says by now",
          len(asked) == 1 and "Short-term data: 3 days" in asked[0] and sent["short"] == 3
          and get(page, "api/retention") == {**was, "short": 3}, asked)
    check("retention: the result names them too, and the form shows what is stored",
          "Short-term data: 3 days" in text(page, "#retentionmsg"), text(page, "#retentionmsg"))
    page.unroute("**/api/retention")


def late_answers(page) -> None:
    """Two requests for the same part of a view, answered in the wrong order."""
    def pair(path: str, ask, newer: object, older: object) -> None:
        held = hold(page, path)
        ask()
        came(page, held)
        ask()
        came(page, held, 2)
        answer(held[1], newer)
        page.wait_for_timeout(500)
        answer(held[0], older)
        page.wait_for_timeout(500)
        page.unroute(path)
        for r in held[2:]:
            r.continue_()

    tab(page, "Admin", "#audit td")
    page.wait_for_function("() => { const v = loadState(tab); return v.started === v.done; }")
    days = get(page, "api/retention")
    pair("**/api/retention", lambda: page.click("#reload"), {**days, "long": 333}, {**days, "long": 222})
    shown = page.input_value("#retention input[name=long]")
    check("late answer: Admin keeps what the newer load drew", shown == "333", shown)
    first = get(page, "api/first-run")
    silent = {**first, "state": "silent", "next_step": "check_edge"}
    pair("**/api/first-run", lambda: page.evaluate("() => { refreshFirstRun(); }"), silent, first)
    shown = text(page, "#simbanner")
    check("late answer: the line about the kind of data is the newer one", "No sensor has reported" in shown, shown)
    held = hold(page, "**/api/nodes/*/diagnostic")
    page.evaluate("() => { showDiagnostic('one'); showDiagnostic('two'); }")
    came(page, held, 2)
    for r in reversed(held):
        answer(r, {"node": r.request.url.split("/")[-2], "lines": []})
        page.wait_for_timeout(200)
    page.unroute("**/api/nodes/*/diagnostic")
    check("late answer: What can I see is about the node asked last", text(page, "#diagnostic").endswith("two"),
          text(page, "#diagnostic"))
    tab(page, "Overview", "#feed td")
    page.wait_for_function("() => { const v = loadState(tab); return v.started === v.done; }")
    page.evaluate("() => clearInterval(timer)")  # only the loads asked for here
    before = get(page, "api/attention")
    held = hold(page, "**/api/attention")
    page.click("#reload")
    came(page, held)
    page.click("#maintstart")
    came(page, held, 2)
    held[1].continue_()
    page.wait_for_function("() => document.querySelector('#attention').textContent.includes('In maintenance')")
    answer(held[0], before)
    page.wait_for_timeout(500)
    page.unroute("**/api/attention")
    check("late answer: a list from before a change here is not drawn over the one from after it",
          "In maintenance" in text(page, "#attention"), text(page, "#attention")[:120])
    page.click("#attention button:text-is('End maintenance')")
    page.wait_for_function("() => !document.querySelector('#attention').textContent.includes('In maintenance')")


def server_time(page) -> None:
    """The page's idea of the server's time, from the times the answers are stamped with (made up here)."""
    midnight = 1_800_057_600  # 2027-01-16 00:00:00 UTC
    held = hold(page, "**/api/range?**")
    # nothing else may tell the time meanwhile
    page.evaluate("() => { clearInterval(timer); clearInterval(alertTimer); clearTimeout(frTimer); }")
    page.wait_for_timeout(1000)

    def ask() -> None:
        n = len(held)
        page.evaluate("() => { api('/api/range?'); }")
        came(page, held, n + 1)

    def stamped(route, at: int) -> float:
        """Seconds after midnight on the page's clock, once this answer is in."""
        route.fulfill(content_type="application/json", body="{}", headers={"date": formatdate(at, usegmt=True)})
        page.wait_for_timeout(100)
        return round(page.evaluate("() => serverNow()") / 1000 - midnight, 1)

    ask()
    late = held[-1]
    ask()
    now = stamped(held[-1], midnight + 12)
    check("server time: it follows the server's clock", 11 <= now <= 15, now)
    now = stamped(late, midnight - 3)
    check("server time: an answer overtaken by a newer one does not turn it back over midnight", now >= 11, now)
    ask()
    page.wait_for_timeout(4000)
    now = stamped(held[-1], midnight + int(now))
    check("server time: a slow answer does not turn it back", now >= 15, now)
    ask()
    now = stamped(held[-1], midnight - 3600)
    check("server time: a clock that was set back is followed", -3602 <= now <= -3597, now)
    page.unroute("**/api/range?**")
    page.reload()
    page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')")


def said_right(page) -> None:
    """Sentences about counts and shares, with answers made up where the data does not have the case."""
    tab(page, "Radio", "#rf .card")
    said = text(page, "#rf")
    check("radio: the busy share is a share of the band, not of the time",
          re.search(r"\d % of the band was busy", said) and "of the time" not in said, said[:200])
    page.route("**/api/summary?**", lambda r: answer(r, {**(got := r.fetch().json()),
               "arrivals_by_day": {day: 0 for day in got["arrivals_by_day"]}}))
    tab(page, "Activity", "#anomalies td")
    page.click("#reload")
    page.wait_for_timeout(500)
    said = page.locator("#arrivals .axis").first.inner_text()
    check("activity: days without arrivals have 0 as the most in a day", said == "most in a day: 0", said)
    page.unroute("**/api/summary?**")

    today = page.evaluate("() => dayIn(serverNow(), 'UTC')")
    base = get(page, f"api/history?day={today}&limit=1")
    if not base["events"]:  # just after midnight: the day before has some
        today = page.evaluate("(d) => addDays(d, -1)", today)
        base = get(page, f"api/history?day={today}&limit=1")

    def history(route) -> None:
        late = "cursor=" in route.request.url
        answer(route, {**base, "events": base["events"] * (100 if late else 1), "total": None if late else 1,
                       "more": late, "late": late})

    page.route("**/api/history?**", history)
    page.evaluate("(d) => { location.hash = `#/history?day=${d}`; }", today)
    page.wait_for_function("() => document.querySelector('#histstatus').textContent === '1 event, all listed.'")
    page.click("#histmore")
    page.wait_for_function("() => document.querySelector('#histmore').textContent === 'Load more'")
    said = text(page, "#histstatus")
    check("history: with more to load it does not say that all are listed", "101 events" in said
          and "all listed" not in said, said)
    page.unroute("**/api/history?**")


def what_a_viewer_reads(page) -> None:
    """The server leaves things out for a viewer, and gives node problems no start time: the page says so."""
    said = page.evaluate("""() => attentionItem({ id: "x", severity: "error", sensor: null, node: "porch",
        cause: "node_offline", text: "Quiet.", fix: "Look at it.", first_seen: null, ignored: false }).textContent""")
    check("viewer: a problem without a start time shows its cause and no time", "Cause: node_offline" in said
          and "Since" not in said and "null" not in said and "NaN" not in said, said)
    page.evaluate("() => { location.hash = '#/history'; }")
    page.wait_for_function("() => document.querySelector('#histstatus').textContent")
    status, note = text(page, "#histstatus"), text(page, "#histnote")
    check("viewer: History claims no more than this account may see", "all listed" not in status
          and "match the filters" not in status and "a camera may be masking" in note, (status, note))
    empty = page.evaluate("""() => { list.listed = 0; list.total = 0; list.choices = { types: [] };
        addPage({ events: [], more: false, next: null, limited: true }); return $("#histstatus").textContent; }""")
    check("viewer: an empty day is not called empty for everyone", empty
          == "Nothing that your account may see is stored for this day.", empty)


def one_sign_in(browser, url: str) -> None:
    page = browser.new_context().new_page()
    held = hold(page, "**/api/login", "POST")
    page.goto(url + "/")
    page.fill("input[name=username]", "admin")
    page.fill("input[name=password]", PASSWORD)
    page.click("#login button")
    came(page, held)
    check("sign-in: a second one cannot be sent while one is under way", page.locator("#login button").is_disabled())
    held[0].continue_()
    page.wait_for_selector("#whoname:not(:empty)")
    page.context.close()


NOT_STORED = "No arrivals are stored for the last 90 days."


def empty(page, shot) -> None:
    check("empty: every step but the simulated data is open, and the command makes a node's settings file",
          steps(page) == [False] * 5 + [True]
          and text(page, "#setupnext pre").startswith("python -m signalweave_edge.firstrun init "),
          text(page, "#setupnext"))
    check("empty: events and sensors say that nothing is stored yet",
          text(page, "#feed td") == "Nothing is stored yet: no sensor has reported."
          and text(page, "#sensors td") == "No sensor has reported yet.", text(page, "#feed td"))
    check("empty: the strips say that nothing was heard",
          "No sensor has reported in the last 24 hours." in text(page, "#timeline"))
    check("empty: no maintenance and no zone card without a sensor",
          page.locator("#maintenancetools").is_hidden() and page.locator("#zonecard").is_hidden())
    shot("overview")
    tab(page, "Activity", "#anomalies td")
    said = [text(page, s) for s in ("#arrivals", "#weeks td", "#zones td", "#anomalies td")]
    check("empty: the charts say that no arrivals are stored, not that nothing is unusual",
          said[0] == said[1] == said[3] == NOT_STORED and said[2] == "No visits are stored for the last 90 days.", said)
    shot("activity")
    tab(page, "Radio", "#rf > *")
    check("empty: no radio readings", text(page, "#rf") == "No radio readings in the last 24 hours.", text(page, "#rf"))
    tab(page, "Admin", "#audit td")
    check("empty: no node has reported, and no settings were sent",
          text(page, "#nodes td") == "No node has reported yet."
          and text(page, "#commands td") == "No settings have been sent to a node.", text(page, "#nodes td"))
    check("empty: the list of sensors and their adapters says why it is empty",
          text(page, "#adapters td") == "No node has reported yet, so no sensor is known.", text(page, "#adapters td"))
    forget_button(page)


def forget_button(page) -> None:
    look = """(id) => { const s = getComputedStyle(document.querySelector(id));
        return [s.cursor, s.backgroundColor, s.borderTopStyle]; }"""
    off, on = page.evaluate(look, "#forgetgo"), page.evaluate(look, "#delete")
    check("a destructive button that is off looks off and has no pointer cursor",
          page.locator("#forgetgo").is_disabled() and off[0] != "pointer" and on[0] == "pointer"
          and off[1] != on[1] and off[2] != on[2], (off, on))


def simulated(page, shot) -> None:
    check("simulated: a node has connected and nothing else is done; the command switches the camera to a real one",
          steps(page) == [True] + [False] * 5
          and text(page, "#setupnext pre") == "python -m signalweave_edge.firstrun use cam camera --config "
                                              "~/sw-edge/edge.toml", text(page, "#setupnext"))
    shot("overview")
    tab(page, "Activity", "#anomalies td")
    check("simulated: one day of data is not ready to be judged, and is not called usual",
          text(page, "#anomalies td").startswith("Not ready yet"), text(page, "#anomalies td"))
    below_banners(page)
    quiet_form(page)
    alert_form(page)
    old_report(page)
    zone_editor(page)
    admin_forms(page)
    late_answers(page)
    server_time(page)
    said_right(page)


def real(page, shot) -> None:
    check("real: retention and the simulated data are left, and there is no command for the first",
          steps(page) == [True, True, True, True, False, False] and page.locator("#setupnext pre").count() == 0,
          text(page, "#setupnext"))
    shot("overview")
    tab(page, "Activity", "#anomalies td")
    said = text(page, "#anomalies td")
    check("real: enough days and none unusual says so with the number of days",
          said.startswith("Nothing unusual in the ") and "judged so far" in said, said)
    page.click("#tabs button:text-is('Overview')")
    with_banners(page, 3)
    page.click("#setupnext button")
    page.wait_for_function("() => document.querySelector('#levelpick').options.length === 3")
    bottom, top = scrolled_to(page, "#privacycontrols")
    check("real: Take me there stops below the banners", bottom > 20 and abs(top - bottom) <= 1, (bottom, top))
    page.unroute("**/api/alerts")
    page.wait_for_function("() => !document.querySelector('.alertbanner')", timeout=15000)
    check("real: the checklist's button opens the place where retention is chosen, and saves nothing itself",
          page.locator("section[data-tab=Admin]").is_visible()
          and page.request.get(page.url.split("#")[0] + "api/setup").json()["complete"] is False)
    page.select_option("#levelpick", "standard")
    page.click("#levelform button")
    page.wait_for_function("() => document.querySelector('#levelmsg').textContent.includes('is saved')")
    page.click("#tabs button:text-is('Overview')")
    page.wait_for_function("() => document.querySelector('#setupnext').textContent.includes('simulated event')",
                           timeout=15000)
    said = text(page, "#setupnext")
    since, until = re.search(r"from (\S+) until (\S+),", said).groups()
    page.click("#setupnext button")
    page.wait_for_function("() => document.querySelector('#adapters td') !== null")
    sensors = text(page, "#adapters")
    page.fill("#data input[name=since]", since)
    page.fill("#data input[name=until]", until)
    page.check("#data input[name=simulated]")
    asked: list[str] = []
    page.once("dialog", lambda d: (asked.append(d.message), d.accept()))
    page.click("#delete")
    page.wait_for_function("() => document.querySelector('#datamsg').textContent.startsWith('Deleted')", timeout=20000)
    check("real: the last step deletes the simulated event and nothing else",
          text(page, "#datamsg") == "Deleted 1 simulated events." and "Real events are kept" in asked[0],
          (asked, text(page, "#datamsg")))
    page.click("#tabs button:text-is('Overview')")
    tab(page, "Admin", "#audit td")
    check("real: after it the sensors are still listed, with their controls",
          "porch-cam" in sensors and text(page, "#adapters") == sensors, text(page, "#adapters"))
    row = text(page, "#audit tr:has-text('Deleted events') .said")
    check("real: the audit log says what was deleted",
          "kind of event: all, removed: 1" in row and "simulated events only: yes" in row, row)
    page.click("#tabs button:text-is('Overview')")
    page.wait_for_function("() => document.querySelector('#setupcard').hidden", timeout=15000)
    check("real: the finished checklist goes away", page.locator("#setupcard").is_hidden())
    shot("overview-complete")
    page.reload()
    page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')")
    page.wait_for_timeout(300)
    check("real: it stays away after a reload", page.locator("#setupcard").is_hidden())


# How many pixels the focus changes: pictures of the control and a margin around it, with the focus and without.
# A style can be set and still show nothing: no colour, the colour of the background, or drawn on another part.
AROUND = """() => { const r = document.activeElement.getBoundingClientRect(), m = 6;
  const x = Math.max(0, r.x - m), y = Math.max(0, r.y - m);
  return { x, y, width: Math.min(innerWidth, r.right + m) - x, height: Math.min(innerHeight, r.bottom + m) - y }; }"""
CHANGED = """async (shots) => { const [a, b] = await Promise.all(shots.map(async (s) => {
    const png = new Blob([Uint8Array.from(atob(s), (c) => c.charCodeAt(0))]), map = await createImageBitmap(png);
    const c = new OffscreenCanvas(map.width, map.height).getContext("2d");
    c.drawImage(map, 0, 0); return c.getImageData(0, 0, map.width, map.height).data; }));
  let n = 0;
  for (let i = 0; i < a.length; i += 4) n += [0, 1, 2].some((k) => Math.abs(a[i + k] - b[i + k]) > 60);
  return n; }"""
SEEN_PX = 40


def focus_pixels(page) -> int:
    clip = page.evaluate(AROUND)
    if clip["width"] < 1 or clip["height"] < 1:
        return 0  # out of sight

    def picture() -> str:
        return base64.b64encode(page.screenshot(clip=clip)).decode()

    focused = picture()
    page.evaluate("() => { window.wasFocused = document.activeElement; wasFocused.blur(); }")
    plain = picture()
    page.evaluate("() => wasFocused.focus({ preventScroll: true })")
    return page.evaluate(CHANGED, [focused, plain])


# the form controls on the page that have no name
UNNAMED = """() => [...document.querySelectorAll("button, input, select")].filter((n) => n.checkVisibility())
  .filter((n) => !n.labels?.length && !n.getAttribute("aria-label") && !n.textContent.trim())
  .map((n) => n.outerHTML.slice(0, 90))"""


def keyboard(browser, url: str) -> None:
    """Every control has a name and shows the keyboard's focus, in light and in dark mode."""
    for scheme in ("light", "dark"):
        page = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme=scheme).new_page()
        sign_in(page, url, "admin")
        unnamed, faint, seen, hidden_day = [], [], 0, None
        for name, ready in (("Overview", "#feed td"), ("Activity", "#anomalies td"), ("History", "#histstatus"),
                            ("Admin", "#audit td")):
            tab(page, name, ready)
            page.wait_for_timeout(200)
            # what is redrawn meanwhile would count as drawn by the focus
            page.evaluate("() => { clearInterval(timer); clearInterval(alertTimer); clearTimeout(frTimer); }")
            unnamed += page.evaluate(UNNAMED)
            page.evaluate("() => document.activeElement.blur()")
            for _ in range(60):
                page.keyboard.press("Tab")
                what = page.evaluate("() => document.activeElement.id || document.activeElement.outerHTML.slice(0, 60)")
                if page.evaluate("() => document.activeElement === document.body"):
                    break
                seen += 1
                if (drawn := focus_pixels(page)) < SEEN_PX:
                    faint.append((name, what, drawn))
                if hidden_day is None and page.evaluate("() => document.activeElement.matches('.day')"):
                    page.evaluate("""() => { const s = document.activeElement.querySelector(".hit").style;
                        s.stroke = "none"; s.fill = "transparent"; }""")
                    hidden_day = focus_pixels(page)
        check(f"{scheme}: every control has a name", not unnamed, unnamed)
        check(f"{scheme}: the keyboard's focus is drawn on every control it reaches", seen > 40 and not faint,
              (seen, faint[:3]))
        check(f"{scheme}: this check notices a day of the chart whose focus is not drawn",
              hidden_day is not None and hidden_day < SEEN_PX, hidden_day)
        page.context.close()


def main() -> int:
    from playwright.sync_api import sync_playwright

    python, shots = os.environ.get("SW_CORE_PYTHON", sys.executable), os.environ.get("SW_SHOTS")
    with tempfile.TemporaryDirectory(prefix="sw-states-") as tmp, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("SW_CHROMIUM") or None)
        for kind in KINDS:
            db, port = str(Path(tmp) / f"{kind}.db"), free_port()
            subprocess.run([python, __file__, "--seed", kind, db], check=True)
            url = f"http://127.0.0.1:{port}"
            server = subprocess.Popen(
                [python, "-m", "signalweave_api.main"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, "SW_DB_PATH": db, "SW_AUTH_DB": db + ".auth", "SW_API_PORT": str(port),
                     "SW_API_HOST": "127.0.0.1", "SW_TIMEZONE": "UTC", "SW_COOKIE_INSECURE": "1"})
            try:
                for _ in range(100):
                    try:
                        urllib.request.urlopen(url + "/", timeout=2).close()
                        break
                    except OSError:
                        time.sleep(0.2)
                page = browser.new_context(viewport={"width": 1100, "height": 900}).new_page()
                errors: list[str] = []
                page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
                sign_in(page, url, "admin")

                def shot(name: str, page=page, kind=kind) -> None:
                    if shots:
                        page.screenshot(path=f"{shots}/state-{kind}-{name}.png", full_page=True)

                globals()[kind](page, shot)
                if kind == "simulated":
                    keyboard(browser, url)
                    one_sign_in(browser, url)
                    for role in ("operator", "viewer"):
                        other = browser.new_context().new_page()
                        asked: list[str] = []
                        other.on("request", lambda r, asked=asked: asked.append(r.url))
                        sign_in(other, url, role)
                        check(f"{role}: no checklist, and it is not asked for", other.locator("#setupcard").is_hidden()
                              and not any("/api/setup" in a for a in asked))
                        if role == "viewer":
                            what_a_viewer_reads(other)
                check(f"{kind}: no script errors", not errors, errors or "")
            finally:
                server.terminate()
                server.wait(20)
        browser.close()
    print(f"{passed[0]} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--seed"]:
        seed(*sys.argv[2:])
    else:
        sys.exit(main())
