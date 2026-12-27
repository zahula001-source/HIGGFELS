from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import manager as store_module
from app.api import profiles as api


@pytest.fixture
def cleanup_store(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(store_module, "DATA_DIR", data)
    monkeypatch.setattr(store_module, "PROFILES_FILE", data / "profiles.json")
    monkeypatch.setattr(store_module, "BROWSERS_DIR", data / "browsers")
    store = store_module.ProfileManager()
    monkeypatch.setattr(api, "manager", store)
    monkeypatch.setattr(api, "is_running", lambda _pid: False)
    monkeypatch.setattr(api, "video_tasks", {})
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        yield store, client


def test_cache_preview_and_cleanup_keep_session_and_other_profiles(cleanup_store):
    store, client = cleanup_store
    profile = store.create_profile("one")
    other = store.create_profile("two")
    cache = Path(profile.user_data_dir) / "Default" / "Cache"
    cache.mkdir(parents=True)
    (cache / "data").write_bytes(b"123456")
    cookie = cache.parent / "Network" / "Cookies"
    cookie.parent.mkdir()
    cookie.write_bytes(b"session")
    other_cache = Path(other.user_data_dir) / "Default" / "Cache"
    other_cache.mkdir(parents=True)
    (other_cache / "data").write_bytes(b"other")
    payload = {"profile_ids": [profile.id], "mode": "cache"}
    preview = client.post("/api/profile-cleanup/preview", json=payload).json()
    assert preview["bytes"] == 6 and cache.exists()
    result = client.post("/api/profile-cleanup/run", json=payload).json()
    assert result["bytes"] == 6 and not cache.exists()
    assert cookie.read_bytes() == b"session"
    assert (other_cache / "data").read_bytes() == b"other"


def test_reset_preserves_legacy_account_and_skips_active(cleanup_store, monkeypatch):
    store, client = cleanup_store
    profile = store.create_profile("one", notes="không free")
    busy = store.create_profile("busy")
    root = Path(profile.user_data_dir)
    root.mkdir()
    (root / "ms_account.txt").write_text("user@example.com|password", encoding="utf-8")
    (root / "cookie").write_text("session", encoding="utf-8")
    runtime = root.with_name(f"aliasmode_{profile.id}")
    runtime.mkdir()
    (runtime / "cookie").write_text("session", encoding="utf-8")
    busy_root = Path(busy.user_data_dir)
    busy_root.mkdir()
    (busy_root / "cookie").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(api, "is_running", lambda pid: pid == busy.id)
    result = client.post("/api/profile-cleanup/run", json={
        "profile_ids": [profile.id, busy.id], "mode": "reset"
    }).json()
    assert result["eligible"] == 1 and result["skipped_busy"] == 1
    assert not root.exists() and not runtime.exists() and busy_root.exists()
    assert store_module.account_file(profile).read_text(encoding="utf-8") == "user@example.com|password"
    cards = client.get("/api/profiles").json()
    assert next(card for card in cards if card["id"] == profile.id)["ms_account"] == "user@example.com|password"


def test_empty_or_invalid_selection_is_rejected(cleanup_store):
    _, client = cleanup_store
    assert client.post("/api/profile-cleanup/preview", json={"profile_ids": [], "mode": "cache"}).status_code == 400
    assert client.post("/api/profile-cleanup/preview", json={"profile_ids": ["x"], "mode": "invalid"}).status_code == 422


def test_pending_video_is_skipped_even_before_browser_opens(cleanup_store, monkeypatch):
    store, client = cleanup_store
    profile = store.create_profile("queued")
    root = Path(profile.user_data_dir)
    root.mkdir()
    (root / "cookie").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(api, "video_tasks", {
        "task": {"status": "pending", "params": {"profile_id": profile.id}}
    })
    result = client.post("/api/profile-cleanup/run", json={
        "profile_ids": [profile.id], "mode": "reset"
    }).json()
    assert result["skipped_busy"] == 1
    assert (root / "cookie").read_text(encoding="utf-8") == "keep"


def test_failed_account_preservation_prevents_reset(cleanup_store, monkeypatch):
    store, client = cleanup_store
    profile = store.create_profile("account")
    root = Path(profile.user_data_dir)
    root.mkdir()
    account = root / "ms_account.txt"
    account.write_text("user@example.com|pw", encoding="utf-8")

    def fail_save(*args, **kwargs):
        raise OSError("test failure")

    monkeypatch.setattr(store_module, "save_account", fail_save)
    result = client.post("/api/profile-cleanup/run", json={
        "profile_ids": [profile.id], "mode": "reset"
    }).json()
    assert result["errors"] == 1
    assert account.read_text(encoding="utf-8") == "user@example.com|pw"


def test_delete_profile_removes_aliasmode_and_preserves_other_profile(cleanup_store):
    store, client = cleanup_store
    profile = store.create_profile("delete me")
    other = store.create_profile("keep me")
    alias = Path(profile.user_data_dir).with_name(f"aliasmode_{profile.id}")
    alias.mkdir()
    (alias / "session").write_text("session", encoding="utf-8")
    other_dir = Path(other.user_data_dir).with_name(f"aliasmode_{other.id}")
    other_dir.mkdir()
    store_module.save_account(profile, "user@example.com|pw")
    assert client.delete(f"/api/profiles/{profile.id}").status_code == 200
    assert not alias.exists()
    assert not store_module.account_file(profile).exists()
    assert other_dir.exists() and store.get_profile(other.id) is not None
