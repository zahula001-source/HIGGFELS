"""Navigate from a video card to its matching profile using offline fixtures."""
from pathlib import Path
from urllib.parse import urlsplit
import re

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def test_video_card_opens_and_highlights_matching_profile():
    profiles = [
        {"id": f"profile-{index:02d}", "name": f"Profile {index:02d}",
         "os": "windows", "created_at": "2026-12-01", "notes": ""}
        for index in range(24)
    ]

    def route_request(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(path=ROOT / "static/index.html", content_type="text/html; charset=utf-8")
        elif path == "/api/profiles":
            route.fulfill(json=profiles)
        elif path == "/api/profiles/free":
            route.fulfill(json={"free_profiles": []})
        else:
            route.fulfill(json={})

    binary = ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=binary, headless=True)
        try:
            for width in (320, 1440):
                page = browser.new_page(viewport={"width": width, "height": 850})
                page.route("**/*", route_request)
                page.goto("http://fixture.test/")
                page.wait_for_function("allProfiles.length === 24")
                page.locator("#tabBtnVideo").click()
                page.evaluate("addVideoForm(null, 'profile-20')")
                select = page.locator('select[id^="videoProfileId_"]').filter(
                    has=page.locator('option[value="profile-20"]:checked')
                )
                expect(select).to_have_count(1)
                form_id = select.get_attribute("id").split("_")[-1]
                video_card = page.locator(f"#vform_{form_id}")
                button = video_card.locator(".video-go-profile")
                expect(button).to_be_visible()
                assert button.bounding_box()["x"] + button.bounding_box()["width"] <= video_card.bounding_box()["x"] + video_card.bounding_box()["width"]

                # An unrelated search and tag would otherwise hide the target.
                page.evaluate("""() => {
                    document.getElementById('searchInput').value = 'not-this-profile';
                    setProfileTag('done');
                }""")
                button.click()
                expect(page.locator("#tab-profiles")).to_have_class("tab-content active")
                target = page.locator('#profilesGrid > .card[data-profile-id="profile-20"]')
                expect(target).to_have_class(re.compile('profile-jump-highlight'))
                expect(target).to_be_focused()
                assert page.locator('#searchInput').input_value() == ''
                assert page.evaluate("activeProfileTag") == 'all'
                expect(target).to_be_in_viewport(timeout=5000)
                page.evaluate('filterProfiles()')
                expect(target).to_have_class(re.compile('profile-jump-highlight'))
                expect(target).to_be_focused()
                page.close()
        finally:
            browser.close()
