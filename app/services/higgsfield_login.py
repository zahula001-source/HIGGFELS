VIDEO_URL = "https://higgsfield.ai/ai/video?model=genjutsu"
VIDEO_GET_STARTED = ':is(header, nav, .hfnav-actions-group) button:visible:text-is("Get started")'


def is_microsoft_login_page(page):
    from urllib.parse import urlsplit
    try:
        url = urlsplit(page.url)
        return url.scheme == 'https' and url.hostname in {
            'login.microsoftonline.com', 'login.microsoft.com', 'login.live.com', 'account.live.com'
        }
    except Exception:
        return False


def has_higgsfield_login_dialog(page):
    """Recognize the visible Higgsfield sign-in panel, including the newer UI."""
    from urllib.parse import urlsplit

    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname != "higgsfield.ai":
        return False
    try:
        return page.evaluate(r"""() => {
        const visible = e => !!e.getClientRects().length &&
            getComputedStyle(e).visibility !== 'hidden' && !e.closest('[aria-hidden="true"]');
        const headings = [...document.querySelectorAll('h1,h2,h3,[role="heading"],div,p')]
            .filter(e => visible(e) && e.children.length < 5 &&
                /^(get started|welcome to higgsfield|log in to unlock more features)/i.test(e.innerText.trim()) &&
                e.innerText.length < 150);
        for (const heading of headings) {
            for (let box = heading, level = 0; box && level < 7; box = box.parentElement, level++) {
                const buttons = [...box.querySelectorAll('button')].filter(visible);
                if (buttons.some(b => /continue with (google|chatgpt|microsoft)/i.test(b.innerText))) return true;
            }
        }
        return false;
        }""") is True
    except Exception:
        return False


def start_higgsfield_microsoft_fallback(page):
    """Start a fresh Clerk OAuth request in this profile; never expose its URL."""
    from urllib.parse import parse_qs, urlsplit

    try:
        current = urlsplit(page.url)
        if current.scheme != 'https' or current.hostname != 'higgsfield.ai':
            return 'not_ready'
        if not has_higgsfield_login_dialog(page):
            return 'not_ready'
        if page.locator('button:has-text("Continue with Microsoft"):visible').count():
            return 'button'
        consent = page.locator('label:has(input[type="checkbox"]):has-text("I agree to the Terms of Use")').first
        if consent.count() and consent.is_visible(timeout=300):
            checkbox = consent.locator('input[type="checkbox"]').first
            if not checkbox.is_checked():
                consent.click(force=True, timeout=2500)
            if not checkbox.is_checked():
                return 'consent'
        model = parse_qs(current.query).get('model')
        destination = 'https://higgsfield.ai/ai/video?model=' + (
            'genjutsu-lite' if current.path == '/ai/video' and model == ['genjutsu-lite'] else 'genjutsu'
        )
        result = page.evaluate("""async destination => {
            const clerk = window.Clerk;
            const settings = clerk?.userSettings || clerk?.__internal_environment?.userSettings;
            if (!clerk?.loaded || !clerk.client?.signIn?.create || !settings) return {status: 'not_ready'};
            const provider = settings.social?.oauth_microsoft;
            if (!provider?.enabled || !provider?.authenticatable) return {status: 'unavailable'};
            try {
                const signIn = await clerk.client.signIn.create({
                    strategy: 'oauth_microsoft', redirectUrl: '/auth/sso-callback',
                    actionCompleteRedirectUrl: destination
                });
                const url = signIn.firstFactorVerification?.externalVerificationRedirectURL;
                return {status: 'created', url: url ? String(url) : null};
            } catch (_) { return {status: 'error'}; }
        }""", destination)
        if not isinstance(result, dict) or result.get('status') != 'created':
            return result.get('status', 'error') if isinstance(result, dict) else 'error'
        target = result.get('url')
        if not isinstance(target, str):
            return 'invalid'
        parsed = urlsplit(target)
        if (parsed.scheme != 'https' or parsed.hostname != 'login.microsoftonline.com'
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443)
                or parsed.path != '/common/oauth2/v2.0/authorize'):
            return 'invalid'
        page.goto(target, wait_until='domcontentloaded', timeout=30000)
        return 'started'
    except Exception:
        # Playwright exceptions can include the full OAuth URL, so never log them.
        return 'started' if is_microsoft_login_page(page) else 'error'


def restart_higgsfield_login(page, context, timeout_ms=10000, log=print):
    """Open the visible login UI and follow its Microsoft tab without reloading it."""
    import time
    from urllib.parse import urlsplit

    initial_pages = set(context.pages)
    current = page
    clicked_entry = False
    clicked_microsoft = False
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for candidate in reversed(context.pages):
            if candidate is not current and candidate in initial_pages:
                continue
            try:
                if candidate.is_closed():
                    continue
                parsed = urlsplit(candidate.url)
                if is_microsoft_login_page(candidate) or (
                    parsed.scheme == 'https' and parsed.hostname == 'higgsfield.ai'
                    and (parsed.path == '/quiz' or parsed.path.startswith('/auth/sso-callback'))
                ):
                    candidate.bring_to_front()
                    return candidate, 'navigated'
                if candidate is not current and parsed.scheme == 'https' and parsed.hostname == 'higgsfield.ai' and (
                    parsed.path.startswith('/auth/') or has_higgsfield_login_dialog(candidate)
                ):
                    current = candidate
                    current.bring_to_front()
            except Exception:
                continue

        try:
            if current.is_closed():
                return current, 'closed'
            parsed = urlsplit(current.url)
            if parsed.scheme != 'https' or parsed.hostname != 'higgsfield.ai':
                current.wait_for_timeout(250)
                continue
            if video_login_state(current, include_lite=True) is True:
                return current, 'authenticated'

            provider = current.locator('button:has-text("Continue with Microsoft"):visible').first
            provider_visible = provider.is_visible(timeout=300)
            panel_visible = provider_visible or has_higgsfield_login_dialog(current)
            if panel_visible and not clicked_microsoft:
                consent = current.locator('label:has(input[type="checkbox"]):has-text("I agree to the Terms of Use")').first
                if consent.count() and consent.is_visible(timeout=300):
                    checkbox = consent.locator('input[type="checkbox"]').first
                    if not checkbox.is_checked():
                        consent.click(timeout=2500, force=True)
                    if not checkbox.is_checked():
                        return current, 'waiting'
                if provider_visible:
                    provider.click(timeout=3000, force=True)
                    clicked_microsoft = True
                    log("Đã bấm Continue with Microsoft; đang chờ trang đăng nhập.")
                elif start_higgsfield_microsoft_fallback(current) == 'started':
                    log("Đã mở đăng nhập Microsoft bằng phiên hiện tại.")
                    return current, 'navigated'
            elif not panel_visible and not clicked_entry and not clicked_microsoft:
                for selector in (
                    'button.hfnav-auth-login:visible',
                    ':is(header, nav, .hfnav-actions-group) button:visible:text-is("Log in")',
                    ':is(header, nav, .hfnav-actions-group) button:visible:text-is("Login")',
                    ':is(header, nav, .hfnav-actions-group) button:visible:text-is("Sign in")',
                    'button.hfnav-auth-signup:visible', VIDEO_GET_STARTED,
                ):
                    button = current.locator(selector).first
                    if not button.is_visible(timeout=200):
                        continue
                    button.click(timeout=3000, force=True)
                    clicked_entry = True
                    log("Đã bấm Login/Sign up; đang chờ bảng đăng nhập.")
                    break
        except Exception as error:
            log(f"Đang chờ giao diện đăng nhập: {type(error).__name__}")
        try:
            current.wait_for_timeout(250)
        except Exception:
            return current, 'closed'
    return current, 'waiting'


def has_seedance_free_seconds_offer(page, timeout_ms=4000):
    """Open Special offers on Genjutsu and read the available 60-second offer."""
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    url = urlsplit(page.url)
    if (
        url.hostname != "higgsfield.ai" or url.path != "/ai/video"
        or parse_qs(url.query).get("model") != ["genjutsu"]
    ):
        return False

    gift = page.locator('button[aria-haspopup="dialog"][aria-label^="Special offers" i]:visible').first
    offer = page.locator('li[data-status="available"]:visible').filter(
        has=page.get_by_text("Seedance 2.5 Free Seconds", exact=True),
    ).filter(has=page.get_by_text("60 free generation seconds", exact=True)).first
    try:
        if gift.get_attribute("aria-expanded", timeout=timeout_ms) != "true":
            gift.click(timeout=timeout_ms)
        offer.wait_for(state="visible", timeout=timeout_ms)
        return True
    except PlaywrightTimeoutError:
        return False


def video_login_state(page, *, include_lite=False):
    """Return None until video navigation has rendered, then inspect auth buttons."""
    from urllib.parse import urlsplit, parse_qs
    url = urlsplit(page.url)
    if url.hostname != "higgsfield.ai" or url.path != "/ai/video":
        return None
    models = [["genjutsu"], ["genjutsu-lite"]] if include_lite else [["genjutsu"]]
    if parse_qs(url.query).get("model") not in models:
        return None
    return page.evaluate(r"""() => {
        const visible = el => !!el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
        const account = [...document.querySelectorAll('button.hfnav-avatar-ring, button[aria-label="Account menu"]')];
        if (account.some(visible)) return true;
        const auth = [...document.querySelectorAll('button.hfnav-auth-login, button.hfnav-auth-signup')];
        if (auth.some(visible)) return false;
        const buttons = [...document.querySelectorAll('button')];
        if (buttons.some(el => visible(el) && /^(log\s*in|sign in|sign up|continue with microsoft)$/i.test(el.innerText.trim()))) return false;
        const headerButtons = [...document.querySelectorAll('header button, nav button, .hfnav-actions-group button')];
        if (headerButtons.some(el => visible(el) && /^get started$/i.test(el.innerText.trim()))) return false;
        return null;
    }""")


def open_video_login_state(pages):
    """An authenticated video tab takes precedence over a stale login tab."""
    observed = None
    for page in pages:
        try:
            state = video_login_state(page, include_lite=True)
        except Exception:
            continue
        if state is True:
            return True
        if state is False:
            observed = False
    return observed


def wait_video_login_state(page, timeout_ms=8000):
    import time
    deadline = time.monotonic() + timeout_ms / 1000
    stable_since = None
    while time.monotonic() < deadline:
        state = video_login_state(page)
        if state is False:
            return False
        if state is True:
            if stable_since is None:
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= 1:
                return True
        else:
            stable_since = None
        page.wait_for_timeout(200)
    return None


def read_free_gens(page, timeout_ms=30000, immediate=False, *, enable=True, negative_grace_ms=0):
    """Read remaining free generations. Pass enable=False for a read-only check.

    The video editor renders this control asynchronously, so it may appear
    several seconds after the authenticated page and can use a slightly
    different wrapper after a route refresh. For read-only checks, an optional
    grace period prevents a transient disabled/zero state from ending the check.
    """
    import time
    import re
    deadline = time.monotonic() + timeout_ms / 1000
    uncounted = None
    pending_negative = None
    negative_since = None
    while immediate or time.monotonic() < deadline:
        try:
            result = page.evaluate(r"""readOnly => {
                const visible = el => !!el && !!el.getClientRects().length &&
                    getComputedStyle(el).visibility !== 'hidden' && !el.closest('[aria-hidden="true"]');
                if (readOnly) {
                    // A compact allowance badge can replace the switch in the editor.
                    const badge = /^(?:use\s+)?free\s+gen(?:eration)?s?\s*[:(]?\s*(\d+)\s*\)?\s*[-·–|,]?\s*(480|720)\s*p?$/i;
                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                    while (walker.nextNode()) {
                        if (!/\bfree\b/i.test(walker.currentNode.data)) continue;
                        let el = walker.currentNode.parentElement;
                        if (!el || !visible(el) || el.closest('script, style, textarea, [contenteditable="true"], [role="textbox"]')) continue;
                        for (let level = 0; el && level < 4; level++, el = el.parentElement) {
                            if (el.textContent.length > 120) break;
                            const match = badge.exec(el.innerText?.trim());
                            if (match) return {count: Number(match[1]), quality: match[2] + 'p', disabled: false};
                        }
                    }
                }
                const switches = [...document.querySelectorAll(readOnly
                    ? '[role="switch"], input[type="checkbox"], [role="checkbox"]' : '[role="switch"]')].filter(visible);
                const sw = switches.find(el => el.closest('[data-generation-free-gens="true"]')) || switches.find(el => {
                    const label = el.getAttribute('aria-label') || '';
                    const text = el.labels?.length ? [...el.labels].map(label => label.innerText).join(' ') : el.innerText || el.textContent || '';
                    return /use\s+free\s+generations|use\s+free\s+gens/i.test(`${label} ${text}`);
                });
                if (!sw || !visible(sw)) return null;
                const control = sw.closest('[data-generation-free-gens="true"]') || sw.parentElement;
                const group = control === document.body ? sw : control;
                const checkbox = group.querySelector('input[type="checkbox"]');
                const badge = [...group.querySelectorAll('[aria-live]')].find(visible);
                const countText = [badge?.innerText, group.innerText, sw.getAttribute('aria-label')].filter(Boolean).join(' ');
                return {
                    enabled: sw.getAttribute('aria-checked') === 'true' ||
                        sw.hasAttribute('data-checked') || sw.getAttribute('data-state') === 'checked' ||
                        !!checkbox?.checked,
                    disabled: !!sw.disabled || sw.getAttribute('aria-disabled') === 'true' ||
                        !!checkbox?.disabled,
                    countText, badgeText: badge?.innerText?.trim()
                };
            }""", not enable)
        except Exception:
            if immediate:
                return None
            pending_negative = None
            negative_since = None
            page.wait_for_timeout(250)
            continue

        if result is not None and result.get('count') is None:
            count_text = result.get('countText') or ''
            match = re.search(r'\b(\d+)\s+(?:left|remaining)\b', count_text, re.IGNORECASE)
            if not match:
                match = re.search(r'\b(\d+)\s+free\s+gen(?:eration)?s?\b', count_text, re.IGNORECASE)
            if not match:
                match = re.search(r'\b(?:use\s+)?free\s+gen(?:eration)?s?\s*[:(]?\s*(\d+)\b(?!\s*p\b)', count_text, re.IGNORECASE)
            if not match:
                match = re.fullmatch(r'(\d+)', result.get('badgeText') or '')
            result['count'] = int(match.group(1)) if match else None
        if immediate:
            return result
        if not enable:
            if result is None:
                pending_negative = None
                negative_since = None
            elif result.get('disabled') or result.get('count') == 0:
                if negative_grace_ms <= 0:
                    return result
                if negative_since is None:
                    negative_since = time.monotonic()
                pending_negative = result
                if time.monotonic() - negative_since >= negative_grace_ms / 1000:
                    return result
                page.wait_for_timeout(250)
                continue
            elif result.get('count') is not None:
                return result
            else:
                pending_negative = None
                negative_since = None
                # The switch can render before the remaining-count badge.
                uncounted = result
                page.wait_for_timeout(250)
                continue
        if result is not None and not result.get('enabled') and not result.get('disabled') and result.get('count') != 0:
            try:
                page.locator(
                    '[data-generation-free-gens="true"] [role="switch"], '
                    '[role="switch"][aria-label="Use free gens"], '
                    '[role="switch"][aria-label="Use free generations"]'
                ).first.click(force=True, timeout=2000)
                page.wait_for_timeout(350)
                continue
            except Exception:
                pass
        if result is not None:
            return result
        page.wait_for_timeout(250)
    return pending_negative if pending_negative is not None else uncounted


def read_quality(page, timeout_ms=6000, immediate=False):
    """Read the selected Quality value (480p/720p) after the editor renders."""
    import time
    deadline = time.monotonic() + timeout_ms / 1000
    while immediate or time.monotonic() < deadline:
        try:
            value = page.evaluate(r"""() => {
                const nodes = [...document.querySelectorAll(
                    '[aria-label^="Quality" i], [role="button"], button, div.rounded-xl'
                )].filter(el => !!el.getClientRects().length);
                for (const el of nodes) {
                    const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
                    const label = el.getAttribute('aria-label') || '';
                    if (!/^Quality\b/i.test(text) && !/^Quality\b/i.test(label)) continue;
                    const resolution = (text + ' ' + label).match(/\b(720|480)\s*p?\b/i);
                    if (resolution) return resolution[1] + 'p';
                }
                return '';
            }""")
        except Exception:
            if immediate:
                return ""
            page.wait_for_timeout(250)
            continue
        if value or immediate:
            return value
        page.wait_for_timeout(250)
    return ""
