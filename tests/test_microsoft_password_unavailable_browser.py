from pathlib import Path

from playwright.sync_api import sync_playwright

from app.services.microsoft_recovery import (
    click_recovery_email_tile,
    has_microsoft_password_unavailable,
)


def test_password_error_selects_only_matching_recovery_link():
    binary = Path(__file__).resolve().parents[1] / "data/browser_bins/chrome-136/chrome-win64/chrome.exe"
    html = """
      <input type="password" value="placeholder">
      <div role="alert">Password sign-in isn't available. Try another method.</div>
      <button onclick="window.picked='wrong'">Send a code to xy*****@fviainboxes.com</button>
      <a href="#" onclick="window.picked='correct';return false">Send a code to ro*****@fviainboxes.com</a>
    """
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=binary, headless=True)
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.fulfill(body=html, content_type="text/html"))
            page.goto("https://login.live.com/")
            assert has_microsoft_password_unavailable(page)
            assert not click_recovery_email_tile(page, "zz@example.com")
            assert page.evaluate("window.picked") is None
            assert click_recovery_email_tile(page, "robert@fviainboxes.com")
            assert page.evaluate("window.picked") == "correct"
            page.locator('[role="alert"]').evaluate("(el) => el.style.display = 'none'")
            assert not has_microsoft_password_unavailable(page)
            page.goto("https://example.com/")
            assert not has_microsoft_password_unavailable(page)
        finally:
            browser.close()
