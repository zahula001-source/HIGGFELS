"""Account imports must skip duplicates before creating any new profile."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import manager as profile_store
from app.api import profiles
from app.models import ProfileCreate


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    data.mkdir()
    monkeypatch.setattr(profile_store, 'DATA_DIR', data)
    monkeypatch.setattr(profile_store, 'PROFILES_FILE', data / 'profiles.json')
    monkeypatch.setattr(profile_store, 'BROWSERS_DIR', data / 'browsers')
    monkeypatch.setattr(profiles, 'BASE_DIR', tmp_path)
    store = profile_store.ProfileManager()
    monkeypatch.setattr(profiles, 'manager', store)
    api = FastAPI()
    api.include_router(profiles.router)
    with TestClient(api) as client:
        yield store, client, tmp_path


def test_quick_import_skips_duplicates_without_creating_empty_cards(isolated_store):
    store, client, _ = isolated_store
    first = client.post('/api/profiles', json={
        'name': 'First', 'ms_account': ' Test@Example.com |pw|token|guid|backup@fviainboxes.com'
    })
    assert first.status_code == 200
    account_file = profile_store.account_file(store.list_profiles()[0])
    assert not Path(store.list_profiles()[0].user_data_dir).exists()
    saved = account_file.read_text(encoding='utf-8')
    duplicate = client.post('/api/profiles', json={'name': 'Copy', 'ms_account': 'test@example.COM|other'})
    assert duplicate.status_code == 409
    assert len(store.list_profiles()) == 1
    assert account_file.read_text(encoding='utf-8') == saved

    # An old empty card displayed by its name must also be recognized.
    store.create_profile('old@example.com')
    assert client.post('/api/profiles', json={'name': 'New', 'ms_account': 'OLD@example.com|pw'}).status_code == 409
    assert len(store.list_profiles()) == 2

    # Editing the account on its own profile remains possible.
    first_id = first.json()['id']
    assert client.post(f'/api/profiles/{first_id}/set-ms-account', json={'raw': 'test@example.com|newpw'}).status_code == 200
    empty = store.create_profile('Empty')
    assert client.post(f'/api/profiles/{empty.id}/set-ms-account', json={'raw': 'TEST@example.com|pw'}).status_code == 409
    assert not profile_store.account_file(empty).exists()
    assert not Path(empty.user_data_dir).exists()


def test_concurrent_import_requests_create_only_one_profile(isolated_store):
    store, _, _ = isolated_store

    def create(index):
        try:
            profiles.create_profile(ProfileCreate(name=f'Card {index}', ms_account='same@example.com|pw'))
            return 200
        except HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(create, range(2))) == [200, 409]
    assert len(store.list_profiles()) == 1


def test_bundle_and_lite_skip_existing_runtime_and_repeated_accounts(isolated_store):
    store, client, root = isolated_store
    old = store.create_profile('Old profile')
    runtime = root / 'data' / 'browsers' / f'chrome136_{old.id}'
    runtime.mkdir()
    (runtime / 'ms_account.txt').write_text('existing@example.com|pw', encoding='utf-8')
    response = client.post('/api/import-bundle', json={'bundle': [
        {'name': 'Duplicate', 'ms_account': 'EXISTING@example.com|other'},
        {'name': 'New', 'email': 'new@example.com'},
        {'name': 'Repeated', 'ms_account': 'NEW@example.com|pw'},
    ]})
    assert response.status_code == 200
    assert response.json()['created'] == 1
    assert len(response.json()['skipped']) == 2
    assert len(store.list_profiles()) == 2
    assert client.post('/api/profiles', json={'name': 'Again', 'ms_account': 'NEW@example.com|pw'}).status_code == 409

    archive = BytesIO()
    with ZipFile(archive, 'w') as zipfile:
        zipfile.writestr('one/profile_meta.json', json.dumps({'name': 'Duplicate Lite'}))
        zipfile.writestr('one/ms_account.txt', 'EXISTING@example.com|pw')
        zipfile.writestr('two/profile_meta.json', json.dumps({'name': 'Fresh Lite'}))
        zipfile.writestr('two/ms_account.txt', 'fresh@example.com|pw')
    archive.seek(0)
    response = client.post('/api/import-lite-session', files={'file': ('fixture.zip', archive, 'application/zip')})
    assert response.status_code == 200
    assert response.json()['count'] == 1
    assert len(response.json()['errors']) == 1
    assert len(store.list_profiles()) == 3


def test_quick_import_defers_browser_directories_and_keeps_accounts(isolated_store):
    store, client, _ = isolated_store
    ids = []
    for i in range(10):
        response = client.post('/api/profiles', json={
            'name': f'Profile {i}', 'ms_account': f'user{i}@example.com|pw'
        })
        assert response.status_code == 200
        ids.append(response.json()['id'])
    profiles_list = store.list_profiles()
    assert all(not Path(p.user_data_dir).exists() for p in profiles_list)
    assert len(client.get('/api/profiles').json()) == 10
    assert profile_store.account_file(store.get_profile(ids[0])).read_text(encoding='utf-8') == 'user0@example.com|pw'
    from app.browser import profile_runtime_dir
    runtime = Path(profile_runtime_dir(store.get_profile(ids[0]), 'aliasmode'))
    assert runtime.is_dir()
    assert not Path(store.get_profile(ids[0]).user_data_dir).exists()
