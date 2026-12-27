import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.services import window_layout


class WindowLayoutTests(unittest.TestCase):
    def test_grid_fits_work_area_without_overlap(self):
        for count in range(2, 9):
            with self.subTest(count=count):
                bounds = window_layout.grid_bounds(count, (10, 20, 1930, 1060))
                self.assertEqual(len(bounds), count)
                for i, rect in enumerate(bounds):
                    self.assertGreaterEqual(rect['left'], 10)
                    self.assertGreaterEqual(rect['top'], 20)
                    self.assertLessEqual(rect['left'] + rect['width'], 1930)
                    self.assertLessEqual(rect['top'] + rect['height'], 1060)
                    for other in bounds[i + 1:]:
                        self.assertTrue(rect['left'] + rect['width'] <= other['left']
                                        or other['left'] + other['width'] <= rect['left']
                                        or rect['top'] + rect['height'] <= other['top']
                                        or other['top'] + other['height'] <= rect['top'])

    def test_only_current_visible_runners_are_moved(self):
        page = SimpleNamespace(is_closed=lambda: False)
        session = Mock()
        session.send.side_effect = lambda method, *args: {'windowId': 42} if method == 'Browser.getWindowForTarget' else {}
        context = SimpleNamespace(pages=[page], new_cdp_session=Mock(return_value=session))
        browser = SimpleNamespace(contexts=[context])
        playwright = SimpleNamespace(chromium=Mock())
        manager = Mock()
        manager.__enter__ = Mock(return_value=playwright)
        manager.__exit__ = Mock(return_value=False)
        runners = [('one', SimpleNamespace(profile_dir='one')), ('two', SimpleNamespace(profile_dir='two'))]
        with patch.object(window_layout, 'primary_work_area', return_value=(0, 0, 1200, 800)), \
             patch('playwright.sync_api.sync_playwright', return_value=manager), \
             patch('app.browser.profile_debug_ports', return_value=[1234]), \
             patch('app.downloads.connect_profile_browser', return_value=browser) as connect:
            window_layout.arrange_visible_browsers(runners, lambda profile_id, runner: profile_id == 'one')
        connect.assert_called_once()
        self.assertIn(('Browser.setWindowBounds', {'windowId': 42, 'bounds': {'left': 0, 'top': 0, 'width': 600, 'height': 800}}),
                      [call.args for call in session.send.call_args_list])
        session.detach.assert_called_once()


if __name__ == '__main__':
    unittest.main()
