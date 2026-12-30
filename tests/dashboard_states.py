"""Browser test of the dashboard on a new, a simulated and a real install, one with gaps, one whose camera failed and
one on which a whole count check is made.
Not collected by pytest: it needs Playwright.

    python tests/dashboard_states.py [kind ...]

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
KINDS = ("empty", "simulated", "real", "gaps", "dark", "count")
DAYS = 35
# accounts that see only the places they were given (ADR-0041)
GUESTS = {"guest": [("porch", "porch-cam", "Drive")], "guest-none": [], "guest-shut": [],
          "guest-two": [("porch", "porch-cam", "Drive"), ("porch", "porch-cam", "Pool")]}


def seed(kind: str, db: str) -> None:
    """Runs with the project's Python."""
    from datetime import datetime, timedelta, timezone

    from signalweave_api.auth import AuthStore
    from signalweave_api.places import Limits
    from signalweave_core import CoreService
    from signalweave_core.walktest import WALK_SECONDS, WalkTests
    from signalweave_events import make_event

    store = AuthStore(db + ".auth")
    for role in ("admin", "operator", "viewer"):
        store.set_user(role, PASSWORD, role)
    for name, places in GUESTS.items():
        store.set_user(name, PASSWORD, "viewer", limited=True)
        Limits(store).change(name, places, shown=places)
    with store._db() as accounts:  # as an older version sets a password
        accounts.execute("UPDATE users SET salt=x'00' WHERE name='guest-shut'")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if kind == "fusion":
        from signalweave_sim.multi_int import review_start, seed_review
        core = CoreService(db, profile="lab")
        seed_review(core, review_start(now))
        core.close()
        return
    if kind == "simulated":
        from signalweave_sim import Scenario, run_scenario
        run_scenario(Scenario(days=1, start=now - timedelta(days=1), end=now, tick_s=600, period_s=600,
                              db_path=db)).core.close()
        return
    if kind in ("gaps", "dark"):
        seed_gaps(kind, db, now)
        return
    if kind == "count":
        from coverage_site import Site
        site, cam = Site(CoreService(db, node_rate=0)), {"sensor": "porch-cam", "node": "porch"}
        site.beats(now - timedelta(days=2), now, **cam)
        for hours in (2, 1):
            site.describe(now - timedelta(hours=hours, minutes=-5), "Walkway", "Drive", **cam)
        site.look(now)
        whole_reports(site.core)
        site.core.close()
        return
    core = CoreService(db)
    if kind == "real":
        n = [0]

        def put(at, event_type, metadata, zone=None, sensor="porch-cam"):
            n[0] += 1
            e = make_event(sensor_id=sensor, node_id="porch", event_type=event_type, when=at, adapter="camera",
                           synthetic=sensor != "porch-cam", event_id=f"states-{n[0]:08d}", metadata=metadata, zone=zone)
            assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"

        from coverage_site import Site
        noon = now.replace(hour=0, minute=0, second=0)
        # it reported all the time: a day without reports is not judged
        site = Site(core)
        site.beats(noon - timedelta(days=DAYS), now, sensor="porch-cam", node="porch")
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
        site.look(now)
        whole_reports(core)
        WalkTests(core).start("porch", "porch-cam", ["Drive"], now - timedelta(seconds=WALK_SECONDS + 5), "admin")
    core.close()


def whole_reports(core) -> None:
    """`Site.beats` stores only what the coverage reads of a report: the History view needs the rest as well."""
    from signalweave_events import make_event, parse_ts

    with core.db:
        for event_id, ts, node, sensor, body in core.db.execute(
                "SELECT event_id, ts, node_id, sensor_id, body FROM events WHERE event_id LIKE 'beat-%'").fetchall():
            e = make_event(sensor_id=sensor, node_id=node, event_type="sensor.health", when=parse_ts(ts),
                           adapter="edge-supervisor", synthetic=False, event_id=event_id,
                           metadata=json.loads(body)["metadata"])
            core.db.execute("UPDATE events SET body=? WHERE event_id=?", (json.dumps(e.to_dict()), event_id))


def seed_gaps(kind: str, db: str, now) -> None:
    """dark: a camera that reports a fault for two days. gaps: a camera that was silent for two whole days and once for
    3 h 20 min, and whose zone was redrawn; one that is dead for 12 days; a radio that was silent for 5 hours."""
    from datetime import timedelta

    from coverage_site import WIDER, Site
    from signalweave_core import CoreService
    from signalweave_core.walktest import WALK_SECONDS, WalkTests

    site, day, hour, minute = Site(CoreService(db, node_rate=0)), timedelta(days=1), timedelta(hours=1), \
        timedelta(minutes=1)
    midnight = now.replace(hour=0, minute=0, second=0)
    cam, start = {"sensor": "porch-cam", "node": "porch"}, midnight - 20 * day
    if kind == "dark":
        site.beats(start, now - 2 * day, **cam)
        site.describe(start, "Drive", **cam)
        for back in range(48 * 12, -1, -1):
            site.health(now - back * 5 * minute, "failed", **cam)
        site.look(now)
        whole_reports(site.core)
        site.core.close()
        return
    quiet = midnight - 5 * day + 2 * hour
    for a, b in ((start, midnight - 9 * day - 5 * minute), (midnight - 7 * day, quiet),
                 (quiet + 200 * minute, now)):
        site.beats(a, b, **cam)
    site.describe(start, "Drive", "Side", **cam)
    site.look(start + hour)
    for back in range(20, 0, -1):
        if back not in (8, 9):
            for i in range(3 + back % 2):
                site.car(midnight - back * day + (10 + i) * hour, "Drive", **cam)
    # hourly again at the end, as a running camera does: a viewer is shown no zone before that
    for when in (midnight - 3 * day + 9 * hour, *(now - k * hour - 5 * minute for k in range(4, -1, -1))):
        site.describe(when, "Drive", "Side", shapes={"Drive": WIDER}, **cam)
    site.health(now, **cam)
    site.beats(start, midnight - 12 * day + 9 * hour, sensor="old-cam", node="shed")
    site.describe(start, sensor="old-cam", node="shed")
    for back in range(144, -1, -1):
        at = now - back * 10 * minute
        if not 60 <= back < 90:
            site.health(at, sensor="roof-sdr", node="porch")
            site.put("rf.band_power", at, {"band": "ism_433", "power_dbm": -70.0 + back % 7, "noise_floor_dbm": -90.0,
                                           "occupancy": 0.1}, sensor="roof-sdr", node="porch")
            site.put("rf.spectrum", at, {"band": "ism_433", "bins_dbm": [-80.0 + (i * back) % 20 for i in range(32)]},
                     sensor="roof-sdr", node="porch")
    site.look(now)
    whole_reports(site.core)
    WalkTests(site.core).start("porch", "porch-cam", ["Drive"], now - timedelta(seconds=WALK_SECONDS + 5), "admin")
    site.core.close()


def counted(db: str) -> None:
    """Runs with the project's Python: what the camera counted during the newest check arrives, all but the second pass,
    and core works the result out. The stored taps are printed first."""
    from datetime import timedelta

    from coverage_site import Site
    from signalweave_core import CoreService
    from signalweave_core.countcheck import CountChecks
    from signalweave_events import parse_ts

    site, second = Site(CoreService(db, node_rate=0)), timedelta(seconds=1)
    cam = {"sensor": "porch-cam", "node": "porch"}
    site.n = 90000
    check = json.loads(site.core.db.execute("SELECT value FROM settings WHERE key='countchecks'").fetchone()[0])[-1]
    print(json.dumps(check))
    start, end = parse_ts(check["started"]), parse_ts(check["ended"])
    for i, at in enumerate(v for v in check["taps"].values() if v is not None):
        if i != 1:
            site.put("vision.person.entered", start + at / 1000 * second, {"track_id": f"p{i}"}, zone="Walkway", **cam)
    for minutes in (1, 5):
        site.health(end + minutes * 60 * second, **cam)
    CountChecks(site.core).tidy(end + 400 * second)
    site.core.close()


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

    def drawn(route, why: str = "") -> None:
        node = "one" if "node=one" in route.request.url else "two"
        both = ("zones", "lines")
        answer(route, {"zones": [{"name": z["zone"], "polygon": shape} for z in zones if z["node_id"] == node],
                       "lines": [], "sent": [], "unknown": dict.fromkeys(both, why) if why else {},
                       "stamps": {} if why else dict.fromkeys(both, "made-up")})
    page.route("**/api/zones", lambda r: answer(r, zones))
    pushes = hold(page, "**/api/nodes/*/settings", "POST")
    page.click("#reload")
    page.wait_for_function("() => [...document.querySelector('#zonecam').options].some((o) => o.value === 'two/cam')")
    pick = page.locator("#zonecam")
    pick.select_option("one/cam")
    held = hold(page, "**/api/zones/drawn*")
    page.click("#zoneedit")
    came(page, held)
    pick.select_option("two/cam")
    for r in held:
        drawn(r)
    page.wait_for_selector("#zonedraft:not([hidden])")
    listed = text(page, "#zonelist li")
    check("zone editor: it names the camera whose zones it shows, and that cannot be changed while they are edited",
          listed.startswith("A") and pick.input_value() == "one/cam" and pick.is_disabled(),
          (listed, pick.input_value(), pick.is_disabled()))
    page.unroute("**/api/zones/drawn*")
    page.route("**/api/zones/drawn*", lambda r: drawn(r, "uncertain" if "node=one" in r.request.url else ""))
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
    pick.select_option("one/cam")  # two/cam was chosen while the editor opened
    page.click("#reload")
    page.wait_for_function("() => document.querySelector('#zones-map').textContent.includes('A (not certain)')")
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
    for pattern in ("**/api/zones", "**/api/zones/drawn*", "**/api/nodes/*/settings"):
        page.unroute(pattern)


def map_camera(page) -> None:
    """Three cameras (made up): the map shows one at a time, and which one stays as chosen."""
    shape = [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5]]
    zones = [{"node_id": n, "sensor_id": "cam", "zone": z, "polygon": shape} for n, z in (("one", "A"), ("two", "B"))]
    lines = [{"node_id": n, "sensor_id": "cam", "line": "Gate", "points": [[0.3, y], [0.7, y]]}
             for n, y in (("two", 0.45), ("three", 0.8))]
    now = [zones, lines]
    page.route("**/api/zones", lambda r: answer(r, now[0]))
    page.route("**/api/lines", lambda r: answer(r, now[1]))
    pick, said, on_map = page.locator("#zonecam"), page.locator("#zonecamsaid"), page.locator("#zones-map svg")

    def again(until: str) -> None:
        page.click("#reload")
        page.wait_for_function(until)

    def shown() -> list:
        return [pick.input_value(), page.locator("#zones-map polygon").count(),
                page.locator("#zones-map .countline").count()]
    page.evaluate("() => { mapCamera = null; }")  # the check of the editor before this one chose
    now[0], now[1] = zones[1:], lines[:1]
    again("() => mapZones.length === 1 && mapLines.length === 1")
    now[0], now[1] = zones[:1], lines[1:]
    again("() => mapZones[0].node_id === 'one'")
    check("map: a camera that nobody chose goes without a word", pick.input_value() == "one/cam"
          and said.text_content() == "" and page.evaluate("mapCamera === null"), said.text_content())
    now[0], now[1] = zones, [{**lines[0], "uncertain": True}, lines[1]]
    again("() => mapZones.length === 2 && mapLines.length === 2")
    named = pick.locator("option").all_text_contents()
    check("map: the choice says of which camera it is not certain, also while another one is shown",
          named[:3] == ["one/cam", "two/cam (not certain)", "three/cam"], named)
    now[1] = lines
    again("() => !mapLines[0].uncertain")
    check("map: and no longer when it is", pick.locator("option").all_text_contents()[1] == "two/cam")
    pick.select_option("one/cam")
    check("map: the zones and lines of one camera", shown() == ["one/cam", 1, 0], shown())
    check("map: it says whose picture it is", "of one/cam" in on_map.get_attribute("aria-label"))
    pick.focus()
    page.keyboard.press("ArrowDown")
    check("map: another camera by keyboard", shown() == ["two/cam", 1, 1] and page.evaluate(
        "document.activeElement.id === 'zonecam'"), shown())
    check("map: the choice has a name for a screen reader",
          page.get_by_role("combobox", name="Camera", exact=True).count() == 1)
    now[1] = [lines[0], {**lines[1], "line": "Side"}]
    again("() => mapLines.some((l) => l.line === 'Side')")
    check("map: a refresh keeps the choice", shown() == ["two/cam", 1, 1] and said.text_content() == "", shown())
    now[0], now[1] = zones[:1], lines[1:]
    again("() => mapZones.length === 1")
    check("map: a camera that went away is said, and whose picture is there instead",
          shown() == ["one/cam", 1, 0] and said.text_content()
          == "No zones or lines of two/cam are known now. This is one/cam.", (shown(), said.text_content()))
    now[0], now[1] = zones, lines
    again("() => mapZones.length === 2")
    check("map: it is shown again when it is back", shown() == ["two/cam", 1, 1] and said.text_content() == "", shown())
    now[0], now[1] = zones[:1], lines[1:]
    again("() => mapZones.length === 1")
    waits = said.text_content()
    ended = page.evaluate("""() => { mapGone -= CHOICE_KEPT_MS; drawMap();
      return [mapCamera, document.querySelector("#zonecamsaid").textContent,
        document.querySelector("#zonecam").value]; }""")
    check("map: after an hour a camera that is gone is no longer spoken of", waits != ""
          and ended == [None, "", "one/cam"], (waits, ended))
    now[0], now[1] = zones, lines
    again("() => mapZones.length === 2")

    pick.select_option("two/cam")
    held = hold(page, "**/api/zones/drawn*")
    page.click("#zoneedit")
    came(page, held)
    now[0], now[1] = zones[:1], lines[1:]
    again("() => mapZones.length === 1")
    for r in held:
        answer(r, {"zones": [{"name": "B", "polygon": shape}], "lines": [], "sent": [], "unknown": {},
                   "stamps": {"zones": "made-up", "lines": "made-up"}})
    page.wait_for_selector("#zonedraft:not([hidden])")
    check("map: the editor names its camera also if that left the list while it opened",
          pick.input_value() == "two/cam" and said.text_content() == "", (pick.input_value(), said.text_content()))
    page.click("#zonelist button")
    check("map: in the editor no zones are drawn yet, whatever the camera reports",
          text(page, "#zonesnone") == "No zones are drawn yet.", text(page, "#zonesnone"))
    page.unroute("**/api/zones/drawn*")
    now[0], now[1] = zones, lines
    page.click("#zonecancel")
    page.wait_for_function("() => !zoneDraft && mapZones.length === 2")
    check("map: of a camera without zones it says only that none are known",
          page.evaluate("""() => { const was = mapZones; mapZones = []; drawZones(); mapZones = was;
            const said = document.querySelector("#zonesnone").textContent; drawMap(); return said; }""")
          == "No zones of this camera are known now.")

    held = hold(page, "**/api/zones/drawn*")
    page.evaluate("() => { mapCamera = null; }")
    asked = pick.input_value()
    page.click("#zoneedit")
    came(page, held)
    refused = {"zones": [], "lines": [], "sent": [], "unknown": {"zones": "silent", "lines": "silent"}, "stamps": {}}
    answer(held[0], refused)
    page.wait_for_function("() => document.querySelector('#zonemsg').textContent.includes('has not reported')")
    check("map: a refused Edit is no choice of a camera",
          page.evaluate("mapCamera") is None and asked == "two/cam", asked)
    page.evaluate("() => { document.querySelector('#zonemsg').textContent = ''; }")
    page.click("#zoneedit")
    came(page, held, 2)
    pick.select_option("one/cam")
    answer(held[1], refused)
    page.wait_for_function("() => document.querySelector('#zonemsg').textContent.includes('has not reported')")
    page.click("#reload")
    page.wait_for_timeout(500)
    check("map: a refused Edit does not take back what was chosen meanwhile", shown() == ["one/cam", 1, 0]
          and text(page, "#zonemsg").startswith("two/cam"), (shown(), text(page, "#zonemsg")))
    pick.select_option("two/cam")
    page.click("#zoneedit")
    came(page, held, 3)
    pick.select_option("one/cam")
    answer(held[2], {**refused, "unknown": {}, "stamps": {"zones": "made-up", "lines": "made-up"}})
    page.wait_for_selector("#zonedraft:not([hidden])")
    edited = pick.input_value()
    page.click("#zonecancel")
    page.wait_for_function("() => document.querySelector('#zonecam').value === 'one/cam'")
    check("map: after the editor it shows what was chosen while that opened", edited == "two/cam"
          and shown() == ["one/cam", 1, 0], (edited, shown()))
    page.unroute("**/api/zones/drawn*")

    pick.select_option("two/cam")
    now[0], now[1] = zones[:1], lines[1:]
    again("() => mapZones.length === 1")
    walks = hold(page, "**/api/walktests", "POST")
    page.click("#walkstart")
    came(page, walks)
    answer(walks[0], {})
    page.unroute("**/api/walktests")
    now[0], now[1] = zones, lines
    again("() => mapZones.length === 2")
    check("map: a walk test is a choice of its camera", walks[0].request.post_data_json["node"] == "one"
          and shown() == ["one/cam", 1, 0] and said.text_content() == "", shown())

    now[0], now[1] = zones[:1], []
    pick.select_option("two/cam")
    again("() => mapZones.length === 1")
    page.evaluate("() => { mapGone -= CHOICE_KEPT_MS - 1000; }")
    now[0], now[1] = zones, lines
    page.evaluate("""() => { const all = [mapZones, mapLines];
      mapLines = [{ node_id: "three", sensor_id: "cam", line: "Gate", points: [[0.3, 0.8], [0.7, 0.8]] }]; drawMap();
      const pick = document.querySelector("#zonecam");
      pick.value = "three/cam"; pick.onchange(); [mapZones, mapLines] = all; drawMap(); }""")
    left = page.evaluate("mapGone !== null && performance.now() - mapGone < 60000")
    check("map: the hour begins anew for another camera that was chosen", left
          and said.text_content().startswith("No zones or lines of three/cam"), said.text_content())
    again("() => mapZones.length === 2")
    pick.select_option("two/cam")
    offered = page.evaluate("""() => {
      const was = [me, mapZones, mapLines, lineCameras], row = document.querySelector("#zonecamrow");
      const pick = document.querySelector("#zonecam");
      const look = () => { drawMap(); return [row.hidden, ...[...pick.options].map((o) => o.value)]; };
      lineCameras = [{ node_id: "four", sensor_id: "cam", can: "yes" }];
      const admin = look();
      me = { ...me, role: "operator" };
      const operator = look();
      [mapZones, mapLines] = [mapZones.slice(1), mapLines.slice(0, 1)];
      const single = look();
      [mapZones, mapLines] = [[], []];
      look();
      const none = document.querySelector("#zonecard").hidden;
      [me, mapZones, mapLines, lineCameras] = was;
      drawMap();
      return { admin, operator, single, none };
    }""")
    check("map: an operator is offered the cameras with zones or lines, and no choice where there is one",
          offered["operator"] == [False, "one/cam", "two/cam", "three/cam"] and offered["single"] == [True, "two/cam"]
          and offered["none"] and "four/cam" in offered["admin"], offered)
    gone = page.evaluate("""() => { const was = mapCamera;
      forget(true);
      return [was, mapZones.length, mapLines.length, mapCamera,
        document.querySelector("#zonecam").options.length]; }""")
    check("map: a sign-out forgets the choice", gone == ["two/cam", 0, 0, None, 0], gone)
    for pattern in ("**/api/zones", "**/api/lines"):
        page.unroute(pattern)
    page.reload()
    page.wait_for_function("() => document.querySelector('#stats').children.length > 0")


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

    drawn = page.evaluate("""() => {
        const box = el("div"), days = ["2026-12-01", "2026-12-02"], day = { length_s: 86400, watched_s: 0, some_s: 0,
            not_watched_s: 86400, unknown_s: 0, state: "not_watched" };
        const draw = (days_, counts) => { bars(box, days.map((d, i) => [d, counts[i]]), () => {},
            { since: "2026-12-01T17:00:00Z", days: days_, changes: [] });
            return [box.querySelector(".axis").textContent, box.querySelector(".day").getAttribute("aria-label"),
                box.querySelectorAll(".missing").length]; };
        const seen = (s) => ({ length_s: s, watched_s: s, some_s: s, not_watched_s: 0, unknown_s: 0,
            state: "watched" });
        return [draw({ [days[0]]: day, [days[1]]: day }, [0, 0]),
            draw({ [days[0]]: seen(25200), [days[1]]: seen(86400) }, [0, 0])]; }""")
    check("activity: if no day is known, neither is the most in a day", drawn[0][0] == "most in a day: not known",
          drawn)
    check("activity: the first day says that only a part of it is counted, and is striped", drawn[1] == [
        "most in a day: 0", "2026-12-01: 0 arrivals. Only the time from 17:00 on is counted here. Open this day",
        1], drawn[1])
    drawn = page.evaluate("""() => {
        const cover = { sensors: [{ node_id: "n", sensor_id: "r" }], gaps: [{ from: "2026-12-01T01:05:00Z",
            to: "2026-12-01T22:55:00Z", sensors: [{ node_id: "n", sensor_id: "r" }] }] };
        const at = ["2026-12-01T01:00:00Z", "2026-12-01T23:00:00Z"], end = Date.parse("2026-12-01T23:01:00Z");
        const svg_ = line(at.map((t) => [t, -70]), end, cover)[1];
        return [svg_.querySelector("path").getAttribute("d").split("M").length - 1, svg_.getAttribute("aria-label"),
            waterfall(at.map((t) => [t, [-80, -70]]), end, cover).height]; }""")
    check("radio: two readings with an outage between them are not joined", drawn[0] == 2
          and drawn[1].endswith("with 1 gap without readings") and drawn[2] > 100, drawn)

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
    check("sign-in: a second one cannot be sent while one is under way",
          page.locator("#login button:not([type])").is_disabled())
    held[0].continue_()
    page.wait_for_selector("#whoname:not(:empty)")
    page.context.close()


NOT_STORED = "No arrivals are stored for the last 90 days."


def empty(page, shot) -> None:
    check("empty: every step but the simulated data is open, and the command makes a node's settings file",
          steps(page) == [False] * 5 + [True]
          and text(page, "#setupnext pre").startswith("python3 scripts/pi_deploy.py --node "),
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
          and text(page, "#setupnext pre") == "python3 scripts/pi_deploy.py sensor use cam camera "
                                              "--node node-a --host user@pi", text(page, "#setupnext"))
    shot("overview")
    tab(page, "Activity", "#anomalies td")
    check("simulated: one day of data is not ready to be judged, and is not called usual",
          text(page, "#anomalies td").startswith("Not ready yet"), text(page, "#anomalies td"))
    below_banners(page)
    quiet_form(page)
    alert_form(page)
    old_report(page)
    zone_editor(page)
    map_camera(page)
    admin_forms(page)
    late_answers(page)
    server_time(page)
    said_right(page)


def real(page, shot) -> None:
    check("real: retention and the simulated data are left, and there is no command for the first",
          steps(page) == [True, True, True, True, False, False] and page.locator("#setupnext pre").count() == 0,
          text(page, "#setupnext"))
    shot("overview")
    tab(page, "Radio", "#rfwatched li")
    said = lines(page, "#rfwatched")
    check("real: without a radio the Radio page does not speak of the camera, which works", said == [
        "Not known for any of this time.", "No sensor for this was known in all this time."], said)
    tab(page, "Activity", "#anomalies td")
    order = page.locator("section[data-tab=Activity] h2").all_text_contents()
    check("real: what is said of the 90 days does not stand above the last 24 hours",
          order.index("Last 24 hours") < order.index("Was it watching? Last 90 days")
          < order.index("Vehicle arrivals per day"), order)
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


def lines(page, selector: str) -> list[str]:
    return page.locator(f"{selector} li").all_inner_texts()


REMOVE = "#watchgone button"


def gaps(page, shot) -> None:
    said = lines(page, "#watchday")
    check("gaps: a camera that is not heard is named beside the figures", len(said) == 2
          and said[0].endswith("it is not known whether every camera was watching. The real number may be higher.")
          and said[1].startswith("Nothing heard from old-cam in all this time."), said)
    stats = text(page, "#stats")
    check("gaps: what was counted is shown, and Vehicles present says that it is not certain",
          "not certain: a camera is not reporting" in stats and "–Not" not in stats, stats)
    shot("overview")
    tab(page, "Activity", "#anomalies td")
    shot("activity")
    today = page.evaluate("() => dayIn(serverNow(), 'UTC')")

    def day(back: int):
        return page.locator(f"#arrivals .day[data-day='{page.evaluate('([d, n]) => addDays(d, n)', [today, -back])}']")

    labels = {back: day(back).get_attribute("aria-label") for back in (0, 3, 5, 8, 9, 15)}
    check("gaps: a day nobody watched is not known, and never 0",
          all("not known. Not watched for 24 h" in labels[b] and " 0 " not in labels[b] for b in (8, 9)), labels)
    check("gaps: a day with a gap has its count and says how much was missing",
          "4 arrivals. Not every camera was watching for 3 h 20 min" in labels[5], labels[5])
    check("gaps: a watched day has only its count", labels[15].endswith(": 4 arrivals. Open this day"), labels[15])
    check("gaps: today is counted so far, and a change is told", "so far" in labels[0] and "changed on this day" in
          labels[3], (labels[0], labels[3]))
    drawn = [[day(b).locator(f".{c}").count() for c in ("missing", "sofar")] for b in (0, 5, 8, 15)]
    check("gaps: the same is drawn: striped, outlined, neither", drawn == [[1, 1], [1, 0], [1, 0], [0, 0]], drawn)
    check("gaps: the two days without a count have a question mark, hidden from a screen reader",
          page.locator("#arrivals .ask[aria-hidden=true]").count() == 2
          and page.locator("#arrivals svg text").count() == 0)
    legend = text(page, "#arrivals .legend")
    check("gaps: the chart explains its marks in words", all(w in legend for w in (
        "Striped", "?:", "Outlined", "▼")), legend)
    weeks = page.locator("#weeks td[data-label=Watched]").all_inner_texts()
    check("gaps: each week says how much of it was watched, this one so far",
          len(weeks) >= 3 and weeks[0].endswith(", so far") and any("not by every camera" in w for w in weeks), weeks)
    zones = [" ".join(z.split()) for z in page.locator("#zones tr:not(.head)").all_inner_texts()]
    check("gaps: a quiet zone is listed too, with what was watched and what changed", len(zones) == 2
          and "redrawn on" in zones[0] and zones[1].startswith("Side 0")
          and all(" of 90 days" in z for z in zones), zones)
    cell = page.locator("#heatmap td.part").first.get_attribute("aria-label")
    check("gaps: an hour of the week that was not always watched is marked and says so",
          page.locator("#heatmap td.part").count() > 0 and ("watched for" in cell or "not known" in cell), cell)
    note = text(page, "#coverage")
    check("gaps: Unusual days names the days that were left out", re.search(r": \d+ \w+ to \d+ \w+\.", note), note)
    note = text(page, "#weathernote")
    check("gaps: the rain comparison says how many days it left out", re.search(
        r"0 days were compared, \d+ days were left out", note), note)

    silent = page.evaluate("(d) => addDays(d, -8)", today)
    page.evaluate("(d) => { location.hash = `#/history?day=${d}`; }", silent)
    page.wait_for_function("() => document.querySelector('#histwatched li')")
    said = lines(page, "#histwatched")
    check("gaps: a radio that came yesterday does not make a list from before it seem to have expired",
          "porch-cam sent no reports in all this time." in said and not any("no longer kept" in x for x in said), said)
    page.evaluate("(d) => { location.hash = `#/history?day=${d}&type=vision.vehicle.entered&zone=Drive`; }",
                  silent)
    page.wait_for_function("() => document.querySelector('#histwatched').textContent.includes('no camera')")
    said = lines(page, "#histwatched")
    check("gaps: an empty day in History does not read as a quiet one",
          "That does not mean that nothing happened." in text(page, "#histstatus")
          and "Not known: no camera was watching." in said and "porch-cam sent no reports in all this time." in said,
          (text(page, "#histstatus"), said))
    shot("history")
    files = {}
    for box in (True, False):
        page.set_checked("#histcover", box)
        with page.expect_download() as info:
            page.click("#histcsv")
        page.wait_for_function("() => document.querySelector('#histmsg').textContent.startsWith('Exported')")
        files[box] = (Path(info.value.path()).read_text().splitlines(), text(page, "#histmsg"))
    check("gaps: an empty export begins with rows that say nobody was watching, and the page counts them",
          sum(",coverage." in row for row in files[True][0]) == len(files[True][0]) - 1 >= 2
          and f"0 events, after {len(files[True][0]) - 1} rows that say" in files[True][1], files[True])
    check("gaps: with the box off it holds only events", len(files[False][0]) == 1
          and files[False][1].endswith(": 0 events."), files[False])
    tab(page, "Radio", "#rf path")
    path = page.locator("#rf path").first.get_attribute("d")
    check("gaps: five hours without a radio reading are a gap in the line", path.count("M") == 2
          and "with 1 gap" in page.locator("#rf svg").first.get_attribute("aria-label")
          and any("roof-sdr sent no reports" in x for x in lines(page, "#rfwatched")), lines(page, "#rfwatched"))
    shot("radio")
    alert_coverage(page)
    remove_camera(page)
    count_after_sign_out(page)


def alert_coverage(page) -> None:
    """The word for now and the coverage of the history, with a rule that waits for vehicles."""
    r = page.request.post(page.url.split("#")[0] + "api/alerts/rules", headers={"x-signalweave": "1"}, data={
        "kind": "activity", "type": "vision.vehicle.entered", "zone": None, "days": [0, 1, 2, 3, 4, 5, 6], "start": 0,
        "end": 0, "source": "all", "cooldown": 30, "enabled": True})
    assert r.ok, r.text()
    tab(page, "Overview", "#feed td")
    page.wait_for_function("() => document.querySelector('#alertcameras').textContent", timeout=15000)
    check("gaps: with an activity rule the alerts say that a camera may not be watching",
          "whether every camera is watching now, so a rule can miss something" in text(page, "#alertcameras")
          and "watching now" in text(page, "#alertsummary"), (text(page, "#alertcameras"), text(page, "#alertsummary")))
    said = page.evaluate("""() => {
        const was = [alertDue, alertState];
        const due = (id, type) => ({ rule: { ...alertState.rules[0], id, type }, match: {
            count: 1, simulated: 0, zones: [], latest: alertState.generated } });
        alertDue = [due("a", "vision.vehicle.entered"), due("b", "contact.state")];
        drawBanners();
        const out = [...document.querySelectorAll("#alertbanners .alertbanner")].map((n) => n.innerText);
        [alertDue, alertState] = was;
        drawBanners();
        return out; }""")
    more = "There may be more: it is not known whether every camera is watching now."
    check("gaps: a banner says so too, but not that of a door", len(said) == 2 and more in said[0]
          and "There may be more" not in said[1], said)
    page.click("#alertbox > summary")
    page.wait_for_selector("#alertpastwatched li")
    said = lines(page, "#alertpastwatched")
    check("gaps: the alert history says what was not watched", any("old-cam" in x for x in said), said)
    page.click("#alertbox > summary")


def count_after_sign_out(page) -> None:
    """The file is saved, and its rows are still being counted when somebody else signs in."""
    page.evaluate("() => { location.hash = '#/history'; }")
    page.wait_for_function("() => document.querySelector('#histstatus').textContent")
    page.evaluate("""() => { const real = countRows;
        countRows = async (...a) => { await new Promise((go) => { window.goOn = go; }); return real(...a); }; }""")
    with page.expect_download():
        page.click("#histcsv")
    page.wait_for_function("() => window.goOn")
    page.click("#logout")
    page.wait_for_selector("#login:visible")
    page.fill("input[name=username]", "viewer")
    page.fill("input[name=password]", PASSWORD)
    page.click("#login button")
    page.wait_for_function("() => document.querySelector('#whoname').textContent.includes('viewer')")
    page.evaluate("() => window.goOn()")
    page.wait_for_timeout(500)
    check("gaps: the next user is not told what was exported before", text(page, "#histmsg") == "",
          text(page, "#histmsg"))


def remove_camera(page) -> None:
    tab(page, "Overview", REMOVE)
    name = page.locator(REMOVE).get_attribute("aria-label")
    check("gaps: the camera that is silent for days, and no other, can be said to be removed",
          page.locator(REMOVE).count() == 1 and name == "This camera was removed: old-cam on shed", name)
    page.evaluate("() => document.querySelector('#watchgone input').focus()")
    page.evaluate("() => load('Overview')")
    page.wait_for_timeout(500)
    check("gaps: a refresh leaves the date and the focus alone",
          page.evaluate("() => document.activeElement.matches('#watchgone input')"))
    page.once("dialog", lambda d: d.dismiss())
    page.click(REMOVE)
    check("gaps: nothing is noted without a yes", text(page, "#watchmsg") == "" and page.locator(REMOVE).count() == 1)
    first = page.input_value("#watchgone input")
    held = hold(page, "**/api/range?**")
    page.evaluate("""(d) => { document.querySelector('#watchgone input').value = addDays(d, 1);
        utcTimes = true; }""", first)  # as when UTC is chosen and the form is not drawn again yet
    page.once("dialog", lambda d: d.accept())
    page.click(REMOVE)
    came(page, held)
    check("gaps: the day of a removal is one of the time zone in which it was chosen", "tz=UTC" not in
          held[0].request.url, held[0].request.url)
    held[0].abort()
    page.wait_for_function("() => document.querySelector('#watchmsg').textContent.startsWith('Not noted')")
    page.unroute("**/api/range?**")
    page.evaluate("() => { utcTimes = false; document.querySelector('#watchmsg').textContent = ''; }")
    page.evaluate("(d) => { document.querySelector('#watchgone input').value = addDays(d, 1); }", first)
    asked: list[str] = []
    page.once("dialog", lambda d: (asked.append(d.message), d.accept()))
    page.focus(REMOVE)
    page.keyboard.press("Enter")
    page.wait_for_function("() => document.querySelector('#watchgone').childElementCount === 0", timeout=15000)
    want = page.evaluate("(d) => sayDay(addDays(d, 1), dayIn(serverNow(), 'UTC'))", first)
    check("gaps: a camera can be said to be removed on a day, with the keyboard",
          text(page, "#watchmsg") == f"Noted: old-cam was removed on {want}." and "old-cam on shed" in asked[0],
          (asked, text(page, "#watchmsg")))
    check("gaps: the message has the focus that the button had",
          page.evaluate("() => document.activeElement.id") == "watchmsg")
    check("gaps: from then on nothing is missing without it",
          lines(page, "#watchday") == ["No gap over 15 minutes known."], lines(page, "#watchday"))
    check("gaps: Vehicles present is certain again", "not certain" not in text(page, "#stats"), text(page, "#stats"))


ZONES_READ = "The figures cover what this account may see. Changes to zones are shown to operators only."


def gaps_for_a_viewer(page) -> None:
    """Before the camera is removed. The words must not depend on what is kept from the viewer."""
    whole = []
    for name, ready in (("Overview", "#feed td"), ("Activity", "#anomalies td"),
                        ("History", "#histstatus:not(:empty)")):
        tab(page, name, ready)
        page.wait_for_timeout(300)
        shown = page.inner_text("main")
        whole.append(shown)
        check(f"viewer: {name} always says that zone changes are for operators only", ZONES_READ in shown)
    said = " ".join(whole)
    check("viewer: no zone change, and no way to remove a camera", "redrawn" not in said and "Side" not in said
          and "This camera was removed" not in said and page.locator("#zones th").count() == 2,
          page.locator("#zones th").all_inner_texts())
    check("viewer: a camera that is no longer shown is not known", "nothing was heard from old-cam for days" in said)


def limited_accounts(browser, url: str) -> None:
    """They have three views of what they were given, and a line that says why there is no more. Nothing else is asked
    of the server."""
    for name, says in (("guest", "You see 1 place: Drive. Other parts of this site are not shown."),
                       ("guest-two", "You see 1 place: Drive. Other parts of this site are not shown. You were given "
                                     "2 places; 1 cannot be shown now. Ask an admin."),
                       ("guest-none", "No place has been given to this account yet. Ask an admin.")):
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        refused: list[str] = []
        page.on("response", lambda r, refused=refused: r.status == 403 and refused.append(f"{r.status} {r.url}"))
        page.on("pageerror", lambda e, refused=refused: refused.append(str(e)))
        sign_in(page, url, name)
        page.wait_for_selector("#stats .card")
        check(f"{name}: is told what it sees", text(page, "#placesnote") == says, text(page, "#placesnote"))
        shown = page.locator("#tabs button:visible").all_inner_texts()
        check(f"{name}: has the three views and nothing else", shown == ["Overview", "Activity", "History"], shown)
        page.evaluate("location.hash = '#/radio'")
        page.wait_for_timeout(300)
        views = page.locator("section[data-tab]:visible").evaluate_all("s => s.map((x) => x.dataset.tab)")
        check(f"{name}: the address of another view shows the Overview", views == ["Overview"], views)
        banner = page.locator("#simbanner")
        check(f"{name}: a banner says something about its places, or is not there", not banner.is_visible()
              or "your places" in banner.inner_text() and name != "guest-none", banner.inner_text())
        check(f"{name}: is told that changes to zones are for operators", all(
            t.endswith("Changes to zones are shown to operators only.")
            for t in page.locator(".viewersread").all_text_contents()))
        heads = [h.split("\n")[0] for h in page.locator("section[data-tab=Overview] h2:visible").all_inner_texts()]
        check(f"{name}: no card about the site on the Overview",
              [h for h in heads if h != "Lines today"] == ["Was it watching? Last 24 hours", "Recent events"], heads)
        stats = page.inner_text("#stats")
        check(f"{name}: the figures of its places, and no count of sensors", "Arrivals, last 24 h" in stats
              and "Sensors" not in stats, stats)
        rows = page.locator("#feed td[data-label=Zone], #feed tr td:nth-child(3)").all_inner_texts()
        check(f"{name}: the events of its places", set(rows) == (set() if name == "guest-none" else {"Drive"}), rows)
        told = {"Overview": page.inner_text("main")}
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"{name}: the Overview fits a phone", over <= 0, over)
        if os.environ.get("SW_SHOTS"):
            page.screenshot(path=f"{os.environ['SW_SHOTS']}/state-{name}-overview.png", full_page=True)
        tab(page, "Activity", "#digest li")
        heads = [h.split("\n")[0] for h in page.locator("section[data-tab=Activity] h2:visible").all_inner_texts()]
        check(f"{name}: no weather among the figures", "Report" in heads and "Rain and arrivals" not in heads, heads)
        told["Activity"] = page.inner_text("main")
        for view, words in told.items():
            words = words.replace("Other parts of this site are not shown.", "")
            check(f"{name}: {view}: nothing is called the site's", not re.search(r"\bsite\b|whole server", words),
                  re.findall(r".*\bsite\b.*", words))
            check(f"{name}: {view}: no name that it was not given", not any(
                word in words for word in ("Side", "old-cam", "roof-sdr", "shed", "null", "undefined", "NaN")), words)
        if name != "guest":
            why = "a place that you were given cannot be shown now" if name == "guest-two" else "Not known whether"
            whole = " ".join(told.values())
            check(f"{name}: what is not known is not called 0 or complete", why in whole
                  and "No gap over 15 minutes" not in whole and not re.search(r"\n0\b", stats), stats)
            days = page.locator("#arrivals .day").evaluate_all("d => d.map((x) => [x.dataset.count, x.ariaLabel])")
            check(f"{name}: a day without an arrival is not known", all(
                count != "0" and (count != "null" or "not known" in label) for count, label in days), days[:3])
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"{name}: the Activity fits a phone", over <= 0, over)
        if os.environ.get("SW_SHOTS"):
            page.screenshot(path=f"{os.environ['SW_SHOTS']}/state-{name}-activity.png", full_page=True)
        if name == "guest":
            def nobody_now(route):
                got = route.fetch()
                route.fulfill(response=got, json={**got.json(), "vehicles_present": None})
            page.route("**/api/summary?*", nobody_now)
            tab(page, "Overview", "#stats .card")
            page.wait_for_function("() => /Vehicles present/.test(document.querySelector('#stats').innerText)"
                                   " && /to be watching now/.test(document.querySelector('#stats').innerText)")
            stats = page.inner_text("#stats")
            check("guest: who is there is not known while nobody watches", re.search(
                r"Vehicles present\s+–|–\s+Vehicles present", stats) and "null" not in stats, stats)
            page.unroute("**/api/summary?*")
            tab(page, "Activity", "#digest li")
        with page.expect_download() as file:
            page.click("#reportform button")
        report = Path(file.value.path()).read_text()
        check(f"{name}: the report is about its places", ",places," in report and "Side" not in report
              and ",limited," not in report, report[:300])
        tab(page, "History", "#histstatus:not(:empty)")
        page.click("#histprev")
        page.wait_for_function("() => !document.querySelector('#histprev').disabled")
        page.wait_for_selector("#histstatus:not(:empty)")
        said = page.inner_text("main")
        check(f"{name}: no other zone, camera or radio on the page", not any(
            word in said for word in ("Side", "old-cam", "roof-sdr", "shed")))
        rows = page.locator("#histrows td.stack, #histrows [role=row]").count()
        check(f"{name}: {'lists nothing' if name == 'guest-none' else 'lists what its place saw'}",
              (rows == 0) == (name == "guest-none"), rows)
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"{name}: fits a phone", over <= 0, over)
        page.evaluate("""() => { window.said = 0;
            new MutationObserver((all) => { window.said += all.length; }).observe(
                document.querySelector("#placesnote"), { childList: true, characterData: true, subtree: true }); }""")
        page.evaluate("refreshFirstRun()")  # what runs every minute
        page.wait_for_timeout(300)
        check(f"{name}: a screen reader is not told the same again", page.evaluate("window.said") == 0)
        check(f"{name}: asks for nothing that is refused", not refused, refused or "")
        if os.environ.get("SW_SHOTS"):
            page.screenshot(path=f"{os.environ['SW_SHOTS']}/state-{name}.png")
        tab(page, "Overview", "#stats .card")
        page.click("#logout")
        page.wait_for_selector("#login:visible")
        check(f"{name}: the line goes with the sign-out", text(page, "#placesnote") == "")
        if name == "guest":  # in the same tab, without a reload
            sign_in_again(page, "viewer")
            check("limited: the next account has all its views and no such line",
                  page.locator("#placesnote").is_hidden() and page.locator("#tabs button:visible").count() == 4)
            page.wait_for_selector("#sensors td")
            check("limited: and the cards about the site",
                  page.locator("#attentioncard").is_visible() and "whole site" in page.evaluate(
                      "document.querySelector('#reportcard').textContent"))
        page.context.close()
    context = browser.new_context()  # two tabs, and somebody else signs in in the second
    page, other = context.new_page(), context.new_page()
    sign_in(page, url, "guest")
    page.wait_for_selector("#stats .card")
    context.clear_cookies()
    sign_in(other, url, "admin")
    page.evaluate("refreshFirstRun()")
    page.wait_for_function("() => document.querySelector('#whoname').textContent === 'admin (admin)'")
    check("limited: a page whose session is another person's now starts anew",
          page.locator("#placesnote").is_hidden() and page.locator("#tabs button:visible").count() > 1)
    context.close()
    page = browser.new_context().new_page()
    sign_in(page, url, "admin")
    tab(page, "Admin", "#accounts td")
    said = page.locator("#accounts").inner_text()
    check("admin: the account list says who cannot sign in", said.count('Cannot sign in: "Places..."') == 1, said)
    check("admin: the account list says who is limited",
          "viewer, 1 place" in said and "viewer, 2 places" in said and "viewer, no places" in said, said)
    page.click("[aria-label='Places of guest-shut']")
    page.wait_for_selector("#stepplaces:not([hidden])")
    said = page.locator("#stepplaces").inner_text()
    check("admin: a shut account says why, and what to do", "Nobody can sign in as guest-shut" in said
          and "`add guest-shut`" in said and page.locator("#placeslift").is_visible(), said)
    page.click("#stepclose")
    page.click("[aria-label='Places of guest-two']")
    page.wait_for_selector("#stepplaces:not([hidden])")
    said = page.locator("#stepplaces").inner_text()
    check("admin: a place that is not there now is marked", "Pool not there now" in said
          and page.locator("#placeslist input:checked").count() == 2, said)
    page.click("#stepclose")
    page.context.close()


def sign_in_again(page, name: str) -> None:
    page.fill("input[name=username]", name)
    page.fill("input[name=password]", PASSWORD)
    page.click("#login button")
    page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')")


def gaps_fit_a_phone(browser, url: str) -> None:
    page = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark").new_page()
    sign_in(page, url, "admin")
    for name, ready in (("Overview", REMOVE), ("Activity", "#anomalies td"), ("History", "#histwatched li"),
                        ("Radio", "#rf path")):
        tab(page, name, ready)
        over = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        check(f"phone: {name} fits with its sentences", over <= 0, over)
    page.context.close()


def dark(page, shot) -> None:
    stats = page.locator("#stats .card").all_inner_texts()
    check("dark: with a camera that only reported a fault, no 0 is shown",
          all("–" in stats[i] and "Not known: no camera was watching." in stats[i] for i in (1, 2)), stats)
    said = lines(page, "#watchday")
    check("dark: the reason is told", said[:2] == ["Not known: no camera was watching.",
          "porch-cam reported a fault in all this time. Counts from then may be missing."], said)
    check("dark: a camera that still reports cannot be said to be removed", page.locator(REMOVE).count() == 0)
    check("dark: an empty list of events is not called quiet",
          "not every camera is known to have been watching" in page.evaluate("""async () => {
              const real = api; let out;
              api = (path, o) => (path.startsWith("/api/events?") ? Promise.resolve([]) : real(path, o));
              try { await TABS.Overview(); out = $("#feed").textContent; } finally { api = real; }
              return out; }"""))
    shot("overview")
    tab(page, "Activity", "#anomalies td")
    label = page.locator("#arrivals .day").last.get_attribute("aria-label")
    check("dark: today is not known", ": not known. Not watched" in label, label)
    shot("activity")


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


def count(browser, url: str, db: str, python: str, shots: str | None) -> None:
    """A whole count check on a phone: start, tap fast, with the thumb and the keyboard, through a lost connection."""
    context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                                  device_scale_factor=2)
    page, asked, errors = context.new_page(), [], []
    page.on("request", lambda r: asked.append(r.url[len(url):]))
    page.on("pageerror", lambda e: errors.append(str(e)))
    sign_in(page, url, "admin")
    page.wait_for_selector("#countplace option", state="attached")

    def shot(name: str) -> None:
        if shots:
            page.screenshot(path=f"{shots}/state-count-{name}.png")

    def tapped(n: int) -> bool:
        try:
            page.wait_for_function("(t) => document.querySelector('.tallycount')?.textContent === t", arg=f"{n} tapped",
                                   timeout=2000)
        except Exception:  # noqa: BLE001 - the check below says what it was
            return False
        return True

    def begin() -> None:
        page.locator("#countstart").scroll_into_view_if_needed()
        page.tap("#countstart")
        page.wait_for_selector(".tallytap")

    check("count: the card fits a phone", page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0)
    page.locator("#countbox").scroll_into_view_if_needed()
    shot("card")
    places = page.locator("#countplace option").all_inner_texts()
    check("count: each zone of each camera can be chosen", sorted(places) == ["Drive (porch/porch-cam)",
          "Walkway (porch/porch-cam)"], places)
    page.select_option("#countplace", label="Walkway (porch/porch-cam)")
    page.evaluate("() => { window.slow = api; }")  # requests that were asked for just before the start
    page.route("**/api/alerts", lambda r: (page.wait_for_timeout(300), r.continue_()))
    late = """() => { window.said = "nothing"; api("/api/alerts").then(() => { said = "handed out"; },
        (e) => { said = e.constructor.name; }); }"""
    page.evaluate(late)
    begin()
    page.wait_for_timeout(1000)
    check("count: an answer that was on its way at the start is not handed out",
          page.evaluate("said") == "nothing", page.evaluate("said"))
    page.unroute("**/api/alerts")
    asked.clear()
    boxes = {n: page.locator(n).bounding_box() for n in (".tallytap", ".tallyrow button >> nth=0",
                                                         ".tallyrow button >> nth=1")}
    low = [b["y"] + b["height"] / 2 > 844 / 2 and b["height"] >= 48 and b["x"] >= 0 and b["x"] + b["width"] <= 390
           and b["y"] + b["height"] <= 844 for b in boxes.values()]
    check("count: every button is large, whole and in the lower half, for a thumb", all(low), boxes)
    check("count: fast taps cannot zoom the page", page.evaluate("""() => [
        ...document.querySelectorAll("dialog.tally, dialog.tally *")].every(
            (n) => getComputedStyle(n).touchAction === "manipulation")"""))
    for _ in range(6):
        page.touchscreen.tap(195, boxes[".tallytap"]["y"] + 40)
    check("count: six fast taps are six, and the page is not zoomed",
          tapped(6) and page.evaluate("visualViewport.scale") == 1, page.inner_text(".tallycount"))
    page.tap(".tallyrow button:text-is('Undo last')")
    check("count: the last tap can be undone", tapped(5), page.inner_text(".tallycount"))
    page.keyboard.press("Space")
    page.keyboard.press("Enter")
    check("count: the keyboard taps on, also right after Undo", tapped(7), page.inner_text(".tallycount"))
    page.keyboard.down("Enter")
    for _ in range(4):
        page.keyboard.down("Enter")  # repeats while it is held
    page.keyboard.up("Enter")
    check("count: a key that is held down is one tap", tapped(8), page.inner_text(".tallycount"))
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    check("count: Escape does not end it", page.locator(".tallytap").is_visible())
    page.route("**/api/countchecks/*/taps", lambda r: r.abort())
    page.wait_for_function("() => document.querySelector('.tallysaid').textContent.includes('No connection')",
                           timeout=15000)
    page.tap(".tallytap")
    check("count: without a connection it goes on and says so", tapped(9))
    shot("tapping")
    page.unroute("**/api/countchecks/*/taps")
    with page.expect_response(lambda r: r.url.endswith("/taps") and r.ok, timeout=15000) as got:
        pass
    check("count: what was tapped meanwhile is sent again", got.value.json() == {
        "state": "running", "taken": True, "passes": 9}, got.value.text())
    page.wait_for_timeout(11000)  # longer than the overview and the alerts wait between two requests
    others = sorted({a for a in asked if not a.startswith("/api/countchecks/")})
    check("count: until it is stopped the page asks for nothing else", not others, others)
    page.tap(".tallyrow button:text-is('Stop')")
    page.wait_for_selector(".tally", state="detached")
    check("count: stopping says how many were tapped, and the button has the focus again",
          text(page, "#countmsg").startswith("Stopped with 9 passes.")
          and page.evaluate("document.activeElement.id") == "countstart", text(page, "#countmsg"))
    check("count: and it is handed out once the tapping is over", page.evaluate("said") == "handed out",
          page.evaluate("said"))
    page.wait_for_function("() => /9 passes tapped. Waiting/.test(document.querySelector('#countlist').textContent)")
    done = subprocess.run([python, __file__, "--counted", db], check=True, capture_output=True, text=True)
    taps = json.loads(done.stdout)["taps"]
    stored = [taps[n] for n in sorted(taps, key=int) if taps[n] is not None]
    check("count: the server had each tap once, in order", len(stored) == 9 and stored == sorted(stored), stored)
    page.evaluate("() => load('Overview')")
    page.wait_for_function("() => /passes counted/.test(document.querySelector('#countlist').textContent)")
    said = text(page, "#countlist")
    check("count: the result is a number of passes, for one place and time", "8 of 9 passes counted, 1 missed" in said
          and "Too few passes for a range" in said and "One place, one time" in said and "%" not in said
          and "people in Walkway" in said, said)
    check("count: the views go on afterwards", any(a.startswith("/api/alerts") for a in asked)
          and any(a.startswith("/api/summary") for a in asked))
    page.locator("#countbox").scroll_into_view_if_needed()
    shot("result")
    check("count: the card with a result fits a phone",
          page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0)

    begin()
    page.tap(".tallytap")
    with page.expect_response("**/api/countchecks/*/stop") as got:
        page.evaluate("""() => { Object.defineProperty(document, "hidden", { value: true, configurable: true });
            document.dispatchEvent(new Event("visibilitychange")); delete document.hidden; }""")
    check("count: leaving the page ends it, with its last taps", got.value.json() == {
        "state": "settling", "taken": True, "passes": 1} and page.locator(".tally").count() == 0, got.value.text())
    check("count: and says so", "ended when you left" in text(page, "#countmsg"), text(page, "#countmsg"))

    begin()
    page.reload()
    page.wait_for_selector("#countlist .countcheck", state="attached")
    check("count: a reload ends it as well", "Running" not in text(page, "#countlist"), text(page, "#countlist")[:300])

    page.select_option("#countplace", label="Drive (porch/porch-cam)")
    begin()
    newest = get(page, "api/countchecks")["checks"][0]["id"]
    page.request.delete(f"{url}/api/countchecks/{newest}", headers={"x-signalweave": "1"})
    page.wait_for_selector(".tally", state="detached", timeout=15000)
    check("count: one that somebody deleted meanwhile is over, and the page says why",
          text(page, "#countmsg") == "This count check was deleted.", text(page, "#countmsg"))
    n = page.locator("#countlist .countcheck").count()
    page.once("dialog", lambda d: d.accept())
    page.locator("#countlist button:text-is('Delete')").first.click()
    page.wait_for_function("(n) => document.querySelectorAll('#countlist .countcheck').length === n", arg=n - 1)
    check("count: a check can be deleted", True)

    page.route("**/api/countchecks", lambda r: (page.wait_for_timeout(2300) if r.request.method == "POST" else None,
                                                r.continue_()))
    page.tap("#countstart")
    page.wait_for_function("() => /too slow/.test(document.querySelector('#countmsg').textContent)", timeout=15000)
    page.unroute("**/api/countchecks")
    check("count: over a slow connection nothing is started", page.locator(".tally").count() == 0
          and all(c["state"] != "running" for c in get(page, "api/countchecks")["checks"]))

    # work that was begun before or during the start goes on
    starts: list = []
    page.route("**/api/countchecks", lambda r: starts.append(r) if r.request.method == "POST" else r.continue_())
    page.tap("#countstart")
    came(page, starts)
    page.click("nav button:text-is('History')")
    try:
        page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')",
                               timeout=4000)
    except Exception:  # noqa: BLE001 - the check below says what it was
        pass
    check("count: another view can be opened while a slow start is under way",
          text(page, "#loadedat").startswith("Updated "), text(page, "#loadedat"))
    page.wait_for_timeout(2300)
    starts[0].continue_()
    page.wait_for_function("() => /too slow/.test(document.querySelector('#countmsg').textContent)", timeout=15000)

    reports: list = []
    page.route("**/api/report?*", lambda r: reports.append(r))
    page.click("nav button:text-is('Activity')")
    page.wait_for_function("() => document.querySelector('#reportform').since.value")
    page.tap("#reportform button")
    came(page, reports)
    page.click("nav button:text-is('Overview')")
    page.tap("#countstart")
    came(page, starts, 2)
    starts[1].continue_()
    page.wait_for_selector(".tallytap")
    reports[0].continue_()
    page.wait_for_timeout(700)
    during = text(page, "#reportmsg")
    try:
        with page.expect_download(timeout=5000) as file:
            page.tap(".tallyrow button:text-is('Stop')")
        name = file.value.suggested_filename
    except Exception as e:  # noqa: BLE001 - the check below says what it was
        name = type(e).__name__
    check("count: a report that arrives during a check is saved after it", during == "Making the report…"
          and name.endswith(".csv") and text(page, "#reportmsg").startswith("Saved "),
          (during, name, text(page, "#reportmsg")))
    page.unroute("**/api/countchecks")
    page.unroute("**/api/report?*")

    # the same, and the request that takes it back is never answered
    held = []
    page.route("**/api/countchecks", lambda r: (page.wait_for_timeout(2300) if r.request.method == "POST" else None,
                                                r.continue_()))
    page.route("**/api/countchecks/*", lambda r: held.append(r) if r.request.method == "DELETE" else r.fallback())
    page.tap("#countstart")
    try:
        page.wait_for_function("() => /too slow/.test(document.querySelector('#countmsg').textContent)", timeout=12000)
    except Exception:  # noqa: BLE001 - the check below says what it was
        pass
    check("count: a server that goes silent after the start does not keep the page waiting", held
          and "too slow" in text(page, "#countmsg") and page.locator("#countstart").is_enabled()
          and page.evaluate("() => !countHides('/api/alerts')"), text(page, "#countmsg"))
    page.unroute("**/api/countchecks")
    page.unroute("**/api/countchecks/*")
    for c in get(page, "api/countchecks")["checks"]:
        page.request.delete(f"{url}/api/countchecks/{c['id']}", headers={"x-signalweave": "1"})
    page.reload()
    page.wait_for_selector("#countplace option", state="attached")

    begin()
    page.tap(".tallytap")
    tapped(1)
    page.wait_for_timeout(500)
    stops: list = []
    page.route("**/api/countchecks/*/stop", lambda r: stops.append(r))
    page.tap(".tallyrow button:text-is('Stop')")
    came(page, stops)
    page.wait_for_timeout(2500)
    page.evaluate("""() => { Object.defineProperty(document, "hidden", { value: true, configurable: true });
        document.dispatchEvent(new Event("visibilitychange")); delete document.hidden; }""")
    came(page, stops, 2)
    ends = [r.request.post_data_json.get("end_ms") for r in stops]
    check("count: leaving the page after Stop does not move the end", ends[0] is not None and ends[0] == ends[1], ends)
    stops[1].continue_()
    page.unroute("**/api/countchecks/*/stop")

    begin()
    page.request.post(f"{url}/api/logout", headers={"x-signalweave": "1"})  # signed out in another tab
    page.wait_for_selector("#login:not([hidden])", timeout=15000)
    check("count: with the session the tapping page goes too", page.locator(".tally").count() == 0
          and "".join(text(page, s) for s in ("#countlist", "#countmsg", "#countplace")) == "")
    for role, card in (("operator", True), ("viewer", False)):
        other = browser.new_context().new_page()
        sign_in(other, url, role)
        other.wait_for_timeout(700)
        check(f"count: {role}: " + ("reads the results and can start nothing" if card else "sees nothing of it"),
              other.locator("#countbox").is_visible() == card and other.locator("#counttools").is_hidden()
              and other.locator("#countlist button").count() == 0)
        other.context.close()
    check("count: no script errors on the phone", not errors, errors or "")
    context.close()


def fusion(page, shot):
    from datetime import datetime, timedelta, timezone

    day = (datetime.now(timezone.utc) - timedelta(hours=2)).date().isoformat()
    page.get_by_role("button", name="Patterns", exact=True).click()
    page.wait_for_selector("#patternsout .trend")
    check("Three synthetic days", page.locator("#patternsout .trend").count() == 3)
    shot("patterns")
    page.select_option("#patternsform [name=group]", "node")
    page.select_option("#patternsform [name=category]", "appearance")
    page.click("#patternsform button")
    page.wait_for_selector("#patternsout .trend strong:text-is('mobile-01')")
    check("Filter by appearance", "wifi_mac selector" not in text(page, "#patternsout"))
    with page.expect_download() as download:
        page.click("#patternsout a:text-is('Export CSV')")
    check("Aggregate export", "gps_node_hours" in download.value.path().read_text())
    page.get_by_role("button", name="Tactical", exact=True).click()
    with page.expect_popup() as rehearsal:
        page.get_by_role("link", name="Open simulation in a new tab").click()
    demo = rehearsal.value
    comparison = demo.locator("main h1")
    comparison.wait_for()
    check("Dashboard rehearsal loads", comparison.text_content() == "Stopped")
    demo.close()
    page.fill("#tacticalform [name=end]", day)
    page.click("#tacticalform button")
    page.wait_for_selector("#tacticalout summary:text-is('Evidence timeline · UTC')")
    for word in ("same person", "same vehicle", "cannot establish", "no_fix"):
        check(word, word in text(page, "#tacticalout"))
    page.set_viewport_size({"width": 390, "height": 850})
    page.locator("#tacticalout summary").last.click()
    check("Mobile review fits", page.evaluate("document.body.scrollWidth <= innerWidth"))
    shot("tactical")
    page.get_by_role("button", name="Compare the last seven days").click()
    page.wait_for_selector("#patternsout .trend")
    check("Preserved day", page.input_value("#patternsform [name=end]") == day)


def main() -> int:
    from playwright.sync_api import sync_playwright

    python, shots = os.environ.get("SW_CORE_PYTHON", sys.executable), os.environ.get("SW_SHOTS")
    with tempfile.TemporaryDirectory(prefix="sw-states-") as tmp, sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("SW_CHROMIUM") or None)
        for kind in sys.argv[1:] or KINDS:
            db, port = str(Path(tmp) / f"{kind}.db"), free_port()
            subprocess.run([python, __file__, "--seed", kind, db], check=True)
            url = f"http://127.0.0.1:{port}"
            server = subprocess.Popen(
                [python, "-m", "signalweave_api.main"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, "SW_DB_PATH": db, "SW_AUTH_DB": db + ".auth", "SW_API_PORT": str(port),
                     "SW_PROFILE": "lab" if kind == "fusion" else "production",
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

                if kind == "gaps":  # first, because it ends with the camera removed
                    other = browser.new_context().new_page()
                    sign_in(other, url, "viewer")
                    gaps_for_a_viewer(other)
                    gaps_fit_a_phone(browser, url)
                    limited_accounts(browser, url)
                if kind == "count":
                    count(browser, url, db, python, shots)
                else:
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
    elif sys.argv[1:2] == ["--counted"]:
        counted(sys.argv[2])
    else:
        sys.exit(main())
