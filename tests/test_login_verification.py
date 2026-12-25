import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.api.profiles import (_handle_login_verification, _has_visible_turnstile_frame,
                              _new_sso_callback_page, _sso_verification_diagnostics)


class LoginVerificationTests(unittest.TestCase):
    def test_sso_diagnostics_only_exposes_counts_and_visibility(self):
        frame = SimpleNamespace(url='https://challenges.cloudflare.com/secret-token',
                                frame_element=lambda: SimpleNamespace(is_visible=lambda **kw: True))
        page = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback?secret=token',
                               is_closed=lambda: False, frames=[frame],
                               evaluate=lambda script: 'visible',
                               locator=lambda selector: SimpleNamespace(count=lambda: 1))
        diagnostics = _sso_verification_diagnostics(page, SimpleNamespace(pages=[page]))
        self.assertEqual(diagnostics['cf_frames'], 1)
        self.assertEqual(diagnostics['visible_cf_frames'], 1)
        self.assertEqual(diagnostics['current_tab'], 1)
        self.assertEqual(diagnostics['challenge_stage'], 1)
        self.assertNotIn('secret', str(diagnostics))
        self.assertNotIn('token', str(diagnostics))

    def test_detects_visible_challenge_frame_even_if_page_locator_cannot_see_it(self):
        frame = SimpleNamespace(url='https://challenges.cloudflare.com/cdn-cgi/challenge-platform/widget',
                                frame_element=lambda: SimpleNamespace(is_visible=lambda **kw: True))
        page = SimpleNamespace(frames=[frame])
        self.assertTrue(_has_visible_turnstile_frame(page))

    def test_ignores_hidden_and_unrelated_frames(self):
        hidden = SimpleNamespace(url='https://challenges.cloudflare.com/turnstile',
                                 frame_element=lambda: SimpleNamespace(is_visible=lambda **kw: False))
        other = SimpleNamespace(url='https://example.com/', frame_element=Mock())
        self.assertFalse(_has_visible_turnstile_frame(SimpleNamespace(frames=[hidden, other])))
        other.frame_element.assert_not_called()

    def test_switches_from_hidden_callback_to_visible_existing_callback(self):
        hidden = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback?old',
                                 is_closed=lambda: False, evaluate=lambda script: 'hidden')
        visible = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback?new',
                                  is_closed=lambda: False, evaluate=lambda script: 'visible')
        context = SimpleNamespace(pages=[visible, hidden])
        self.assertIs(_new_sso_callback_page(hidden, context, [visible, hidden]), visible)

    def test_keeps_callback_if_visible_tab_cannot_be_identified(self):
        current = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback',
                                  is_closed=lambda: False, evaluate=lambda script: 'hidden')
        other = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback?old',
                                is_closed=lambda: False, evaluate=lambda script: 'hidden')
        self.assertIs(_new_sso_callback_page(current, SimpleNamespace(pages=[other, current]),
                                              [other, current]), current)

    def test_follows_visible_existing_callback_from_hidden_microsoft_tab(self):
        microsoft = SimpleNamespace(url='https://login.microsoftonline.com/consumers/',
                                    is_closed=lambda: False, evaluate=lambda script: 'hidden')
        callback = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback?rp=video',
                                   is_closed=lambda: False, evaluate=lambda script: 'visible')
        context = SimpleNamespace(pages=[callback, microsoft])
        self.assertIs(_new_sso_callback_page(microsoft, context, [callback, microsoft]), callback)

    def test_keeps_visible_microsoft_tab_instead_of_old_callback(self):
        microsoft = SimpleNamespace(url='https://login.microsoftonline.com/consumers/',
                                    is_closed=lambda: False, evaluate=lambda script: 'visible')
        callback = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback?rp=video',
                                   is_closed=lambda: False, evaluate=lambda script: 'hidden')
        context = SimpleNamespace(pages=[callback, microsoft])
        self.assertIs(_new_sso_callback_page(microsoft, context, [callback, microsoft]), microsoft)

    def test_follows_only_new_sso_callback_tab(self):
        current = SimpleNamespace(url='https://login.microsoft.com/', is_closed=lambda: False)
        old = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback', is_closed=lambda: False)
        new = SimpleNamespace(url='https://higgsfield.ai/auth/sso-callback?x=1', is_closed=lambda: False)
        context = SimpleNamespace(pages=[current, old, new])
        self.assertIs(_new_sso_callback_page(current, context, [current, old]), new)
        self.assertIs(_new_sso_callback_page(current, context, [current, old, new]), current)

    def test_clicks_visible_clerk_widget_before_login_is_ready(self):
        widget = SimpleNamespace(count=lambda: 1, is_visible=lambda **kw: True,
                                 bounding_box=lambda: {'x': 100, 'y': 200, 'width': 300, 'height': 60})
        page = SimpleNamespace(locator=lambda selector: SimpleNamespace(first=widget),
                               mouse=SimpleNamespace(move=Mock(), down=Mock(), up=Mock()),
                               wait_for_timeout=Mock())
        self.assertTrue(_handle_login_verification(page))
        page.mouse.move.assert_called_once_with(145, 230)
        page.mouse.down.assert_called_once()
        page.mouse.up.assert_called_once()

    def test_uses_existing_turnstile_handler_when_frame_is_visible(self):
        empty = SimpleNamespace(count=lambda: 0)
        frame = SimpleNamespace(is_visible=lambda **kw: True)
        frames = SimpleNamespace(count=lambda: 1, nth=lambda index: frame)
        page = SimpleNamespace(locator=lambda selector: SimpleNamespace(first=empty)
                               if selector == '#clerk-captcha' else frames)
        with patch('app.services.stealth.solve_cloudflare_turnstile', return_value=True) as solve:
            self.assertTrue(_handle_login_verification(page))
        solve.assert_called_once_with(page, timeout_sec=10)

    def test_ignores_absent_or_hidden_verification(self):
        empty = SimpleNamespace(count=lambda: 0)
        frames = SimpleNamespace(count=lambda: 1, nth=lambda index: SimpleNamespace(is_visible=lambda **kw: False))
        page = SimpleNamespace(locator=lambda selector: SimpleNamespace(first=empty)
                               if selector == '#clerk-captcha' else frames)
        self.assertFalse(_handle_login_verification(page))


if __name__ == '__main__':
    unittest.main()
