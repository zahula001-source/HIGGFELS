VIDEO_URL = "https://higgsfield.ai/ai/video?model=genjutsu"
VIDEO_GET_STARTED = ':is(header, nav, .hfnav-actions-group) button:visible:text-is("Get started")'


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


def read_free_gens(page, timeout_ms=30000, immediate=False, *, enable=True):
    """Read remaining free generations. Pass enable=False for a read-only check.

    The video editor renders this control asynchronously, so it may appear
    several seconds after the authenticated page and can use a slightly
    different wrapper after a route refresh.
    """
    import time
    import re
    deadline = time.monotonic() + timeout_ms / 1000
    uncounted = None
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
        if not enable and result is not None:
            if result.get('count') is not None or result.get('disabled'):
                return result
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
    return uncounted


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
