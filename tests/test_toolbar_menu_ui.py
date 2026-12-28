from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def test_toolbar_groups_preserve_controls_and_tab_actions():
    def route_request(route):
        path = urlsplit(route.request.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles':
            route.fulfill(json=[])
        elif path == '/api/profiles/free':
            route.fulfill(json={'free_profiles': []})
        else:
            route.fulfill(json={})

    binary = ROOT / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page(viewport={'width': 1440, 'height': 900})
            page.route('**/*', route_request)
            page.goto('http://fixture.test/')
            assert page.evaluate('''() => {
                const ids = [...document.querySelectorAll('[id]')].map(el => el.id);
                return ids.length === new Set(ids).size;
            }''')
            page.get_by_text('Nhập / Xuất', exact=False).first.click()
            page.locator('#exportCookieMainBtn').click()
            expect(page.locator('#exportCookieDropdown')).to_be_visible()
            page.locator('#exportCookieMainBtn').click()
            page.get_by_text('Mạng & VPN', exact=False).first.click()
            expect(page.locator('#globalGenerateHma')).to_be_visible()
            page.locator('#globalGenerateHma').click(button='right')
            expect(page.locator('#hmaRegionMenu')).to_be_visible()
            page.locator('[data-hma-region="asia"]').click()
            expect(page.locator('#hmaRegionLabel')).to_contain_text('Châu Á')
            page.get_by_text('Mạng & VPN', exact=False).first.click()
            page.get_by_text('Tự động', exact=False).first.click()
            page.locator('#globalAutoFp').check()
            assert page.evaluate("localStorage.getItem('globalAutoFp')") == 'true'
            page.keyboard.press('Escape')
            expect(page.locator('#globalAutoFp')).not_to_be_visible()
            page.locator('#signupConcurrencyMenuButton').click()
            expect(page.locator('#signupConcurrencyMenu')).to_be_visible()
            page.locator('[data-signup-limit="2"]').click()
            expect(page.locator('#signupConcurrencyLabel')).to_contain_text('2:2')
            page.evaluate('''() => {
                allProfiles = [
                    {id: 'one', notes: 'free gen 1 720p'},
                    {id: 'two', notes: 'free gen 2 720p lite'},
                    {id: 'three', notes: 'không free'}
                ];
                updateProfileTagCounts();
            }''')
            page.locator('#tabBtnVideo').click()
            expect(page.locator('#videoFreeType1Count')).to_have_text('1')
            page.evaluate("allProfiles[0].notes = 'không free'; updateProfileTagCounts()")
            expect(page.locator('#videoFreeType1Count')).to_have_text('0')
            expect(page.locator('#videoTabFileActions #videoFileActions')).to_be_visible()
            page.locator('#tabBtnProfiles').click()
            expect(page.locator('#profileFileActions #videoFileActions')).to_be_visible()
            page.set_viewport_size({'width': 1024, 'height': 768})
            page.get_by_text('Thao tác khác', exact=False).first.click()
            expect(page.get_by_text('Xóa Hàng Loạt', exact=False)).to_be_visible()
        finally:
            browser.close()


def test_free_gen_steps_menu_persists_and_sends_selected_steps():
    profiles = [{'id': 'p1', 'name': 'Fixture', 'os': 'windows', 'created_at': '2026-01-01'}]
    launches = []
    def route_request(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles':
            route.fulfill(json=profiles)
        elif path == '/openapi.json':
            route.fulfill(json={'components': {'schemas': {'LaunchRequest': {'properties': {'check_free_gen_steps': {}}}}}})
        elif path.endswith('/launch') and req.method == 'POST':
            launches.append(req.post_data_json)
            route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={})
    binary = ROOT / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page()
            page.route('**/*', route_request)
            page.goto('http://fixture.test/')
            expect(page.locator('#profilesGrid .card')).to_have_count(1)
            page.get_by_text('Thao tác khác', exact=False).first.click()
            page.locator('#batchCheckFreeGenButton').click(button='right')
            happy = page.locator('[data-free-gen-step="happywan"]')
            expect(happy).to_have_attribute('aria-pressed', 'true')
            happy.click()
            expect(happy).to_have_attribute('aria-pressed', 'false')
            page.reload()
            page.get_by_text('Thao tác khác', exact=False).first.click()
            page.locator('#batchCheckFreeGenButton').click(button='right')
            expect(page.locator('[data-free-gen-step="happywan"]')).to_have_attribute('aria-pressed', 'false')
            page.keyboard.press('Escape')
            page.locator('#batchCheckFreeGenButton').click()
            page.locator('.batch-chk').check()
            page.locator('#batchCheckStartBtn').click()
            page.wait_for_function("!document.querySelector('#batchCheckModal').classList.contains('active')")
            page.wait_for_timeout(300)
            assert launches and launches[0]['check_free_gen_steps'] == ['genjutsu', 'kling', 'genjutsu_final']
        finally:
            browser.close()


def test_outdated_backend_blocks_check_when_steps_disabled():
    profiles = [{'id': 'p1', 'name': 'Fixture', 'os': 'windows'}]
    launches, alerts = [], []
    def route_request(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles':
            route.fulfill(json=profiles)
        elif path == '/openapi.json':
            route.fulfill(json={'components': {'schemas': {'LaunchRequest': {'properties': {}}}}})
        elif path.endswith('/launch'):
            launches.append(path)
            route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={})
    binary = ROOT / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page()
            page.route('**/*', route_request)
            page.on('dialog', lambda dialog: (alerts.append(dialog.message), dialog.accept()))
            page.goto('http://fixture.test/')
            expect(page.locator('#profilesGrid .card')).to_have_count(1)
            page.evaluate("localStorage.setItem('checkFreeGenSteps', JSON.stringify(['genjutsu']))")
            page.evaluate('openBatchCheckFreeGenModal()')
            page.locator('.batch-chk').check()
            page.locator('#batchCheckStartBtn').click()
            page.wait_for_timeout(500)
            assert alerts and 'phiên bản cũ' in alerts[-1]
            assert launches == []
            expect(page.locator('#batchCheckModal')).to_have_class(__import__('re').compile('active'))
        finally:
            browser.close()


def test_free_gen_settings_apply_to_card_and_both_signup_paths():
    profiles = [{'id': 'p1', 'name': 'Fixture', 'os': 'windows'}]
    requests = []
    def route_request(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles':
            route.fulfill(json=profiles)
        elif path == '/openapi.json':
            route.fulfill(json={'components': {'schemas': {'LaunchRequest': {'properties': {'check_free_gen_steps': {}}}}}})
        elif path.endswith('/launch') or path.endswith('/auto-signup'):
            requests.append((path, req.post_data_json))
            route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={})
    binary = ROOT / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page()
            page.route('**/*', route_request)
            page.goto('http://fixture.test/')
            expect(page.locator('#profilesGrid .card')).to_have_count(1)
            page.evaluate("localStorage.setItem('checkFreeGenSteps', JSON.stringify(['genjutsu','genjutsu_final']))")
            page.locator('#profilesGrid .card').get_by_role('button', name='🔍 Check Free Gen').click()
            page.wait_for_function("document.querySelector('#profilesGrid .card') != null")
            page.evaluate("autoSignup('p1', false)")
            page.evaluate("autoSignup('p1', true)")
            page.wait_for_timeout(500)
            assert len(requests) == 3
            expected = ['genjutsu', 'genjutsu_final']
            assert requests[0][1]['check_free_gen_steps'] == expected
            assert requests[1][1]['check_free_gen_steps'] == expected
            assert requests[2][1] == expected
        finally:
            browser.close()
