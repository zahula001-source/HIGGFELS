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
