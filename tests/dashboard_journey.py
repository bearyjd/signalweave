"""Run only on a disposable dashboard_states simulated server with an admin-bound journal."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from dashboard_states import sign_in, tab
from playwright.sync_api import expect, sync_playwright
from signalweave_analytics.journey import Journey
from signalweave_api import journeys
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
    page.click("#logout")
    expect(rows).to_have_count(0)
    expect(page.locator("#journeycoverage li")).to_have_count(0)
    expect(page.locator("#journeygps")).to_be_empty()
    expect(page.locator("#journeystats")).to_be_empty()
    sign_in(page, url, "secondreader")
    expect(page.locator("#tabs").get_by_text("Journey")).to_be_hidden()
    assert page.request.get(url + "/api/journey").status == 403


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        run(browser.new_page(), os.environ["SW_URL"])
        browser.close()
