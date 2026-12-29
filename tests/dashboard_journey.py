"""Run only on a disposable dashboard_states simulated server with an admin-bound journal."""
import json
import os
from datetime import datetime, timezone
from uuid import uuid4

from dashboard_states import sign_in, tab
from playwright.sync_api import expect, sync_playwright
from signalweave_events import format_ts


def run(page, url):
    sign_in(page, url, "admin")
    tab(page, "Journey", "#journeybuttons button")
    buttons = page.locator("#journeybuttons")
    rows = page.locator("#journeyrows li")
    for count, action in enumerate(("Start journey", "Pause", "Mark incident", "Resume", "Urgent mark"), 1):
        buttons.get_by_text(action, exact=True).click()
        expect(rows).to_have_count(count)
    expect(page.locator("#journeystate")).to_contain_text("Urgent mark")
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
    page.click("#logout")
    expect(rows).to_have_count(0)
    sign_in(page, url, "secondreader")
    expect(page.locator("#tabs").get_by_text("Journey")).to_be_hidden()
    assert page.request.get(url + "/api/journey").status == 403


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        run(browser.new_page(), os.environ["SW_URL"])
        browser.close()
