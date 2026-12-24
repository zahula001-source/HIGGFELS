import tempfile
import unittest
from os import utime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.api import video
from app.browser import ensure_profile_network_mode, running_browsers
from app.browser_sessions import record_browser_open, record_higgsfield_login
from app.models import CheckVideoReq
from app.services import video_check


class VideoBrowserStatusTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.profile = SimpleNamespace(
            id="example", user_data_dir=str(self.root / "profile_example"), notes="",
        )
        self.task = {
            "status": "running", "created_at_ts": 10,
            "params": {"profile_id": self.profile.id, "browser_engine": "aliasmode", "check_task": True},
        }
        for mock in (
            patch.dict(video.video_tasks, {"test": self.task}, clear=True),
            patch.object(video.manager, "get_profile", return_value=self.profile),
            patch.object(video.time, "time", return_value=100),
            patch.object(video, "save_video_tasks_cache"),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_slow_startup_is_not_reported_as_a_closed_browser(self):
        with patch("urllib.request.urlopen") as request:
            self.assertEqual(video.video_status("test")["status"], "running")
        request.assert_not_called()
        self.assertNotIn("force_stop", self.task)

    def test_reads_aliasmode_native_devtools_port(self):
        alias_dir = self.root / "aliasmode_example"
        alias_dir.mkdir()
        (alias_dir / "DevToolsActivePort").write_text("19231\n/devtools/browser/test", encoding="utf-8")
        (alias_dir / "cdp_port.txt").write_text("11111", encoding="utf-8")
        self.task["browser_opened_at_ts"] = 50
        with patch("urllib.request.urlopen") as request:
            request.return_value.__enter__.return_value.status = 200
            self.assertEqual(video.video_status("test")["status"], "running")
        request.assert_called_once_with("http://127.0.0.1:19231/json/version", timeout=1)
        self.assertEqual(self.task["browser_last_seen_ts"], 100)

    def test_closed_aliasmode_is_not_masked_by_a_different_engine(self):
        chrome_dir = self.root / "chrome136_example"
        chrome_dir.mkdir()
        (chrome_dir / "cdp_port.txt").write_text("19232", encoding="utf-8")
        self.task["browser_opened_at_ts"] = 50
        self.task["browser_last_seen_ts"] = 95
        with patch("urllib.request.urlopen") as request:
            self.assertEqual(video.video_status("test")["status"], "running")
            self.task["browser_last_seen_ts"] = 81
            self.assertEqual(video.video_status("test")["status"], "error")
        request.assert_not_called()
        self.assertTrue(self.task["force_stop"])
        self.assertIn("Bấm Check", self.task["message"])
        self.assertFalse((self.root / "aliasmode_example").exists())


class VideoCheckEngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.profile = SimpleNamespace(id="example", user_data_dir=str(Path(folder.name) / "profile_example"))
        for mock in (
            patch.dict(video.video_tasks, {}, clear=True),
            patch.object(video.manager, "get_profile", return_value=self.profile),
            patch.object(video, "check_video_task_ids", set()),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def open_profile(self, engine, opened_at, signed_in=None, *, legacy=False):
        runtime = Path(video.profile_runtime_dir(self.profile, engine))
        runtime.mkdir(exist_ok=True)
        if legacy:
            opened_file = runtime / "Local State"
            opened_file.touch()
        else:
            record_browser_open(runtime)
            record_higgsfield_login(runtime, signed_in)
            opened_file = runtime / "tool_last_browser_open"
        utime(opened_file, (opened_at, opened_at))

    def check(self, engine, *, recheck_task_id=None):
        with patch.object(video.threading, "Thread") as thread, patch.object(video, "run_check_video_automation") as worker:
            response = video.api_check_video(CheckVideoReq(
                profile_id=self.profile.id, engine=engine, recheck_task_id=recheck_task_id,
            ))
            task_id = response["task_id"]
            call = thread.call_args.kwargs
            call["target"](*call["args"], **call["kwargs"])
            selected = video.video_tasks[task_id]["params"]["browser_engine"]
            self.assertEqual(worker.call_args.kwargs["engine"], selected)
            return selected

    def test_requested_engine_is_respected_even_when_other_session_is_signed_in(self):
        for signed_in, other in (("cloakbrowser", "aliasmode"), ("aliasmode", "cloakbrowser")):
            with self.subTest(signed_in=signed_in):
                self.open_profile(signed_in, 10, True)
                self.open_profile(other, 20, False)
                self.assertEqual(self.check(other), other)

    def test_two_signed_in_engines_use_latest_actual_open(self):
        self.open_profile("cloakbrowser", 10, True)
        self.open_profile("aliasmode", 20, True)
        self.assertEqual(self.check("cloakbrowser"), "cloakbrowser")
        self.open_profile("cloakbrowser", 30, True)
        self.assertEqual(self.check("aliasmode"), "aliasmode")

    def test_legacy_successful_video_identifies_engine_with_session(self):
        self.open_profile("cloakbrowser", 10, legacy=True)
        self.open_profile("aliasmode", 20, legacy=True)
        self.assertEqual(self.check("cloakbrowser"), "cloakbrowser")
        video.video_tasks["legacy"] = {
            "status": "success",
            "params": {"profile_id": self.profile.id, "browser_engine": "cloakbrowser"},
        }
        self.assertEqual(self.check("aliasmode"), "aliasmode")
        self.open_profile("cloakbrowser", 30, False)
        self.assertEqual(self.check("cloakbrowser"), "cloakbrowser")

    def test_new_profile_and_explicit_chrome_choice_use_dropdown(self):
        self.assertEqual(self.check("aliasmode"), "aliasmode")
        self.open_profile("aliasmode", 10, True)
        self.assertEqual(self.check("chrome"), "chrome")

    def test_recheck_keeps_the_engine_of_that_video(self):
        self.open_profile("cloakbrowser", 10, True)
        self.open_profile("aliasmode", 20, True)
        video.video_tasks["scheduled"] = {
            "status": "awaiting_recheck", "recheck_after_minutes": 10, "video_recheck": {"asset_id": "test"},
            "params": {"profile_id": self.profile.id, "browser_engine": "cloakbrowser"},
        }
        self.assertEqual(self.check("aliasmode", recheck_task_id="scheduled"), "cloakbrowser")

    def test_check_cannot_switch_engine_while_profile_is_open(self):
        process = SimpleNamespace(launch_request=SimpleNamespace(engine="aliasmode"), poll=lambda: None)
        with patch.dict(running_browsers, {self.profile.id: process}, clear=True), \
             patch("app.browser.close_profile") as close:
            with self.assertRaisesRegex(RuntimeError, "Đóng cửa sổ"):
                ensure_profile_network_mode(self.profile, engine="cloakbrowser", keep_other_engine=True)
        close.assert_not_called()

    def test_check_cannot_interrupt_a_create_worker_that_is_opening_chrome(self):
        create = {"status": "pending", "params": {"profile_id": self.profile.id}}
        run_create = Mock()
        with (
            patch.dict(video._video_workers, {}, clear=True),
            patch.object(video, "list_running", return_value={}),
            patch.object(video, "save_video_tasks_cache"),
            patch.object(video.threading, "Thread") as thread,
        ):
            video._start_video_worker("create", create, run_create, ())
            first_worker = thread.call_args.kwargs
            self.assertEqual(video.clear_stuck_tasks({})["cleared_count"], 0)
            self.assertEqual(create["status"], "pending")
            with self.assertRaises(HTTPException) as error:
                video.api_check_video(CheckVideoReq(profile_id=self.profile.id, engine="aliasmode"))
            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(list(video.video_tasks), ["create"])
            first_worker["target"](*first_worker["args"], **first_worker["kwargs"])
            run_create.assert_called_once_with()
            self.assertEqual(self.check("aliasmode"), "aliasmode")

    def test_aliasmode_check_uses_default_device_settings_for_existing_profile(self):
        self.profile.name = "Example"
        self.profile.extensions = ""
        self.profile.fingerprint = {"os": "macos", "random_id": 12345}
        with (
            patch("playwright.sync_api.sync_playwright") as playwright,
            patch("app.aliasmode.ensure_binary", return_value=Path("aliasmode/chrome.exe")),
            patch("app.extensions.ensure_account_badge_extension", return_value=None),
            patch("app.extensions.pin_oneclick_extension"),
            patch("app.browser_settings.get_algo_proxy", return_value=None),
            patch("app.browser_settings.algodata_disabled", return_value=False),
            patch("app.browser_settings.get_global_args", return_value=[]),
        ):
            launch = playwright.return_value.start.return_value.chromium.launch_persistent_context
            launch.side_effect = RuntimeError("test ends after capturing launch options")
            video_check.run_check_video_automation("test", self.profile.id, engine="aliasmode")

        launch.assert_called_once()
        self.assertEqual(Path(launch.call_args.args[0]).name, "aliasmode_example")
        self.assertFalse(launch.call_args.kwargs["headless"])
        self.assertFalse(any(arg.startswith("--fingerprint") for arg in launch.call_args.kwargs["args"]))
