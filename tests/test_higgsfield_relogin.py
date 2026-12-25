"""Test re-login using intercepted synthetic pages and no user account."""
from pathlib import Path

from playwright.sync_api import sync_playwright

from app.services.higgsfield_login import restart_higgsfield_login


VIDEO = 'https://higgsfield.ai/ai/video?model=genjutsu'
MS = 'https://login.live.com/fixture'


def test_relogin_clicks_login_and_microsoft_after_panel_loads():
    html = '''<header><button class="hfnav-auth-login" onclick="openPanel()">Log in</button></header>
        <script>
        window.entryClicks=0;window.providerClicks=0;
        function openPanel() {window.entryClicks++;setTimeout(() => {
          document.body.insertAdjacentHTML('beforeend', `<div role="dialog"><h2>Get started with Higgsfield</h2>
            <button onclick="window.providerClicks++;window.location.href='https://login.live.com/fixture'">Continue with Microsoft</button></div>`);
        }, 300);}
        </script>'''
    run_relogin_fixture(html, expect_navigation=True)


def test_relogin_follows_new_microsoft_tab():
    html = '''<header><button class="hfnav-auth-login" onclick="openPanel()">Log in</button></header>
        <script>
        window.entryClicks=0;window.providerClicks=0;
        function openPanel() {window.entryClicks++;
          document.body.insertAdjacentHTML('beforeend', `<div role="dialog"><h2>Get started with Higgsfield</h2>
            <button onclick="window.providerClicks++;window.open('https://login.live.com/fixture','_blank')">Continue with Microsoft</button></div>`);
        }
        </script>'''
    run_relogin_fixture(html, expect_navigation=True, popup=True)


def test_relogin_keeps_open_panel_without_reloading_when_provider_missing():
    html = '''<header><button class="hfnav-auth-login" onclick="window.entryClicks++">Log in</button></header>
        <div role="dialog"><h2>Get started with Higgsfield</h2><button>Continue with Google</button></div>
        <script>window.entryClicks=0;window.providerClicks=0;</script>'''
    run_relogin_fixture(html, expect_navigation=False)


def test_relogin_follows_higgsfield_signin_tab_before_clicking_microsoft():
    binary = Path(__file__).resolve().parents[1] / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    homepage = '''<header><button class="hfnav-auth-login"
        onclick="window.open('https://higgsfield.ai/auth/sign-in','_blank')">Log in</button></header>'''
    signin = '''<h2>Get started with Higgsfield</h2><button
        onclick="window.location.href='https://login.live.com/fixture'">Continue with Microsoft</button>'''
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=binary, headless=True)
        try:
            context = browser.new_context()
            context.route('**/*', lambda route: route.fulfill(content_type='text/html', body=(
                signin if '/auth/sign-in' in route.request.url else homepage
            )))
            page = context.new_page()
            page.goto(VIDEO)
            target, status = restart_higgsfield_login(page, context, timeout_ms=2500)
            assert status == 'navigated'
            assert target is not page
            assert target.url == MS
            context.close()
        finally:
            browser.close()


def run_relogin_fixture(html, *, expect_navigation, popup=False):
    binary = Path(__file__).resolve().parents[1] / 'data/browser_bins/chrome-136/chrome-win64/chrome.exe'
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=binary, headless=True)
        try:
            context = browser.new_context()
            context.route('**/*', lambda route: route.fulfill(
                content_type='text/html', body='<title>Microsoft fixture</title>' if route.request.url.startswith(MS) else html
            ))
            page = context.new_page()
            page.goto(VIDEO)
            logs = []
            target, status = restart_higgsfield_login(page, context, timeout_ms=2000 if expect_navigation else 700, log=logs.append)
            if expect_navigation:
                assert status == 'navigated'
                assert target.url == MS
                if popup:
                    assert target is not page
                    assert page.evaluate('window.entryClicks') == 1
                    assert page.evaluate('window.providerClicks') == 1
                assert any('bấm Login' in entry for entry in logs)
                assert any('bấm Continue with Microsoft' in entry for entry in logs)
            else:
                assert status == 'waiting'
                assert target is page
                assert page.url == VIDEO
                assert page.evaluate('window.entryClicks') == 0
                assert page.locator('[role=dialog]').is_visible()
            context.close()
        finally:
            browser.close()
