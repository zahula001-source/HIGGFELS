"""Check quick-paste duplicate handling using only local browser fixtures."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def test_quick_paste_reports_skipped_duplicates_and_never_creates_empty_card():
    accounts = {'existing@example.com'}
    requests = []
    profiles = [{'id': 'original', 'name': 'Original', 'ms_email': 'existing@example.com',
                 'os': 'windows', 'created_at': '2026-01-01'}]

    def route_request(route):
        request = route.request
        path = urlsplit(request.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles' and request.method == 'POST':
            payload = request.post_data_json
            requests.append((path, payload))
            raw = payload.get('ms_account') or ''
            email = raw.split('|')[0].strip().lower()
            if email in accounts:
                route.fulfill(status=409, json={'detail': 'Tài khoản đã có, bỏ qua.'})
            elif '|' not in raw:
                route.fulfill(status=400, json={'detail': 'Sai định dạng'})
            else:
                accounts.add(email)
                profile = {'id': f'new{len(profiles)}', 'name': payload['name'], 'ms_email': email,
                           'os': 'windows', 'created_at': '2026-01-01'}
                profiles.append(profile)
                route.fulfill(json=profile)
        elif path == '/api/profiles':
            route.fulfill(json=profiles)
        else:
            requests.append((path, None))
            route.fulfill(json={})

    binary = ROOT / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page()
            page.route('**/*', route_request)
            page.goto('http://fixture.test/')
            page.wait_for_function('allProfiles.length === 1')
            page.evaluate('window.fixtureAlerts = []; window.alert = message => window.fixtureAlerts.push(message)')
            page.evaluate('openModal()')
            page.locator('#f_name').fill('Existing profile')
            page.locator('#f_quick_paste').fill('EXISTING@example.com|example-password')
            page.evaluate('createProfile()')
            assert 'bỏ qua' in page.evaluate('window.fixtureAlerts.filter(Boolean).at(-1)')
            assert len(profiles) == 1

            page.evaluate('window.fixtureAlerts = []')
            page.locator('#f_quick_paste').fill(
                'existing@example.com|pw\nnew@example.com|pw\nNEW@example.com|pw\ninvalid-row'
            )
            page.evaluate('createBulkProfiles()')
            assert 'Đã tạo 1 profile' in page.evaluate('window.fixtureAlerts.filter(Boolean).at(-1)')
            assert 'Bỏ qua 2 tài khoản' in page.evaluate('window.fixtureAlerts.filter(Boolean).at(-1)')
            assert 'Không tạo được 1 tài khoản' in page.evaluate('window.fixtureAlerts.filter(Boolean).at(-1)')
            assert len(profiles) == 2
            assert all('/set-ms-account' not in path for path, _ in requests)
        finally:
            browser.close()
