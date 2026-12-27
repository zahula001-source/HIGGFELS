"""Test the signup queue with local fixtures and simulated task statuses."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


def test_signup_concurrency_queue_and_controls():
    profiles = [{"id": name, "name": name, "os": "windows", "created_at": "2026-12-01"}
                for name in "ABCDEFG"]

    def route_request(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(path=ROOT / "static/index.html", content_type="text/html; charset=utf-8")
        elif path == "/api/profiles":
            route.fulfill(json=profiles)
        elif path == "/api/profiles/free":
            route.fulfill(json={"free_profiles": []})
        else:
            route.fulfill(json={})

    binary = ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.route("**/*", route_request)
            page.goto("http://fixture.test/")
            page.wait_for_function("allProfiles.length === 7")
            page.evaluate("""() => {
                window.fixtureStarts = [];
                window.fixtureStatuses = {};
                const originalFetch = window.fetch;
                window.fetch = (url, options) => {
                    const match = String(url).match(/\\/api\\/profiles\\/([^/]+)\\/signup-status/);
                    if (!match) return originalFetch(url, options);
                    const running = window.fixtureStatuses[decodeURIComponent(match[1])] !== false;
                    return Promise.resolve({ok: true, json: async () => ({running, signing_up: running})});
                };
                const originalTimeout = window.setTimeout;
                window.setTimeout = (fn, delay, ...args) => originalTimeout(fn, delay === 2000 ? 50 : delay, ...args);
                window.autoSignup = async id => { window.fixtureStarts.push(id); return id !== 'F'; };
            }""")

            page.locator('#signupConcurrencyLabel').click(button='right')
            expect(page.locator('#signupConcurrencyMenu')).to_be_visible()
            page.locator('[data-signup-limit="2"]').click()
            expect(page.locator('#signupConcurrencyLabel')).to_contain_text('2:2')
            expect(page.locator('#globalSequentialSignup')).to_be_checked()

            for name in 'ABCD':
                page.locator(f'#btnAutoSignup_{name}').click()
            assert page.evaluate('window.fixtureStarts') == ['A', 'B']
            assert page.evaluate('window._signup1v1Queue') == ['C', 'D']
            expect(page.locator('#signup1v1QueueStatus')).to_contain_text('Đang tạo (2)')
            page.locator('#btnAutoSignup_D').click()
            assert page.evaluate('window._signup1v1Queue') == ['C']

            page.wait_for_function("window._signup1v1Active.get('A')?.started && window._signup1v1Active.get('B')?.started")
            page.evaluate("window.fixtureStatuses.A = false")
            page.wait_for_function("window.fixtureStarts.includes('C')")
            assert page.evaluate('window.fixtureStarts') == ['A', 'B', 'C']

            page.locator('#signupConcurrencyMenuButton').click()
            page.locator('[data-signup-limit="1"]').click()
            page.locator('#btnAutoSignup_D').click()
            page.evaluate("window.fixtureStatuses.B = false")
            page.wait_for_function("!window._signup1v1Active.has('B')")
            assert page.evaluate('window._signup1v1Queue') == ['D']
            assert 'D' not in page.evaluate('window.fixtureStarts')
            page.wait_for_function("window._signup1v1Active.get('C')?.started")
            page.evaluate("window.fixtureStatuses.C = false")
            page.wait_for_function("window.fixtureStarts.includes('D')")

            page.locator('#signupConcurrencyMenuButton').click()
            page.locator('[data-signup-limit="3"]').click()
            for name in 'EFG':
                page.locator(f'#btnAutoSignup_{name}').click()
            page.wait_for_function("window.fixtureStarts.includes('G')")
            assert page.evaluate("[...window._signup1v1Active.keys()].sort()") == ['D', 'E', 'G']
            assert page.evaluate('window._signup1v1Queue') == []
            expect(page.locator('#signup1v1QueueStatus')).to_contain_text('Đang tạo (3)')

            page.reload()
            expect(page.locator('#signupConcurrencyLabel')).to_contain_text('3:3')
            expect(page.locator('#globalSequentialSignup')).to_be_checked()
        finally:
            browser.close()


def test_custom_signup_concurrency_and_persistence():
    def route_request(route):
        path = urlsplit(route.request.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles':
            route.fulfill(json=[])
        else:
            route.fulfill(json={})

    binary = ROOT / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page()
            page.route('**/*', route_request)
            page.goto('http://fixture.test/')
            page.locator('#signupConcurrencyMenuButton').click()
            page.locator('#signupConcurrencyCustom').fill('10')
            page.locator('#signupConcurrencyCustom').press('Enter')
            expect(page.locator('#signupConcurrencyLabel')).to_contain_text('10:10')
            expect(page.locator('#globalSequentialSignup')).to_be_checked()
            page.reload()
            expect(page.locator('#signupConcurrencyLabel')).to_contain_text('10:10')
            page.evaluate('''() => {
                startSignup1v1ForProfile = id => window._signup1v1Active.set(id, {});
                window._signup1v1Queue = Array.from({length: 11}, (_, i) => String(i));
                drainSignup1v1Queue();
            }''')
            assert page.evaluate('window._signup1v1Active.size') == 10
            assert page.evaluate('window._signup1v1Queue.length') == 1
            page.locator('#signupConcurrencyMenuButton').click()
            page.locator('#signupConcurrencyCustom').fill('0')
            page.get_by_role('button', name='Áp dụng').click()
            expect(page.locator('#signupConcurrencyLabel')).to_contain_text('10:10')
        finally:
            browser.close()
