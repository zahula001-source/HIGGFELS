import json
import re
import urllib.request
import urllib.error
from dataclasses import dataclass
from typing import Optional, Set, Tuple
from urllib.parse import urlsplit


SMAIL1S_MESSAGES_URL = "https://smail1s.com/get_messages"
MICROSOFT_PASSWORD_LOCKOUT_NOTE = "⚠️ Microsoft: cần xác minh thủ công"
MICROSOFT_PASSWORD_LOCKOUT_MESSAGE = (
    "Microsoft đã giới hạn đăng nhập vì thử sai quá nhiều lần. "
    "Hãy mở Chrome của profile và tự xác minh trên trang Microsoft."
)


def _security_info_confirmation(page):
    """Locate the visible Microsoft security-info confirmation."""
    if urlsplit(page.url).hostname not in {
        "login.live.com", "login.microsoftonline.com", "login.microsoft.com", "account.live.com",
    }:
        return None
    button = page.locator(
        '#iLooksGood:visible, input[value*="Looks good" i]:visible, '
        'input[value*="Trông rất được" i]:visible, '
        'button:visible:text-is("Looks good!"), button:visible:text-is("Looks good"), '
        'a[role="button"]:visible:text-is("Looks good!")'
    ).first
    return button if button.count() and button.is_visible(timeout=200) else None


def has_security_info_confirmation(page) -> bool:
    try:
        return _security_info_confirmation(page) is not None
    except Exception:
        return False


def click_microsoft_looks_good(page) -> bool:
    try:
        button = _security_info_confirmation(page)
        if button is None:
            return False
        button.click(timeout=3000, force=True)
        return True
    except Exception:
        return False


def has_microsoft_password_lockout(page):
    """Detect a visible Microsoft password lockout without interacting with the form."""
    try:
        if urlsplit(page.url).hostname not in {
            "login.live.com", "login.microsoftonline.com", "login.microsoft.com", "account.live.com",
        }:
            return False
        alert = page.locator(
            '[role="alert"]:visible, .fui-Field__validationMessage:visible, [id$="__validationMessage"]:visible'
        ).filter(has_text=re.compile(
            r"you(?:['’]ve| have)\s+tried to sign in too many times with an incorrect account or password",
            re.IGNORECASE,
        ))
        return alert.count() > 0
    except Exception:
        return False


def has_microsoft_password_unavailable(page):
    """Detect Microsoft's visible password-unavailable message."""
    try:
        if urlsplit(page.url).hostname not in {
            "login.live.com", "login.microsoftonline.com", "login.microsoft.com", "account.live.com",
        }:
            return False
        alerts = page.locator(
            '[role="alert"]:visible, .fui-Field__validationMessage:visible, '
            '[id$="__validationMessage"]:visible, #passwordError:visible, #i0118Error:visible'
        ).filter(has_text=re.compile(
            r"password\s+sign[\s-]*in\s+(?:isn['’]t|is\s+not)\s+available", re.IGNORECASE,
        ))
        if alerts.count() > 0:
            return True
        messages = page.get_by_text(re.compile(
            r"password\s+sign[\s-]*in\s+(?:isn['’]t|is\s+not)\s+available", re.IGNORECASE,
        ))
        return any(messages.nth(index).is_visible(timeout=200) for index in range(messages.count()))
    except Exception:
        return False


class MailboxAccessDenied(RuntimeError):
    """The provider denied access; retrying the same client is not useful."""


def read_code_in_smail_tab(
    context,
    email: str,
    password: str,
    timeout_ms: int = 60000,
    *,
    refresh: bool = False,
    exclude_codes: Optional[Set[str]] = None,
) -> str:
    """Read a wmhotmail code through the visible smail1s web UI."""
    smail_pages = [p for p in context.pages if not p.is_closed() and "smail1s.com" in p.url]
    page = next((p for p in smail_pages if p.locator("#data").count() > 0), None)
    page = page or (smail_pages[0] if smail_pages else None)
    if page is None:
        page = context.new_page()
    for duplicate in smail_pages:
        if duplicate != page:
            try:
                duplicate.close()
            except Exception:
                pass
    page.bring_to_front()
    # The watchdog calls this function repeatedly. Keep the existing page and
    # request; navigating here would clear the results and cause an endless reload.
    data = page.locator("#data")
    needs_request = not page.url.startswith("https://smail1s.com") or data.count() == 0
    if needs_request:
        try:
            page.goto("https://smail1s.com/", wait_until="commit", timeout=15000)
        except Exception:
            # Cloudflare or slow resources can outlive navigation; the DOM may
            # still become usable, so continue and wait for the form explicitly.
            pass
        data = page.locator("#data")
        data.wait_for(state="visible", timeout=15000)
        data.fill(f"{email}|{password}")
        mode = page.locator("#modeRoundcube")
        if mode.count() > 0:
            try:
                mode.check(force=True)
            except Exception:
                page.locator('label[for="modeRoundcube"]').click(force=True)
        else:
            page.locator('label[for="modeRoundcube"]').click(force=True)
        page.locator("#btnFetch").click(force=True)
    elif refresh:
        # Existing result rows are deliberately refreshed.  Otherwise a
        # failed Microsoft OTP would make us submit the same stale code again.
        fetch_button = page.locator("#btnFetch")
        fetch_button.wait_for(state="visible", timeout=10000)
        fetch_button.click(force=True)
        page.wait_for_timeout(300)
        refresh_deadline = __import__("time").monotonic() + min(timeout_ms / 1000, 30)
        while __import__("time").monotonic() < refresh_deadline:
            try:
                label = fetch_button.inner_text(timeout=500).lower()
            except Exception:
                label = ""
            if "đang tải" not in label and "loading" not in label:
                break
            page.wait_for_timeout(300)
        page.wait_for_timeout(500)
    excluded = {str(code).strip() for code in (exclude_codes or set()) if code}
    deadline = __import__("time").monotonic() + timeout_ms / 1000
    while __import__("time").monotonic() < deadline:
        buttons = page.locator("button.copy-btn[data-code]")
        for i in range(buttons.count()):
            button = buttons.nth(i)
            if button.is_visible(timeout=200):
                code = (button.get_attribute("data-code") or "").strip()
                if re.fullmatch(r"\d{4,8}", code) and code not in excluded:
                    try:
                        row_text = button.locator("xpath=ancestor::tr[1]").inner_text(timeout=200).lower()
                    except Exception:
                        row_text = ""
                    if not row_text or "microsoft" in row_text or "security" in row_text or "安全" in row_text:
                        return code
        page.wait_for_timeout(1000)
    raise TimeoutError("Không thấy mã Microsoft trên tab smail1s")


def _extract_microsoft_code(text: str) -> Optional[str]:
    """Trích xuất mã OTP Microsoft (single-use code, security code, mã dùng một lần, v.v.)."""
    if not text:
        return None
    normalized = text.replace("\xa0", " ").replace("&nbsp;", " ")
    patterns = [
        # Dạng single-use code: "Your single-use code is: 899030" hoặc "single-use code is: 899030"
        r"single[- ]use\s+code(?:\s+is)?\s*[:：]?\s*(?:<[^>]+>)*\s*(\d{6})\b",
        # Tiếng Việt: "Mã dùng một lần của bạn là: 899030"
        r"mã\s+dùng\s+một\s+lần(?:\s+của\s+bạn)?(?:\s+là)?\s*[:：]?\s*(?:<[^>]+>)*\s*(\d{6})\b",
        # Dạng truyền thống: "Security code: 825827" hoặc "Security code is: 825827"
        r"security\s+code(?:\s+is)?\s*[:：]?\s*(?:<[^>]+>)*\s*(\d{6,8})\b",
        # Tiếng Việt: "Mã bảo mật: 825827"
        r"mã\s+bảo\s+mật(?:\s+là)?\s*[:：]?\s*(?:<[^>]+>)*\s*(\d{6,8})\b",
        # Microsoft sends security and single-use codes in Simplified or Traditional Chinese.
        r"(?:安全代[码碼]|安全[码碼]|验[证證][码碼]|驗證[码碼]|一次性(?:代[码碼]|[码碼]))\s*(?:是|为|為|是：)?\s*[:：]?\s*(?:<[^>]+>\s*)*([0-9]{6,8})(?![0-9])",
        # Các dạng khác: "Verification code: 899030" / "Your code is: 899030"
        r"(?:verification|account|confirmation)\s+code(?:\s+is)?\s*[:：]?\s*(?:<[^>]+>)*\s*(\d{6})\b",
        r"(?:sign[- ]in|log[- ]in|login)\s+code(?:\s+is)?\s*[:：]?\s*(?:<[^>]+>\s*)*(\d{6,8})\b",
        r"your\s+code\s+is\s*[:：]?\s*(?:<[^>]+>)*\s*(\d{6})\b",
        # Fallback: "code: 899030"
        r"\bcode\s*[:：]\s*(?:<[^>]+>)*\s*(\d{6})\b",
    ]
    for pat in patterns:
        m = re.search(pat, normalized, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return None


def is_fviainboxes_notice_present(page) -> bool:
    """Kiểm tra nhanh xem popup thông báo Notice có đang hiển thị không."""
    if not page or getattr(page, "is_closed", lambda: True)():
        return False
    try:
        return bool(page.evaluate("""() => {
            const srSpan = Array.from(document.querySelectorAll('span.sr-only')).find(s => 
                (s.innerText || '').toLowerCase().includes('close announcement')
            );
            if (srSpan) return true;
            const dialog = document.querySelector('[id*="headlessui-dialog"], [data-headlessui-state="open"]');
            if (dialog && (dialog.innerText || '').includes('Notice')) return true;
            const h2 = Array.from(document.querySelectorAll('h2')).find(h => (h.innerText || '').trim() === 'Notice');
            return !!h2;
        }"""))
    except Exception:
        return False


def dismiss_fviainboxes_notice(page) -> bool:
    """Tự động phát hiện và đóng popup thông báo (Notice / Close announcement) trên fviainboxes.com.

    Hỗ trợ các phương thức đóng tự nhiên:
    1. Click trực tiếp vào nút 'Close announcement' (nút X có svg M6 18L18 6M6 6l12 12).
    2. Focus vào popup và ấn phím Escape như người thật.
    3. Click nút 'Close' ở chân popup.
    4. Fallback dọn dẹp DOM nếu dialog hoặc backdrop bị kẹt.
    """
    if not page or getattr(page, "is_closed", lambda: True)():
        return False
    try:
        if not is_fviainboxes_notice_present(page):
            return False

        print("fviainboxes: Phat hien popup thong bao Notice, dang dong...", flush=True)

        # 1. Thử click trực tiếp vào nút 'Close announcement' (nút X)
        x_btn = page.locator('button:has(span:has-text("Close announcement")), button:has(svg path[d*="M6 18L18 6M6 6l12 12"])').first
        if x_btn.count() > 0:
            try:
                x_btn.focus(timeout=500)
                page.wait_for_timeout(100)
                x_btn.click(timeout=1000)
                page.wait_for_timeout(200)
            except Exception:
                pass

        if not is_fviainboxes_notice_present(page):
            print("fviainboxes: Da dong popup thong bao Notice (qua nut X)!", flush=True)
            return True

        # 2. Thử focus và ấn phím Escape như người thật
        try:
            page.focus("body")
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
        except Exception:
            pass

        if not is_fviainboxes_notice_present(page):
            print("fviainboxes: Da dong popup thong bao Notice (qua phim Escape)!", flush=True)
            return True

        # 3. Thử click nút 'Close' ở footer
        close_btn = page.locator('[id*="headlessui-dialog-panel"] button:has-text("Close"), [data-headlessui-state="open"] button:has-text("Close")').first
        if close_btn.count() > 0:
            try:
                close_btn.click(timeout=1000, force=True)
                page.wait_for_timeout(200)
            except Exception:
                pass

        if not is_fviainboxes_notice_present(page):
            print("fviainboxes: Da dong popup thong bao Notice (qua nut Close)!", flush=True)
            return True

        # 4. Fallback DOM nếu vẫn còn sót
        page.evaluate("""() => {
            const allBtns = Array.from(document.querySelectorAll('button'));
            for (const b of allBtns) {
                const sr = b.querySelector('.sr-only');
                const t = (b.innerText || '').trim();
                const srText = (sr ? sr.innerText : '').trim();
                if (srText.toLowerCase().includes('close announcement') || t === 'Close') {
                    b.click();
                }
            }
            document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true}));
            const dialogs = document.querySelectorAll('[id*="headlessui-dialog"], [data-headlessui-state="open"]');
            for (const d of dialogs) {
                if ((d.innerText || '').includes('Notice') || (d.innerText || '').includes('server is under heavy load')) {
                    d.remove();
                }
            }
            const backdrops = document.querySelectorAll('div[class*="backdrop"], div.fixed.inset-0');
            for (const bd of backdrops) {
                if (bd.className.includes('bg-gray') || bd.className.includes('backdrop')) {
                    bd.remove();
                }
            }
        }""")
        page.wait_for_timeout(100)
        print("fviainboxes: Da dong popup thong bao Notice (qua fallback DOM)!", flush=True)
        return True
    except Exception as e:
        print(f"fviainboxes notice check error: {e}", flush=True)
        return False


def install_fviainboxes_notice_guard(page) -> None:
    """Cài đặt MutationObserver tự động phát hiện và đóng popup Notice ngay khi vừa gắn vào DOM."""
    if not page or getattr(page, "is_closed", lambda: True)():
        return
    try:
        page.evaluate("""() => {
            if (window.__fvia_notice_guard_installed) return;
            window.__fvia_notice_guard_installed = true;
            const tryDismiss = () => {
                const sr = Array.from(document.querySelectorAll('span.sr-only')).find(s => 
                    (s.innerText || '').toLowerCase().includes('close announcement')
                );
                if (sr) {
                    const btn = sr.closest('button');
                    if (btn && btn.offsetParent !== null) {
                        btn.click();
                        return;
                    }
                }
                const dialog = document.querySelector('[id*="headlessui-dialog"], [data-headlessui-state="open"]');
                if (dialog && (dialog.innerText || '').includes('Notice')) {
                    const closeBtn = Array.from(dialog.querySelectorAll('button')).find(b => (b.innerText || '').trim() === 'Close');
                    if (closeBtn && closeBtn.offsetParent !== null) {
                        closeBtn.click();
                        return;
                    }
                    dialog.remove();
                }
            };
            tryDismiss();
            const observer = new MutationObserver(() => tryDismiss());
            observer.observe(document.documentElement, {childList: true, subtree: true});
        }""")
    except Exception:
        pass


def _read_visible_fviainboxes_code(page) -> Optional[str]:
    """Read the selected Microsoft message when it is rendered inline."""
    sender_address = "account-security-noreply@accountprotection.microsoft.com"
    senders = page.get_by_text(sender_address, exact=True)
    for sender in senders.all():
        if not sender.is_visible():
            continue
        panes = sender.evaluate(r"""(sender, address) => {
            const panes = [];
            const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
            for (let pane = sender.parentElement; pane && pane !== document.body; pane = pane.parentElement) {
                if (pane.querySelector('#username, input[name="username"]')) break;
                const text = pane.innerText;
                const senderIndex = text.toLowerCase().indexOf(address);
                if (senderIndex < 0) continue;
                if (!/security code|single[- ]use code|sign[- ]in\s+code|mã dùng một lần|mã bảo mật|安全代[码碼]|安全[码碼]|验证码|驗證碼|一次性(?:代[码碼]|[码碼])/i.test(text)) continue;
                const message = text.slice(senderIndex + address.length);
                const copyControls = pane.querySelectorAll('button, [role="button"], [title*="copy" i], [aria-label*="copy" i], [data-code], span, div');
                let badge = '';
                for (const control of copyControls) {
                    if (!visible(control)) continue;
                    if (!(sender.compareDocumentPosition(control) & Node.DOCUMENT_POSITION_FOLLOWING)) continue;
                    const digits = (control.getAttribute('data-code') || control.innerText || '').trim();
                    const label = `${control.getAttribute('aria-label') || ''} ${control.title || ''}`;
                    const isControl = control.matches('button, [role="button"], [data-code], [title*="copy" i], [aria-label*="copy" i]');
                    const match = /copy|sao chép|复制|複製/i.test(label)
                        ? digits.match(/(?:^|\D)(\d{6,8})$/)
                        : digits.match(isControl ? /^(?:📋\s*)?(\d{6,8})$/u : /^📋\s*(\d{6,8})$/u);
                    if (match) { badge = match[1]; break; }
                }
                panes.push({message, badge});
            }
            return panes;
        }""", sender_address, timeout=500)
        for pane in panes:
            code = _extract_microsoft_code(pane["message"]) or pane["badge"]
            if code:
                return code
    return None


def read_code_in_fviainboxes_tab(
    context, email: str, timeout_ms: int = 60000, *, refresh: bool = False,
    exclude_codes: Optional[Set[str]] = None, return_to=None,
) -> str:
    """Read the newest code using DOM clicks, unaffected by ad overlays."""
    import time
    from urllib.parse import urlsplit

    def host(tab):
        return urlsplit(tab.url).hostname

    microsoft_pages = [return_to] if return_to is not None else [p for p in context.pages if not p.is_closed() and host(p) in {
        "account.live.com", "login.live.com", "login.microsoftonline.com", "login.microsoft.com",
    }]
    pages = [p for p in context.pages if not p.is_closed() and host(p) == "fviainboxes.com"]
    page = pages[0] if pages else context.new_page()
    for duplicate in pages[1:]:
        duplicate.close()

    def close_mailbox_popup(popup):
        # Only popups opened by this mailbox; other profile tabs are preserved.
        try:
            popup.close()
        except Exception:
            pass

    page.on("popup", close_mailbox_popup)
    try:
        page.bring_to_front()
        if host(page) != "fviainboxes.com":
            page.goto("https://fviainboxes.com/", wait_until="domcontentloaded", timeout=20000)
        install_fviainboxes_notice_guard(page)
        dismiss_fviainboxes_notice(page)
        # Tự động phát hiện và giải Cloudflare Turnstile như người thật nếu fviainboxes bắt xác minh
        try:
            from app.services.stealth import solve_cloudflare_turnstile
            solve_cloudflare_turnstile(page, timeout_sec=10)
        except Exception as e_cf:
            print(f"fviainboxes turnstile check: {e_cf}")
        dismiss_fviainboxes_notice(page)
        user_input = page.locator("#username, input[name='username']").first
        for _ in range(15):
            dismiss_fviainboxes_notice(page)
            if user_input.is_visible():
                break
            page.wait_for_timeout(1000)
        user_input.wait_for(state="visible", timeout=5000)
        dismiss_fviainboxes_notice(page)
        # Enter the mailbox name through keyboard events too.  This keeps the
        # mailbox tab consistent with the Microsoft forms and avoids relying on
        # a framework-only value setter.
        type_like_human(user_input, email.split("@", 1)[0], timeout=3000, delay=35)
        # Give the mailbox form a moment to settle after the last keystroke
        # before requesting the inbox for the first time.
        page.wait_for_timeout(1500)
        # No generic submit fallback: the page also contains sponsored controls.
        # Match the span's text even while it is hidden by the loading spinner.
        get_mail = page.locator('button[type="submit"]:has(span:text-is("Get Email"))')
        dismiss_fviainboxes_notice(page)
        get_mail.wait_for(state="visible", timeout=10000)
        excluded = {str(c).strip() for c in (exclude_codes or set()) if c}
        deadline = time.monotonic() + timeout_ms / 1000
        click_dom = """el => {
            if (el.disabled) return false;
            // Let the element's Vue handler run, then stop bubbling to ads.
            el.addEventListener('click', event => event.stopPropagation(), {once: true});
            HTMLElement.prototype.click.call(el);
            return true;
        }"""

        for attempt in range(4):
            if time.monotonic() >= deadline:
                break
            dismiss_fviainboxes_notice(page)
            # Nếu fviainboxes kích hoạt captcha_required giữa chừng, tự động click giải Turnstile
            try:
                from app.services.stealth import solve_cloudflare_turnstile
                solve_cloudflare_turnstile(page, timeout_sec=8)
            except Exception:
                pass
            dismiss_fviainboxes_notice(page)
            # Wait for the previous request to finish instead of force-clicking
            # a disabled/loading button. Retry only when no usable code arrived.
            while not get_mail.evaluate(click_dom):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Get Email vẫn đang tải")
                dismiss_fviainboxes_notice(page)
                page.wait_for_timeout(250)
            # Exclude codes already tried or rejected. A new code may already
            # be visible before, or appear immediately after, Get Email.
            request_excluded = set(excluded)
            print(f"fviainboxes: requested inbox ({attempt + 1}/4)")
            page.wait_for_timeout(1000)
            opened = False
            read_deadline = min(deadline, time.monotonic() + 10)
            while time.monotonic() < read_deadline:
                page.wait_for_timeout(250)
                dismiss_fviainboxes_notice(page)
                if not get_mail.is_enabled():
                    continue
                if not opened:
                    rows = page.locator("div.overflow-y-auto li:visible, ul li:visible").filter(
                        has_text="account-security-noreply"
                    )
                    if rows.count() == 0:
                        rows = page.locator("li:visible, tr:visible, [role='listitem']:visible").filter(
                            has_text="account-security-noreply"
                        )
                        if rows.count() == 0:
                            rows = page.locator('button:visible, [role="button"]:visible, .cursor-pointer:visible').filter(
                                has=page.get_by_text("account-security-noreply", exact=True),
                            ).filter(has_text=re.compile(r"security code|single[- ]use code|sign[- ]in\s+code|mã bảo mật|安全代[码碼]|验证码|驗證碼|一次性", re.I))
                    if rows.count():
                        # Ưu tiên thư có tiêu đề liên quan đến mã xác minh.
                        code_rows = rows.filter(
                            has_text=re.compile(r"security code|single[- ]use code|sign[- ]in\s+code|mã dùng một lần|mã bảo mật|安全代[码碼]|验证码|驗證碼|一次性", re.I)
                        )
                        row = code_rows.first if code_rows.count() else rows.first
                        opened = row.evaluate(click_dom, timeout=1000)
                        if opened:
                            continue  # Let the selected message render before reading it.

                # Some versions display the copy badge and message outside any iframe,
                # even when no inbox row is matched by the list selectors.
                try:
                    code = _read_visible_fviainboxes_code(page)
                except Exception:
                    code = None  # The reading pane can be replaced while the inbox updates.
                if code:
                    if code not in request_excluded:
                        print("fviainboxes: read security code from the selected message")
                        return code
                    # The mailbox can keep showing the previous message after
                    # Get Email is pressed.  Do not keep polling that same DOM
                    # node; immediately request the next inbox snapshot so a
                    # genuinely new code can be found.
                    print("fviainboxes: found an excluded/previous code; requesting a fresh Get Email")
                    break
                if not opened:
                    continue

                stale_code_found = False
                # 1. Kiểm tra iframe chứa nội dung email
                frames = page.locator('iframe[title="Email content"]:visible')
                for index in range(frames.count()):
                    iframe = frames.nth(index).element_handle()
                    frame = iframe.content_frame() if iframe else None
                    if frame is None:
                        continue
                    # A) Kiểm tra ô td#i4 nếu có (dạng email Microsoft cũ)
                    try:
                        cell = frame.locator("td#i4")
                        if cell.count() > 0:
                            text = cell.first.text_content(timeout=500) or ""
                            code = _extract_microsoft_code(text)
                            if code and code not in request_excluded:
                                print("fviainboxes: read security code from iframe td#i4")
                                return code
                            if code:
                                stale_code_found = True
                                break
                    except Exception:
                        pass
                    # B) Kiểm tra toàn bộ body của iframe (dạng Your single-use code)
                    try:
                        body_loc = frame.locator("body")
                        if body_loc.count() > 0:
                            text = body_loc.first.inner_text(timeout=500) or ""
                            code = _extract_microsoft_code(text)
                            if code and code not in request_excluded:
                                print("fviainboxes: read security code from iframe body")
                                return code
                            if code:
                                stale_code_found = True
                                break
                            # Thử raw html content nếu có thẻ span/b ngăn cách
                            raw_html = frame.content()
                            code = _extract_microsoft_code(raw_html)
                            if code and code not in request_excluded:
                                print("fviainboxes: read security code from iframe html")
                                return code
                            if code:
                                stale_code_found = True
                                break
                    except Exception:
                        pass

                if stale_code_found:
                    print("fviainboxes: iframe still contains an excluded/previous code; requesting a fresh Get Email")
                    break

                # 2. Kiểm tra vùng đọc email trực tiếp trên trang chính (nếu không dùng iframe)
                if opened:
                    try:
                        reading_pane = page.locator(
                            '#message, div.email-content, div.message-content, [data-testid="email-body"], '
                            'div:has-text("Your single-use code"):not(:has(li)), '
                            'div:has-text("single-use code"):not(:has(li))'
                        )
                        for p_idx in range(min(reading_pane.count(), 5)):
                            p_elem = reading_pane.nth(p_idx)
                            p_text = p_elem.inner_text(timeout=300) or ""
                            code = _extract_microsoft_code(p_text)
                            if code and code not in request_excluded:
                                print("fviainboxes: read security code from main reading pane")
                                return code
                            if code:
                                stale_code_found = True
                                break
                    except Exception:
                        pass
                    if stale_code_found:
                        print("fviainboxes: reading pane still contains an excluded/previous code; requesting a fresh Get Email")
                        break
            if attempt < 3 and time.monotonic() < deadline:
                dismiss_fviainboxes_notice(page)
                print("fviainboxes: no usable security code; retrying Get Email")
                page.wait_for_timeout(min(3000, max(0, (deadline - time.monotonic()) * 1000)))
        raise TimeoutError("Không thấy mã Microsoft trên tab fviainboxes")
    finally:
        page.remove_listener("popup", close_mailbox_popup)
        for microsoft_page in microsoft_pages:
            if not microsoft_page.is_closed():
                try:
                    microsoft_page.bring_to_front()
                except Exception:
                    pass
                break


def has_microsoft_code_entry(page) -> bool:
    """Recognize Microsoft's visible verification-code screen."""
    try:
        if urlsplit(page.url).hostname not in {
            "login.live.com", "login.microsoftonline.com", "login.microsoft.com", "account.live.com",
        }:
            return False
        fields = page.locator(
            'input[id^="codeEntry-"]:visible, '
            '[data-testid="codeEntry"] input:visible, '
            '[data-testid="codeInputWrapper"] input:visible, '
            'input[aria-label*="Enter code digit" i]:visible, '
            '#iOttText:visible, input[name="otc"]:visible, '
            'input[autocomplete="one-time-code"]:visible, '
            'input[id^="idTxtBx_SAOTCC_OTC"]:visible'
        )
        if fields.count():
            return True
        headings = page.get_by_text(re.compile(
            r"^(?:enter (?:your|the) (?:security )?code|nhập mã(?: bảo mật)?)$", re.I
        ), exact=True)
        return any(headings.nth(index).is_visible(timeout=200) for index in range(headings.count()))
    except Exception:
        return False


def click_use_password(page) -> bool:
    """Check the current DOM and click 'Use your password' / 'Sử dụng mật khẩu của bạn'."""
    if has_microsoft_code_entry(page):
        return False
    selectors = [
        'span[role="button"]:has-text("Use your password")',
        'span.fui-Link:has-text("Use your password")',
        '[role="button"]:has-text("Use your password")',
        'span:has-text("Use your password")',
        'a:has-text("Use your password")',
        'button:has-text("Use your password")',
        'span[role="button"]:has-text("Sử dụng mật khẩu")',
        'span.fui-Link:has-text("Sử dụng mật khẩu")',
        '[role="button"]:has-text("Sử dụng mật khẩu")',
        'span:has-text("Sử dụng mật khẩu")',
        'a:has-text("Sử dụng mật khẩu")',
        'button:has-text("Sử dụng mật khẩu")',
        '#iUsePasswordLink',
        '#idA_PWD_SwitchToPassword',
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=250):
                try:
                    loc.scroll_into_view_if_needed(timeout=1000)
                except Exception:
                    pass
                loc.click(force=True, timeout=2000)
                page.wait_for_timeout(500)
                print(f"[click_use_password] Clicked via selector: {sel}")
                return True
        except Exception:
            pass

    try:
        clicked = page.evaluate("""() => {
            const isVisible = (el) => {
                if (!el) return false;
                const style = window.getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
                const rect = el.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0;
            };

            const candidates = document.querySelectorAll('span, a, button, div, [role="button"], .fui-Link, input[type="button"]');
            for (const el of candidates) {
                const text = (el.innerText || el.textContent || el.value || '').trim().toLowerCase();
                const matches = (
                    text === 'use your password' ||
                    text.includes('use your password') ||
                    text.includes('use password') ||
                    text.includes('sử dụng mật khẩu') ||
                    text.includes('dùng mật khẩu') ||
                    text.includes('usar su contraseña') ||
                    text.includes('usar contraseña') ||
                    text.includes('utiliser votre mot de passe') ||
                    el.id === 'iUsePasswordLink' ||
                    el.id === 'idA_PWD_SwitchToPassword'
                );
                if (matches && isVisible(el)) {
                    try { el.focus(); } catch(e) {}
                    try { el.click(); } catch(e) {}
                    try { el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true })); } catch(e) {}
                    try { el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true })); } catch(e) {}
                    try { el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })); } catch(e) {}
                    try { el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true })); } catch(e) {}
                    return true;
                }
            }
            return false;
        }""")
        if clicked:
            page.wait_for_timeout(500)
            print("[click_use_password] Clicked via JS evaluation")
            return True
    except Exception as e:
        print(f"[click_use_password] JS error: {e}")

    return False


def click_other_ways_to_sign_in(page) -> bool:
    """Click Microsoft's Fluent UI link for choosing another sign-in method."""
    selectors = [
        '[role="button"]:has-text("Other ways to sign in")',
        'span[role="button"]:has-text("Other ways to sign in")',
        'span.fui-Link:has-text("Other ways to sign in")',
        'a:has-text("Other ways to sign in")',
        'button:has-text("Other ways to sign in")',
        '[role="button"]:has-text("Các cách khác để đăng nhập")',
        'span:has-text("Các cách khác để đăng nhập")',
        'a:has-text("Các cách khác để đăng nhập")',
        'button:has-text("Các cách khác để đăng nhập")',
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=250):
                try:
                    loc.scroll_into_view_if_needed(timeout=1000)
                except Exception:
                    pass
                loc.click(force=True, timeout=2500)
                page.wait_for_timeout(500)
                print(f"[click_other_ways] Clicked via selector: {sel}")
                return True
        except Exception:
            pass

    try:
        clicked = page.evaluate("""() => {
            const visible = (el) => {
                if (!el) return false;
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' &&
                    style.opacity !== '0' && rect.width > 0 && rect.height > 0;
            };
            const wanted = ['other ways to sign in', 'các cách khác để đăng nhập'];
            const nodes = document.querySelectorAll(
                'span, a, button, [role="button"], .fui-Link'
            );
            for (const el of nodes) {
                const text = (el.innerText || el.textContent || '').trim().toLowerCase();
                if (visible(el) && wanted.some(value => text === value || text.includes(value))) {
                    el.click();
                    return true;
                }
            }
            return false;
        }""")
        if clicked:
            page.wait_for_timeout(500)
            print("[click_other_ways] Clicked via JS evaluation")
            return True
    except Exception as error:
        print(f"[click_other_ways] JS error: {error}")
    return False


def recovery_option_matches(option_text: str, recovery_email: str) -> bool:
    """Match a visible, possibly masked recovery address to the account data."""
    target = str(recovery_email or "").strip().lower()
    if "@" not in target:
        return False
    local_part, domain = target.rsplit("@", 1)
    prefix = local_part[:2]
    if len(prefix) != 2 or not domain:
        return False
    address_pattern = re.compile(
        rf"(?<![a-z0-9._%+-])([a-z0-9_%+-]+(?:\.[a-z0-9_%+-]+)*)([*•.…·]+)?@{re.escape(domain)}(?![a-z0-9.-])",
        re.IGNORECASE,
    )
    return any(
        (len(match.group(1)) >= 2 and local_part.startswith(match.group(1).lower()) if match.group(2)
         else local_part == match.group(1).lower())
        for match in address_pattern.finditer(str(option_text or ""))
    )


def click_almost_there_email_option(page, recovery_email: str = "") -> bool:
    """Choose an available email-code option, preferring the stored mailbox."""
    try:
        choices = page.get_by_text(re.compile(
            r"^\s*(?:send\s+a\s+code\s+to|gửi\s+mã\s+đến)\s+\S+@\S+\s*$", re.I
        ))
        candidates = []
        for index in range(choices.count()):
            candidate = choices.nth(index)
            if not candidate.is_visible(timeout=250):
                continue
            if candidate.evaluate("""el => !!el.closest(
                '[disabled], [aria-disabled="true"], [inert]'
            )"""):
                continue
            text = candidate.inner_text(timeout=300) or ""
            candidates.append((candidate, recovery_option_matches(text, recovery_email)))
        if not candidates:
            return False
        candidate, matched = next((item for item in candidates if item[1]), candidates[0])
        candidate.scroll_into_view_if_needed(timeout=1000)
        candidate.click(timeout=2500)
        page.wait_for_timeout(700)
        if matched:
            print("[microsoft] Selected an email-code option matching the saved recovery address")
        else:
            print("[microsoft] Selected an available email-code option; it may not match the saved recovery address")
        return True
    except Exception as error:
        print(f"[microsoft] Unable to select an email-code option: {type(error).__name__}")
        return False


def click_recovery_email_tile(page, recovery_email: str = "", *, before_click=None, require_unique=False) -> bool:
    """Click only the tile whose masked address matches the stored email."""
    target = str(recovery_email or "").strip().lower()
    domain = target.rsplit("@", 1)[-1] if "@" in target else ""
    prefix = target.split("@", 1)[0][:2] if "@" in target else ""
    if len(prefix) != 2 or not domain:
        print("[click_recovery_tile] Missing recovery prefix; refusing ambiguous choice")
        return False
    selectors = [
        'a:has-text("Send a code to")',
        'button:has-text("Send a code to")',
        '[role="button"]:has-text("Send a code to")',
        'a:has-text("Gửi mã đến")',
        'button:has-text("Gửi mã đến")',
        '[role="button"]:has-text("Gửi mã đến")',
        '[data-testid="tile"][aria-label*="Send a code to" i]',
        '[data-testid="tile"]:has-text("Send a code to")',
        '[role="listitem"] [data-testid="tile"]:has-text("Send a code")',
        '[role="group"][aria-label*="Send a code to" i]',
        '[role="listitem"] [role="group"][aria-label*="Send a code to" i]',
        '[role="listitem"]:has-text("Send a code to")',
    ]
    if require_unique:
        # The password page may render this option as a plain Fluent UI span.
        # Masked addresses are ambiguous if more than one visible option matches.
        try:
            matches = []
            text_options = page.get_by_text(re.compile(
                r"^\s*(?:send\s+a\s+code\s+to|gửi\s+mã\s+đến)\s+\S+\s*$", re.I
            ))
            groups = (text_options, page.locator(", ".join(selectors[:6])),
                      page.locator(", ".join(selectors[6:])))
            for choices in groups:
                for index in range(choices.count()):
                    candidate = choices.nth(index)
                    if not candidate.is_visible(timeout=250):
                        continue
                    label = candidate.get_attribute("aria-label") or ""
                    text = candidate.inner_text(timeout=300) or ""
                    if recovery_option_matches(" ".join((label, text)), target):
                        matches.append(candidate)
                if matches:
                    break
            if len(matches) != 1:
                return False
            candidate = matches[0]
            candidate.scroll_into_view_if_needed(timeout=1000)
            if before_click:
                before_click()
            candidate.click(force=True, timeout=2500)
            page.wait_for_timeout(700)
            print(f"[click_recovery_tile] Clicked matching {prefix}*@{domain} option")
            return True
        except Exception as error:
            print(f"[click_recovery_tile] Unable to select matching option: {type(error).__name__}")
            return False
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for index in range(loc.count()):
                candidate = loc.nth(index)
                if not candidate.is_visible(timeout=250):
                    continue
                try:
                    label = candidate.get_attribute("aria-label") or ""
                    text = candidate.inner_text(timeout=300) or ""
                    card_text = candidate.text_content(timeout=300) or ""
                    if not recovery_option_matches(" ".join((label, text, card_text)), target):
                        continue
                except Exception:
                    continue
                candidate.scroll_into_view_if_needed(timeout=1000)
                if before_click:
                    before_click()
                candidate.click(force=True, timeout=2500)
                page.wait_for_timeout(700)
                print(f"[click_recovery_tile] Clicked matching {prefix}*@{domain} option via selector: {sel}")
                return True
        except Exception:
            pass

    try:
        if before_click:
            before_click()
        clicked = page.evaluate("""([domain, localPart]) => {
            const visible = (el) => {
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' &&
                    style.opacity !== '0' && rect.width > 0 && rect.height > 0;
            };
            const addressPattern = /([a-z0-9_%+-]+(?:\\.[a-z0-9_%+-]+)*)([*•.…·]+)?@([a-z0-9.-]+\\.[a-z]{2,})/ig;
            const tiles = document.querySelectorAll(
                '[data-testid="tile"], [role="group"][aria-label*="Send a code to" i]'
            );
            for (const tile of tiles) {
                const label = tile.getAttribute('aria-label') || '';
                const text = (tile.innerText || tile.textContent || '').replace(/\\s+/g, ' ');
                if (!visible(tile) || !text.toLowerCase().includes('send a code to')) continue;
                const matchesTarget = [...(label + ' ' + text).matchAll(addressPattern)].some(match =>
                    match[3].toLowerCase() === domain && (match[2]
                        ? match[1].length >= 2 && localPart.startsWith(match[1].toLowerCase())
                        : localPart === match[1].toLowerCase())
                );
                addressPattern.lastIndex = 0;
                if (!matchesTarget) continue;
                tile.click();
                return true;
            }
            return false;
        }""", [domain, target.split("@", 1)[0]])
        if clicked:
            page.wait_for_timeout(700)
            print(f"[click_recovery_tile] Clicked matching {prefix}*@{domain} option via JS evaluation")
            return True
    except Exception as error:
        print(f"[click_recovery_tile] JS error: {error}")
    print(f"[click_recovery_tile] No visible tile matched {prefix}*@{domain}")
    return False


def type_like_human(locator, value: str, *, timeout: int = 3000, delay: int = 35) -> bool:
    """Type into a visible input through keyboard events instead of JS value assignment."""
    text = str(value or "")
    try:
        locator.click(timeout=min(timeout, 1500))
    except Exception:
        pass
    try:
        locator.press("Control+A", timeout=min(timeout, 1500))
    except Exception:
        try:
            locator.fill("", timeout=min(timeout, 1500))
        except Exception:
            pass

    sequential = getattr(locator, "press_sequentially", None)
    if callable(sequential) and "unittest.mock" not in type(sequential).__module__:
        sequential(text, delay=delay, timeout=timeout)
        return True

    # Test doubles and older Playwright builds may not expose
    # press_sequentially.  Their normal fill path still dispatches input/change.
    locator.fill(text, timeout=timeout)
    return True


def click_human_like(page, target) -> bool:
    """Mô phỏng click chuột như người thật:
    - Blur phần tử đang focus để kích hoạt xác thực giá trị (tránh lỗi 'That code didn't work')
    - Cuộn phần tử vào màn hình (scroll_into_view_if_needed)
    - Di chuyển chuột từ từ đến tâm nút (page.mouse.move)
    - Hover phần tử (element.hover)
    - Giữ chuột (page.mouse.down -> sleep 80ms -> page.mouse.up)
    - Playwright click với delay
    - JavaScript dispatch đầy đủ chuỗi sự kiện chuột
    """
    if target is None:
        return False
    try:
        # Blur phần tử đang focus để kích hoạt sự kiện change/blur của Microsoft
        try:
            if hasattr(page, "evaluate"):
                page.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")
        except Exception:
            pass

        if isinstance(target, str):
            loc = page.locator(target) if hasattr(page, "locator") else None
            if loc is None or (hasattr(loc, "count") and loc.count() == 0):
                return False
            elem = loc.first if hasattr(loc, "first") else loc
        else:
            elem = target

        if hasattr(elem, "is_visible") and not elem.is_visible(timeout=500):
            return False

        # 1. Scroll vào tầm nhìn
        if hasattr(elem, "scroll_into_view_if_needed"):
            try:
                elem.scroll_into_view_if_needed(timeout=1000)
            except Exception:
                pass

        # 2. Lấy tọa độ bounding box và di chuyển chuột đến nút
        box = None
        if hasattr(elem, "bounding_box"):
            try:
                b = elem.bounding_box()
                if isinstance(b, dict):
                    box = b
            except Exception:
                box = None

        if box and hasattr(page, "mouse"):
            target_x = box.get("x", 0) + box.get("width", 0) / 2
            target_y = box.get("y", 0) + box.get("height", 0) / 2
            try:
                page.mouse.move(target_x, target_y, steps=5)
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(80)
            except Exception:
                pass

        # 3. Hover vào nút
        if hasattr(elem, "hover"):
            try:
                elem.hover(timeout=1000)
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(80)
            except Exception:
                pass

        # 4. Nhấn giữ chuột như người thật (mousedown -> wait 80ms -> mouseup)
        if box and hasattr(page, "mouse"):
            try:
                page.mouse.down()
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(80)
                page.mouse.up()
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(50)
            except Exception:
                pass

        # 5. Playwright click
        clicked = False
        if hasattr(elem, "click"):
            try:
                elem.click(timeout=3000)
                clicked = True
            except TypeError:
                try:
                    elem.click()
                    clicked = True
                except Exception:
                    pass
            except Exception:
                pass

        # 6. JavaScript dispatch chuỗi sự kiện chuột đầy đủ
        if hasattr(elem, "evaluate"):
            try:
                elem.evaluate(r"""(btn) => {
                    if (!btn) return;
                    btn.focus();
                    const opts = { bubbles: true, cancelable: true, view: window };
                    btn.dispatchEvent(new MouseEvent('mouseenter', opts));
                    btn.dispatchEvent(new MouseEvent('mouseover', opts));
                    btn.dispatchEvent(new MouseEvent('mousedown', opts));
                    btn.dispatchEvent(new MouseEvent('mouseup', opts));
                    btn.dispatchEvent(new MouseEvent('click', opts));
                    if (btn.form) {
                        try { btn.form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); } catch(e){}
                    }
                }""")
                clicked = True
            except Exception:
                pass

        return clicked
    except Exception as e:
        print(f"click_human_like error: {e}")
        return False


def fill_and_submit_otp(page, otp_code: str, first_visible_func=None, *, force_reenter: bool = False) -> bool:
    """Điền mã OTP vào trang Microsoft (hỗ trợ cả ô đơn lẻ và nhiều ô rời rạc Fluent UI: codeEntry-0..5)
    và bấm nút xác nhận / Tiếp theo hoặc Enter.
    """
    code_digits = re.sub(r"\D", "", str(otp_code or "").strip())
    if not code_digits:
        return False

    seg_selector = (
        'input[id^="codeEntry-"], '
        'div[data-testid="codeEntry"] input, '
        'div[data-testid="codeInputWrapper"] input, '
        'input[aria-label*="Enter code digit" i], '
        'input[id^="idTxtBx_SAOTCC_OTC_"]'
    )
    segmented_inputs = page.locator(seg_selector)
    seg_count = 0
    try:
        seg_count = segmented_inputs.count()
    except Exception:
        seg_count = 0

    if seg_count >= 4:
        print(f"Watchdog: detected {seg_count} segmented OTP inputs, filling code...")
        if force_reenter:
            # A rejected form can retain all digits. Clear them so re-entering
            # the same latest code dispatches input events and submits again.
            try:
                for i in range(seg_count):
                    segmented_inputs.nth(i).fill("", timeout=1000)
            except Exception:
                return False
        # Type each digit through the focused inputs so Microsoft's normal
        # keyboard handlers receive the same events as a user entry.
        for i, digit in enumerate(code_digits):
            if has_security_info_confirmation(page):
                return False
            if i < seg_count:
                try:
                    inp = segmented_inputs.nth(i)
                    val = ""
                    if hasattr(inp, "input_value"):
                        try:
                            val = inp.input_value(timeout=100)
                        except Exception:
                            val = ""
                    if val != digit:
                        if hasattr(inp, "click"):
                            try:
                                inp.click(timeout=500)
                            except Exception:
                                pass
                        type_like_human(inp, digit, timeout=1000, delay=45)
                        page.wait_for_timeout(50)
                except Exception:
                    try:
                        type_like_human(segmented_inputs.nth(i), digit, timeout=1000, delay=45)
                    except Exception:
                        pass
    else:
        single_input = None
        if first_visible_func is not None:
            single_input = first_visible_func(
                '#iOttText, input[name="otc"], input[autocomplete="one-time-code"], '
                'input[id^="idTxtBx_SAOTCC_OTC"], input[id*="otc" i], '
                'input[inputmode="numeric"]:not([maxlength="1"]), input[type="text"]:not([maxlength="1"])'
            )
        if single_input is None:
            try:
                loc = page.locator(
                    '#iOttText, input[name="otc"], input[autocomplete="one-time-code"], '
                    'input[id^="idTxtBx_SAOTCC_OTC"], input[id*="otc" i]'
                )
                if loc.count() > 0:
                    single_input = loc.first
            except Exception:
                pass

        if single_input is not None:
            try:
                single_input.click(timeout=1000)
            except Exception:
                pass
            type_like_human(single_input, code_digits, timeout=3000, delay=55)
            print("Watchdog: filled OTP in single input")
        else:
            return False

    # Bấm nút xác nhận / tiếp theo
    page.wait_for_timeout(300)
    if has_security_info_confirmation(page):
        return False
    if seg_count >= 4:
        try:
            if segmented_inputs.count() < len(code_digits):
                return False
            if any(segmented_inputs.nth(i).input_value(timeout=300) != digit
                   for i, digit in enumerate(code_digits)):
                return False
        except Exception:
            return False
    elif single_input is None:
        return False
    submit_selectors = (
        '#iVerifyCodeAction, #idSubmit_SAOTCC_Continue, #idSIButton9, '
        'button[data-testid="primaryButton"], '
        'button[type="submit"], input[type="submit"], '
        'button:has-text("Next"), button:has-text("Verify"), '
        'button:has-text("Tiếp theo"), button:has-text("Xác nhận"), '
        'button:has-text("Tiếp tục")'
    )
    submit_button = None
    if first_visible_func is not None:
        submit_button = first_visible_func(submit_selectors)
    if submit_button is None:
        try:
            btn_loc = page.locator(submit_selectors)
            for idx in range(btn_loc.count()):
                btn = btn_loc.nth(idx)
                if btn.is_visible(timeout=200):
                    submit_button = btn
                    break
        except Exception:
            pass

    submitted = False
    if submit_button is not None:
        try:
            is_en = True
            if hasattr(submit_button, "is_enabled"):
                try:
                    is_en = submit_button.is_enabled()
                except Exception:
                    is_en = True
            if is_en:
                submit_button.click(timeout=3000)
                submitted = True
                print("Watchdog: clicked submit button for OTP")
        except Exception as e:
            print(f"Watchdog: error clicking OTP submit button: {e}")
            return False

    if not submitted:
        try:
            if seg_count >= 4:
                segmented_inputs.last.press("Enter", timeout=1000)
            elif single_input is not None:
                single_input.press("Enter", timeout=1000)
            submitted = True
            print("Watchdog: pressed Enter to submit OTP")
        except Exception as e:
            print(f"Watchdog: error pressing Enter: {e}")

    return submitted


@dataclass(frozen=True)
class MicrosoftAccount:
    email: str
    password: str
    refresh_token: str = ""
    client_id: str = ""
    recovery_email: str = ""
    recovery_password: str = ""

    @property
    def is_v2(self) -> bool:
        # A recovery address is enough for Microsoft's proof-selection page.
        # The mailbox password is optional because the OTP may be entered
        # manually (or retrieved by a separate mailbox integration).
        return bool(self.recovery_email)


def parse_microsoft_account(raw: str) -> Optional[MicrosoftAccount]:
    """Parse legacy rows and recovery-mail rows.

    Supported layouts:
      email|password|refresh_token|client_id
      email|password|refresh_token|client_id|recovery_email
      email|password|refresh_token|client_id|recovery_email|recovery_password
    """
    parts = [part.strip() for part in (raw or "").strip().split("|")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    # Five-field rows are the common imported format where the recovery
    # mailbox password is intentionally omitted.
    recovery_email = parts[4] if len(parts) > 4 else ""
    recovery_password = parts[5] if len(parts) > 5 else ""
    return MicrosoftAccount(
        email=parts[0],
        password=parts[1],
        refresh_token=parts[2] if len(parts) > 2 else "",
        client_id=parts[3] if len(parts) > 3 else "",
        recovery_email=recovery_email,
        recovery_password=recovery_password,
    )


def _extract_code(message: dict) -> str:
    direct = str(message.get("code") or "").strip()
    if re.fullmatch(r"\d{4,8}", direct):
        return direct
    text = " ".join(
        str(message.get(field) or "")
        for field in ("subject", "message", "body", "text")
    )
    extracted = _extract_microsoft_code(text)
    if extracted:
        return extracted
    patterns = (
        r"(?:single[- ]use\s+code(?:\s+is)?)\D{0,20}(\d{4,8})",
        r"(?:security|verification|confirmation)\s+code\D{0,30}(\d{4,8})",
        r"(?:m[aã]\s+(?:b[aả]o\s+m[aậ]t|x[aá]c\s+(?:minh|nh[aậ]n)|d[uù]ng\s+m[oộ]t\s+l[aầ]n))\D{0,30}(\d{4,8})",
        r"\b(\d{6})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return ""


def fetch_roundcube_messages(
    email: str,
    password: str,
    timeout: float = 15,
) -> Tuple[Set[str], str]:
    """Return message UIDs and the newest extracted OTP via the smail1s API.

    ProxyHandler({}) is deliberate: the mailbox request must use the host's
    original connection, not the VPN/proxy assigned to the browser profile.
    """
    payload = json.dumps(
        {"mode": "roundcube", "data": f"{email}|{password}"}
    ).encode("utf-8")
    request = urllib.request.Request(
        SMAIL1S_MESSAGES_URL,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise MailboxAccessDenied(
                f"smail1s refused API access (HTTP {error.code}); manual OTP required"
            ) from None
        raise

    rows = result.get("data") or []
    if not rows:
        return set(), ""
    row = rows[0] or {}
    if row.get("error"):
        raise RuntimeError(str(row["error"]))
    messages = row.get("messages") or []
    uids = {str(message.get("uid")) for message in messages if message.get("uid") is not None}
    for message in messages:
        code = _extract_code(message)
        if code:
            return uids, code
    return uids, ""

