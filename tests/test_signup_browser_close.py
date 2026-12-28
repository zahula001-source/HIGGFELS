"""Regression tests for closing the correct profile after OTP and Free Gen checks.

The real signup worker runs against a simulated Microsoft recovery flow. Browser
launch/close and the profile store are isolated from the user's running profiles.
"""

import importlib.util
import io
import sys
import tempfile
import threading
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


VIDEO_URL = "https://higgsfield.ai/ai/video?model=genjutsu"


class RecoveryLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector
        self.first = self.last = self

    def count(self):
        if self.selector == "body":
            return 1
        if self.page.stage == "proof":
            return int("#iProofEmail" in self.selector or "#iSelectProofAction" in self.selector)
        if self.page.stage == "otp":
            return int("#iOttText" in self.selector or "#iVerifyCodeAction" in self.selector)
        if self.page.stage == "rejected":
            return int(any(text in self.selector for text in (
                "#iOttText", "#iVerifyCodeError", "Use a different verification option",
            )))
        return 0

    def nth(self, index):
        return self

    def is_visible(self, **kwargs):
        return bool(self.count())

    def is_enabled(self):
        return True

    def inner_text(self, **kwargs):
        if self.page.stage == "rejected" and self.selector != "body":
            return "That code didn't work. Check the code and try again."
        return "Verify your email - Send code" if self.page.stage == "proof" else "Enter code"

    def fill(self, value, **kwargs):
        self.page.filled.append(value)

    def click(self, **kwargs):
        if "#iSelectProofAction" in self.selector:
            self.page.stage = "otp"
        elif "#iVerifyCodeAction" in self.selector:
            self.page.stage = "done"
            self.page.url = VIDEO_URL
        elif "Use a different verification option" in self.selector:
            self.page.retry_events.append("choose verification")

    def filter(self, **kwargs):
        return self


class RecoveryPage:
    def __init__(self, recover_otp=True):
        self.url = VIDEO_URL
        self.stage = "initial"
        self.recover_otp = recover_otp
        self.frames = []
        self.filled = []
        self.retry_events = []

    def is_closed(self):
        return False

    def locator(self, selector):
        return RecoveryLocator(self, selector)

    def bring_to_front(self):
        pass

    def wait_for_timeout(self, milliseconds):
        if self.stage == "rejected" and 2500 <= milliseconds <= 6500:
            self.retry_events.append("wait")
        if self.recover_otp and milliseconds == 800 and self.stage == "initial":
            self.stage = "proof"
            self.url = "https://account.live.com/proofs/Verify"

    def wait_for_url(self, *args, **kwargs):
        raise RuntimeError("No quiz redirect")

    def goto(self, url, **kwargs):
        self.url = url

    def go_back(self, **kwargs):
        self.retry_events.append("back")
        self.stage = "proof"

    def reload(self, **kwargs):
        pass

    def evaluate(self, *args):
        return False

    def evaluate_handle(self, *args):
        return SimpleNamespace(as_element=lambda: None)


class SignupBrowserCloseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="signup_close_test_")
        self.addCleanup(temporary.cleanup)
        profile_dir = Path(temporary.name)
        (profile_dir / "cdp_port.txt").write_text("12345", encoding="utf-8")
        (profile_dir / "ms_account.txt").write_text(
            "primary@example.com|password|refresh|client|backup@fviainboxes.com|secret",
            encoding="utf-8",
        )
        self.profile = SimpleNamespace(
            id="signup-test", name="Test profile", notes="", user_data_dir=str(profile_dir)
        )
        self.manager = SimpleNamespace(
            get_profile=Mock(return_value=self.profile), _save=Mock()
        )
        manager_module = types.ModuleType("app.manager")
        manager_module.manager = self.manager
        manager_module.account_file = lambda profile: Path(profile.user_data_dir) / "ms_account.txt"
        manager_module.save_account = lambda profile, raw: manager_module.account_file(profile).write_text(raw, encoding="utf-8")
        browser_module = types.ModuleType("app.browser")
        for name in (
            "launch_profile_with_fallback", "close_profile", "is_running", "list_running",
            "prepare_chrome_136_profile",
            "ensure_profile_network_mode",
            "register_runner_exit_callback", "last_profile_engine",
        ):
            setattr(browser_module, name, Mock())
        browser_module.close_profile.return_value = {"status": "closed"}
        browser_module.profile_runtime_dir = lambda profile, engine: profile.user_data_dir
        browser_module.profile_debug_ports = lambda runtime: [
            int((Path(runtime) / "cdp_port.txt").read_text(encoding="utf-8").strip())
        ] if (Path(runtime) / "cdp_port.txt").exists() else []
        browser_module.running_lock = threading.Lock()
        browser_module.profile_lock = lambda profile_id: threading.RLock()
        self.runner = Mock(pid=123, profile_dir=str(profile_dir))
        self.runner.poll.return_value = None
        browser_module.running_browsers = {self.profile.id: self.runner}
        browser_module.list_running.return_value = {self.profile.id: self.runner.pid}
        self.close_profile = browser_module.close_profile
        modules = patch.dict(sys.modules, {
            "app.manager": manager_module, "app.browser": browser_module,
        })
        modules.start()
        self.addCleanup(modules.stop)

        source = Path(__file__).resolve().parents[1] / "app" / "api" / "profiles.py"
        spec = importlib.util.spec_from_file_location("signup_profiles_under_test", source)
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        j2_proxy = patch("app.services.j2proxy.profile_for_launch", side_effect=lambda profile: (profile, False))
        j2_proxy.start()
        self.addCleanup(j2_proxy.stop)
        for target in ("app.services.j2proxy.reserve_pool_launch", "app.services.j2proxy.release_pool_launch"):
            mocked = patch(target)
            mocked.start()
            self.addCleanup(mocked.stop)

        self.page = RecoveryPage()
        self.context = SimpleNamespace(pages=[self.page])
        self.playwright = SimpleNamespace(
            chromium=SimpleNamespace(connect_over_cdp=Mock(return_value=SimpleNamespace(
                contexts=[self.context]
            ))),
            stop=Mock(),
        )
        self.sync_playwright = Mock(return_value=SimpleNamespace(start=lambda: self.playwright))
        self.thread = Mock()
        self.worker = None

        def capture_worker(*args, **kwargs):
            self.worker = kwargs["target"]
            return self.thread

        for target, replacement in (
            ("threading.Thread", capture_worker),
            ("time.sleep", lambda _: None),
            ("playwright.sync_api.sync_playwright", self.sync_playwright),
        ):
            mocked = patch(target, replacement)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.api.install_upgrade_plan_guard = Mock()
        self.api.wait_video_login_state = Mock(return_value=True)
        self.api.click_use_password = Mock(return_value=False)
        self.api.fetch_roundcube_messages = Mock(side_effect=self.api.MailboxAccessDenied("denied"))
        self.api.read_code_in_fviainboxes_tab = Mock(return_value="123456")
        self.api.read_free_gens = Mock(return_value={"count": 1, "enabled": True, "disabled": False})
        self.api.read_quality = Mock(return_value="480p")
        self.output = io.StringIO()

    def start_signup(self, keep_open=False, manual_open=False):
        return self.api.auto_signup_endpoint(
            self.profile.id, keep_open=keep_open, engine="cloakbrowser", manual_open=manual_open,
        )

    def test_sso_callback_reaches_watchdog_without_restarting_microsoft_login(self):
        class WatchdogReached(BaseException):
            pass

        self.page.recover_otp = False
        self.page.url = 'https://higgsfield.ai/auth/sso-callback?rp=%2Fai%2Fvideo'
        self.api.wait_video_login_state = Mock(return_value=None)
        self.api.start_higgsfield_microsoft_fallback = Mock(return_value='not_ready')
        self.start_signup(keep_open=True)
        real_print = print

        def observe_print(*args, **kwargs):
            if args and args[0] == 'Handling post-login popups...':
                raise WatchdogReached()
            real_print(*args, **kwargs)

        with patch('builtins.print', side_effect=observe_print):
            with self.assertRaises(WatchdogReached):
                self.worker()
        self.api.start_higgsfield_microsoft_fallback.assert_not_called()

    def test_sso_callback_checks_visible_widget_even_without_frames(self):
        class VerificationReached(BaseException):
            pass

        self.page.recover_otp = False
        self.page.url = 'https://higgsfield.ai/auth/sso-callback?rp=%2Fai%2Fvideo'
        self.api.wait_video_login_state = Mock(return_value=None)
        original_locator = self.page.locator
        def locator(selector):
            result = original_locator(selector)
            if selector == 'body':
                result.inner_text = lambda **kwargs: 'Wait just a moment...'
            return result
        self.page.locator = locator
        self.start_signup(keep_open=True)
        with patch('app.services.stealth.click_full_page_sso_checkbox', side_effect=VerificationReached()) as click:
            with self.assertRaises(VerificationReached):
                self.worker()
        click.assert_called_once_with(self.page)

    def test_sso_callback_detects_challenge_frame_hidden_from_locators(self):
        class VerificationReached(BaseException):
            pass

        self.page.recover_otp = False
        self.page.url = 'https://higgsfield.ai/auth/sso-callback?rp=%2Fai%2Fvideo'
        self.page.frames = [SimpleNamespace(
            url='https://challenges.cloudflare.com/cdn-cgi/challenge-platform/widget',
            frame_element=lambda: SimpleNamespace(is_visible=lambda **kw: True),
        )]
        self.api.wait_video_login_state = Mock(return_value=None)
        self.start_signup(keep_open=True)
        with patch('app.services.stealth.solve_cloudflare_turnstile', side_effect=VerificationReached()) as solve:
            with self.assertRaises(VerificationReached):
                self.worker()
        solve.assert_called_once_with(self.page, timeout_sec=10)

    def test_sso_callback_handles_clerk_before_nested_turnstile_frame(self):
        class VerificationReached(BaseException):
            pass

        self.page.recover_otp = False
        self.page.url = 'https://higgsfield.ai/auth/sso-callback?rp=%2Fai%2Fvideo'
        self.api.wait_video_login_state = Mock(return_value=None)
        original_locator = self.page.locator
        widget = SimpleNamespace(count=lambda: 1, is_visible=lambda **kw: True,
                                 bounding_box=lambda: {'x': 100, 'y': 200, 'width': 300, 'height': 60})

        def locator(selector):
            if selector == '#clerk-captcha':
                return SimpleNamespace(first=widget)
            if 'iframe[src*="challenges.cloudflare.com"]' in selector:
                return SimpleNamespace(count=lambda: 1)
            return original_locator(selector)

        self.page.locator = locator
        self.api._handle_login_verification = Mock(side_effect=VerificationReached())
        self.start_signup(keep_open=True)
        with patch('app.services.stealth.solve_cloudflare_turnstile') as solve:
            with self.assertRaises(VerificationReached):
                self.worker()
        self.api._handle_login_verification.assert_called_once_with(self.page)
        solve.assert_not_called()

    def test_sso_callback_with_genjutsu_redirect_waits_for_late_widget(self):
        class VerificationReached(BaseException):
            pass

        self.page.recover_otp = False
        self.page.url = ('https://higgsfield.ai/auth/sso-callback?'
                         'rp=%2Fai%2Fvideo%3Fmodel%3Dgenjutsu')
        self.page.reload = Mock()
        self.api.wait_video_login_state = Mock(return_value=None)
        self.api._has_visible_clerk_verification = Mock(side_effect=[False, True])
        self.api._handle_login_verification = Mock(side_effect=VerificationReached())
        self.start_signup(keep_open=True)
        with patch('app.services.stealth.solve_cloudflare_turnstile', return_value=False):
            with self.assertRaises(VerificationReached):
                self.worker()
        # Only the initial probe is allowed; do not treat the callback's
        # redirect query as a video page or reload it before the widget appears.
        self.api.wait_video_login_state.assert_called_once()
        self.page.reload.assert_not_called()
        self.api._handle_login_verification.assert_called_once_with(self.page)

    def test_sso_callback_recognition_rejects_other_hosts(self):
        self.assertTrue(self.api._is_higgsfield_sso_callback(
            'https://higgsfield.ai/auth/sso-callback?rp=%2Fai%2Fvideo'))
        self.assertFalse(self.api._is_higgsfield_sso_callback(
            'https://example.com/auth/sso-callback'))

    def test_microsoft_fido_security_key_url_is_detected(self):
        self.assertTrue(self.api._is_microsoft_security_key_challenge(
            "https://login.microsoft.com/consumers/fido/create?mkt=vi-VN"
        ))
        self.assertFalse(self.api._is_microsoft_security_key_challenge(
            "https://higgsfield.ai/ai/video?model=genjutsu"
        ))

    def test_passkey_intro_clicks_only_the_visible_next_button(self):
        next_button = Mock()
        next_button.is_visible.return_value = True
        next_button.is_enabled.return_value = True
        buttons = Mock()
        buttons.count.return_value = 1
        buttons.nth.return_value = next_button
        page = Mock()
        page.url = "https://account.live.com/interrupt"
        page.locator.return_value.inner_text.return_value = (
            "Sign in faster with your face, fingerprint, or PIN. "
            "Create a passkey to sign in to your account."
        )
        page.get_by_role.return_value = buttons

        self.assertTrue(self.api._click_microsoft_passkey_intro_next(page))
        page.get_by_role.assert_called_once_with("button", name="Next", exact=True)
        next_button.click.assert_called_once()

        page.url = "https://example.com/interrupt"
        self.assertFalse(self.api._click_microsoft_passkey_intro_next(page))
        self.assertEqual(next_button.click.call_count, 1)
        page.url = "https://account.live.com/interrupt"
        page.locator.return_value.inner_text.return_value = "Help us protect your account. Add email."
        self.assertFalse(self.api._click_microsoft_passkey_intro_next(page))
        self.assertEqual(next_button.click.call_count, 1)

    def test_passkey_intro_advances_once_and_does_not_cancel_windows_security(self):
        self.page.recover_otp = False
        original_wait = self.page.wait_for_timeout

        def wait(milliseconds):
            if milliseconds == 800 and self.page.stage == "initial":
                self.page.stage = "passkey-intro"
                self.page.url = "https://account.live.com/interrupt"
            elif milliseconds == 1000 and self.page.stage == "passkey-challenge":
                self.page.stage = "done"
                self.page.url = VIDEO_URL
            else:
                original_wait(milliseconds)

        def click_next(page):
            page.stage = "passkey-challenge"
            page.url = "https://login.microsoft.com/consumers/fido/create"
            return True

        self.page.wait_for_timeout = wait
        self.api._is_microsoft_passkey_intro = Mock(side_effect=lambda page: page.stage == "passkey-intro")
        self.api._click_microsoft_passkey_intro_next = Mock(side_effect=click_next)
        self.api._dismiss_microsoft_security_key_challenge = Mock()
        self.api._send_escape_to_foreground_security_prompt = Mock(return_value=False)
        self.start_signup(keep_open=False)
        self.run_worker()

        self.api._click_microsoft_passkey_intro_next.assert_called_once_with(self.page)
        self.api._dismiss_microsoft_security_key_challenge.assert_not_called()
        self.assertNotIn("Temp email for verification", self.output.getvalue())

    def test_signup_consent_is_checked_only_when_present_and_unchecked(self):
        consent = Mock()
        consent.is_checked.side_effect = [False, True, True]
        label = Mock()
        label.count.return_value = 1
        label.is_visible.return_value = True
        label.locator.return_value.first = consent
        page = Mock()
        page.locator.return_value.first = label

        self.assertTrue(self.api._check_higgsfield_signup_consent(page))
        label.click.assert_called_once_with(force=True, timeout=2500)

        consent.is_checked.reset_mock()
        consent.is_checked.side_effect = None
        consent.is_checked.return_value = True
        label.click.reset_mock()
        self.assertTrue(self.api._check_higgsfield_signup_consent(page))
        label.click.assert_not_called()

    def test_missing_signup_consent_is_optional(self):
        page = Mock()
        label = page.locator.return_value.first
        label.count.return_value = 0

        self.assertIsNone(self.api._check_higgsfield_signup_consent(page))
        label.locator.assert_not_called()

    def test_fido_challenge_uses_escape_and_resumes_after_leaving_fido_url(self):
        page = SimpleNamespace(url="https://login.microsoft.com/consumers/fido/create")
        page.wait_for_timeout = Mock()

        def press_key(key):
            self.assertEqual(key, "Escape")
            page.url = "https://login.microsoftonline.com/common/oauth2/authorize"

        page.keyboard = SimpleNamespace(press=Mock(side_effect=press_key))
        page.locator = Mock()

        self.assertTrue(self.api._dismiss_microsoft_security_key_challenge(page))
        page.keyboard.press.assert_called_once_with("Escape")
        page.locator.assert_not_called()

    def test_fido_challenge_uses_native_escape_when_windows_security_is_foreground(self):
        page = SimpleNamespace(url="https://login.microsoft.com/consumers/fido/create")
        page.wait_for_timeout = Mock()
        page.keyboard = SimpleNamespace(press=Mock())
        page.locator = Mock()

        def dismiss_native_prompt():
            page.url = "https://login.microsoftonline.com/common/oauth2/authorize"
            return True

        with patch.object(
            self.api, "_send_escape_to_foreground_security_prompt", side_effect=dismiss_native_prompt
        ) as native_escape:
            self.assertTrue(self.api._dismiss_microsoft_security_key_challenge(page))

        native_escape.assert_called_once()
        page.keyboard.press.assert_not_called()
        page.locator.assert_not_called()

    def test_native_escape_targets_visible_security_dialog_when_other_app_is_foreground(self):
        import ctypes

        class FakeUser32:
            def __init__(self):
                self.posted = []

            def EnumWindows(self, callback, extra):
                callback(101, extra)

            def IsWindowVisible(self, hwnd):
                return True

            def GetWindowTextLengthW(self, hwnd):
                return len("Windows Security")

            def GetWindowTextW(self, hwnd, buffer, count):
                buffer.value = "Windows Security"
                return len(buffer.value)

            def SetForegroundWindow(self, hwnd):
                return False

            def GetForegroundWindow(self):
                return 202

            def PostMessageW(self, hwnd, message, key, detail):
                self.posted.append((hwnd, message, key))
                return True

        user32 = FakeUser32()
        self.assertTrue(self.api._send_escape_to_security_window(user32, ctypes))
        self.assertEqual(user32.posted, [(101, 0x0100, 0x1B), (101, 0x0101, 0x1B)])

    def test_fido_dismissal_rechecks_for_late_native_security_dialog(self):
        page = SimpleNamespace(url="https://login.microsoft.com/consumers/fido/create")
        page.keyboard = SimpleNamespace(press=Mock())
        page.locator = Mock()
        page.wait_for_timeout = Mock()
        with patch.object(
            self.api, "_send_escape_to_foreground_security_prompt", side_effect=[False, False, True]
        ) as native_escape:
            page.wait_for_timeout.side_effect = lambda _: setattr(
                page, "url", "https://login.microsoftonline.com/common/oauth2/authorize"
            ) if native_escape.call_count == 3 else None
            self.assertTrue(self.api._dismiss_microsoft_security_key_challenge(page))

        self.assertEqual(native_escape.call_count, 3)

    def test_fido_wait_resumes_when_url_leaves_challenge(self):
        page = SimpleNamespace(
            url="https://login.microsoft.com/consumers/fido/create",
            is_closed=Mock(return_value=False),
            wait_for_timeout=Mock(),
        )
        page.wait_for_timeout.side_effect = lambda _: setattr(
            page, "url", "https://login.microsoftonline.com/common/oauth2/authorize"
        )

        self.assertTrue(self.api._wait_for_microsoft_security_key_resolution(page))
        page.wait_for_timeout.assert_called_once_with(1000)

    def test_fido_wait_exits_when_tab_is_closed(self):
        page = SimpleNamespace(
            url="https://login.microsoft.com/consumers/fido/create",
            is_closed=Mock(return_value=True),
            wait_for_timeout=Mock(),
        )

        self.assertFalse(self.api._wait_for_microsoft_security_key_resolution(page))
        page.wait_for_timeout.assert_not_called()

    def test_fido_challenge_clicks_cancel_after_escape_does_not_dismiss_it(self):
        page = SimpleNamespace(url="https://login.microsoft.com/consumers/fido/create")
        page.keyboard = SimpleNamespace(press=Mock())
        page.wait_for_timeout = Mock()
        cancel = Mock()
        cancel.count.return_value = 1
        cancel.nth.return_value = cancel
        cancel.is_visible.return_value = True

        def click_cancel(**kwargs):
            page.url = "https://login.microsoftonline.com/common/oauth2/authorize"

        cancel.click.side_effect = click_cancel
        page.locator = Mock(return_value=cancel)

        self.assertTrue(self.api._dismiss_microsoft_security_key_challenge(page))
        self.assertEqual(page.keyboard.press.call_count, 1)
        cancel.click.assert_called_once()

    def run_worker(self):
        with redirect_stdout(self.output):
            self.worker()
        self.assertNotIn("Auto signup FATAL err", self.output.getvalue())
        self.assertNotIn(self.profile.id, self.api._running_signups)
        self.assertNotIn(self.profile.id, self.api._signup_options)

    def test_closes_after_successful_web_otp_and_free_gen_check(self):
        self.start_signup(keep_open=False)
        self.run_worker()
        self.api.fetch_roundcube_messages.assert_called_once()
        self.api.read_code_in_fviainboxes_tab.assert_called_once()
        self.assertEqual(self.api.read_free_gens.call_args_list[0].kwargs["timeout_ms"], self.api.FREE_GEN_AUTO_FIRST_WAIT_MS)
        self.assertEqual(self.api.read_free_gens.call_count, 1)
        self.assertEqual(self.api.read_free_gens.call_args.kwargs["negative_grace_ms"], self.api.FREE_GEN_GENJUTSU_NEGATIVE_GRACE_MS)
        self.assertIn("123456", self.page.filled)
        self.assertEqual(self.profile.notes, "free gen 1 480p")
        self.close_profile.assert_called_once_with(self.profile.id)
        self.playwright.stop.assert_called_once()
        self.assertIn("Đã đóng Chrome", self.output.getvalue())

    def test_microsoft_signin_identifier_is_handled_before_recovery_mailbox(self):
        original_locator = self.page.locator
        original_wait = self.page.wait_for_timeout
        events = []
        self.page.recover_otp = False
        self.page.stage = "initial"

        class SigninLocator(RecoveryLocator):
            def count(inner):
                return 1
            def input_value(inner, **kwargs):
                return ""
            def fill(inner, value, **kwargs):
                events.append("email")
            def press(inner, key, **kwargs):
                pass
            def click(inner, **kwargs):
                if "#idSIButton9" in inner.selector:
                    events.append("next")
                    inner.page.stage = "done"
                    inner.page.url = VIDEO_URL

        def locator(selector):
            if self.page.stage == "signin" and (
                '#i0116:not' in selector or '#idSIButton9' in selector
            ):
                return SigninLocator(self.page, selector)
            return original_locator(selector)

        def wait(ms):
            if ms == 800 and self.page.stage == "initial":
                self.page.stage = "signin"
                self.page.url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
            else:
                original_wait(ms)

        self.page.locator = locator
        self.page.wait_for_timeout = wait
        self.api.fetch_roundcube_messages.side_effect = lambda *args, **kwargs: events.append("mailbox")
        self.start_signup(keep_open=True)
        self.run_worker()
        self.assertEqual(events[:2], ["email", "next"])
        self.assertNotIn("mailbox", events)

    def test_password_unavailable_chooses_recovery_then_processes_otp(self):
        self.page.recover_otp = False
        original_wait = self.page.wait_for_timeout

        def wait(milliseconds):
            if milliseconds == 800 and self.page.stage == "initial":
                self.page.stage = "password-unavailable"
                self.page.url = "https://login.live.com/"
            else:
                original_wait(milliseconds)

        def select_recovery(page, address, **kwargs):
            self.assertEqual(address, "backup@fviainboxes.com")
            self.assertTrue(kwargs["require_unique"])
            kwargs["before_click"]()
            page.stage = "proof"
            page.url = "https://account.live.com/proofs/Verify"
            return True

        self.page.wait_for_timeout = wait
        self.api.has_microsoft_password_unavailable = Mock(
            side_effect=lambda page: page.stage == "password-unavailable"
        )
        self.api.click_recovery_email_tile = Mock(side_effect=select_recovery)
        self.start_signup()
        self.run_worker()

        self.api.click_recovery_email_tile.assert_called_once()
        self.assertEqual(self.api.click_recovery_email_tile.call_args.args,
                         (self.page, "backup@fviainboxes.com"))
        self.assertTrue(self.api.click_recovery_email_tile.call_args.kwargs["require_unique"])
        self.assertIn("backup@fviainboxes.com", self.page.filled)
        self.assertIn("123456", self.page.filled)
        self.assertEqual(self.profile.notes, "free gen 1 480p")
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_preserves_explicit_keep_chrome_after_successful_check(self):
        self.start_signup(keep_open=True)
        self.run_worker()
        self.api.read_code_in_fviainboxes_tab.assert_called_once()
        self.assertEqual(self.profile.notes, "free gen 1 480p")
        self.close_profile.assert_not_called()
        self.assertIn("theo yêu cầu", self.output.getvalue())

    def test_missing_free_gen_rechecks_genjutsu_before_closing(self):
        self.api.read_free_gens.return_value = None
        self.page.goto = Mock(wraps=self.page.goto)
        self.start_signup(keep_open=False)

        self.run_worker()

        self.assertEqual(self.api.read_free_gens.call_count, 6)
        self.assertEqual(self.page.goto.call_args_list[-1].args[0], VIDEO_URL)
        self.assertEqual(self.profile.notes, "không free")
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_waits_and_closes_manual_chrome_only_after_five_wrong_code_errors(self):
        codes = ["111111", "222222", "333333", "444444", "555555"]
        attempted = []

        def read_code(*args, exclude_codes, **kwargs):
            return codes[min(len(attempted), len(codes) - 1)]

        def auto_submit(page, code, first_visible, **kwargs):
            self.close_profile.assert_not_called()
            attempted.append(code)
            page.stage = "rejected"
            return False  # Segmented OTP can submit before the explicit click.

        self.api.read_code_in_fviainboxes_tab.side_effect = read_code
        self.api.fill_and_submit_otp = auto_submit
        self.start_signup(keep_open=True, manual_open=True)
        self.run_worker()

        self.assertEqual(attempted, codes)
        self.assertEqual(self.page.retry_events.count("back"), 2)
        self.close_profile.assert_called_once_with(self.profile.id)
        self.assertIn("mã sai quá 4 lần", self.profile.notes)

    def test_rejected_code_retries_latest_on_same_page_before_recovery(self):
        for retry_code in ("222222", "111111"):
            with self.subTest(retry_code=retry_code):
                attempted = []
                events = []
                self.page.stage = "initial"
                self.page.url = VIDEO_URL
                self.page.retry_events.clear()
                self.output = io.StringIO()

                def read_code(*args, **kwargs):
                    events.append(("read", kwargs, self.page.stage))
                    return "111111" if len(events) == 1 else retry_code

                def submit(page, code, first_visible, **kwargs):
                    attempted.append((code, kwargs.get("force_reenter", False)))
                    page.stage = "rejected" if len(attempted) == 1 else "done"
                    if page.stage == "done":
                        page.url = VIDEO_URL
                    return True

                self.api.read_code_in_fviainboxes_tab.side_effect = read_code
                self.api.fill_and_submit_otp = submit
                self.start_signup(keep_open=True)
                self.run_worker()
                self.assertEqual(attempted, [("111111", False), (retry_code, True)])
                self.assertEqual(events[1][2], "rejected")
                self.assertTrue(events[1][1]["refresh"])
                self.assertIs(events[1][1]["return_to"], self.page)
                self.assertNotIn("111111", events[1][1]["exclude_codes"])
                self.assertNotIn("back", self.page.retry_events)

    def test_retry_failure_or_missing_code_returns_to_recovery_email(self):
        for retry_code in ("222222", None):
            with self.subTest(retry_code=retry_code):
                attempts = []
                reads = []
                self.page.stage = "initial"
                self.page.url = VIDEO_URL
                self.page.retry_events.clear()
                self.page.filled.clear()
                self.output = io.StringIO()

                def read_code(*args, **kwargs):
                    reads.append((self.page.stage, list(self.page.retry_events)))
                    return ("111111", retry_code, "333333")[min(len(reads) - 1, 2)]

                def submit(page, code, first_visible, **kwargs):
                    attempts.append(code)
                    page.stage = "done" if code == "333333" else "rejected"
                    if page.stage == "done":
                        page.url = VIDEO_URL
                    return True

                self.api.read_code_in_fviainboxes_tab.side_effect = read_code
                self.api.fill_and_submit_otp = submit
                self.start_signup(keep_open=True)
                self.run_worker()
                self.assertEqual(attempts, ["111111"] + ([retry_code] if retry_code else []) + ["333333"])
                self.assertEqual(reads[1][0], "rejected")
                self.assertNotIn("back", reads[1][1])
                self.assertIn("back", reads[2][1])
                self.assertEqual(self.page.filled.count("backup@fviainboxes.com"), 2)

    def test_page_changed_during_mailbox_refresh_does_not_submit_or_go_back(self):
        attempts = []

        def read_code(*args, **kwargs):
            if attempts:
                self.page.stage = "done"
                self.page.url = VIDEO_URL
                return "222222"
            return "111111"

        def submit(page, code, first_visible, **kwargs):
            attempts.append(code)
            page.stage = "rejected"
            return True

        self.api.read_code_in_fviainboxes_tab.side_effect = read_code
        self.api.fill_and_submit_otp = submit
        self.start_signup(keep_open=True)
        self.run_worker()
        self.assertEqual(attempts, ["111111"])
        self.assertNotIn("back", self.page.retry_events)

    def test_retry_latest_uses_smail_or_roundcube_for_other_mailboxes(self):
        for mailbox in ("smail", "roundcube"):
            with self.subTest(mailbox=mailbox):
                Path(self.profile.user_data_dir, "ms_account.txt").write_text(
                    "primary@example.com|password|refresh|client|backup@example.com|secret", encoding="utf-8"
                )
                self.page.stage = "initial"
                self.page.url = VIDEO_URL
                self.page.retry_events.clear()
                self.output = io.StringIO()
                attempts = []
                if mailbox == "smail":
                    self.api.fetch_roundcube_messages = Mock(side_effect=self.api.MailboxAccessDenied("denied"))
                    self.api.read_code_in_smail_tab = Mock(side_effect=["111111", "222222"])
                else:
                    self.api.fetch_roundcube_messages = Mock(side_effect=[
                        ({"old"}, None), ({"old", "new"}, "111111"), ({"old", "new", "latest"}, "222222")
                    ])

                def submit(page, code, first_visible, **kwargs):
                    attempts.append(code)
                    page.stage = "rejected" if len(attempts) == 1 else "done"
                    if page.stage == "done":
                        page.url = VIDEO_URL
                    return True

                self.api.fill_and_submit_otp = submit
                self.start_signup(keep_open=True)
                self.run_worker()
                self.assertEqual(attempts, ["111111", "222222"])
                self.assertNotIn("back", self.page.retry_events)
                if mailbox == "smail":
                    self.assertTrue(self.api.read_code_in_smail_tab.call_args.kwargs["refresh"])
                else:
                    self.assertEqual(self.api.fetch_roundcube_messages.call_args.kwargs["timeout"], 15)

    def test_new_close_request_applies_to_already_running_signup(self):
        self.start_signup(keep_open=True)
        with redirect_stdout(self.output):
            self.start_signup(keep_open=False)
        self.thread.start.assert_called_once()
        self.run_worker()
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_signup_reserves_profile_before_network_mode_change(self):
        def assert_reserved(*args, **kwargs):
            self.assertIn(self.profile.id, self.api._running_signups)

        self.api.ensure_profile_network_mode.side_effect = assert_reserved
        self.start_signup()
        with redirect_stdout(self.output):
            self.start_signup(keep_open=True)
        self.api.ensure_profile_network_mode.assert_called_once()
        self.thread.start.assert_called_once()
        self.run_worker()

    def test_regular_check_preserves_note_and_closes_when_switch_never_loads(self):
        self.page.recover_otp = False
        self.api.read_free_gens.return_value = None
        self.start_signup(keep_open=False)
        self.run_worker()
        self.assertEqual(self.api.read_free_gens.call_count, 6)
        self.assertEqual(self.profile.notes, "không free")
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_check_free_gen_falls_back_to_happy_wan(self):
        self.page.recover_otp = False
        self.api.read_free_gens.side_effect = [
            None,
            None,
            None,
            {"count": 1, "enabled": True, "disabled": False},
            {"count": 1, "enabled": True, "disabled": False},
            {"count": 0}, {"count": 0}, {"count": 0}, {"count": 0}
        ]
        self.api.read_quality = Mock(return_value="720p")
        self.start_signup(keep_open=False)
        self.run_worker()
        self.assertEqual(self.api.read_free_gens.call_count, 4)
        self.assertEqual(self.profile.notes, "free gen 1 720p happy-wan")
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_homepage_login_stall_retries_then_closes_automatic_session(self):
        self.page.recover_otp = False
        self.page.evaluate = Mock(return_value="Login")
        self.api.wait_video_login_state.return_value = False
        self.api.video_login_state = Mock(return_value=False)
        self.start_signup(keep_open=False)

        self.run_worker()

        self.assertEqual(self.profile.notes, "⚠️ Cần đăng nhập thủ công")
        self.manager._save.assert_called_once()
        self.assertIn("sau 5 lần thử", self.output.getvalue())
        self.assertIn("trang có thể vẫn đang tải", self.output.getvalue())
        self.close_profile.assert_called_once_with(self.profile.id)
        self.playwright.stop.assert_called_once()

    def test_homepage_login_stall_preserves_manual_session(self):
        self.page.recover_otp = False
        self.page.evaluate = Mock(return_value="Login")
        self.api.wait_video_login_state.return_value = False
        self.api.video_login_state = Mock(return_value=False)
        self.start_signup(manual_open=True)

        self.run_worker()

        self.assertEqual(self.profile.notes, "⚠️ Cần đăng nhập thủ công")
        self.close_profile.assert_not_called()
        self.playwright.stop.assert_not_called()

    def test_manual_open_checks_all_models_and_keeps_chrome(self):
        self.page.recover_otp = False
        self.page.reload = Mock()
        self.start_signup(manual_open=True)
        self.run_worker()
        self.assertEqual(self.api.read_free_gens.call_count, 4)
        self.assertEqual(self.api.read_free_gens.call_args_list[0].kwargs["timeout_ms"], 12000)
        self.assertEqual(self.page.url, VIDEO_URL)
        self.assertEqual(self.profile.notes, "free gen 1 480p")
        self.page.reload.assert_not_called()
        self.close_profile.assert_not_called()
        self.playwright.stop.assert_not_called()

    def test_manual_open_missing_switch_tags_no_free_without_close(self):
        self.page.recover_otp = False
        self.page.reload = Mock()
        self.profile.notes = "existing tag"
        self.api.read_free_gens.return_value = None
        self.start_signup(manual_open=True)
        self.run_worker()
        self.assertEqual(self.api.read_free_gens.call_count, 5)
        self.assertEqual(self.page.reload.call_count, 1)
        self.assertEqual(self.profile.notes, "không free")
        self.close_profile.assert_not_called()
        self.playwright.stop.assert_not_called()

    def test_manual_open_returns_to_genjutsu_for_first_check(self):
        self.page.recover_otp = False
        self.page.reload = Mock()
        self.page.goto = Mock(wraps=self.page.goto)

        def leave_video(*args, **kwargs):
            self.page.url = "https://higgsfield.ai/ai/video?model=other"
            raise RuntimeError("No quiz redirect")

        self.page.wait_for_url = leave_video
        self.start_signup(manual_open=True)
        self.run_worker()
        self.assertEqual(self.api.read_free_gens.call_count, 4)
        self.assertEqual([call.args[0] for call in self.page.goto.call_args_list], [
            VIDEO_URL, "https://higgsfield.ai/ai/video?model=happy-wan",
            "https://higgsfield.ai/ai/video?model=kling_4_5_preview", VIDEO_URL,
        ])
        self.page.reload.assert_not_called()
        self.close_profile.assert_not_called()

    def test_manual_open_disabled_switch_tags_without_closing(self):
        self.page.recover_otp = False
        self.api.read_free_gens.return_value = {"count": 0, "enabled": False, "disabled": True}
        self.start_signup(manual_open=True)
        self.run_worker()
        self.assertEqual(self.profile.notes, "không free")
        self.close_profile.assert_not_called()

    def test_manual_open_off_switch_with_remaining_gens_is_free(self):
        self.page.recover_otp = False
        self.api.read_free_gens.return_value = {"count": 1, "enabled": False, "disabled": False}
        self.start_signup(manual_open=True)
        self.run_worker()
        self.assertEqual(self.profile.notes, "free gen 1 480p")
        self.close_profile.assert_not_called()

    def test_manual_open_is_preserved_when_delayed_signup_requests_close(self):
        self.page.recover_otp = False
        self.start_signup(keep_open=False)
        with redirect_stdout(self.output):
            self.start_signup(manual_open=True)
            self.start_signup(keep_open=False)
        self.run_worker()
        self.thread.start.assert_called_once()
        self.assertEqual(self.api.read_free_gens.call_count, 4)
        self.close_profile.assert_not_called()

    def test_manual_open_check_error_still_keeps_chrome(self):
        self.page.recover_otp = False
        self.api.read_free_gens.side_effect = RuntimeError("Page navigating")
        self.start_signup(manual_open=True)
        with redirect_stdout(self.output):
            self.worker()
        self.assertNotIn(self.profile.id, self.api._running_signups)
        self.assertNotIn(self.profile.id, self.api._signup_options)
        self.close_profile.assert_not_called()
        self.playwright.stop.assert_not_called()

    def test_manual_launch_passes_its_mode_to_login_worker(self):
        self.profile.extensions = ""
        self.api.video_tasks.clear()
        self.api.launch_profile_with_fallback.return_value = {"status": "already_running", "pid": 12}
        self.api.auto_signup_endpoint = Mock()
        req = self.api.LaunchRequest(manual_open=True, keep_open_after_check=False)
        result = self.api.launch_profile_endpoint(self.profile.id, req)
        self.assertTrue(result["ok"])
        self.assertTrue(self.api.auto_signup_endpoint.call_args.kwargs["manual_open"])

    def test_reports_close_failure_instead_of_claiming_chrome_closed(self):
        self.close_profile.return_value = {"status": "error", "message": "Runner did not stop"}
        self.start_signup(keep_open=False)
        self.run_worker()
        self.close_profile.assert_called_once_with(self.profile.id)
        self.assertIn("Runner did not stop", self.output.getvalue())
        self.assertNotIn("Đã đóng Chrome", self.output.getvalue())

    def test_old_signup_worker_does_not_close_a_new_runner(self):
        self.page.recover_otp = False
        self.start_signup(keep_open=False)
        new_runner = Mock(pid=456, poll=Mock(return_value=None))
        self.api.running_browsers[self.profile.id] = new_runner
        self.api._signup_runner_owners[self.profile.id] = new_runner
        new_result = {"result_id": "new"}
        self.api._signup_last_results[self.profile.id] = new_result

        with redirect_stdout(self.output):
            self.worker()

        self.close_profile.assert_not_called()
        self.assertIs(self.api.running_browsers[self.profile.id], new_runner)
        self.assertIs(self.api._signup_last_results[self.profile.id], new_result)
        self.assertNotIn("result_done", new_result)

    def test_original_manual_button_request_is_recognized_without_new_flag(self):
        req = self.api.LaunchRequest(
            headless=False, auto_random_fp=False, startup_urls="", startup_mode="once",
            enable_ext_btn2=False, enable_ext=True, keep_open_after_check=False,
            engine="cloakbrowser", generate_ip=False,
        )
        self.assertTrue(self.api._is_manual_launch(req))

    def test_other_legacy_launch_handlers_keep_their_original_mode(self):
        payloads = (
            {"keep_open_after_check": False, "enable_ext": True, "startup_urls": ""},
            {"enable_ext_btn2": False, "enable_ext": True, "startup_urls": ""},
            {"enable_ext_btn2": False, "keep_open_after_check": False, "manual_open": False},
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertFalse(self.api._is_manual_launch(self.api.LaunchRequest(**payload)))

    def test_manual_route_overrides_false_payload_and_keeps_runner_for_later_signup(self):
        self.profile.extensions = ""
        self.api.video_tasks.clear()
        self.api.launch_profile_with_fallback.return_value = {"status": "already_running", "pid": 12}
        self.api.list_running.return_value = {self.profile.id: 12}
        self.page.recover_otp = False
        req = self.api.LaunchRequest(manual_open=False, keep_open_after_check=False)
        with redirect_stdout(self.output):
            self.api.launch_manual_profile_endpoint(self.profile.id, req)
        self.run_worker()
        self.assertTrue(req.manual_open)
        self.assertTrue(req.keep_open_after_check)
        self.start_signup(keep_open=False)
        self.run_worker()
        self.assertEqual(self.api.read_free_gens.call_count, 8)
        self.close_profile.assert_not_called()

    def test_manual_session_protection_expires_for_a_different_runner(self):
        self.api._manual_open_sessions[self.profile.id] = 12
        self.api.list_running.return_value = {self.profile.id: 13}
        self.start_signup(keep_open=False)
        self.run_worker()
        self.close_profile.assert_called_once_with(self.profile.id)
        self.assertNotIn(self.profile.id, self.api._manual_open_sessions)

    def test_manual_open_keeps_old_tab_when_another_higgsfield_tab_appears(self):
        self.page.recover_otp = False
        self.page.close = Mock()
        second_page = RecoveryPage(recover_otp=False)
        self.context.pages.append(second_page)
        self.start_signup(manual_open=True)
        self.run_worker()
        self.page.close.assert_not_called()
        self.assertEqual([call.args[0] for call in self.api.read_free_gens.call_args_list], [second_page] * 4)
        self.close_profile.assert_not_called()

    def test_regular_signup_still_closes_old_tab_when_switching(self):
        self.page.recover_otp = False
        self.page.close = Mock()
        self.context.pages.append(RecoveryPage(recover_otp=False))
        self.start_signup(keep_open=False)
        self.run_worker()
        self.page.close.assert_called_once()
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_navigation_failure_keeps_chrome_and_existing_tag(self):
        self.page.url = 'about:blank'
        self.profile.notes = 'existing tag'
        self.page.goto = Mock(side_effect=RuntimeError('VPN connection interrupted'))
        self.start_signup(keep_open=False)
        self.run_worker()
        self.assertEqual(self.page.goto.call_count, 3)
        self.close_profile.assert_called_once_with(self.profile.id)
        self.api.read_free_gens.assert_not_called()
        self.assertEqual(self.profile.notes, 'existing tag')
        self.playwright.stop.assert_called_once()
        self.assertNotIn('sau khi hoàn tất cập nhật', self.output.getvalue())

    def test_domcontentloaded_navigation_continues_signup_after_ip_change(self):
        self.page.url = 'about:blank'
        self.page.goto = Mock(wraps=self.page.goto)
        self.start_signup(keep_open=False)
        self.run_worker()
        self.assertEqual(self.page.goto.call_args_list[0].kwargs['wait_until'], 'domcontentloaded')
        self.assertEqual(self.profile.notes, 'free gen 1 480p')
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_incomplete_login_closes_chrome_without_claiming_success(self):
        self.page.recover_otp = False
        self.api.wait_video_login_state.return_value = None
        self.profile.notes = 'existing tag'
        continue_button = Mock()
        continue_button.first = continue_button
        continue_button.is_visible.return_value = True
        original_locator = self.page.locator
        self.page.locator = lambda selector: (
            continue_button if selector == 'button:has-text("Continue with Microsoft"):visible'
            else original_locator(selector)
        )

        self.start_signup(keep_open=False)
        self.run_worker()

        continue_button.click.assert_called_once()
        self.assertEqual(self.profile.notes, "⚠️ Cần đăng nhập thủ công")
        self.close_profile.assert_called_once_with(self.profile.id)
        self.api.read_free_gens.assert_not_called()
        self.assertNotIn('sau khi hoàn tất cập nhật', self.output.getvalue())

    def test_new_login_panel_uses_microsoft_fallback_before_retrying_signup(self):
        self.page.recover_otp = False
        self.api.wait_video_login_state.return_value = False
        self.api.video_login_state = Mock(return_value=False)
        panel = {'open': False}
        self.api.has_higgsfield_login_dialog = Mock(side_effect=lambda page: panel['open'])
        self.api._check_higgsfield_signup_consent = Mock(return_value=None)
        self.api.has_microsoft_password_lockout = Mock(return_value=True)
        signup = Mock()
        signup.first = signup
        signup.is_visible.return_value = True
        signup.click.side_effect = lambda **kwargs: panel.update(open=True)
        original_locator = self.page.locator
        self.page.locator = lambda selector: signup if selector == '.hfnav-auth-signup' else original_locator(selector)

        def open_microsoft(page):
            page.url = 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize'
            return 'started'

        self.api.start_higgsfield_microsoft_fallback = Mock(side_effect=open_microsoft)
        self.start_signup(keep_open=True)
        self.run_worker()

        signup.click.assert_called_once()
        self.api.start_higgsfield_microsoft_fallback.assert_called_once_with(self.page)
        self.assertIn('Đã mở đăng nhập Microsoft bằng phiên hiện tại.', self.output.getvalue())
        self.assertNotIn('Sign up did not open Microsoft sign-in', self.output.getvalue())

    def test_logged_out_video_restarts_login_then_resumes_recovery(self):
        self.page.recover_otp = False
        self.api.wait_video_login_state.side_effect = [True, False, True, True]
        self.api.video_login_state = Mock(return_value=False)

        def restart(page, context):
            page.url = 'https://account.live.com/proofs/Verify'
            page.stage = 'proof'
            return page, 'navigated'

        self.api.restart_higgsfield_login = Mock(side_effect=restart)
        self.start_signup(keep_open=False)
        self.run_worker()
        self.api.restart_higgsfield_login.assert_called_once_with(self.page, self.context)
        self.assertIn('backup@fviainboxes.com', self.page.filled)
        self.assertEqual(self.profile.notes, 'free gen 1 480p')
        self.assertNotIn('tải lại trang video', self.output.getvalue())

    def test_logged_out_video_reopens_twice_and_stops_after_six_attempts(self):
        self.page.recover_otp = False
        self.api.wait_video_login_state.side_effect = [True] + [False] * 20
        self.api.video_login_state = Mock(return_value=False)
        events = []
        def attempt(page, context):
            events.append('attempt')
            return page, 'waiting'
        self.api.restart_higgsfield_login = Mock(side_effect=attempt)
        self.api._restart_signup_browser = Mock(side_effect=lambda *args, **kwargs: (events.append('reopen_pause' if kwargs.get('pause_seconds') else 'reopen'), self.runner)[1])
        self.start_signup(keep_open=False)
        self.run_worker()

        self.assertEqual(events, ['attempt', 'attempt', 'reopen', 'attempt', 'attempt', 'reopen_pause', 'attempt', 'attempt'])
        self.assertIn('sau 6 lần thử', self.output.getvalue())
        self.assertTrue(self.api._signup_last_results[self.profile.id]['retry_exhausted'])
        self.assertEqual(self.profile.notes, '⚠️ Cần đăng nhập thủ công')
        self.close_profile.assert_called_once_with(self.profile.id)
        self.playwright.stop.assert_called_once()

    def test_restart_signup_browser_keeps_worker_and_original_launch_settings(self):
        browser_module = sys.modules['app.browser']
        self.runner.launch_request = self.api.LaunchRequest(engine='cloakbrowser', headless=True)
        options = {'keep_open': False}
        self.api._signup_options[self.profile.id] = options
        self.api._signup_runner_owners[self.profile.id] = self.runner
        self.api._running_signups.add(self.profile.id)
        new_runner = Mock(pid=456)
        new_runner.poll.return_value = None

        def close_during_restart(profile_id, stop_video_tasks):
            self.assertFalse(stop_video_tasks)
            self.runner.poll.return_value = 0
            self.api._clear_stale_signup_state(profile_id)
            self.assertIn(profile_id, self.api._running_signups)
            browser_module.running_browsers.pop(profile_id)
            return {'status': 'closed'}

        def launch_again(profile, request):
            self.assertIs(profile, self.profile)
            self.assertIs(request, self.runner.launch_request)
            browser_module.running_browsers[profile.id] = new_runner
            return {'status': 'launched'}

        self.close_profile.side_effect = close_during_restart
        self.api.launch_profile_with_fallback.side_effect = launch_again
        result = self.api._restart_signup_browser(self.profile, self.runner, options, 'cloakbrowser', None)
        self.assertIs(result, new_runner)
        self.assertIs(self.api._signup_runner_owners[self.profile.id], new_runner)
        self.assertIn(self.profile.id, self.api._running_signups)
        self.assertNotIn(self.profile.id, self.api._signup_restarting)

    def test_relogin_continues_when_higgsfield_signin_tab_loads_slowly(self):
        self.page.recover_otp = False
        self.api.wait_video_login_state.side_effect = [True, False, True, True]
        self.api.video_login_state = Mock(return_value=False)
        attempts = []

        def restart(page, context):
            attempts.append(page.url)
            if len(attempts) == 1:
                page.url = 'https://higgsfield.ai/auth/sign-in'
                return page, 'waiting'
            page.url = 'https://account.live.com/proofs/Verify'
            page.stage = 'proof'
            return page, 'navigated'

        self.api.restart_higgsfield_login = Mock(side_effect=restart)
        self.start_signup(keep_open=False)
        self.run_worker()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1], 'https://higgsfield.ai/auth/sign-in')
        self.assertIn('backup@fviainboxes.com', self.page.filled)
        self.assertEqual(self.profile.notes, 'free gen 1 480p')

    def test_unfinished_video_stops_reloading_after_one_retry(self):
        self.page.recover_otp = False
        self.page.reload = Mock()
        self.api.wait_video_login_state.side_effect = [True, None, None]
        self.start_signup(keep_open=True, manual_open=True)
        self.run_worker()

        self.page.reload.assert_called_once_with(wait_until="domcontentloaded", timeout=30000)
        self.assertIn("trang video chưa tải xong", self.profile.notes)
        self.api.read_free_gens.assert_not_called()
        self.close_profile.assert_not_called()

    def test_existing_quiz_is_handled_without_navigating_away(self):
        self.page.recover_otp = False
        self.page.url = 'https://higgsfield.ai/quiz?redirect=%2Fai%2Fvideo'
        self.page.goto = Mock(wraps=self.page.goto)

        def answer_quiz(page, state):
            self.page.goto.assert_not_called()
            page.url = VIDEO_URL
            return True

        self.api.handle_quiz_step = Mock(side_effect=answer_quiz)
        self.start_signup(keep_open=False)
        self.run_worker()
        self.api.handle_quiz_step.assert_called_once()
        self.page.goto.assert_not_called()
        self.assertEqual(self.profile.notes, 'free gen 1 480p')
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_microsoft_auth_url_detection(self):
        for url in (
            "https://login.live.com/login.srf?wa=wsignin1.0",
            "https://account.live.com/proofs/Verify",
            "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            "https://login.microsoft.com/consumers/oauth",
        ):
            with self.subTest(url=url):
                self.assertTrue(self.api._is_microsoft_auth_url(url))

        for non_ms_url in (
            "https://higgsfield.ai/ai/video",
            "https://higgsfield.ai/auth/sign-in",
            "about:blank",
        ):
            with self.subTest(url=non_ms_url):
                self.assertFalse(self.api._is_microsoft_auth_url(non_ms_url))

    def test_initial_page_on_microsoft_proceeds_without_continue_with_microsoft_button(self):
        self.page.recover_otp = False
        self.page.url = "https://login.live.com/login.srf?wa=wsignin1.0"
        self.api.wait_video_login_state = Mock(side_effect=[False, True, True])
        self.api.click_use_password = Mock(return_value=True)
        self.start_signup(keep_open=False)
        self.run_worker()
        self.assertNotIn("Microsoft sign-in option did not appear", self.output.getvalue())
        self.assertNotEqual(self.profile.notes, "⚠️ Cần đăng nhập thủ công")
        self.assertEqual(self.profile.notes, "free gen 1 480p")
        self.close_profile.assert_called_once_with(self.profile.id)

    def test_click_use_password_fluent_ui_span_locator(self):
        from app.services.microsoft_recovery import click_use_password
        mock_span = Mock()
        mock_span.count.return_value = 1
        mock_span.is_visible.return_value = True
        mock_span.first = mock_span
        page = Mock()
        page.locator.return_value = mock_span
        self.assertTrue(click_use_password(page))
        mock_span.click.assert_called_once_with(force=True, timeout=2000)



class ImmediateFreeGenReadTests(unittest.TestCase):
    def test_new_free_generation_badge_counts_are_parsed(self):
        from app.services.higgsfield_login import read_free_gens

        for count in (2, 1):
            with self.subTest(count=count):
                page = Mock()
                page.evaluate.return_value = {
                    "countText": f"{count} left",
                    "enabled": False,
                    "disabled": False,
                }
                result = read_free_gens(page, immediate=True)
                self.assertEqual(result["count"], count)
                self.assertFalse(result["enabled"])

    def test_missing_switch_returns_after_one_dom_read(self):
        from app.services.higgsfield_login import read_free_gens
        page = Mock()
        page.evaluate.return_value = None
        self.assertIsNone(read_free_gens(page, immediate=True))
        page.evaluate.assert_called_once()
        page.wait_for_timeout.assert_not_called()
        page.locator.assert_not_called()

    def test_off_switch_is_read_without_clicking_or_waiting(self):
        from app.services.higgsfield_login import read_free_gens
        page = Mock()
        page.evaluate.return_value = {"count": 1, "enabled": False, "disabled": False}
        self.assertEqual(read_free_gens(page, immediate=True), page.evaluate.return_value)
        page.evaluate.assert_called_once()
        page.wait_for_timeout.assert_not_called()
        page.locator.assert_not_called()

    def test_missing_quality_returns_after_one_dom_read(self):
        from app.services.higgsfield_login import read_quality
        page = Mock()
        page.evaluate.return_value = ""
        self.assertEqual(read_quality(page, immediate=True), "")
        page.evaluate.assert_called_once()
        page.wait_for_timeout.assert_not_called()


    def test_fill_and_submit_otp_segmented_inputs(self):
        from app.services.microsoft_recovery import fill_and_submit_otp

        filled_digits = []
        input_elements = []
        for i in range(6):
            inp = Mock()
            inp.input_value.return_value = ""
            def make_fill(idx):
                def _fill(val, **kwargs):
                    filled_digits.append((idx, val))
                    input_elements[idx].input_value.return_value = val
                return _fill
            inp.fill = make_fill(i)
            inp.click = Mock()
            input_elements.append(inp)

        submit_btn = Mock()
        submit_btn.is_visible.return_value = True
        submit_btn.is_enabled.return_value = True
        submit_btn.click = Mock()

        class MockSegmentedLocator:
            def count(self):
                return len(input_elements)

            def nth(self, idx):
                return input_elements[idx]

            @property
            def last(self):
                return input_elements[-1]

        class MockButtonLocator:
            def count(self):
                return 1

            def nth(self, idx):
                return submit_btn

            @property
            def first(self):
                return submit_btn

        page = Mock()
        def mock_locator(sel):
            if "codeEntry" in sel or "codeInputWrapper" in sel:
                return MockSegmentedLocator()
            return MockButtonLocator()

        page.locator = mock_locator
        page.evaluate = Mock()
        page.wait_for_timeout = Mock()

        success = fill_and_submit_otp(page, "892073")
        self.assertTrue(success)
        # Verify all 6 digits were filled
        self.assertEqual(len(filled_digits), 6)
        self.assertEqual(filled_digits, [(0, "8"), (1, "9"), (2, "2"), (3, "0"), (4, "7"), (5, "3")])
        # Verify submit button was clicked
        submit_btn.click.assert_called_once()

        # Microsoft can keep the rejected digits. Retrying the same latest
        # code must clear and enter every digit again, not just click submit.
        filled_digits.clear()
        submit_btn.click.reset_mock()
        self.assertTrue(fill_and_submit_otp(page, "892073", force_reenter=True))
        self.assertEqual(filled_digits[:6], [(i, "") for i in range(6)])
        self.assertEqual(filled_digits[6:], [(0, "8"), (1, "9"), (2, "2"), (3, "0"), (4, "7"), (5, "3")])
        submit_btn.click.assert_called_once()

    def test_fill_and_submit_otp_single_input(self):
        from app.services.microsoft_recovery import fill_and_submit_otp

        single_inp = Mock()
        single_inp.fill = Mock()
        single_inp.click = Mock()
        single_inp.is_visible.return_value = True

        submit_btn = Mock()
        submit_btn.is_visible.return_value = True
        submit_btn.is_enabled.return_value = True
        submit_btn.click = Mock()

        class MockEmptyLocator:
            def count(self):
                return 0

        class MockSingleLocator:
            def count(self):
                return 1

            @property
            def first(self):
                return single_inp

        class MockButtonLocator:
            def count(self):
                return 1

            def nth(self, idx):
                return submit_btn

            @property
            def first(self):
                return submit_btn

        page = Mock()
        def mock_locator(sel):
            if "codeEntry" in sel:
                return MockEmptyLocator()
            if "iOttText" in sel:
                return MockSingleLocator()
            return MockButtonLocator()

        page.locator = mock_locator
        page.evaluate = Mock()
        page.wait_for_timeout = Mock()

        success = fill_and_submit_otp(page, "123456")
        self.assertTrue(success)
        single_inp.fill.assert_called_once_with("123456", timeout=3000)
        submit_btn.click.assert_called_once()


if __name__ == "__main__":
    unittest.main()
