import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import browser, browser_settings, manager as profile_store
from app.api import profiles, video
from app.models import LaunchRequest


class ManualProfileSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.root.mkdir()
        for module, name, value in (
            (profile_store, "DATA_DIR", self.root),
            (profile_store, "PROFILES_FILE", self.root / "profiles.json"),
            (profile_store, "BROWSERS_DIR", self.root / "browsers"),
            (browser, "DATA_DIR", self.root),
            (browser, "LOGS_DIR", self.root / "logs"),
            (browser_settings, "CONFIG_PATH", self.root / "config.json"),
        ):
            self.enter_patch(patch.object(module, name, value))
        browser_settings.CONFIG_PATH.write_text('{}', encoding="utf-8")
        self.store = profile_store.ProfileManager()
        self.profile = self.store.create_profile("Manual test")
        self.enter_patch(patch.object(profiles, "manager", self.store))
        self.enter_patch(patch.object(video, "manager", self.store))
        self.enter_patch(patch.dict(video.video_tasks, clear=True))
        self.enter_patch(patch.dict(profiles._manual_open_sessions, clear=True))
        self.enter_patch(patch.dict(browser.running_browsers, clear=True))
        api = FastAPI()
        api.include_router(profiles.router)
        api.include_router(video.router)
        self.client = TestClient(api)
        self.addCleanup(self.client.close)
        self.url = "/api/profiles/" + self.profile.id

    def enter_patch(self, item):
        value = item.start()
        self.addCleanup(item.stop)
        return value

    def test_auto_login_off_opens_visible_and_updates_last_used(self):
        with patch.object(profiles, "auto_signup_endpoint") as login, patch.object(
            profiles, "launch_profile_with_fallback", return_value={"status": "launched", "pid": 123}
        ) as launch:
            response = self.client.post(self.url + "/launch-manual", json={"auto_login": False, "headless": True})
        self.assertEqual(response.status_code, 200)
        req = launch.call_args.args[1]
        self.assertTrue(req.keep_open_after_check)
        self.assertFalse(req.headless)
        login.assert_not_called()
        self.assertIsNotNone(self.store.list_profiles()[0].last_used)

    def test_auto_login_on_default_and_explicit_actions(self):
        for route, payload in (("launch-manual", {}), ("launch-manual", {"auto_login": True}),
                               ("launch", {"manual_open": False, "auto_login": False})):
            with self.subTest(route=route, payload=payload), patch.object(
                profiles, "launch_profile_with_fallback", return_value={"status": "already_running", "pid": 123}
            ), patch.object(profiles, "auto_signup_endpoint") as login:
                self.assertEqual(self.client.post(self.url + "/" + route, json=payload).status_code, 200)
                login.assert_called_once()

    def test_auto_login_waits_for_chrome_port(self):
        with patch.object(profiles, "launch_profile_with_fallback", return_value={"status": "launched", "pid": 123}), \
                patch.object(profiles, "auto_signup_endpoint", side_effect=[
                    HTTPException(400, "Chưa thấy cổng kết nối Chrome (CDP)"), {"ok": True},
                ]) as login, patch.object(profiles.time, "sleep") as sleep:
            response = self.client.post(self.url + "/launch-manual", json={"auto_login": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(login.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_auto_login_failure_is_returned_to_client(self):
        with patch.object(profiles, "launch_profile_with_fallback", return_value={"status": "launched", "pid": 123}), \
                patch.object(profiles, "auto_signup_endpoint", side_effect=HTTPException(400, "Lỗi kết nối")):
            response = self.client.post(self.url + "/launch-manual", json={"auto_login": True})
        self.assertEqual(response.status_code, 503)
        self.assertIn("Chrome đã mở nhưng không bắt đầu được Auto LG", response.json()["detail"])

    def test_saved_proxy_is_used_for_global_launch_and_running_session_replacement(self):
        self.client.put(self.url + "/proxy", json={"proxy": {"host": "test.invalid", "port": 8080}}).raise_for_status()
        req = LaunchRequest(manual_open=False, generate_ip=True, auto_random_fp=True)
        with patch.object(profiles, "launch_profile_with_fallback", return_value={"status": "launched", "pid": 7}), patch.object(
            profiles, "auto_signup_endpoint", return_value={"ok": True}
        ) as login:
            for route in ("/launch", "/launch-manual"):
                response = self.client.post(self.url + route, json=req.model_dump())
                self.assertEqual(response.status_code, 200)
            self.assertTrue(login.called)
        response = self.client.post(self.url + "/auto-signup")
        self.assertNotEqual(response.status_code, 409)
        with patch.object(browser, "close_profile") as close, patch.object(browser_settings, "get_algo_proxy") as fallback:
            close.return_value = {"status": "closed"}
            with patch.object(browser, "launch_profile_with_fallback", return_value={"status": "launched", "pid": 8}):
                self.assertEqual(browser._launch_profile(self.profile, req)["status"], "launched")
            with self.assertRaises(RuntimeError):
                browser.ensure_profile_network_mode(self.profile)
            close.assert_not_called()
            fallback.assert_not_called()

    def test_proxied_video_start_check_and_retry_stop_before_job_creation(self):
        self.client.put(self.url + "/proxy", json={"proxy": {"host": "test.invalid", "port": 8080}}).raise_for_status()
        pid = self.profile.id
        params = {"profile_id": pid, "prompt": "fixture"}
        with patch.object(video, "save_video_tasks_cache") as save, patch.object(video, "run_video_automation") as run:
            for selection in ({"profile_id": pid}, {}):
                response = self.client.post("/api/video/create", data={"prompt": "fixture", **selection})
                self.assertEqual(response.status_code, 200)
            response = self.client.post("/api/video/check", json={"profile_id": pid})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(video.video_tasks)
            video.video_tasks["saved"] = {"params": params, "status": "error"}
            self.assertEqual(self.client.post("/api/video/retry/saved").status_code, 409)
            self.assertEqual(video.video_tasks["saved"]["status"], "pending")

    def test_edit_replace_validate_and_clear_persist(self):
        for proxy in ({"host": "proxy.example", "port": 8000},
                      {"type": "socks5", "host": "[::1]", "port": 9000}):
            response = self.client.put(self.url + "/proxy", json={"proxy": proxy})
            self.assertEqual(response.json(), {"ok": True})
            stored = profile_store.ProfileManager().get_profile(self.profile.id).proxy
            self.assertEqual(stored.port, proxy["port"])
            self.assertEqual(stored.host, proxy["host"])
        for invalid in ({}, {"proxy": {"host": "a/b", "port": 1}}, {"proxy": {"host": "a", "port": 65536}}):
            self.assertEqual(self.client.put(self.url + "/proxy", json=invalid).status_code, 422)
            self.assertEqual(self.store.get_profile(self.profile.id).proxy.port, 9000)
        self.assertEqual(self.client.put(self.url + "/proxy", json={"proxy": None}).status_code, 200)
        self.assertIsNone(profile_store.ProfileManager().get_profile(self.profile.id).proxy)

    def test_manual_runner_uses_saved_proxy_with_direct_mode_enabled(self):
        server = "http://127.0.0.1:8123"
        secret = "test-only-manual-proxy-secret"
        cfg = {"host": "127.0.0.1", "port": 8123, "username": "fixture", "password": secret}
        self.client.put(self.url + "/proxy", json={"proxy": cfg}).raise_for_status()
        ext = self.root / "extensions" / "1clickvpn"
        ext.mkdir(parents=True)
        (ext / "manifest.json").write_text('{"permissions":["proxy"]}', encoding="utf-8")
        captured = {}

        def process(cmd, *, stdout, env, **kwargs):
            source = Path(cmd[1]).read_text(encoding="utf-8")
            self.assertNotIn(secret, source)
            compile(source, cmd[1], "exec")
            setup = source.split('    log("Launching browser...")')[0]
            setup += "\nfinally:\n    if runner_lock: runner_lock.close()\n"
            namespace = {"__file__": cmd[1]}
            with patch.dict(os.environ, env), patch("playwright.sync_api.sync_playwright"), patch(
                "app.extensions.direct_connection_extension", side_effect=AssertionError
            ):
                exec(compile(setup, cmd[1], "exec"), namespace)
            captured.update(namespace["launch_args"])
            stdout.write("BROWSER_READY\n")
            stdout.flush()
            return Mock(pid=123, poll=Mock(return_value=None))

        for engine, generate_ip in (("chrome", False), ("cloakbrowser", True)):
            req = LaunchRequest(manual_open=True, auto_login=False, engine=engine, generate_ip=generate_ip)
            browser.running_browsers.clear()
            with self.subTest(engine=engine), patch.object(browser_settings, "ensure_chrome_extension_binary"), patch.object(
                browser_settings, "get_algo_proxy", side_effect=AssertionError
            ), patch.object(browser.subprocess, "Popen", side_effect=process), patch.object(browser.time, "sleep"), \
                    patch.object(browser.threading, "Thread"):
                result = browser._launch_profile(self.profile, req)
                self.assertEqual(result["status"], "launched")
                self.assertEqual(captured["proxy"], {"server": server, "username": "fixture", "password": secret})
                self.assertNotIn("--no-proxy-server", captured["args"])
                self.assertNotIn(str(ext.resolve()), captured["extension_paths"])
                self.assertFalse(any("direct_connection" in path for path in captured["extension_paths"]))
                self.profile = self.store.list_profiles()[0]
                self.assertEqual(browser._launch_profile(self.profile, req)["status"], "already_running")
        self.client.put(self.url + "/proxy", json={"proxy": None}).raise_for_status()
        with patch.object(browser, "close_profile", return_value={"status": "error", "message": "cannot close"}) as close:
            self.assertEqual(browser._launch_profile(self.profile, req)["status"], "error")
            close.assert_called_once_with(self.profile.id)
