import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

from app.services.video_history import open_video_generations


ROOT = Path(__file__).resolve().parents[1]


class VideoGenerationsTabTests(unittest.TestCase):
    def test_waits_for_tab_and_retries_when_first_click_is_ignored(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe",
                headless=True,
            )
            try:
                page = browser.new_page()
                page.set_content("""
                    <div id="tabs"></div>
                    <script>
                    setTimeout(() => {
                        document.querySelector('#tabs').innerHTML =
                            '<button type="button" role="tab" aria-selected="false" class="q-tabs-tab">' +
                            '<span class="q-tabs-tab-text" data-text="My generations">My generations</span></button>';
                        const tab = document.querySelector('button');
                        window.tabAppeared = performance.now();
                        tab.addEventListener('click', () => {
                            if (!window.firstClick) window.firstClick = performance.now();
                            window.clicks = (window.clicks || 0) + 1;
                            if (window.clicks > 1) tab.setAttribute('aria-selected', 'true');
                        });
                    }, 1200);
                    </script>
                """)
                self.assertEqual(open_video_generations(page, timeout=15), "My generations")
                self.assertEqual(page.locator("button").get_attribute("aria-selected"), "true")
                self.assertGreaterEqual(page.evaluate("window.clicks"), 2)
                self.assertGreaterEqual(page.evaluate("window.firstClick - window.tabAppeared"), 1900)
            finally:
                browser.close()

    def test_stops_when_requested(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe",
                headless=True,
            )
            try:
                page = browser.new_page()
                with self.assertRaises(InterruptedError):
                    open_video_generations(page, should_stop=lambda: True)
            finally:
                browser.close()

    def test_retries_when_page_resets_selected_tab(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe",
                headless=True,
            )
            try:
                page = browser.new_page()
                page.set_content("""
                    <button role="tab" aria-selected="false" class="q-tabs-tab">
                      <span class="q-tabs-tab-text" data-text="My generations">My generations</span>
                    </button>
                    <script>
                      const tab = document.querySelector('button');
                      tab.addEventListener('click', () => {
                        window.clicks = (window.clicks || 0) + 1;
                        tab.setAttribute('aria-selected', 'true');
                        if (window.clicks === 1)
                          setTimeout(() => tab.setAttribute('aria-selected', 'false'), 400);
                      });
                    </script>
                """)
                self.assertEqual(
                    open_video_generations(page, timeout=15, stable_seconds=0.2, selected_seconds=1),
                    "My generations",
                )
                self.assertGreaterEqual(page.evaluate("window.clicks"), 2)
                self.assertEqual(page.locator("button").get_attribute("aria-selected"), "true")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
