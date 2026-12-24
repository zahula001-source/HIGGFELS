import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


class ProfileOrderTest(unittest.TestCase):
    def test_profile_dates_across_filters_refresh_and_video_picker(self):
        profiles = [
            {"id": "older", "name": "B Team", "created_at": "2026-10-01T09:00:00.200000",
             "notes": "Đang tạo video (12:00 02/10/2026)"},
            {"id": "unknown", "name": "A", "created_at": "invalid"},
            {"id": "newer", "name": "Z Team", "created_at": "2026-10-01T09:00:00.800000",
             "notes": "Đang tạo video (11:00 02/10/2026)"},
        ]

        def fixture(route):
            path = urlsplit(route.request.url).path
            if path == "/":
                route.fulfill(path=ROOT / "static/index.html", content_type="text/html; charset=utf-8")
            else:
                route.fulfill(json=profiles if path == "/api/profiles" else {})

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe",
                headless=True,
            )
            try:
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.route("**/*", fixture)
                page.goto("http://fixture.test/")
                cards = page.locator("#profilesGrid .card-title")
                order = page.locator("#profileSortOrder")
                expect(cards).to_have_text(["Z Team", "B Team", "A"])
                page.locator("#searchInput").fill("team")
                expect(cards).to_have_text(["Z Team", "B Team"])
                order.select_option("oldest")
                expect(cards).to_have_text(["B Team", "Z Team"])
                page.locator('[data-tag="genning"]').click()
                expect(cards).to_have_text(["Z Team", "B Team"])
                page.locator('[data-tag="all"]').click()
                page.locator("#searchInput").fill("")
                profiles.append({"id": "last", "name": "M", "created_at": "2026-10-02"})
                page.evaluate("loadProfiles()")
                expect(cards).to_have_text(["B Team", "Z Team", "M", "A"])
                page.reload()
                expect(order).to_have_value("oldest")
                expect(cards).to_have_text(["B Team", "Z Team", "M", "A"])

                page.locator("#tabBtnVideo").click()
                options = page.locator("#videoProfileId_1 optgroup:first-of-type option")
                expect(options).to_have_count(4)
                values = "items => items.map(item => item.value)"
                self.assertEqual(options.evaluate_all(values), ["older", "newer", "last", "unknown"])
                page.locator("#tabBtnProfiles").click()
                order.select_option("newest")
                expect(cards).to_have_text(["M", "Z Team", "B Team", "A"])
                self.assertEqual(options.evaluate_all(values), ["last", "newer", "older", "unknown"])
            finally:
                browser.close()
