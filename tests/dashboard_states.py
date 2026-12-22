"""Browser test of the dashboard on a new, a simulated and a real install. Not collected by pytest: it needs Playwright.

    python tests/dashboard_states.py

It makes its own databases in a temporary directory and serves each on a port of this machine, so it needs no running
server and touches no data. All of it is made up: the events of the "real" install are marked as real because that is
what the page has to tell apart. Playwright may live in another environment than the project: SW_CORE_PYTHON names the
Python that has the project (default: this one). SW_CHROMIUM picks a browser binary, SW_SHOTS a directory for
screenshots.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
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

        def put(at, event_type, metadata, zone=None):
            n[0] += 1
            e = make_event(sensor_id="porch-cam", node_id="porch", event_type=event_type, when=at, adapter="camera",
                           synthetic=False, event_id=f"states-{n[0]:08d}", metadata=metadata, zone=zone)
            assert core.ingest(json.dumps(e.to_dict()), at) == "accepted"

        noon = now.replace(hour=0, minute=0, second=0)
        for back in range(DAYS, 0, -1):  # the same three arrivals on every past day: nothing unusual
            for i in range(3):
                at = noon - timedelta(days=back) + timedelta(hours=10 + i)
                put(at, "vision.vehicle.entered", {"track_id": f"t{back}x{i}", "category": "car"}, "Drive")
        start = now - timedelta(minutes=5)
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


def real(page, shot) -> None:
    check("real: only the retention is left to choose, and there is no command for it",
          steps(page) == [True, True, True, True, False, True] and page.locator("#setupnext pre").count() == 0,
          text(page, "#setupnext"))
    shot("overview")
    tab(page, "Activity", "#anomalies td")
    said = text(page, "#anomalies td")
    check("real: enough days and none unusual says so with the number of days",
          said.startswith("Nothing unusual in the ") and "judged so far" in said, said)
    page.click("#tabs button:text-is('Overview')")
    page.click("#setupnext button")
    page.wait_for_function("() => document.querySelector('#levelpick').options.length === 3")
    check("real: the checklist's button opens the place where retention is chosen, and saves nothing itself",
          page.locator("section[data-tab=Admin]").is_visible()
          and page.request.get(page.url.split("#")[0] + "api/setup").json()["complete"] is False)
    page.select_option("#levelpick", "standard")
    page.click("#levelform button")
    page.wait_for_function("() => document.querySelector('#levelmsg').textContent.includes('is saved')")
    page.click("#tabs button:text-is('Overview')")
    page.wait_for_function("() => document.querySelector('#setupcard').hidden", timeout=15000)
    check("real: the finished checklist goes away", page.locator("#setupcard").is_hidden())
    shot("overview-complete")
    page.reload()
    page.wait_for_function("() => document.querySelector('#loadedat').textContent.startsWith('Updated ')")
    page.wait_for_timeout(300)
    check("real: it stays away after a reload", page.locator("#setupcard").is_hidden())


# how the focused control is drawn: a day of the chart draws it on its bar, a date field on the part that is edited (by
# the browser itself). And the form controls on the page that have no name.
FOCUS = """() => { const n = document.activeElement, s = getComputedStyle(n);
  if (n.matches(".day")) return [n.tagName, "bar", parseFloat(getComputedStyle(n.querySelector(".hit")).strokeWidth)];
  if (n.matches("input[type=date], input[type=time]")) return [n.tagName, "native", 1];
  return [n.tagName, s.outlineStyle, parseFloat(s.outlineWidth)]; }"""
UNNAMED = """() => [...document.querySelectorAll("button, input, select")].filter((n) => n.checkVisibility())
  .filter((n) => !n.labels?.length && !n.getAttribute("aria-label") && !n.textContent.trim())
  .map((n) => n.outerHTML.slice(0, 90))"""


def keyboard(browser, url: str) -> None:
    """Every control has a name and shows the keyboard's focus, in light and in dark mode."""
    for scheme in ("light", "dark"):
        page = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme=scheme).new_page()
        sign_in(page, url, "admin")
        unnamed, faint, seen = [], [], 0
        for name, ready in (("Overview", "#feed td"), ("Activity", "#anomalies td"), ("History", "#histstatus"),
                            ("Admin", "#audit td")):
            tab(page, name, ready)
            page.wait_for_timeout(200)
            unnamed += page.evaluate(UNNAMED)
            page.evaluate("() => document.activeElement.blur()")
            for _ in range(25):
                page.keyboard.press("Tab")
                tag, style, width = page.evaluate(FOCUS)
                if tag == "BODY":
                    break
                seen += 1
                if style == "none" or width < 1:
                    faint.append((name, tag, style, width))
        check(f"{scheme}: every control has a name", not unnamed, unnamed)
        check(f"{scheme}: the keyboard's focus is drawn on every control it reaches", seen > 40 and not faint,
              (seen, faint[:3]))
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
                    for role in ("operator", "viewer"):
                        other = browser.new_context().new_page()
                        asked: list[str] = []
                        other.on("request", lambda r, asked=asked: asked.append(r.url))
                        sign_in(other, url, role)
                        check(f"{role}: no checklist, and it is not asked for", other.locator("#setupcard").is_hidden()
                              and not any("/api/setup" in a for a in asked))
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
