"""Local-only checks for the two stock browsers. No site credentials required."""
import os
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from app import browser, standard_browsers as stock
from app.api import profiles, video
from app.browser_sessions import STANDARD_ENGINES
from app.models import LaunchRequest, Profile, ProxyConfig
from app.services import video_check, video_gen


class StandardBrowsersTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.profile = Profile(id=Profile.generate_id(), name="Local test", os="windows",
                               browser="chromium", created_at="2026-01-01",
                               user_data_dir=str(self.root / "profile_test"), auto_random_fp=False)

    def test_api_manual_open_and_video_routes(self):
        app = FastAPI()
        app.include_router(profiles.router)
        app.include_router(video.router)
        manager = Mock()
        manager.get_profile.return_value = self.profile
        with (
            TestClient(app) as client,
            patch.object(profiles, "manager", manager),
            patch.object(video, "manager", manager),
            patch.object(profiles, "launch_profile_with_fallback",
                         return_value={"status": "launched", "pid": 123}) as start,
            patch.object(profiles, "auto_signup_endpoint") as login,
            patch.dict(profiles._manual_open_sessions, {}, clear=True),
            patch.dict(video.video_tasks, {}, clear=True),
            patch.object(video, "_start_video_worker") as worker,
            patch.object(video, "save_video_tasks_cache"),
            patch.object(video, "list_running", return_value={}),
        ):
            for mode in STANDARD_ENGINES:
                payload = dict(engine=mode, auto_login=True, generate_ip=True, headless=True)
                url = f"/api/profiles/{self.profile.id}/launch"
                response = client.post(url + "-manual", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                request = start.call_args.args[1]
                self.assertEqual(request.engine, mode)
                self.assertTrue(request.headless and request.auto_login and request.generate_ip)
                self.assertEqual(client.post(url, json=payload).status_code, 200)
                login.assert_called()
                manager.randomize_fingerprint.assert_not_called()
                response = client.post("/api/video/create", data={
                    "profile_id": self.profile.id, "browser_engine": mode, "prompt": "local",
                    "generate_ip": "true", "generate_hma": "true",
                })
                self.assertEqual(response.status_code, 200, response.text)
                params = worker.call_args.args[1]["params"]
                self.assertEqual(params["browser_engine"], mode)
                self.assertTrue(params["generate_ip"] and params["generate_hma"])
                response = client.post("/api/video/check", json=dict(profile_id=self.profile.id, engine=mode))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(worker.call_args.kwargs["engine"], mode)

    def test_no_brave_fallback_or_invalid_proxy(self):
        with patch.dict(os.environ, {"BRAVE_EXECUTABLE_PATH": str(self.root / "absent.exe")}):
            with self.assertRaisesRegex(RuntimeError, "BRAVE_EXECUTABLE_PATH"):
                stock.executable(Mock(), "brave")
        self.profile.proxy = ProxyConfig(type="socks5", host="localhost", port=9000, username="test")
        with self.assertRaisesRegex(ValueError, "SOCKS"):
            stock.profile_proxy(self.profile)

    def test_video_context_selects_requested_engine(self):
        import app.browser_settings as settings
        with (patch.object(browser, "ensure_profile_network_mode"),
              patch.object(settings, "get_algo_proxy", return_value=None),
              patch.object(stock, "executable", side_effect=lambda _, mode: Path(mode + ".exe")),
              patch.object(video_gen, "configure_browser_downloads"),
              patch.object(video_gen, "install_vpn_welcome_guard"),
              patch.object(video_gen, "install_upgrade_plan_guard"),
              patch.object(video_gen, "install_higgsfield_pricing_guard")):
            for engine in STANDARD_ENGINES:
                playwright = Mock()
                launch = playwright.chromium.launch_persistent_context
                launch.side_effect = RuntimeError("captured browser launch")
                with self.assertRaisesRegex(RuntimeError, "captured browser launch"):
                    video_gen._open_browser_with_fp(playwright, self.profile, None, engine=engine)
                self.assertEqual(launch.call_args.kwargs["executable_path"], engine + ".exe")
                self.assertEqual(Path(launch.call_args.args[0]).name, f"{engine}_{self.profile.id}")

    def test_engine_picker_remembers_choice_and_sends_manual_launch(self):
        requests = []
        def fixture(route):
            path = urlsplit(route.request.url).path
            if path == "/":
                route.fulfill(path=browser.BASE_DIR / "static/index.html", content_type="text/html; charset=utf-8")
            elif path == "/api/profiles":
                route.fulfill(json=[self.profile.model_dump()])
            else:
                if path.endswith("/launch-manual"):
                    requests.append(route.request.post_data_json)
                route.fulfill(json={})

        with sync_playwright() as pw:
            instance = pw.chromium.launch(headless=True)
            try:
                page = instance.new_page()
                page.set_default_timeout(5000)
                page.route("**/*", fixture)
                page.goto("http://fixture.test/")
                picker = page.locator("#globalBrowserEngine")
                for mode, name in STANDARD_ENGINES.items():
                    picker.select_option(mode)
                    expect(page.locator("#browserEngineInfo")).to_contain_text(name)
                    expect(page.locator("#globalAutoLogin")).to_be_visible()
                    expect(page.locator("#profilesGrid").get_by_role("button", name="🔍 Check Free Gen")).to_be_visible()
                    page.reload()
                    expect(picker).to_have_value(mode)
                    with page.expect_response("**/launch-manual"):
                        page.locator("#profilesGrid").get_by_role("button", name=f"Mở {name}").click()
                    self.assertEqual(requests[-1]["engine"], mode)
                    self.assertTrue(requests[-1]["auto_login"])
                picker.select_option("aliasmode")
                expect(page.locator("#globalAutoLogin")).to_be_visible()
            finally:
                instance.close()

    def test_profile_proxy_routes_a_local_fixture(self):
        class FixtureProxy(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = b"<title>Local proxy</title>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), FixtureProxy) as server, sync_playwright() as pw:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.profile.proxy = ProxyConfig(host="127.0.0.1", port=server.server_port)
            try:
                for engine in STANDARD_ENGINES:
                    root = self.root / engine
                    ctx = stock.open_context(pw.chromium, engine, root, headless=True,
                                             proxy=stock.profile_proxy(self.profile))
                    try:
                        page = ctx.pages[0]
                        page.goto("http://fixture.invalid/proxy", timeout=5000)
                        self.assertEqual(page.title(), "Local proxy")
                    finally:
                        ctx.close()
                    self.assertEqual(browser.profile_debug_ports(root), [])
            finally:
                server.shutdown()

    def test_browsers_load_local_extension(self):
        extension = self.root / "fixture_extension"
        extension.mkdir()
        (extension / "manifest.json").write_text(json.dumps({
            "manifest_version": 3, "name": "Local test", "version": "1.0",
            "background": {"service_worker": "background.js"},
        }), encoding="utf-8")
        (extension / "background.js").write_text("console.log('loaded')", encoding="utf-8")
        with sync_playwright() as pw:
            for engine in STANDARD_ENGINES:
                context = pw.chromium.launch_persistent_context(
                    str(self.root / (engine + "_extension")), executable_path=str(stock.executable(pw.chromium, engine)),
                    headless=False, ignore_default_args=["--disable-extensions"],
                    args=["--disable-features=DisableLoadExtensionCommandLineSwitch", f"--load-extension={extension}"],
                )
                try:
                    worker = context.service_workers or [context.wait_for_event("serviceworker", timeout=15000)]
                    self.assertTrue(worker[0].url.startswith("chrome-extension://"), engine)
                finally:
                    context.close()

    @unittest.skipUnless(os.name == "nt", "Windows profile manager")
    def test_window_open_close_persistence_and_separation(self):
        original = browser.get_chromium_runner_simple
        def fixture_runner(*args, **kwargs):
            source = original(*args, **kwargs)
            source = source.replace('global_ext_dir = Path(__file__).parent.parent / "data" / "extensions"',
                                    'global_ext_dir = Path(user_data_dir) / "empty_extensions"')
            return source.replace("https://higgsfield.ai/ai/video?model=genjutsu", "data:text/html,<title>Local</title>")
        with patch.object(browser, "LOGS_DIR", self.root), patch.object(browser, "get_chromium_runner_simple", side_effect=fixture_runner), patch("app.browser_settings.get_algo_proxy", return_value=None), sync_playwright() as pw:
            for mode in ("playwright", "brave", "playwright", "brave"):
                path = Path(browser.profile_runtime_dir(self.profile, mode, prepare=False))
                reopened = path.exists()
                req = LaunchRequest(engine=mode, manual_open=True, auto_login=False, startup_urls="about:blank",
                                    startup_mode="always")
                result = browser.launch_profile(self.profile, req)
                self.assertEqual(result["status"], "launched", result)
                try:
                    self.assertTrue(browser.is_running(self.profile.id))
                    self.assertEqual(browser.launch_profile(self.profile, req)["status"], "already_running")
                    other = req.model_copy(update={"engine": "brave" if mode == "playwright" else "playwright"})
                    self.assertEqual(browser.launch_profile(self.profile, other)["status"], "error")
                    port = int((path / "cdp_port.txt").read_text())
                    remote = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                    page = remote.contexts[0].pages[0]
                    page.route("**/*", lambda route: route.fulfill(body="<title>Local</title>", content_type="text/html"))
                    page.goto("http://fixture.test/")
                    self.assertEqual(page.evaluate("!!navigator.brave"), mode == "brave")
                    self.assertEqual(page.evaluate("localStorage.getItem('mode')"), mode if reopened else None)
                    page.evaluate("mode => localStorage.setItem('mode', mode)", mode)
                finally:
                    browser.close_profile(self.profile.id, stop_video_tasks=False)
                self.assertFalse(browser.is_running(self.profile.id))
                self.assertFalse((path / "runner.pid").exists())
                self.assertFalse((path / "cdp_port.txt").exists())
