import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
CHROME = ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe"


def make_profile(pid, notes="không free", email=None):
    return {"id": pid, "name": f"Account {pid}", "ms_email": email or f"{pid}@example.com",
            "notes": notes, "os": "windows", "created_at": "2026-01-01T12:00:00"}


def test_shift_selection_cleanup_and_confirmed_delete():
    profiles = [make_profile(str(i)) for i in range(6)]
    deleted = []
    prompts = []

    def route_request(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/":
            route.fulfill(path=ROOT / "static/index.html", content_type="text/html; charset=utf-8")
        elif path == "/api/profiles" and req.method == "GET":
            route.fulfill(json=profiles)
        elif path.startswith("/api/profiles/") and req.method == "DELETE":
            pid = path.rsplit("/", 1)[-1]
            deleted.append(pid)
            profiles[:] = [p for p in profiles if p["id"] != pid]
            route.fulfill(json={"ok": True})
        elif path == "/api/profile-cleanup/preview" and req.method == "GET":
            route.fulfill(status=405, json={"detail": "Method Not Allowed"})
        else:
            route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME, headless=True)
        try:
            page = browser.new_page()
            page.route("**/*", route_request)
            page.on("dialog", lambda dialog: (prompts.append(dialog.message), dialog.accept()))
            page.goto("http://fixture.test/")
            cards = page.locator("#profilesGrid .card")
            expect(cards).to_have_count(6)
            cards.nth(0).locator(".card-header").click()
            for index in (1, 2, 3, 4):
                cards.nth(index).locator(".card-header").click(modifiers=["Shift"])
            expect(page.locator("#profileSelectionCount")).to_contain_text("5 thẻ")
            expect(page.locator("#profilesGrid .profile-selected")).to_have_count(5)
            cards.nth(2).get_by_role("button", name="🧹 Dọn", exact=True).click()
            expect(page.locator("#profileCleanupCount")).to_have_text("Đã chọn: 5")
            expect(page.locator("#profileCleanupList [data-cleanup-id]")).to_have_count(5)
            expect(page.locator("#profileCleanupList input:checked")).to_have_count(5)
            page.locator("#profileCleanupModal .cleanup-footer").get_by_role("button", name="Đóng", exact=True).click()
            cards.nth(2).locator("button.btn-danger").click()
            expect(cards).to_have_count(1)
            assert set(deleted) == {"0", "1", "2", "3", "4"}
            assert len(prompts) == 1 and "5 thẻ" in prompts[0]
        finally:
            browser.close()


def test_search_switches_to_all_tags_and_matches_saved_email():
    profiles = [make_profile("a"), make_profile("b", "đã ra video", "special@example.com")]

    def route_request(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(path=ROOT / "static/index.html", content_type="text/html; charset=utf-8")
        else:
            route.fulfill(json=profiles if path == "/api/profiles" else {})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME, headless=True)
        try:
            page = browser.new_page()
            page.route("**/*", route_request)
            page.goto("http://fixture.test/")
            expect(page.locator("#profilesGrid .card")).to_have_count(2)
            page.locator('[data-tag="notfree"]').click()
            expect(page.locator("#profilesGrid .card")).to_have_count(1)
            page.locator("#searchInput").fill("special@example.com")
            expect(page.locator('#profilesGrid .card[data-profile-id="b"]')).to_have_count(1)
            expect(page.locator('[data-tag="all"]')).to_have_class(re.compile('btn-primary'))
        finally:
            browser.close()


def test_export_selected_cards_and_unselected_card(tmp_path):
    import json

    profiles = [make_profile(str(i)) for i in range(3)]
    requests = []
    deleted = []

    def route_request(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles':
            route.fulfill(json=profiles)
        elif path == '/api/export-bundle':
            ids = req.post_data_json['profile_ids']
            requests.append(ids)
            route.fulfill(json={'ok': True, 'count': len(ids), 'bundle': [
                {'name': f'Account {pid}', 'ms_account': f'{pid}@example.com|password', 'notes': 'không free'} for pid in ids
            ]})
        elif req.method == 'DELETE':
            deleted.append(path)
            route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME, headless=True)
        try:
            page = browser.new_page(accept_downloads=True)
            page.route('**/*', route_request)
            page.goto('http://fixture.test/')
            cards = page.locator('#profilesGrid .card')
            expect(cards).to_have_count(3)
            cards.nth(0).locator('[data-profile-select]').check()
            cards.nth(1).locator('[data-profile-select]').check()
            cards.nth(0).get_by_role('button', name='📤 Xuất', exact=True).click()
            expect(page.locator('#exportChoiceDialog')).to_contain_text('2 thẻ đã chọn')
            assert set(requests[-1]) == {'0', '1'}
            assert page.locator('#singleExportDeleteAfter').count() == 0
            with page.expect_download() as download_info:
                page.locator('#ecBtnFile').click()
            download = download_info.value
            dest = tmp_path / 'bundle.json'
            download.save_as(dest)
            data = json.loads(dest.read_text(encoding='utf-8'))
            assert {entry['ms_account'] for entry in data} == {'0@example.com|password', '1@example.com|password'}
            page.get_by_role('button', name='📤 Xuất đã chọn').click()
            expect(page.locator('#exportChoiceDialog')).to_contain_text('2 thẻ đã chọn')
            page.locator('#ecBtnCancel').click()
            cards.nth(2).get_by_role('button', name='📤 Xuất', exact=True).click()
            expect(page.locator('#exportChoiceDialog')).to_be_visible()
            assert requests[-1] == ['2']
            expect(page.locator('#singleExportDeleteAfter')).not_to_be_checked()
            page.locator('#ecBtnCancel').click()
            page.evaluate('openExportSelectModal()')
            assert set(page.locator('.export-select-cb:checked').evaluate_all('(nodes) => nodes.map(n => n.value)')) == {'0', '1'}
            assert deleted == []
        finally:
            browser.close()


def test_custom_tag_create_filter_and_move_on_delete():
    profiles = [make_profile('a'), make_profile('b')]
    def route_request(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == '/':
            route.fulfill(path=ROOT / 'static/index.html', content_type='text/html; charset=utf-8')
        elif path == '/api/profiles':
            route.fulfill(json=profiles)
        elif path.startswith('/api/profiles/') and path.endswith('/notes') and req.method == 'PUT':
            pid = path.split('/')[-2]
            next(p for p in profiles if p['id'] == pid)['notes'] = req.post_data_json['notes']
            route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME, headless=True)
        try:
            page = browser.new_page()
            page.route('**/*', route_request)
            page.goto('http://fixture.test/')
            expect(page.locator('#profilesGrid .card')).to_have_count(2)
            page.evaluate("saveProfileTag('a', 'Nhóm riêng')")
            tag = page.locator('[data-custom-tag="Nhóm riêng"]')
            expect(tag).to_contain_text('1')
            tag.click()
            expect(page.locator('#profilesGrid .card')).to_have_count(1)
            page.on('dialog', lambda dialog: dialog.accept('Nhóm mới') if dialog.type == 'prompt' else dialog.accept())
            tag.click(button='right')
            expect(page.locator('[data-custom-tag="Nhóm riêng"]')).to_have_count(0)
            expect(page.locator('[data-custom-tag="Nhóm mới"]')).to_contain_text('1')
            assert profiles[0]['notes'] == 'Nhóm mới'
            assert profiles[1]['notes'] == 'không free'
        finally:
            browser.close()
