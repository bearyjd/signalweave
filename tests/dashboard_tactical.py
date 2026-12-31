"""Exercise the downloadable Tactical rehearsal with Chromium disconnected."""
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def exercise(page, path):
    errors, network = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda r: network.append(r.url) if r.url.startswith(("http:", "https:")) else None)
    page.goto(path.resolve().as_uri())
    expect(page.locator("h1")).to_have_text("Stopped")

    def press(label):
        page.get_by_role("button", name=label, exact=True).click()

    def contains(text):
        expect(page.locator("main")).to_contain_text(text)

    for size, theme in [(390, "dark"), (800, "light"), (1260, "dark"), (320, "light")]:
        page.set_viewport_size({"width": size, "height": 920})
        page.emulate_media(color_scheme=theme)
        for tab in ("Now", "Review", "Patterns", "Evidence", "System"):
            press(tab)
            if tab == "Patterns":
                page.select_option("#point", "1220")
                contains("Insufficient history")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (size, tab)
            if os.getenv("SW_SHOTS") and size != 320 and tab in ("Now", "Review", "Patterns"):
                page.screenshot(path=f"{os.environ['SW_SHOTS']}/{tab}-{size}.png", full_page=True)
            if tab == "Patterns":
                page.select_option("#point", "560")
    press("Reset")
    contains("No reports")
    press("System")
    page.set_viewport_size({"width": 320, "height": 568})
    press("Simulate full storage")
    press("Now")
    press("+ Mark incident")
    expect(page.get_by_role("alert")).to_contain_text("Not saved")
    expect(page.get_by_role("alert")).to_be_in_viewport()
    expect(page.locator(".primary")).to_be_focused()
    press("Evidence")
    contains("No marks at this point")
    press("System")
    press("Restore practice storage")
    press("Now")
    press("Next step →")
    contains("No fix")
    expect(page.locator("h1")).to_have_text("Location unavailable")
    press("+ Mark incident")
    contains("Practice marks: 1")
    contains("Owner marks0")
    press("Reset")
    press("Keep marks")
    contains("Practice marks: 1")
    press("Evidence")
    page.locator("summary").click()
    with page.expect_download() as download:
        page.locator("a").click()
    data = json.loads(download.value.path().read_text())
    assert data["synthetic"] and data["practice_marks"] == [{"at": 160, "id": "practice-1"}]
    assert all(item["at_s"] <= 160 and "practice" not in item["source"] for item in data["observations"])
    page.select_option("#point", "320")
    press("Now")
    expect(page.locator("h1")).to_have_text("Stopped")
    press("Patterns")
    contains("Reconnect to compare past Tuesdays")
    expect(page.locator("main")).not_to_contain_text("Typical arrivals")
    page.locator("summary").click()
    contains("14:05:20")
    expect(page.locator("main")).not_to_contain_text("14:09:00")
    page.select_option("#point", "340")
    press("Review")
    contains("Restart with pending events")
    contains("Receiver overflow")
    expect(page.locator("main")).not_to_contain_text("Gate opened")
    expect(page.locator("main")).not_to_contain_text("Phone reported travel")
    page.select_option("#point", "1220")
    contains("Gate opened")
    contains("Practice mark")
    expect(page.get_by_text("Phone reported travel", exact=True)).to_have_count(1)
    press("System")
    contains("Reconnected")
    contains("Sensor backlog0")
    press("Patterns")
    press("Jump to home history ↓")
    expect(page.get_by_role("heading", name="Home · previous 30 days")).to_be_focused()
    contains("Typical arrivals2")
    contains("Usable Tuesdays3 of 4")
    contains("180 min")
    contains("Insufficient history")
    contains("1 incident · 1 outage")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.select_option("#scenario", "control")
    press("Review")
    contains("No reports")
    expect(page.locator("main")).not_to_contain_text("Practice mark")
    press("Reset")
    press("Clear both sessions")
    page.select_option("#point", "1220")
    press("Evidence")
    expect(page.locator("main")).not_to_contain_text("practice-1")
    assert not network and not errors, (network, errors)


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("SW_CHROMIUM"))
        exercise(browser.new_page(offline=True), Path(sys.argv[1]))
        browser.close()
