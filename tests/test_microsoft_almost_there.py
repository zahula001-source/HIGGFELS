"""Exercise the Microsoft method picker using synthetic, offline pages."""
from pathlib import Path
from types import FunctionType
from unittest.mock import patch
import time

import pytest
from playwright.sync_api import sync_playwright

import app.api.profiles as profiles
from app.services.microsoft_recovery import click_almost_there_email_option
from scripts.verify_microsoft_recovery_fixture import find_code, make_cell


@pytest.fixture
def page():
    binary = Path(__file__).resolve().parents[1] / "data/browser_bins/chrome-136/chrome-win64/chrome.exe"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=binary, headless=True)
        context = browser.new_context()
        context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<main></main>"))
        page = context.new_page()
        page.goto("https://login.live.com/fixture")
        yield page
        context.close()
        browser.close()


def test_prefers_matching_option_and_ignores_hidden_or_disabled(page):
    page.set_content('''<h1>Almost there</h1>
        <button disabled><span>Send a code to ro*****@example.com</span></button>
        <button style="display:none">Send a code to ro*****@example.com</button>
        <button onclick="window.picked='other'">Send a code to ot*****@example.com</button>
        <button onclick="window.picked='match'"><span>Send a code to ro*****@example.com</span></button>''')
    assert click_almost_there_email_option(page, "robert@example.com")
    assert page.evaluate("window.picked") == "match"


def test_selects_first_option_when_no_address_matches(page):
    page.set_content('''<h1>Almost there</h1>
        <button onclick="window.picked='first'">Send a code to aa*****@example.com</button>
        <button onclick="window.picked='second'">Send a code to bb*****@example.com</button>
        <button onclick="window.picked='other'">Already have a code?</button>''')
    assert click_almost_there_email_option(page, "unknown@example.net")
    assert page.evaluate("window.picked") == "first"


def test_worker_selects_one_of_duplicate_masked_options(page):
    page.set_content('''<main><h1>Almost there</h1>
        <button onclick="choose('first')"><span>Send a code to te*****@example.com</span></button>
        <button onclick="choose('second')"><span>Send a code to te*****@example.com</span></button>
        </main><script>
        window.picked='';window.clicks=0;
        function choose(value) { window.picked=value;window.clicks++;
            document.querySelector('main').innerHTML='<h1>Verify your email</h1>'; }
        </script>''')
    worker_code = find_code(profiles.auto_signup_endpoint.__code__)
    values = {
        "page": page, "ms_email": "fixture@example.com", "ms_password": "fixture-password",
        "is_v2_account": True, "recovery_email": "test@example.com", "time": time,
        "set_watchdog_note": lambda note: None, "restore_watchdog_note": lambda: None,
        "wrong_code_error_count": 0, "wrong_code_error_active": False,
        "unavailable_keep_open_before": None, "unavailable_recovery_clicked": False,
        "unavailable_last_attempt": 0.0, "unavailable_baseline_attempted": False,
    }
    handler = FunctionType(worker_code, profiles.__dict__, closure=tuple(
        make_cell(values.get(name)) for name in worker_code.co_freevars
    ))
    with patch.object(profiles, "_click_microsoft_kmsi_yes", return_value=False):
        assert handler()
    assert page.evaluate("window.picked") == "first"
    assert page.evaluate("window.clicks") == 1
    assert page.get_by_text("Verify your email", exact=True).is_visible()
