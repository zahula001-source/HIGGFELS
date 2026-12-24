import os
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


class VideoBrowserLayoutTest(unittest.TestCase):
    def test_controls_fit_and_remain_usable_at_multiple_widths(self):
        profiles = [{"id": "fixture", "name": "Profile thử nghiệm", "os": "windows",
                     "created_at": "2026-12-01", "remembered_engine": "aliasmode"}]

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

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                for width in (320, 400, 1440):
                    with self.subTest(width=width):
                        page = browser.new_page(viewport={"width": width, "height": 900})
                        page.set_default_timeout(6000)
                        page.route("**/*", route_request)
                        page.goto("http://fixture.test/")
                        page.locator("#tabBtnVideo").click()
                        page.evaluate("addVideoForm(null, 'fixture')")
                        select = page.locator('select[id^="videoProfileId_"]').filter(has=page.locator('option[value="fixture"]:checked'))
                        expect(select).to_have_count(1)
                        f_id = select.get_attribute("id").split("_")[-1]
                        card = page.locator(f"#vform_{f_id}")
                        controls = card.locator(".video-profile-controls")
                        items = controls.locator(":scope > *")
                        boxes = items.evaluate_all("elements => elements.map(e => { const r=e.getBoundingClientRect(); return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:r.width}; })")
                        bounds = controls.bounding_box()
                        self.assertEqual(len(boxes), 6)
                        for box in boxes:
                            self.assertGreaterEqual(box["width"], 35)
                            self.assertGreaterEqual(box["left"], bounds["x"] - 1)
                            self.assertLessEqual(box["right"], bounds["x"] + bounds["width"] + 1)
                        for index, first in enumerate(boxes):
                            for second in boxes[index + 1:]:
                                overlap_x = min(first["right"], second["right"]) - max(first["left"], second["left"])
                                overlap_y = min(first["bottom"], second["bottom"]) - max(first["top"], second["top"])
                                self.assertFalse(overlap_x > 1 and overlap_y > 1, (width, first, second))
                        self.assertLessEqual(card.bounding_box()["width"], page.locator("#videoFormsContainer").bounding_box()["width"] + 1)
                        expect(page.locator(f"#videoBrowserEngine_{f_id}")).to_have_value("aliasmode")
                        alignment = page.locator(f"#videoBrowserEngine_{f_id}").evaluate(
                            "e => Math.abs(e.getBoundingClientRect().top - e.closest('.video-profile-controls').querySelector('.profile-picker').getBoundingClientRect().top)"
                        )
                        self.assertLessEqual(alignment, 1)
                        if width == 400 and os.environ.get("HIGGSFIELD_LAYOUT_SCREENSHOT"):
                            card.screenshot(path=os.environ["HIGGSFIELD_LAYOUT_SCREENSHOT"])
                        page.locator(f"#videoBrowserEngine_{f_id}").select_option("brave")
                        expect(card.locator(".video-open-browser")).to_have_attribute("title", "Mở Brave")
                        card.locator(".profile-picker-trigger").click()
                        expect(card.locator(".profile-picker-panel")).to_be_visible()
                        card.locator(".profile-picker-trigger").click()
                        card.locator(f"#timerBtn_{f_id}").click()
                        expect(card.locator(f"#timerDropdown_{f_id}")).to_be_visible()
                        page.close()
            finally:
                browser.close()
