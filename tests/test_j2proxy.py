import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.models import Profile, ProxyConfig
from app.services import j2proxy


class J2ProxyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=j2proxy.DATA_DIR)
        self.addCleanup(self.temp.cleanup)
        self.config = patch.object(j2proxy, "CONFIG_FILE", Path(self.temp.name) / "config.json")
        self.config.start()
        self.addCleanup(self.config.stop)
        self.requests = []

    def provider(self, status="success"):
        calls = self.requests
        class Client:
            def __init__(self, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def get(self, url, params):
                calls.append((url, params))
                return SimpleNamespace(status_code=200, json=lambda: {
                    "status": status, "proxy": "123.45.67.89:8386:user:password",
                    "location": "HCM", "timeRemaining": 99})
        return patch.object(j2proxy.httpx, "Client", Client)

    def test_shared_check_rotate_and_no_secret_in_public_results(self):
        j2proxy.update_config(True, "shared", "private-key")
        with self.provider():
            current = j2proxy.check_or_rotate()
            j2proxy.check_or_rotate(rotate=True)
        self.assertEqual(self.requests[0][1], {"token": "private-key", "checkOnly": "true"})
        self.assertEqual(self.requests[1][1], {"token": "private-key"})
        self.assertEqual(current["host"], "123.45.67.89")
        self.assertNotIn("private-key", str(j2proxy.public_config()))
        self.assertNotIn("password", str(current))

    def test_profile_key_overrides_without_mutating_saved_proxy(self):
        j2proxy.update_config(True, "profile")
        j2proxy.set_profile_key("p1", "key-one")
        original = Profile(id="p1", name="first", os="windows", browser="chromium", created_at="2026-01-01", user_data_dir="dir", proxy=ProxyConfig(host="old.example", port=80))
        with self.provider():
            selected, active = j2proxy.profile_for_launch(original)
            with self.assertRaises(j2proxy.J2ProxyError):
                j2proxy.profile_for_launch(original.model_copy(update={"id": "p2"}))
        self.assertTrue(active)
        self.assertEqual(selected.proxy.host, "123.45.67.89")
        self.assertEqual(original.proxy.host, "old.example")
        self.assertEqual(self.requests[0][1]["token"], "key-one")

    def test_provider_failure_never_returns_proxy_or_leaks_key(self):
        j2proxy.update_config(True, "shared", "private-key")
        with self.provider(status="error"):
            with self.assertRaises(j2proxy.J2ProxyError) as caught:
                j2proxy.check_or_rotate(rotate=True)
        self.assertNotIn("private-key", str(caught.exception))
        with patch.object(j2proxy.httpx, "Client", side_effect=httpx.ConnectError("private-key")):
            with self.assertRaises(j2proxy.J2ProxyError) as caught:
                j2proxy.check_or_rotate()
        self.assertNotIn("private-key", str(caught.exception))

    def test_disabled_does_not_call_provider(self):
        profile = Profile(id="p1", name="first", os="windows", browser="chromium", created_at="2026-01-01", user_data_dir="dir")
        with patch.object(j2proxy, "_request") as request:
            self.assertEqual(j2proxy.profile_for_launch(profile), (profile, False))
        request.assert_not_called()

    def test_cooldown_check_can_use_current_proxy_but_cannot_rotate(self):
        j2proxy.update_config(True, "shared", "private-key")
        profile = Profile(id="p1", name="first", os="windows", browser="chromium", created_at="2026-01-01", user_data_dir="dir")
        class Client:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, url, params):
                return SimpleNamespace(status_code=200, json=lambda: {
                    "status": "error", "message": "Chưa tới thời gian xoay: 38s",
                    "proxy": "123.45.67.89:8386:user:password", "timeRemaining": 38})
        with patch.object(j2proxy.httpx, "Client", Client):
            selected, active = j2proxy.profile_for_launch(profile)
            self.assertTrue(active)
            self.assertEqual(selected.proxy.host, "123.45.67.89")
            self.assertEqual(j2proxy.check_or_rotate()["time_remaining"], 38)
            with self.assertRaises(j2proxy.J2ProxyError):
                j2proxy.check_or_rotate(rotate=True)

    def test_launch_api_blocks_when_provider_cannot_be_reached(self):
        from fastapi import HTTPException
        from app.api import profiles
        from app.models import LaunchRequest
        profile = Profile(id="p1", name="first", os="windows", browser="chromium", created_at="2026-01-01", user_data_dir="dir")
        j2proxy.update_config(True, "shared", "private-key")
        with patch.object(profiles.manager, "get_profile", return_value=profile), \
             patch.object(j2proxy, "_request", side_effect=j2proxy.J2ProxyError("Không kết nối được")), \
             patch.object(profiles, "launch_profile_with_fallback") as launch:
            with self.assertRaises(HTTPException) as caught:
                profiles._launch_profile_request("p1", LaunchRequest())
        self.assertEqual(caught.exception.status_code, 400)
        launch.assert_not_called()

    def test_settings_api_rejects_remote_and_foreign_origin(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.profiles import router
        app = FastAPI()
        app.include_router(router)
        with TestClient(app, client=("127.0.0.1", 1234)) as local:
            response = local.put("/api/j2proxy", json={"enabled": True, "mode": "shared", "shared_key": "secret"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("secret", response.text)
            saved = local.get("/api/j2proxy/key?mode=shared")
            self.assertEqual(saved.json(), {"key": "secret"})
            self.assertEqual(saved.headers.get("cache-control"), "no-store")
            self.assertEqual(local.get("/api/j2proxy", headers={"Origin": "https://example.com"}).status_code, 403)
            self.assertEqual(local.get("/api/j2proxy/key?mode=shared", headers={"Origin": "https://example.com"}).status_code, 403)
        with TestClient(app, client=("192.0.2.1", 1234)) as remote:
            self.assertEqual(remote.get("/api/j2proxy").status_code, 403)
            self.assertEqual(remote.get("/api/j2proxy/key?mode=shared").status_code, 403)

    def test_saved_key_selects_shared_or_individual_profile(self):
        j2proxy.update_config(True, "shared", "shared-secret")
        j2proxy.set_profile_key("p1", "profile-secret")
        self.assertEqual(j2proxy.saved_key("shared"), "shared-secret")
        self.assertEqual(j2proxy.saved_key("profile", "p1"), "profile-secret")
        self.assertEqual(j2proxy.saved_key("profile", "p2"), "")

    def test_auto_rotate_only_shared_and_respects_cooldown(self):
        with patch.object(j2proxy, "_request") as request:
            self.assertEqual(j2proxy.auto_rotate_shared()["state"], "disabled")
            j2proxy.update_config(True, "profile")
            self.assertEqual(j2proxy.auto_rotate_shared()["state"], "private")
            request.assert_not_called()
            j2proxy.update_config(True, "shared", "key")
            request.return_value = (None, {"time_remaining": 15})
            self.assertEqual(j2proxy.auto_rotate_shared(), {"state": "cooldown", "wait_seconds": 15})
            self.assertEqual(request.call_count, 1)
            request.reset_mock()
            request.side_effect = [(None, {"time_remaining": 0}), (None, {"time_remaining": 60})]
            self.assertEqual(j2proxy.auto_rotate_shared()["state"], "rotated")
            self.assertEqual([call.kwargs["rotate"] for call in request.call_args_list], [False, True])

    def test_auto_rotate_propagates_provider_error(self):
        j2proxy.update_config(True, "shared", "key")
        with patch.object(j2proxy, "_request", side_effect=j2proxy.J2ProxyError("offline")) as request:
            with self.assertRaises(j2proxy.J2ProxyError):
                j2proxy.auto_rotate_shared()
        self.assertEqual(request.call_count, 1)

    def test_pool_keys_assign_profiles_independently_and_keep_existing_modes(self):
        j2proxy.update_config(True, "shared", "old-shared")
        keys = [{"id": "first", "key": "key-one"}, {"id": "second", "key": "key-two"}]
        public = j2proxy.update_config(True, "pool", pool_keys=keys)
        self.assertEqual(public["pool_key_ids"], ["first", "second"])
        self.assertNotIn("key-one", str(public))
        self.assertEqual(j2proxy.saved_pool_keys(), keys)
        profile = Profile(id="p1", name="first", os="windows", browser="chromium", created_at="2026-01-01", user_data_dir="dir")
        with self.provider():
            selected, active = j2proxy.profile_for_launch(profile, "second")
            j2proxy.profile_for_launch(profile)
        self.assertTrue(active)
        self.assertEqual(selected.proxy.host, "123.45.67.89")
        self.assertEqual([req[1]["token"] for req in self.requests], ["key-two", "key-two"])
        self.assertEqual(j2proxy.saved_key("shared"), "old-shared")

    def test_pool_rejects_duplicates_without_overwriting_config(self):
        j2proxy.update_config(True, "pool", pool_keys=[{"id": "one", "key": "key-one"}])
        with self.assertRaises(j2proxy.J2ProxyError):
            j2proxy.update_config(True, "pool", pool_keys=[
                {"id": "one", "key": "duplicate"}, {"id": "two", "key": "duplicate"}])
        self.assertEqual(j2proxy.saved_pool_keys(), [{"id": "one", "key": "key-one"}])

    def test_pool_rotation_targets_only_requested_key_and_respects_cooldown(self):
        j2proxy.update_config(True, "pool", pool_keys=[
            {"id": "one", "key": "key-one"}, {"id": "two", "key": "key-two"}])
        with patch.object(j2proxy, "_request") as request:
            request.return_value = (None, {"time_remaining": 12})
            self.assertEqual(j2proxy.auto_rotate_pool("two"), {"state": "cooldown", "wait_seconds": 12})
            request.assert_called_once_with("key-two", rotate=False)
            request.reset_mock()
            request.side_effect = [(None, {"time_remaining": 0}), (None, {"time_remaining": 60})]
            self.assertEqual(j2proxy.auto_rotate_pool("one")["state"], "rotated")
            self.assertEqual([call.args[0] for call in request.call_args_list], ["key-one", "key-one"])

    def test_pool_rotation_is_blocked_while_profile_is_running_or_launching(self):
        j2proxy.update_config(True, "pool", pool_keys=[{"id": "one", "key": "key-one"}])
        profile = Profile(id="p1", name="first", os="windows", browser="chromium", created_at="2026-01-01", user_data_dir="dir")
        with self.provider():
            j2proxy.profile_for_launch(profile, "one")
        with patch.object(j2proxy, "_request") as request, patch("app.browser.is_running", return_value=True):
            with self.assertRaisesRegex(j2proxy.J2ProxyError, "Chrome"):
                j2proxy.auto_rotate_pool("one")
            request.assert_not_called()
        reservation = j2proxy.reserve_pool_launch("p1", "one")
        try:
            with patch.object(j2proxy, "_request") as request, patch("app.browser.is_running", return_value=False):
                with self.assertRaisesRegex(j2proxy.J2ProxyError, "Chrome"):
                    j2proxy.auto_rotate_pool("one")
                request.assert_not_called()
                with self.assertRaisesRegex(j2proxy.J2ProxyError, "trước khi sửa"):
                    j2proxy.update_config(True, "pool", pool_keys=[{"id": "one", "key": "another"}])
        finally:
            j2proxy.release_pool_launch(reservation)


if __name__ == "__main__":
    unittest.main()
