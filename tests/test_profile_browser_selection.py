import tempfile
import unittest
from os import utime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from app.browser import last_profile_engine, profile_runtime_dir
from app.browser_sessions import record_browser_open


ROOT = Path(__file__).resolve().parents[1]


class BrowserSelectionTests(unittest.TestCase):
    def test_latest_successful_open_is_used_for_each_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = SimpleNamespace(id="one", user_data_dir=str(Path(tmp) / "profile_one"))
            other = SimpleNamespace(id="two", user_data_dir=str(Path(tmp) / "profile_two"))
            self.assertIsNone(last_profile_engine(profile))
            for engine, opened in (("aliasmode", 100), ("cloakbrowser", 200), ("brave", 300)):
                directory = Path(profile_runtime_dir(profile, engine))
                directory.mkdir(parents=True, exist_ok=True)
                record_browser_open(directory)
                utime(directory / "tool_last_browser_open", (opened, opened))
            old = Path(profile_runtime_dir(other, "aliasmode"))
            (old / "Local State").write_text("{}", encoding="utf-8")
            self.assertEqual(last_profile_engine(profile), "brave")
            self.assertEqual(last_profile_engine(other), "aliasmode")
            self.assertEqual(last_profile_engine(profile), "brave")

    def test_profile_and_video_selectors_and_requests(self):
        profiles = [
            {"id": "a", "name": "A", "created_at": "2026-01-01", "os": "windows", "remembered_engine": "aliasmode"},
            {"id": "b", "name": "B", "created_at": "2026-01-02", "os": "windows", "remembered_engine": "cloakbrowser"},
            {"id": "c", "name": "C", "created_at": "2026-01-03", "os": "windows", "remembered_engine": None},
        ]
        requests = []

        def fixture(route):
            request = route.request
            path = urlsplit(request.url).path
            if path == "/":
                route.fulfill(path=ROOT / "static/index.html", content_type="text/html; charset=utf-8")
            elif path == "/api/profiles":
                route.fulfill(json=profiles)
            elif path == "/api/profiles/free":
                route.fulfill(json={"free_profiles": []})
            elif path.endswith("/launch-manual") or path == "/api/video/check" or path == "/api/video/create":
                requests.append((path, request.post_data or ""))
                route.fulfill(json={"ok": True, "task_id": "fixture", "profile_id": "a"})
            else:
                route.fulfill(json={})

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(6000)
                page.route("**/*", fixture)
                page.goto("http://fixture.test/")
                page.locator("#globalBrowserEngine").select_option("brave")
                a = page.locator('select.profile-browser-engine[data-profile-id="a"]')
                b = page.locator('select.profile-browser-engine[data-profile-id="b"]')
                c = page.locator('select.profile-browser-engine[data-profile-id="c"]')
                expect(a).to_have_value("aliasmode")
                expect(b).to_have_value("cloakbrowser")
                expect(c).to_have_value("brave")
                with page.expect_response("**/launch-manual"):
                    page.locator(".card").filter(has=a).get_by_role("button", name="Mở AliasMode").click()
                self.assertIn('"engine":"aliasmode"', requests[-1][1])
                page.locator("#tabBtnVideo").click()
                page.evaluate("addVideoForm(null, 'a')")
                select = page.locator('select[id^="videoProfileId_"]').filter(has=page.locator('option[value="a"]:checked'))
                expect(select).to_have_count(1)
                f_id = select.get_attribute("id").split("_")[-1]
                engine = page.locator(f"#videoBrowserEngine_{f_id}")
                expect(engine).to_have_value("aliasmode")
                engine.select_option("brave")
                expect(a).to_have_value("brave")
                with page.expect_response("**/api/video/check"):
                    page.locator(f"#videoCheckBtn_{f_id}").click()
                self.assertIn('"engine":"brave"', requests[-1][1])
                page.locator(f"#videoPrompt_{f_id}").fill("Fixture")
                with page.expect_response("**/api/video/create"):
                    page.locator(f"#createVideoBtn_{f_id}").click()
                self.assertIn('name="browser_engine"', requests[-1][1])
                self.assertIn("brave", requests[-1][1])
                page.reload()
                expect(page.locator('select.profile-browser-engine[data-profile-id="a"]')).to_have_value("brave")
                expect(page.locator('select.profile-browser-engine[data-profile-id="b"]')).to_have_value("cloakbrowser")
            finally:
                browser.close()
