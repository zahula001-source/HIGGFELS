"""Navigation regressions without connecting to user profiles or the website."""
import unittest
from unittest.mock import Mock

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright
from app.services.browser_navigation import install_higgsfield_pricing_guard, navigate_higgsfield
from app.services.higgsfield_login import VIDEO_GET_STARTED, has_seedance_free_seconds_offer, read_free_gens, read_quality, video_login_state


URL = 'https://higgsfield.ai/ai/video?model=genjutsu'


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock()
        self.page.is_closed.return_value = False
        self.page.url = URL
        self.logs = []

    def navigate(self):
        navigate_higgsfield(self.page, URL, log=self.logs.append)

    def test_waits_for_dom_instead_of_media_load(self):
        self.navigate()
        self.page.goto.assert_called_once_with(URL, wait_until='domcontentloaded', timeout=30000)

    def test_usable_quiz_redirect_survives_timeout(self):
        self.page.url = 'https://higgsfield.ai/quiz?redirect=%2Fai%2Fvideo'
        self.page.goto.side_effect = PlaywrightTimeoutError('slow asset')
        self.page.evaluate.return_value = True
        self.navigate()
        self.page.goto.assert_called_once()

    def test_blank_document_is_retried_until_success(self):
        self.page.goto.side_effect = [PlaywrightTimeoutError('blank'), None]
        self.page.evaluate.return_value = False
        self.navigate()
        self.assertEqual(self.page.goto.call_count, 2)
        self.page.wait_for_timeout.assert_called_once_with(1500)

    def test_unrelated_document_is_not_accepted_as_video(self):
        for url in ('https://example.com/', 'https://higgsfield.ai/pricing'):
            with self.subTest(url=url):
                self.page.reset_mock()
                self.page.url = url
                self.page.goto.side_effect = [PlaywrightTimeoutError('not committed'), None]
                self.navigate()
                self.assertEqual(self.page.goto.call_count, 2)
                self.page.evaluate.assert_not_called()

    def test_transient_vpn_failure_is_retried(self):
        self.page.goto.side_effect = [RuntimeError('net::ERR_CONNECTION_RESET'), None]
        self.navigate()
        self.assertEqual(self.page.goto.call_count, 2)

    def test_permanent_failure_is_bounded(self):
        self.page.goto.side_effect = PlaywrightTimeoutError('VPN down')
        self.page.evaluate.return_value = False
        with self.assertRaises(PlaywrightTimeoutError):
            self.navigate()
        self.assertEqual(self.page.goto.call_count, 3)

    def test_closed_page_is_not_retried(self):
        self.page.goto.side_effect = RuntimeError('closed')
        self.page.is_closed.return_value = True
        with self.assertRaises(RuntimeError):
            self.navigate()
        self.page.goto.assert_called_once()


class VideoLoginStateTests(unittest.TestCase):
    def test_waits_for_account_menu_instead_of_accepting_an_unfinished_header(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.route("**/*", lambda route: route.fulfill(
                    content_type="text/html", body='<header><nav></nav></header><main aria-busy="true"></main>',
                ))
                page.goto(URL)
                self.assertIsNone(video_login_state(page))

                page.set_content('<header><nav><button>Get started</button></nav></header>')
                self.assertIs(video_login_state(page), False)
                self.assertTrue(page.locator(VIDEO_GET_STARTED).is_visible())

                page.set_content('<header><button aria-label="Account menu">Profile</button></header>')
                self.assertIs(video_login_state(page), True)
            finally:
                browser.close()


class SeedanceOfferTests(unittest.TestCase):
    def test_visible_free_gen_badge_after_hidden_copy(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content("""
                    <div hidden data-generation-free-gens="true"><button role="switch">0 left</button></div>
                    <div><button role="switch" aria-label="Use free generations" aria-checked="false"
                        onclick="this.dataset.clicked = 'true'">Use free generations</button><span aria-live="polite"></span></div>
                    <button aria-label="Quality: 720p">Quality</button>
                    <script>setTimeout(() => document.querySelector('[aria-live]').textContent = '1', 300)</script>
                """)
                self.assertEqual(read_free_gens(page, timeout_ms=3000, enable=False)["count"], 1)
                self.assertEqual(read_quality(page, immediate=True), "720p")
                self.assertIsNone(page.get_by_role("switch").get_attribute("data-clicked"))
                for resolution in ("720p", "480p"):
                    page.set_content(f"""
                        <p>Seedance 2.5 Free Seconds</p><span hidden>free gen 1 480p</span>
                        <div><span>free gen</span> <b>1</b> <span>{resolution}</span></div>
                    """)
                    allowance = read_free_gens(page, immediate=True, enable=False)
                    self.assertEqual((allowance["count"], allowance["quality"]), (1, resolution))
            finally:
                browser.close()

    def test_reads_available_60_second_card_after_opening_gift(self):
        html = """
            <button aria-haspopup="dialog" aria-label="Special offers, new offers available"
                    aria-expanded="false">Gift</button>
            <div role="dialog" hidden>
                <ul><li data-status="available">
                    <p>Seedance 2.5 <span>Free Seconds</span></p>
                    <p>60 free generation seconds</p>
                    <button id="try" onclick="this.dataset.clicked = 'true'">Try</button>
                </li></ul>
            </div>
            <script>
                document.querySelector('button').addEventListener('click', ({currentTarget}) => {
                    currentTarget.setAttribute('aria-expanded', 'true');
                    setTimeout(() => document.querySelector('[role="dialog"]').hidden = false, 100);
                });
            </script>
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
                page.goto(URL)
                self.assertTrue(has_seedance_free_seconds_offer(page))
                self.assertIsNone(page.locator("#try").get_attribute("data-clicked"))
                page.locator("li").evaluate("(el) => el.dataset.status = 'expired'")
                self.assertFalse(has_seedance_free_seconds_offer(page, timeout_ms=350))
            finally:
                browser.close()


class PricingNavigationGuardTests(unittest.TestCase):
    def setUp(self):
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(headless=True)
        self.context = self.browser.new_context()
        self.context.route("**/*", lambda route: route.fulfill(
            content_type="text/html",
            body="<a href='/pricing?from=ad'>View offer</a><button id='upload'>Upload</button>",
        ))
        self.page = self.context.new_page()
        self.page.goto(URL)
        install_higgsfield_pricing_guard(self.context)

    def tearDown(self):
        self.browser.close()
        self.playwright.stop()

    def test_pricing_link_is_blocked_and_upload_page_stays_usable(self):
        self.page.get_by_role("link", name="View offer").click()
        self.assertEqual(self.page.url, URL)
        self.assertTrue(self.page.get_by_role("button", name="Upload").is_visible())

    def test_client_side_pricing_navigation_is_blocked(self):
        self.page.evaluate("history.pushState({}, '', '/pricing?from=ad')")
        self.assertEqual(self.page.url, URL)


if __name__ == '__main__':
    unittest.main()
