"""Exercise the preserved worker against local Microsoft-like pages.

This uses a temporary headless browser and intercepts both sites; it does not
contact Microsoft or a real mailbox. Run as a module from the project root.
"""
import time
from types import CodeType, FunctionType
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import app.api.profiles as profiles


HTML = """<!doctype html><html><body>
<main id="app">
  <h1>Enter your password</h1><input type="password" value="example">
  <div role="alert">Password sign-in isn't available. Try another method.</div>
  <button type="button">Next</button>
  <span class="fui-Link" onclick="verify()">Send a code to te*****@fviainboxes.com</span>
</main>
<script>
window.passwordSwitches = 0;
function verify() {
  document.querySelector('#app').innerHTML = `
    <h1>Verify your email</h1><input type="email" id="iProofEmail">
    <button id="idSIButton9" onclick="window.enteredRecovery=document.querySelector('#iProofEmail').value; code()">Send code</button>
    <span>Update your password instead</span>`;
}
function code() {
  document.querySelector('#app').innerHTML = `<h1>Enter your code</h1>
    ${Array.from({length:6},(_,i)=>`<input id="codeEntry-${i}" maxlength="1" aria-label="Enter code digit ${i+1}">`).join('')}
    <span role="button" onclick="window.passwordSwitches++">Use your password</span>`;
  document.querySelector('#codeEntry-5').addEventListener('keydown', event => {
    if (event.key === 'Enter') window.codeSubmitted = true;
  });
}
</script></body></html>"""

MAIL_HTML = """<!doctype html><html><body>
<input id="username">
<button type="submit" onclick="document.querySelector('#inbox').hidden=false">
  <span>Get Email</span>
</button>
<ul id="inbox" hidden><li onclick="document.querySelector('#message').hidden=false">
  account-security-noreply Microsoft single-use code
</li></ul>
<section id="message" hidden>
  <span>account-security-noreply@accountprotection.microsoft.com</span>
  <p>Your single-use code is 123456</p>
</section>
</body></html>"""


def find_code(code):
    if code.co_name == "handle_microsoft_credentials":
        return code
    for value in code.co_consts:
        if isinstance(value, CodeType):
            found = find_code(value)
            if found:
                return found
    return None


def make_cell(value):
    return (lambda: value).__closure__[0]


def run():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            context = browser.new_context()
            page = context.new_page()
            context.route("https://login.live.com/**", lambda route: route.fulfill(
                status=200, content_type="text/html", body=HTML
            ))
            context.route("https://fviainboxes.com/**", lambda route: route.fulfill(
                status=200, content_type="text/html", body=MAIL_HTML
            ))
            page.goto("https://login.live.com/fixture")
            assert not profiles.click_recovery_email_tile(
                page, "different@example.com", require_unique=True
            )
            page.evaluate("""() => {
                const extra = document.createElement('span');
                extra.id = 'ambiguous';
                extra.textContent = 'Send a code to te*****@fviainboxes.com';
                document.querySelector('#app').appendChild(extra);
            }""")
            assert not profiles.click_recovery_email_tile(
                page, "test-recovery@fviainboxes.com", require_unique=True
            )
            page.locator('#ambiguous').evaluate('(el) => el.remove()')
            worker_code = find_code(profiles.auto_signup_endpoint.__code__)
            assert worker_code is not None
            values = {
                "page": page, "context": context, "ms_email": "test@example.com",
                "ms_password": "test-password", "is_v2_account": True,
                "recovery_email": "test-recovery@fviainboxes.com", "recovery_password": "",
                "set_watchdog_note": lambda note: None, "time": time,
                "recovery_code_requested": False, "recovery_last_poll": 0.0,
                "recovery_last_web_code": "", "recovery_api_denied": False,
                "recovery_baseline_ready": True, "recovery_known_uids": set(),
                "rejected_recovery_codes": set(), "signup_options": {},
                "max_recovery_retries": 4, "wrong_code_error_count": 0,
                "wrong_code_error_active": False, "use_password_last_click": 0.0,
                "restore_watchdog_note": lambda: None,
                "unavailable_baseline_attempted": False,
                "unavailable_keep_open_before": None,
                "unavailable_last_attempt": 0.0,
                "unavailable_recovery_clicked": False,
            }
            cells = tuple(make_cell(values.get(name)) for name in worker_code.co_freevars)
            handler = FunctionType(worker_code, profiles.__dict__, closure=cells)
            with patch.object(profiles, "_click_microsoft_kmsi_yes", return_value=False), \
                 patch("app.services.stealth.solve_cloudflare_turnstile", return_value=False):
                assert handler(), "Failed to select the recovery option"
                assert page.get_by_text("Verify your email", exact=True).is_visible()
                assert handler(), "Failed to enter the recovery address"
                assert page.evaluate("window.enteredRecovery") == "test-recovery@fviainboxes.com"
                assert page.get_by_text("Enter your code", exact=True).is_visible()
                assert handler(), "Failed to enter the recovery code"
            mailbox = next(tab for tab in context.pages if tab.url.startswith("https://fviainboxes.com/"))
            assert mailbox.locator("#username").input_value() == "test-recovery"
            assert page.evaluate("window.passwordSwitches") == 0
            assert page.evaluate("window.codeSubmitted") is True
            assert "".join(page.locator(f"#codeEntry-{i}").input_value() for i in range(6)) == "123456"
            print("PASS: selected option, entered recovery email, read mailbox, and entered OTP without switching to password")
        finally:
            browser.close()


if __name__ == "__main__":
    run()
