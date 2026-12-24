"""Integration checks for AliasMode's browser and extension support."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from app.aliasmode import ensure_binary
from app.api import profiles
from app.browser import DATA_DIR, LOGS_DIR, get_chromium_runner_simple, profile_runtime_dir
from app.browser_sessions import browser_session_info
from app.models import Profile


class AliasModeTests(unittest.TestCase):
    def test_manual_open_passes_selected_engine_and_auto_login(self):
        profile = Profile(id="abc123", name="test", os="windows", browser="chromium",
                          user_data_dir="D:/test/profile_abc123", created_at="2026-01-01")
        app = FastAPI()
        app.include_router(profiles.router)
        fake_manager = Mock()
        fake_manager.get_profile.return_value = profile
        with TestClient(app) as client, patch.object(profiles, "manager", fake_manager), \
             patch.object(profiles, "launch_profile_with_fallback", return_value={"status": "launched", "pid": 1}) as launch, \
             patch.object(profiles, "auto_signup_endpoint") as login, \
             patch.dict(profiles.video_tasks, {}, clear=True), patch.dict(profiles._manual_open_sessions, {}, clear=True):
            response = client.post("/api/profiles/abc123/launch-manual",
                                   json={"engine": "aliasmode", "auto_login": True})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(launch.call_args.args[1].engine, "aliasmode")
            self.assertEqual(login.call_args.kwargs["engine"], "aliasmode")

    def test_runner_uses_aliasmode_and_its_own_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Profile(id="abc123", name="test", os="windows", browser="chromium",
                              user_data_dir=str(Path(tmp) / "profile_abc123"),
                              created_at="2026-01-01", fingerprint={"random_id": 12345})
            runtime = profile_runtime_dir(profile, "aliasmode")
            self.assertEqual(Path(runtime).name, "aliasmode_abc123")
            script = get_chromium_runner_simple(profile.id, profile.name, runtime, None,
                                                profile.fingerprint, port=12345, engine="aliasmode")
            compile(script, "runner.py", "exec")
            self.assertIn("--fingerprint=12345", script)
            self.assertIn("engine in ('chrome', 'aliasmode', 'playwright', 'brave')", script)

    def test_runner_launches_and_exposes_cdp(self):
        name = "aliascheck" + uuid.uuid4().hex[:12]
        with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix="aliascheck-") as tmp:
            root = Path(tmp)
            profile = root / "profile"
            profile.mkdir()
            script = get_chromium_runner_simple(name, "Local check", str(profile), None,
                    {"random_id": 12345, "os": "windows"}, port=0, engine="aliasmode", enable_ext=False)
            script = script.replace('global_ext_dir = Path(__file__).parent.parent / "data" / "extensions"',
                                    'global_ext_dir = Path(user_data_dir) / "empty_extensions"')
            script = script.replace("https://higgsfield.ai/ai/video?model=genjutsu",
                                    "data:text/html,<title>Local check</title>")
            runner = root / "runner.py"
            runner.write_text(script, encoding="utf-8")
            log = LOGS_DIR / f"launch_{name}.log"
            with log.open("w", encoding="utf-8") as output_file:
                proc = subprocess.Popen([sys.executable, str(runner)], stdout=output_file, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 45
                output = ""
                while time.monotonic() < deadline and proc.poll() is None:
                    output = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
                    if "BROWSER_READY" in output:
                        break
                    time.sleep(0.25)
                self.assertIn("BROWSER_READY", output, output[-3000:])
                port = int((profile / "cdp_port.txt").read_text())
                with sync_playwright() as p:
                    browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                    self.assertGreater(len(browser.contexts), 0)
                    page = browser.contexts[0].pages[0]
                    page.route("**/*", lambda route: route.fulfill(
                        content_type="text/html",
                        body='<header><button aria-label="Account menu">Profile</button></header>',
                    ))
                    page.goto("https://higgsfield.ai/ai/video?model=genjutsu-lite")
                    self.assert_login_record(page, profile, True)
                    page.set_content('<header><button class="hfnav-auth-login">Log in</button></header>')
                    self.assert_login_record(page, profile, False)
            finally:
                (profile / "runner.stop").touch()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                log.unlink(missing_ok=True)

    def assert_login_record(self, page, runtime, expected):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if browser_session_info(runtime)[1] is expected:
                return
            page.wait_for_timeout(200)
        self.assertIs(browser_session_info(runtime)[1], expected)

    def test_browser_loads_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext = root / "extension"
            ext.mkdir()
            (ext / "manifest.json").write_text(json.dumps({
                "manifest_version": 3, "name": "Local extension check", "version": "1.0",
                "background": {"service_worker": "background.js"},
            }), encoding="utf-8")
            (ext / "background.js").write_text("console.log('extension loaded');", encoding="utf-8")
            with sync_playwright() as p:
                context = p.chromium.launch_persistent_context(
                    str(root / "profile"), executable_path=str(ensure_binary()), headless=False,
                    ignore_default_args=["--disable-extensions"],
                    args=["--no-proxy-server", "--fingerprint=12345",
                          "--disable-features=DisableLoadExtensionCommandLineSwitch",
                          f"--load-extension={ext}"],
                )
                try:
                    worker = context.service_workers or [context.wait_for_event("serviceworker", timeout=15000)]
                    self.assertTrue(worker[0].url.startswith("chrome-extension://"))
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto("data:text/html,<title>Local browser check</title>")
                    self.assertEqual(page.title(), "Local browser check")
                finally:
                    context.close()


if __name__ == "__main__":
    unittest.main()
