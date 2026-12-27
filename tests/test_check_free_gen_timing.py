"""Check slow Free Gen rendering without accessing a real account."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from app.api import profiles as profiles_api
from app.services.higgsfield_login import read_free_gens


URL = "https://higgsfield.ai/ai/video?model=genjutsu"


class FreeGenReadTimingTests(unittest.TestCase):
    def test_zero_waits_for_count_to_stabilize_without_clicking(self):
        now = [0.0]
        page = Mock()
        page.evaluate.side_effect = [
            {"count": 0, "disabled": False},
            {"count": 0, "disabled": False},
            {"count": 1, "disabled": False},
        ]
        page.wait_for_timeout.side_effect = lambda ms: now.__setitem__(0, now[0] + ms / 1000)
        with patch("time.monotonic", side_effect=lambda: now[0]):
            result = read_free_gens(page, timeout_ms=8000, enable=False, negative_grace_ms=5000)
        self.assertEqual(result["count"], 1)
        self.assertEqual(page.evaluate.call_count, 3)
        page.locator.assert_not_called()

    def test_persistent_disabled_result_is_returned_after_grace(self):
        now = [0.0]
        page = Mock()
        page.evaluate.return_value = {"count": 0, "disabled": True}
        page.wait_for_timeout.side_effect = lambda ms: now.__setitem__(0, now[0] + ms / 1000)
        with patch("time.monotonic", side_effect=lambda: now[0]):
            result = read_free_gens(page, timeout_ms=8000, enable=False, negative_grace_ms=5000)
        self.assertTrue(result["disabled"])
        self.assertGreaterEqual(now[0], 5)
        self.assertLess(now[0], 8)
        page.locator.assert_not_called()

    def test_disappearing_negative_is_not_returned_as_current_state(self):
        now = [0.0]
        page = Mock()
        page.evaluate.side_effect = [{"count": 0, "disabled": True}, None, None, None]
        page.wait_for_timeout.side_effect = lambda ms: now.__setitem__(0, now[0] + ms / 1000)
        with patch("time.monotonic", side_effect=lambda: now[0]):
            result = read_free_gens(page, timeout_ms=1000, enable=False, negative_grace_ms=5000)
        self.assertIsNone(result)

    def test_immediate_check_still_returns_without_waiting(self):
        page = Mock()
        page.evaluate.return_value = {"count": 0, "disabled": True}
        result = read_free_gens(page, immediate=True, enable=False, negative_grace_ms=5000)
        self.assertEqual(result["count"], 0)
        page.wait_for_timeout.assert_not_called()


class FreeGenSlowPageTests(unittest.TestCase):
    def check_slow_page(self, *, initial_control):
        switch_html = '''<div data-generation-free-gens="true">
          <button role="switch" aria-label="Use free gens" aria-checked="false" aria-disabled="true">Use free gens</button>
          <span aria-live="polite">0 left</span>
        </div>'''
        html = f"""<div id="control">{switch_html if initial_control else ''}</div>
            <button aria-label="Quality: 720p">Quality</button>
            <script>
            setTimeout(() => {{
                document.querySelector('#control').innerHTML =
                  '<div data-generation-free-gens="true"><button role="switch" aria-label="Use free gens" aria-checked="false">Use free gens</button><span aria-live="polite">1 left</span></div>';
            }}, 5500);
            </script>"""
        calls = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                def handle(route):
                    calls.append(route.request.url)
                    route.fulfill(content_type="text/html; charset=utf-8", body=html)

                page.route("https://higgsfield.ai/**", handle)
                page.goto(URL)
                manager = Mock()
                manager.get_profile.return_value = SimpleNamespace(notes="")
                manager.update_notes.return_value = True
                with patch.object(profiles_api, "manager", manager):
                    tag = profiles_api.check_free_gen_full_flow(page, "fixture")
                self.assertEqual(tag, "free gen 1 720p")
                self.assertEqual(calls, [URL])
                manager.update_notes.assert_called_once_with("fixture", "free gen 1 720p")
                self.assertEqual(page.get_by_role("switch").get_attribute("aria-checked"), "false")
            finally:
                browser.close()

    def test_waits_for_initially_missing_control(self):
        self.check_slow_page(initial_control=False)

    def test_waits_for_transient_disabled_zero_before_reloading(self):
        self.check_slow_page(initial_control=True)

    def test_signup_confirms_after_second_reload_on_slow_page(self):
        visits = []
        negative = '<div data-generation-free-gens="true"><button role="switch" aria-label="Use free gens" aria-checked="false" aria-disabled="true">Use free gens</button><span aria-live="polite">0 left</span></div>'
        positive = '<div data-generation-free-gens="true"><button role="switch" aria-label="Use free gens" aria-checked="false">Use free gens</button><span aria-live="polite">1 left</span></div>'
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                def handle(route):
                    visits.append(route.request.url)
                    control = negative if len(visits) < 3 else ""
                    script = "" if len(visits) < 3 else f"setTimeout(() => {{ document.querySelector('#control').innerHTML = {positive!r}; }}, 150);"
                    route.fulfill(content_type="text/html; charset=utf-8", body=f'<div id="control">{control}</div><button aria-label="Quality: 720p">Quality</button><script>{script}</script>')
                page.route("https://higgsfield.ai/**", handle)
                page.goto(URL)
                manager = Mock()
                manager.get_profile.return_value = SimpleNamespace(notes="")
                manager.update_notes.return_value = True
                with patch.object(profiles_api, "manager", manager):
                    tag = profiles_api.check_free_gen_full_flow(
                        page, "fixture", timeout_ms=1000, fast_first_step_ms=1000,
                        confirm_reload=True, page_settle_ms=20, negative_grace_ms=100,
                    )
                self.assertEqual(tag, "free gen 1 720p")
                self.assertEqual(visits, [
                    URL, URL, URL,
                ])
                self.assertEqual(page.get_by_role("switch").get_attribute("aria-checked"), "false")
                manager.update_notes.assert_called_once_with("fixture", "free gen 1 720p")
            finally:
                browser.close()


class SignupFreeGenConfirmationTests(unittest.TestCase):
    def test_genjutsu_positive_stops_before_other_models(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="")
        manager.update_notes.return_value = True
        reads = []
        def navigate(page, url, **kwargs):
            page.url = url
        def read(page, **kwargs):
            reads.append(page.url)
            if page.url == URL and reads.count(URL) == 2:
                return {"count": 2, "quality": "720p"}
            return {"count": 1, "quality": "480p"}
        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=navigate), \
             patch.object(profiles_api, "read_free_gens", side_effect=read):
            tag = profiles_api.check_free_gen_full_flow(page, "fixture")
        self.assertEqual(reads, [URL])
        self.assertEqual(tag, "free gen 1 480p")
        self.assertEqual(page.wait_for_timeout.call_args_list[0].args[0], 5000)
        self.assertEqual(page.url, URL)

    def run_check(self, results, *, saved="ghi chú"):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes=saved)
        manager.update_notes.return_value = True
        settings = {
            "confirm_reload": True,
            "fast_first_step_ms": profiles_api.FREE_GEN_AUTO_FIRST_WAIT_MS,
            "timeout_ms": profiles_api.FREE_GEN_AUTO_RETRY_WAIT_MS,
            "page_settle_ms": profiles_api.FREE_GEN_AUTO_SETTLE_MS,
            "negative_grace_ms": profiles_api.FREE_GEN_AUTO_NEGATIVE_GRACE_MS,
        }
        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=lambda page, url, **kwargs: setattr(page, "url", url)), \
             patch.object(profiles_api, "read_free_gens", side_effect=results) as read:
            tag = profiles_api.check_free_gen_full_flow(page, "fixture", **settings)
        return tag, page, manager, read

    def test_positive_result_stops_even_when_reload_confirmation_requested(self):
        results = [{"count": 1, "quality": "720p"}, {"count": 2, "quality": "720p"}] + [{"count": 0}] * 7
        tag, page, manager, read = self.run_check(results)
        self.assertEqual(tag, "free gen 1 720p")
        page.reload.assert_not_called()
        self.assertEqual([c.kwargs["timeout_ms"] for c in read.call_args_list], [6000])
        self.assertEqual(read.call_args.kwargs["negative_grace_ms"], 5000)
        self.assertFalse(read.call_args.kwargs["enable"])
        self.assertEqual(page.wait_for_timeout.call_args_list, [unittest.mock.call(5000)])
        manager.update_notes.assert_called_once_with("fixture", "free gen 1 720p")

    def test_checks_kling_after_genjutsu_and_happy_wan_without_lite(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="")
        manager.update_notes.return_value = True
        visited = []

        def navigate(page, url, **kwargs):
            visited.append(url)
            page.url = url

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=navigate), \
             patch.object(profiles_api, "read_free_gens", side_effect=[
                 {"count": 0}, {"count": 0}, {"count": 0},
                 {"count": 2, "quality": "720p"}
             ]):
            tag = profiles_api.check_free_gen_full_flow(page, "fixture")
        self.assertEqual(visited, [
            "https://higgsfield.ai/ai/video?model=happy-wan",
            "https://higgsfield.ai/ai/video?model=kling_4_5_preview",
        ])
        self.assertEqual(tag, "free gen 2 720p kling_4_5_preview")
        manager.update_notes.assert_called_once_with("fixture", tag)

    def test_redirect_to_wrong_model_is_not_recorded_as_its_free_gen(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="")
        manager.update_notes.return_value = True

        def navigate(page, url, **kwargs):
            page.url = URL if "happy-wan" in url else url

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=navigate), \
             patch.object(profiles_api, "read_free_gens", side_effect=[
                 {"count": 0}, {"count": 0}, {"count": 1, "quality": "480p"}, {"count": 0}
             ]) as read:
            tag = profiles_api.check_free_gen_full_flow(page, "fixture")
        self.assertEqual(read.call_count, 3)
        self.assertEqual(tag, "free gen 1 480p kling_4_5_preview")

    def test_redirect_while_reading_does_not_save_wrong_model(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="")
        manager.update_notes.return_value = True

        def read(page, **kwargs):
            if page.url == URL:
                page.url = "https://higgsfield.ai/ai/video?model=other"
            return {"count": 1, "quality": "720p"}

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=lambda page, url, **kwargs: setattr(page, "url", url)), \
             patch.object(profiles_api, "read_free_gens", side_effect=read):
            tag = profiles_api.check_free_gen_full_flow(page, "fixture")
        self.assertIsNone(tag)
        manager.update_notes.assert_not_called()

    def test_missing_controls_after_full_check_set_no_free(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="previous tag")
        manager.update_notes.return_value = True
        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=lambda page, url, **kwargs: setattr(page, "url", url)), \
             patch.object(profiles_api, "read_free_gens", return_value=None) as read:
            self.assertEqual(profiles_api.check_free_gen_full_flow(page, "fixture"), "không free")
        self.assertEqual(read.call_count, 5)
        manager.update_notes.assert_called_once_with("fixture", "không free")

    def test_reloads_twice_when_result_is_still_negative(self):
        results = [{"count": 0}, {"count": 0}, {"count": 1, "quality": "720p"}] + [{"count": 0}] * 7
        tag, page, manager, read = self.run_check(results)
        self.assertEqual(tag, "free gen 1 720p")
        self.assertEqual(page.reload.call_count, 2)
        self.assertEqual(read.call_count, 3)
        manager.update_notes.assert_called_once_with("fixture", "free gen 1 720p")

    def test_missing_controls_replace_old_free_tag_after_full_confirmation(self):
        tag, page, manager, read = self.run_check([None] * 10, saved="free gen 3 720p")
        self.assertEqual(tag, "không free")
        self.assertEqual(page.reload.call_count, 2)
        self.assertEqual(read.call_count, 6)
        for call in read.call_args_list[3:5]:
            self.assertEqual(call.kwargs["timeout_ms"], profiles_api.FREE_GEN_OTHER_READ_MS)
            self.assertEqual(call.kwargs["negative_grace_ms"], profiles_api.FREE_GEN_OTHER_GRACE_MS)
        self.assertEqual(read.call_args.kwargs["timeout_ms"], 12500)
        self.assertEqual(read.call_args.kwargs["negative_grace_ms"], 5000)
        manager.update_notes.assert_called_once_with("fixture", "không free")

    def test_persistent_negative_can_still_set_no_free(self):
        tag, page, manager, read = self.run_check([{"count": 0}] * 10)
        self.assertEqual(tag, "không free")
        self.assertEqual(page.reload.call_count, 2)
        self.assertEqual(read.call_count, 6)
        for call in read.call_args_list[3:5]:
            self.assertEqual(call.kwargs["timeout_ms"], profiles_api.FREE_GEN_OTHER_READ_MS)
            self.assertEqual(call.kwargs["negative_grace_ms"], profiles_api.FREE_GEN_OTHER_GRACE_MS)
        self.assertEqual(read.call_args.kwargs["timeout_ms"], 12500)
        self.assertEqual(read.call_args.kwargs["negative_grace_ms"], 5000)
        manager.update_notes.assert_called_once_with("fixture", "không free")

    def test_final_genjutsu_recheck_can_find_free_gen(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="old")
        manager.update_notes.return_value = True
        reads = []

        def read(page, **kwargs):
            reads.append(page.url)
            if len(reads) == 6:
                return {"count": 4, "quality": "720p"}
            return {"count": 0}

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=lambda page, url, **kwargs: setattr(page, "url", url)), \
             patch.object(profiles_api, "read_free_gens", side_effect=read):
            tag = profiles_api.check_free_gen_full_flow(page, "fixture", confirm_reload=True)
        self.assertEqual(reads, [
            URL, URL, URL,
            "https://higgsfield.ai/ai/video?model=happy-wan",
            "https://higgsfield.ai/ai/video?model=kling_4_5_preview",
            URL,
        ])
        self.assertEqual(tag, "free gen 4 720p")
        self.assertEqual(page.wait_for_timeout.call_args.args[0], 5000)
        manager.update_notes.assert_called_once_with("fixture", tag)

    def test_final_genjutsu_navigation_failure_keeps_old_tag(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="old")

        def navigate(page, url, **kwargs):
            if url == URL:
                raise RuntimeError("navigation failed")
            page.url = url

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=navigate), \
             patch.object(profiles_api, "read_free_gens", return_value={"count": 0}):
            self.assertIsNone(profiles_api.check_free_gen_full_flow(page, "fixture"))
        manager.update_notes.assert_not_called()

    def test_final_genjutsu_redirect_keeps_old_tag(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="old")

        def navigate(page, url, **kwargs):
            page.url = "https://higgsfield.ai/auth/sign-in" if url == URL else url

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=navigate), \
             patch.object(profiles_api, "read_free_gens", return_value={"count": 0}):
            self.assertIsNone(profiles_api.check_free_gen_full_flow(page, "fixture"))
        manager.update_notes.assert_not_called()

    def test_reload_failure_does_not_write_a_result(self):
        page = Mock(url=URL)
        page.reload.side_effect = RuntimeError("Không tải lại được")
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="free gen 2 720p")
        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "read_free_gens", return_value={"count": 0}):
            self.assertIsNone(profiles_api.check_free_gen_full_flow(page, "fixture", confirm_reload=True))
        manager.update_notes.assert_not_called()

    def test_happy_wan_navigation_failure_still_tags_no_free(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="old tag")
        manager.update_notes.return_value = True

        def navigate(page, url, **kwargs):
            if "happy-wan" in url:
                raise RuntimeError("net::ERR_ABORTED")
            page.url = url

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=navigate), \
             patch.object(profiles_api, "read_free_gens", return_value={"count": 0}):
            self.assertEqual(profiles_api.check_free_gen_full_flow(page, "fixture"), "không free")
        manager.update_notes.assert_called_once_with("fixture", "không free")

    def test_happy_wan_failure_still_checks_kling(self):
        page = Mock(url=URL)
        manager = Mock()
        manager.get_profile.return_value = SimpleNamespace(notes="old tag")
        manager.update_notes.return_value = True

        def navigate(page, url, **kwargs):
            if "happy-wan" in url:
                raise RuntimeError("net::ERR_ABORTED")
            page.url = url

        def read(page, **kwargs):
            return {"count": 1, "quality": "720p"} if "kling" in page.url else {"count": 0}

        with patch.object(profiles_api, "manager", manager), \
             patch.object(profiles_api, "navigate_higgsfield", side_effect=navigate), \
             patch.object(profiles_api, "read_free_gens", side_effect=read):
            self.assertEqual(profiles_api.check_free_gen_full_flow(page, "fixture"), "free gen 1 720p kling_4_5_preview")
        manager.update_notes.assert_called_once_with("fixture", "free gen 1 720p kling_4_5_preview")


if __name__ == "__main__":
    unittest.main()


def test_compact_check_zoom_survives_navigation_and_reload():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.route('https://higgsfield.ai/**', lambda route: route.fulfill(body='<html><body>fixture</body></html>', content_type='text/html'))
            page.goto(URL)
            manager = Mock()
            manager.get_profile.return_value = SimpleNamespace(notes='')
            manager.update_notes.return_value = True
            with patch.object(profiles_api, 'manager', manager), \
                 patch.object(profiles_api, 'read_free_gens', return_value={'count': 1, 'disabled': False, 'quality': '720p'}), \
                 patch.object(profiles_api, 'FREE_GEN_GENJUTSU_SETTLE_MS', 0):
                assert profiles_api.check_free_gen_full_flow(page, 'fixture', page_settle_ms=0, compact_view=True) == 'free gen 1 720p'
            assert page.evaluate('document.documentElement.style.zoom') == '67%'
            page.reload()
            assert page.evaluate('document.documentElement.style.zoom') == '67%'
            page.goto('https://higgsfield.ai/ai/video?model=happy-wan')
            assert page.evaluate('document.documentElement.style.zoom') == '67%'
        finally:
            browser.close()



def test_check_flow_skips_disabled_models_and_preserves_empty_selection():
    page = Mock()
    page.url = URL
    manager = Mock()
    manager.get_profile.return_value = SimpleNamespace(notes='old tag')
    manager.update_notes.return_value = True
    visits = []
    def navigate(target, url, **kwargs):
        visits.append(url)
        target.url = url
    def read(target, **kwargs):
        if 'kling_4_5_preview' in target.url:
            return {'count': 1, 'quality': '720p', 'disabled': False}
        return {'count': 0, 'disabled': True}
    with patch.object(profiles_api, 'manager', manager), \
         patch.object(profiles_api, 'navigate_higgsfield', side_effect=navigate), \
         patch.object(profiles_api, 'read_free_gens', side_effect=read):
        tag = profiles_api.check_free_gen_full_flow(page, 'fixture', steps=['genjutsu', 'kling', 'genjutsu_final'])
        assert tag == 'free gen 1 720p kling_4_5_preview'
        assert all('happy-wan' not in url for url in visits)
        manager.update_notes.reset_mock()
        assert profiles_api.check_free_gen_full_flow(page, 'fixture', steps=[]) is None
        manager.update_notes.assert_not_called()


def test_check_flow_can_skip_initial_and_final_genjutsu():
    page = Mock()
    page.url = URL
    manager = Mock()
    manager.get_profile.return_value = SimpleNamespace(notes='old')
    manager.update_notes.return_value = True
    visits = []
    def navigate(target, url, **kwargs):
        visits.append(url)
        target.url = url
    with patch.object(profiles_api, 'manager', manager), \
         patch.object(profiles_api, 'navigate_higgsfield', side_effect=navigate), \
         patch.object(profiles_api, 'read_free_gens', return_value={'count': 0, 'disabled': True}):
        assert profiles_api.check_free_gen_full_flow(page, 'fixture', steps=['happywan', 'kling']) == 'không free'
    assert len(visits) == 2
    assert 'happy-wan' in visits[0] and 'kling_4_5_preview' in visits[1]
    page.reload.assert_not_called()
