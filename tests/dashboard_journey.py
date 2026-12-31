"""Run only on a disposable dashboard_states simulated server with an admin-bound journal."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from dashboard_states import PASSWORD, came, free_port, hold, seed, sign_in, tab
from playwright.sync_api import expect, sync_playwright
from signalweave_analytics.journey import Journey
from signalweave_api import journeys
from signalweave_api.auth import AuthStore
from signalweave_api.journey_gps import record
from signalweave_events import format_ts


def check_gps(page, url):
    """Use only a disposable private journal shared with this local test server."""
    now = datetime.now(timezone.utc)
    with journeys.transaction(Path(os.environ["SW_JOURNEY_DB"]), now) as db:
        for action, age in (("start", 200), ("mark", 190), ("mark", 30), ("end", 10)):
            command = dict(action=action, id=str(uuid4()))
            if action in journeys.CONTROLS:
                command["revision"] = journeys._current(db)[0]
            journeys.apply(db, now - timedelta(seconds=age), command)
        for segment, age in ((1, 190), (2, 30)):
            record(db, Journey(segment=segment, mode="stopped"), now - timedelta(seconds=age), False)
    page.reload()
    tab(page, "Journey", "#journeybuttons button")
    expect(page.locator("#journeyrows")).to_contain_text("concerns marked in different segments")
    expect(page.locator("#journeycoverage li")).to_have_count(2)
    if os.getenv("BB_THREAD_STORAGE"):
        page.screenshot(path=os.environ["BB_THREAD_STORAGE"] + "/gps-journal.png", full_page=True)


def check_mark_retry(page):
    """A poll must preserve focus, and losing the receipt must not create a second mark."""
    mark = page.locator("#journeybuttons").get_by_role("button", name="Mark incident", exact=True)
    rows = page.locator("#journeyrows li")
    retry = page.locator("#journeyretry")
    discard = page.locator("#journeydiscard")
    expect(retry).to_be_hidden()
    mark.focus()
    page.evaluate("() => load('Journey')")
    expect(mark).to_be_focused()
    before = rows.count()
    path = "**/api/journey"
    held = hold(page, path, "POST")
    try:
        page.keyboard.press("Space")
        came(page, held)
        # Trigger the same refresh as the timer while the write is in flight.
        unchanged = page.evaluate("""async () => {
            const before = loadState('Journey').at;
            await load('Journey');
            return loadState('Journey').at === before;
        }""")
        assert unchanged, "A skipped poll advanced the journal's last successful load time"
        receipt = held[0].fetch()
        assert receipt.ok and receipt.json()["saved"] == 1
        held[0].abort()
        expect(retry).to_be_visible()
        expect(discard).to_be_visible()
        retry.click()
        came(page, held, 2)
        assert held[1].request.post_data_json == held[0].request.post_data_json
        held[1].continue_()
        expect(page.locator("#journeymessage")).to_have_text("Already saved in your private journal.")
        expect(rows).to_have_count(before + 1)
        expect(retry).to_be_hidden()
        expect(discard).to_be_hidden()

        # A separate write that never reaches the journal can be explicitly abandoned.
        mark.click()
        came(page, held, 3)
        assert held[2].request.post_data_json["id"] != held[0].request.post_data_json["id"]
        held[2].abort()
        discard.click()
        expect(retry).to_be_hidden()
        expect(mark).to_be_enabled()
        page.evaluate("() => load('Journey')")
        expect(rows).to_have_count(before + 1)
        mark.click()
        came(page, held, 4)
        held[3].fulfill(status=404, json={"detail": "Private journal unavailable."})
        expect(page.locator("#journeymessage")).to_contain_text("Save refused")
        expect(rows).to_have_count(0)
        expect(retry).to_be_hidden()
    finally:
        page.unroute(path)


def run(page, url):
    sign_in(page, url, "admin")
    tab(page, "Journey", "#journeybuttons button")
    expect(page.locator("#journeygps")).to_have_text("No recent journey GPS fix.")
    buttons = page.locator("#journeybuttons")
    rows = page.locator("#journeyrows li")
    for count, action in enumerate(("Start journey", "Pause", "Mark incident", "Resume", "Urgent mark"), 1):
        buttons.get_by_text(action, exact=True).click()
        expect(rows).to_have_count(count)
        if action == "Pause":
            expect(page.locator("#journeygps")).to_have_text("Journey GPS paused.")
    expect(page.locator("#journeystate")).to_contain_text("Urgent mark")
    expect(page.locator("#journeystats")).to_contain_text("Incident marks1")
    page.locator("#journeyfile").locator("..").locator("summary").click()
    file = page.locator("#journeyfile")
    data = {"reports": [dict(id=str(uuid4()), action="nearby", at=format_ts(datetime.now(timezone.utc)))]}
    for saved in (1, 0):
        file.set_input_files(dict(name="reports.json", mimeType="application/json", buffer=json.dumps(data).encode()))
        page.click("#journeyimport")
        expect(page.locator("#journeymessage")).to_have_text(f"Saved {saved}, already present {1-saved}, expired 0.")
    expect(rows).to_have_count(6)
    if os.getenv("BB_THREAD_STORAGE"):
        page.screenshot(path=os.environ["BB_THREAD_STORAGE"] + "/owner-journey.png", full_page=True)
    buttons.get_by_text("End journey").click()
    expect(page.locator("#journeystate")).to_have_text("No journey open")
    expect(page.locator("#journeygps")).to_have_text("Automatic start suspended.")
    if os.getenv("SW_DISPOSABLE_JOURNEY") == "1":
        check_gps(page, url)
    check_mark_retry(page)
    page.click("#logout")
    expect(rows).to_have_count(0)
    expect(page.locator("#journeycoverage li")).to_have_count(0)
    expect(page.locator("#journeygps")).to_be_empty()
    expect(page.locator("#journeystats")).to_be_empty()
    sign_in(page, url, "secondreader")
    expect(page.locator("#tabs").get_by_text("Journey")).to_be_hidden()
    assert page.request.get(url + "/api/journey").status == 403


def disposable(browser):
    """Exercise the actual owner UI and API without importing any installed server settings."""
    with tempfile.TemporaryDirectory(prefix="tactical-owner-") as tmp:
        db = str(Path(tmp) / "demo.db")
        seed("simulated", db)
        AuthStore(db + ".auth").set_user("secondreader", PASSWORD, "viewer")
        path = Path(tmp) / "journal.db"
        journeys.provision(path, Path(db + ".auth"), "admin")
        port = free_port()
        url = f"http://127.0.0.1:{port}"
        env = {k: v for k, v in os.environ.items() if not k.startswith("SW_")}
        env.update(SW_DB_PATH=db, SW_AUTH_DB=db + ".auth", SW_API_HOST="127.0.0.1", SW_API_PORT=str(port),
                   SW_TIMEZONE="UTC", SW_COOKIE_INSECURE="1", SW_JOURNEY_DB=str(path))
        os.environ.update(SW_JOURNEY_DB=str(path), SW_DISPOSABLE_JOURNEY="1")
        server = subprocess.Popen([sys.executable, "-m", "signalweave_api.main"], env=env,
                                  stdout=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError("test server stopped")
                try:
                    urllib.request.urlopen(url + "/", timeout=2).close()
                    break
                except OSError:
                    time.sleep(.2)
            else:
                raise RuntimeError("test server unavailable")
            run(browser.new_page(viewport={"width": 390, "height": 844}), url)
        finally:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        if sys.argv[1:] == ["--disposable"]:
            disposable(browser)
        else:
            run(browser.new_page(), os.environ["SW_URL"])
        browser.close()
