import asyncio
import threading
import time
import os
import sys
import json
import shutil
import traceback
from pathlib import Path
from typing import Optional, List, Dict, Literal

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Body, Request, Form, UploadFile, File
from fastapi.responses import FileResponse, JSONResponse

from app.core.state import pw_lock, video_tasks, video_tasks_chat, check_video_task_ids, MAX_RETRIES
from app.core.config import BASE_DIR, STATIC_DIR, DATA_DIR, PROFILES_FILE
from app.models import ProfileCreate, ProfileProxyUpdate, LaunchRequest
from app.manager import manager, account_file, save_account
from app.downloads import connect_profile_browser
from app.browser import launch_profile_with_fallback, close_profile, is_running, list_running, ensure_profile_network_mode, running_lock, running_browsers, register_runner_exit_callback, last_profile_engine, profile_lock
from app.services import profile_cleanup
from app.browser_settings import PROFILE_PROXY_REQUIRED, browser_launch_options, VERSION as CLOAK_VERSION
from app.browser_sessions import STANDARD_ENGINES
from app.standard_browsers import MANUAL_LOGIN
from app.services.microsoft_recovery import (
    MailboxAccessDenied,
    MICROSOFT_PASSWORD_LOCKOUT_MESSAGE,
    MICROSOFT_PASSWORD_LOCKOUT_NOTE,
    click_use_password,
    click_other_ways_to_sign_in,
    click_almost_there_email_option,
    click_recovery_email_tile,
    recovery_option_matches,
    type_like_human,
    fetch_roundcube_messages,
    has_microsoft_password_lockout,
    has_microsoft_code_entry,
    has_microsoft_password_unavailable,
    read_code_in_smail_tab,
    read_code_in_fviainboxes_tab,
    parse_microsoft_account,
    fill_and_submit_otp,
    click_human_like,
    has_security_info_confirmation,
    click_microsoft_looks_good,
)
from app.services.higgsfield_login import (
    VIDEO_GET_STARTED,
    has_higgsfield_login_dialog,
    start_higgsfield_microsoft_fallback,
    restart_higgsfield_login,
    video_login_state,
    wait_video_login_state,
    read_free_gens,
    read_quality,
)
from app.services.higgsfield_popups import install_upgrade_plan_guard
from app.services.higgsfield_quiz import handle_quiz_step
from app.services.browser_navigation import navigate_higgsfield

router = APIRouter()


class J2PoolKey(BaseModel):
    id: str = ""
    key: str = ""


class J2Settings(BaseModel):
    enabled: bool = False
    mode: str = "shared"
    shared_key: Optional[str] = None
    pool_keys: Optional[List[J2PoolKey]] = None
    pool_batch_size: Optional[int] = None
    pool_parallel: Optional[bool] = None


class J2ProfileKey(BaseModel):
    key: str = ""


def _j2_error(error):
    raise HTTPException(status_code=400, detail=str(error)) from None


def _j2_local_only(request: Request):
    from urllib.parse import urlsplit
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "Cài đặt J2Proxy chỉ dùng được trên máy chạy tool.")
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise HTTPException(403, "Nguồn truy cập J2Proxy không hợp lệ.")


@router.get("/api/j2proxy")
def j2_settings(request: Request):
    _j2_local_only(request)
    from app.services import j2proxy
    try:
        return j2proxy.public_config()
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


@router.put("/api/j2proxy")
def j2_update_settings(settings: J2Settings, request: Request):
    _j2_local_only(request)
    from app.services import j2proxy
    try:
        keys = None if settings.pool_keys is None else [item.model_dump() for item in settings.pool_keys]
        return j2proxy.update_config(settings.enabled, settings.mode, settings.shared_key, keys,
                                     settings.pool_batch_size, settings.pool_parallel)
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


@router.put("/api/j2proxy/profiles/{profile_id}/key")
def j2_set_profile_key(profile_id: str, data: J2ProfileKey, request: Request):
    _j2_local_only(request)
    from app.services import j2proxy
    if not manager.get_profile(profile_id):
        raise HTTPException(404, "Profile not found")
    try:
        j2proxy.set_profile_key(profile_id, data.key)
        return {"ok": True}
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


@router.get("/api/j2proxy/key")
def j2_get_saved_key(request: Request, mode: str = "shared", profile_id: Optional[str] = None):
    _j2_local_only(request)
    from app.services import j2proxy
    if mode == "profile" and profile_id and not manager.get_profile(profile_id):
        raise HTTPException(404, "Profile not found")
    try:
        return JSONResponse({"key": j2proxy.saved_key(mode, profile_id)},
                            headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


@router.get("/api/j2proxy/pool-keys")
def j2_get_pool_keys(request: Request):
    _j2_local_only(request)
    from app.services import j2proxy
    try:
        return JSONResponse({"keys": j2proxy.saved_pool_keys()},
                            headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


@router.post("/api/j2proxy/check")
@router.post("/api/j2proxy/rotate")
def j2_action(request: Request, profile_id: Optional[str] = None, pool_key_id: Optional[str] = None):
    _j2_local_only(request)
    from app.services import j2proxy
    if profile_id and not manager.get_profile(profile_id):
        raise HTTPException(404, "Profile not found")
    try:
        return j2proxy.check_or_rotate(profile_id, rotate=request.url.path.endswith("/rotate"), pool_key_id=pool_key_id)
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


@router.post("/api/j2proxy/auto-rotate-shared")
def j2_auto_rotate_shared(request: Request):
    _j2_local_only(request)
    from app.services import j2proxy
    try:
        return j2proxy.auto_rotate_shared()
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


@router.post("/api/j2proxy/auto-rotate-pool/{key_id}")
def j2_auto_rotate_pool(key_id: str, request: Request):
    _j2_local_only(request)
    from app.services import j2proxy
    try:
        return j2proxy.auto_rotate_pool(key_id)
    except j2proxy.J2ProxyError as error:
        _j2_error(error)


def _is_higgsfield_sso_callback(url: str) -> bool:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname == "higgsfield.ai"
                and parsed.path.rstrip("/") == "/auth/sso-callback")
    except (TypeError, ValueError):
        return False


def _sso_verification_diagnostics(page, context):
    """Collect counts only; never print page content, query strings or tokens."""
    result = {"tabs": None, "current_tab": None, "callback_tabs": 0,
              "frames": None, "cf_frames": 0, "visible_cf_frames": 0,
              "frame_errors": 0, "cf_iframes": None, "challenge_stage": None,
              "visibility": "unknown"}
    try:
        pages = context.pages
        result["tabs"] = len(pages)
        result["current_tab"] = next((i + 1 for i, item in enumerate(pages) if item is page), None)
        for item in pages:
            try:
                if not item.is_closed() and _is_higgsfield_sso_callback(item.url):
                    result["callback_tabs"] += 1
            except Exception:
                pass
    except Exception:
        pass
    try:
        frames = page.frames
        result["frames"] = len(frames)
        for frame in frames:
            frame_url = (getattr(frame, "url", "") or "").lower()
            if "challenges.cloudflare.com" in frame_url or "turnstile" in frame_url:
                result["cf_frames"] += 1
                try:
                    if frame.frame_element().is_visible(timeout=300):
                        result["visible_cf_frames"] += 1
                except Exception:
                    result["frame_errors"] += 1
    except Exception:
        pass
    for key, selector in (("cf_iframes", 'iframe[src*="challenges.cloudflare.com"], iframe[src*="turnstile"], iframe[title*="Cloudflare"]'),
                          ("challenge_stage", '#challenge-stage')):
        try:
            result[key] = page.locator(selector).count()
        except Exception:
            pass
    try:
        visibility = page.evaluate("() => document.visibilityState")
        if visibility in ("visible", "hidden", "prerender"):
            result["visibility"] = visibility
    except Exception:
        pass
    return result


def _has_visible_turnstile_frame(page) -> bool:
    """Find challenge frames even when their iframe is inside a shadow root."""
    try:
        for frame in page.frames:
            frame_url = (getattr(frame, 'url', '') or '').lower()
            if 'challenges.cloudflare.com' not in frame_url and 'turnstile' not in frame_url:
                continue
            try:
                if frame.frame_element().is_visible(timeout=300):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _new_sso_callback_page(page, context, known_pages):
    """Follow the visible callback tab, or a newly opened callback tab."""
    try:
        pages = context.pages
        on_callback = _is_higgsfield_sso_callback(page.url)
        on_microsoft = _is_microsoft_auth_url(page.url)
        try:
            current_visibility = page.evaluate("() => document.visibilityState")
        except Exception:
            current_visibility = None
        # A Microsoft redirect may navigate an already-existing callback tab.
        # If Microsoft is in the background, follow the visible callback even
        # if it was present before the watchdog started.
        if on_callback or (on_microsoft and current_visibility == "hidden"):
            for candidate in pages:
                try:
                    if (not candidate.is_closed()
                            and _is_higgsfield_sso_callback(candidate.url)
                            and candidate.evaluate("() => document.visibilityState") == "visible"):
                        return candidate
                except Exception:
                    continue
            if on_callback:
                return page
        for candidate in reversed(pages):
            if candidate is page or candidate in known_pages or candidate.is_closed():
                continue
            if _is_higgsfield_sso_callback(candidate.url):
                return candidate
    except Exception:
        pass
    return page


def _has_visible_clerk_verification(page) -> bool:
    """Detect the visible Clerk widget before examining its nested iframe."""
    try:
        wrapper = page.locator('#clerk-captcha').first
        if not wrapper.count() or not wrapper.is_visible(timeout=300):
            return False
        box = wrapper.bounding_box()
        return bool(box and box.get('width', 0) > 0 and box.get('height', 0) > 0)
    except Exception:
        return False


def _handle_login_verification(page) -> bool:
    """Handle a visible verification while the sign-in UI is still loading."""
    try:
        wrapper = page.locator('#clerk-captcha').first
        if wrapper.count() and wrapper.is_visible(timeout=300):
            box = wrapper.bounding_box()
            if box and box.get('width', 0) > 0 and box.get('height', 0) > 0:
                # Keep the original offset for the normal widget, but scale
                # the click for the compact callback frame used on some
                # machines/browser zoom levels.
                from app.services.stealth import turnstile_checkbox_offset
                offset_x = turnstile_checkbox_offset(box['width'])
                page.mouse.move(box['x'] + offset_x, box['y'] + box['height'] / 2)
                page.wait_for_timeout(300)
                page.mouse.down()
                page.wait_for_timeout(150)
                page.mouse.up()
                page.wait_for_timeout(1500)
                return True
        frames = page.locator(
            'iframe[src*="challenges.cloudflare.com"], '
            'iframe[src*="turnstile"], iframe[title*="Cloudflare"]'
        )
        for index in range(frames.count()):
            if frames.nth(index).is_visible(timeout=300):
                from app.services.stealth import solve_cloudflare_turnstile
                if solve_cloudflare_turnstile(page, timeout_sec=10):
                    return True
        if _is_higgsfield_sso_callback(page.url):
            from app.services.stealth import click_full_page_sso_checkbox
            return click_full_page_sso_checkbox(page)
    except Exception as error:
        print(f"Login verification check: {type(error).__name__}")
    return False


def _normalize_account_email(raw) -> str:
    """Extract a comparable email from ms_account/email fields."""
    import re

    if isinstance(raw, dict):
        raw = raw.get("email") or raw.get("ms_email") or ""
    value = str(raw or "").strip().split("|", 1)[0].strip().lower()
    return value if re.fullmatch(r"[^\s@|]+@[^\s@|]+", value) else ""


def _profile_name_email(name: str) -> str:
    import re

    match = re.search(r'[\w.+-]+@[\w.-]+\.\w+', name or '')
    return match.group(0).lower() if match else ''


def _is_microsoft_security_key_challenge(url: str) -> bool:
    from urllib.parse import urlsplit

    parsed = urlsplit(str(url or "").lower())
    if parsed.hostname not in {
        "login.live.com", "login.microsoftonline.com", "login.microsoft.com", "account.live.com",
    }:
        return False
    path = parsed.path.lower()
    return "/fido" in path or "/passkey" in path or path.endswith("/fido") or path.endswith("/passkey")


def _is_microsoft_passkey_intro(page) -> bool:
    """Recognize Microsoft's passkey introduction, not other Next screens."""
    from urllib.parse import urlsplit

    try:
        host = urlsplit(page.url).hostname
        if host not in {"login.live.com", "login.microsoftonline.com", "login.microsoft.com", "account.live.com"}:
            return False
        text = " ".join(page.locator("body").inner_text(timeout=1000).lower().split())
        return ("sign in faster with your face" in text and "fingerprint" in text
                and "passkey" in text)
    except Exception:
        return False


def _click_microsoft_passkey_intro_next(page) -> bool:
    if not _is_microsoft_passkey_intro(page):
        return False
    for label in ("Next", "Tiếp theo"):
        buttons = page.get_by_role("button", name=label, exact=True)
        for index in range(buttons.count()):
            button = buttons.nth(index)
            if button.is_visible(timeout=300) and button.is_enabled():
                button.click(timeout=3000)
                return True
    return False


def _is_microsoft_auth_url(url: str) -> bool:
    if not url:
        return False
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(str(url or "").lower())
        host = parsed.hostname or ""
    except Exception:
        host = ""
    return host in {
        "login.live.com", "login.microsoftonline.com", "login.microsoft.com", "account.live.com",
    } or any(k in host for k in ("login.microsoft", "login.live", "account.live"))


def _is_microsoft_kmsi_page(page) -> bool:
    try:
        current_url = str(getattr(page, "url", "") or "").lower()
        if "kmsi" in current_url:
            return True
        if hasattr(page, "evaluate"):
            return bool(page.evaluate("""() => {
                const text = (document.body ? document.body.innerText : '').toLowerCase();
                if (text.includes('verify your email') || text.includes('xác minh email') || 
                    text.includes('send code') || text.includes('gửi mã') ||
                    text.includes('enter code') || text.includes('nhập mã') ||
                    text.includes('alternate email') || text.includes('proof')) {
                    return false;
                }
                if (text.includes('stay signed in') || text.includes('duy trì đăng nhập') || text.includes('do this to reduce the number of times')) return true;
                if (document.getElementById('KmsiCheckboxField') || document.querySelector('input[name="DontShowAgain"]')) return true;
                const btn = document.getElementById('idSIButton9') || document.querySelector('button[data-testid="primaryButton"]');
                if (btn) {
                    const t = (btn.innerText || btn.value || '').trim().toLowerCase();
                    if (t === 'yes' || t === 'có') return true;
                }
                return false;
            }"""))
    except Exception:
        pass
    return False


def _click_microsoft_kmsi_yes(page) -> bool:
    """Tự động tick 'Don't show this again' (nếu có) và click nút 'Yes' / 'Có' trên màn hình Stay signed in."""
    if not _is_microsoft_kmsi_page(page):
        return False

    try:
        clicked = page.evaluate("""() => {
            const bodyText = (document.body ? document.body.innerText : '').toLowerCase();
            const isKmsi = bodyText.includes('stay signed in') || 
                           bodyText.includes('duy trì đăng nhập') || 
                           bodyText.includes('do this to reduce the number of times') ||
                           document.getElementById('KmsiCheckboxField') !== null ||
                           document.querySelector('input[name="DontShowAgain"]') !== null;
            if (!isKmsi) return false;

            // Checkbox "Không hiển thị lại thông báo này" / "Don't show this again"
            const cb = document.getElementById('KmsiCheckboxField') || document.querySelector('input[name="DontShowAgain"]');
            if (cb && !cb.checked) {
                try { cb.click(); } catch (e) {}
            }

            // Nút Yes / Có (idSIButton9 hoặc primaryButton)
            const yesBtn = document.getElementById('idSIButton9') || 
                           document.querySelector('button[data-testid="primaryButton"]') ||
                           document.querySelector('input[type="submit"][value="Yes"]') ||
                           document.querySelector('input[type="submit"][value="Có"]') ||
                           document.querySelector('button[type="submit"]');
            
            if (yesBtn) {
                const btnText = (yesBtn.innerText || yesBtn.value || '').trim().toLowerCase();
                if (btnText === 'yes' || btnText === 'có' || isKmsi) {
                    yesBtn.click();
                    return true;
                }
            }
            const btns = document.querySelectorAll('button, input[type="submit"], [role="button"]');
            for (let b of btns) {
                const t = (b.innerText || b.value || '').trim().toLowerCase();
                if (t === 'yes' || t === 'có') {
                    b.click();
                    return true;
                }
            }
            return false;
        }""")
        if clicked:
            return True
    except Exception:
        pass

    try:
        kmsi_btn = page.locator(
            'button:has-text("Yes"), input[value="Yes"], button:has-text("Có"), input[value="Có"], #idSIButton9, button[data-testid="primaryButton"]'
        ).first
        if kmsi_btn.count() > 0 and kmsi_btn.is_visible(timeout=500):
            try:
                cb = page.locator('#KmsiCheckboxField, input[name="DontShowAgain"]').first
                if cb.count() > 0 and not cb.is_checked():
                    cb.check(timeout=500)
            except Exception:
                pass
            kmsi_btn.click(force=True, timeout=2000)
            return True
    except Exception:
        pass
    return False



def _send_escape_to_security_window(user32, ctypes_module) -> bool:
    dialogs = []
    callback_type = ctypes_module.WINFUNCTYPE(ctypes_module.c_bool, ctypes_module.c_void_p, ctypes_module.c_void_p)

    def collect_dialog(hwnd, _extra):
        if not user32.IsWindowVisible(hwnd):
            return True
        title_length = user32.GetWindowTextLengthW(hwnd)
        if not title_length:
            return True
        title_buffer = ctypes_module.create_unicode_buffer(title_length + 1)
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        title = title_buffer.value.casefold()
        if any(label in title for label in ("windows security", "bảo mật windows", "security key setup")):
            dialogs.append(hwnd)
        return True

    callback = callback_type(collect_dialog)
    user32.EnumWindows(callback, 0)
    if not dialogs:
        return False

    vk_escape = 0x1B
    key_up = 0x0002
    wm_keydown = 0x0100
    wm_keyup = 0x0101
    for hwnd in dialogs:
        if user32.SetForegroundWindow(hwnd) and user32.GetForegroundWindow() == hwnd:
            user32.keybd_event(vk_escape, 0, 0, 0)
            user32.keybd_event(vk_escape, 0, key_up, 0)
            return True
        if user32.PostMessageW(hwnd, wm_keydown, vk_escape, 0):
            user32.PostMessageW(hwnd, wm_keyup, vk_escape, 0)
            return True
    return False


def _send_escape_to_foreground_security_prompt() -> bool:
    """Dismiss only a visible Windows Security dialog; never send Enter/OK."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        return _send_escape_to_security_window(ctypes.windll.user32, ctypes)
    except Exception:
        return False


def _dismiss_microsoft_security_key_challenge(page) -> bool:
    """Cancel the optional FIDO setup when possible; never interact with its OK button."""
    if not _is_microsoft_security_key_challenge(page.url) or _is_microsoft_kmsi_page(page):
        return True

    for _ in range(6):
        if _send_escape_to_foreground_security_prompt():
            print("Sent Escape to the foreground Windows Security prompt")
            page.wait_for_timeout(500)
            if not _is_microsoft_security_key_challenge(page.url) or _is_microsoft_kmsi_page(page):
                return True

        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        if not _is_microsoft_security_key_challenge(page.url) or _is_microsoft_kmsi_page(page):
            return True

        try:
            cancel_buttons = page.locator(
                '#iCancel, a#iCancel, button#iCancel, input[value="Hủy"], '
                'input[value="Cancel"], a:has-text("Hủy"), button:has-text("Hủy"), '
                'a:has-text("Cancel"), button:has-text("Cancel"), '
                'a:has-text("Bỏ qua"), button:has-text("Bỏ qua"), a:has-text("Skip"), button:has-text("Skip"), '
                'a:has-text("No thanks"), button:has-text("No thanks"), a:has-text("Để sau"), button:has-text("Để sau")'
            )
            for index in range(cancel_buttons.count()):
                cancel_button = cancel_buttons.nth(index)
                if not cancel_button.is_visible(timeout=300):
                    continue
                cancel_button.click(timeout=1500, force=True)
                page.wait_for_timeout(500)
                if not _is_microsoft_security_key_challenge(page.url) or _is_microsoft_kmsi_page(page):
                    return True
                break
        except Exception:
            pass
        page.wait_for_timeout(400)
    return not _is_microsoft_security_key_challenge(page.url) or _is_microsoft_kmsi_page(page)


def _wait_for_microsoft_security_key_resolution(page, poll_ms: int = 1000, max_wait_sec: int = 4) -> bool:
    """Keep the browser task alive until the security prompt is resolved or tab closes."""
    deadline = time.time() + max_wait_sec
    try:
        while time.time() < deadline:
            if page.is_closed():
                return False
            if not _is_microsoft_security_key_challenge(page.url) or _is_microsoft_kmsi_page(page):
                return True
            if _send_escape_to_foreground_security_prompt():
                print("Sent Escape to foreground Windows Security prompt during wait")
            if _click_microsoft_kmsi_yes(page):
                return True
            page.wait_for_timeout(poll_ms)
        return True
    except Exception:
        return False


def _check_higgsfield_signup_consent(page) -> bool | None:
    """Check the visible signup consent when present; None means no such step."""
    label = page.locator(
        'label:has(input[type="checkbox"]):has-text("I agree to the Terms of Use")'
    ).first
    if not label.count() or not label.is_visible(timeout=300):
        return None

    checkbox = label.locator('input[type="checkbox"]').first
    if checkbox.is_checked():
        return True
    label.click(force=True, timeout=2500)
    return checkbox.is_checked()


def _profile_account_emails(exclude_profile_id: str | None = None) -> set[str]:
    emails: set[str] = set()
    for profile in manager.list_profiles():
        if exclude_profile_id and profile.id == exclude_profile_id:
            continue
        profile_emails = set()
        for candidate_file in (
            account_file(profile),
            BASE_DIR / "data" / "browsers" / f"chrome136_{profile.id}" / "ms_account.txt",
        ):
            try:
                if candidate_file.exists():
                    email = _normalize_account_email(candidate_file.read_text(encoding="utf-8"))
                    if email:
                        profile_emails.add(email)
            except OSError:
                continue
        if not profile_emails:
            email = _profile_name_email(profile.name)
            if email:
                profile_emails.add(email)
        emails.update(profile_emails)
    return emails

@router.get("/api/profiles")
def get_profiles():
    profiles = manager.list_profiles()
    result = []
    for p in profiles:
        d = p.model_dump()
        d["running"] = is_running(p.id)
        with running_lock:
            request = getattr(running_browsers.get(p.id), "launch_request", None)
        d["browser_engine"] = getattr(request, "engine", None) or os.environ.get("HIGGSFIELD_BROWSER_ENGINE", "chrome").lower()
        d["remembered_engine"] = last_profile_engine(p)
        d["browser_version"] = CLOAK_VERSION if d["browser_engine"] == "cloakbrowser" else None
        # Đếm cookie imported
        cookie_file = Path(p.user_data_dir) / "imported_cookies.json"
        d["cookies_count"] = 0
        if cookie_file.exists():
            try:
                import json
                d["cookies_count"] = len(json.loads(cookie_file.read_text(encoding="utf-8")))
            except:
                pass
        # Tabs
        tabs_file = Path(p.user_data_dir) / "tabs.json"
        d["tabs_count"] = 0
        if tabs_file.exists():
            try:
                import json
                d["tabs_count"] = len(json.loads(tabs_file.read_text(encoding="utf-8")))
            except:
                pass
                
        # MS account
        ms_acc_file = account_file(p)
        d["ms_account"] = ""
        d["ms_email"] = ""
        d["recovery_email"] = ""
        d["has_fviainboxes"] = False
        if ms_acc_file.exists():
            try:
                acc_text = ms_acc_file.read_text(encoding="utf-8").strip()
                d["ms_account"] = acc_text
                parts = [x.strip() for x in acc_text.split("|")]
                if parts:
                    d["ms_email"] = parts[0]
                if len(parts) >= 5 and "@" in parts[4]:
                    d["recovery_email"] = parts[4]
                if "@fviainboxes.com" in acc_text.lower():
                    d["has_fviainboxes"] = True
            except:
                pass
        if not d["ms_email"] and p.name and "@" in p.name:
            import re
            m = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', p.name)
            if m:
                d["ms_email"] = m.group(0)
        if not d["has_fviainboxes"] and "@fviainboxes.com" in (p.name or "").lower():
            d["has_fviainboxes"] = True

        # Check bundle import
        is_bundle = False
        bundle_flag = Path(p.user_data_dir) / "bundle_imported.flag"
        if bundle_flag.exists():
            is_bundle = True
        elif cookie_file.exists():
            is_bundle = True
        elif p.notes and ("đã nhập cookie" in p.notes.lower() or "nhập cookie" in p.notes.lower() or "bundle" in p.notes.lower()):
            is_bundle = True
        d["is_bundle"] = is_bundle

        result.append(d)
    return result

@router.post("/api/profiles")
def create_profile(data: ProfileCreate):
    name = data.name
    if not name or name.strip() == "":
        profiles = manager.list_profiles()
        max_id = len(profiles)
        import re
        for p in profiles:
            m = re.search(r'tk\s*(\d+)', p.name.lower())
            if m:
                num = int(m.group(1))
                if num > max_id:
                    max_id = num
        name = f"tk {max_id + 1}"
        
    raw = (data.ms_account or '').strip()
    if raw and ('\n' in raw or '\r' in raw or len(raw.split('|')) < 2):
        raise HTTPException(400, "Sai định dạng. Cần một dòng email|password hoặc email|password|token|guid")
    account_email = _normalize_account_email(raw) if raw else _profile_name_email(name)
    if raw and not account_email:
        raise HTTPException(400, "Email tài khoản không hợp lệ")
    # Serialize the duplicate check with creation and saving the account.
    with manager._lock:
        if account_email and account_email in _profile_account_emails():
            raise HTTPException(409, "Tài khoản này đã có trong một profile khác; đã bỏ qua.")
        profile = manager.create_profile(
            name=name,
            os=data.os,
            browser=data.browser,
            proxy=data.proxy,
            notes=data.notes,
            fingerprint_preset=data.fingerprint_preset
        )
        if raw:
            try:
                save_account(profile, raw)
            except OSError:
                manager.delete_profile(profile.id)
                raise HTTPException(500, "Không lưu được tài khoản; không tạo profile.")
    return profile.model_dump()

@router.put("/api/profiles/{profile_id}/proxy")
def update_profile_proxy(profile_id: str, data: ProfileProxyUpdate):
    if not manager.update_proxy(profile_id, data.proxy):
        raise HTTPException(404, "Profile not found")
    return {"ok": True}

@router.delete("/api/profiles/{profile_id}")
def delete_profile(profile_id: str):
    if is_running(profile_id):
        close_profile(profile_id)
    ok = manager.delete_profile(profile_id)
    if not ok:
        raise HTTPException(404, "Profile not found")
    return {"ok": True}


class ProfileCleanupRequest(BaseModel):
    profile_ids: List[str]
    mode: Literal["cache", "reset"]


def _cleanup_busy(profile_id):
    if is_running(profile_id) or profile_cleanup.runtime_locked(manager.get_profile(profile_id)):
        return True
    with _signup_lock:
        if profile_id in _running_signups or profile_id in _signup_restarting:
            return True
    for task in list(video_tasks.values()):
        if isinstance(task, dict) and task.get("status") in ("running", "pending") and task.get("params", {}).get("profile_id") == profile_id:
            return True
    return False


def _cleanup_profiles(request: ProfileCleanupRequest, *, execute: bool):
    ids = list(dict.fromkeys(request.profile_ids))
    if not ids or len(ids) > 2000:
        raise HTTPException(400, "Hãy chọn từ 1 đến 2.000 profile")
    result = {"selected": len(ids), "eligible": 0, "skipped_busy": 0,
              "missing": 0, "without_account": 0, "errors": 0, "bytes": 0}
    for profile_id in ids:
        # Share the launch lock so a browser cannot start while its files are removed.
        with profile_lock(profile_id), manager._lock:
            profile = manager.get_profile(profile_id)
            if not profile:
                result["missing"] += 1
                continue
            try:
                if _cleanup_busy(profile_id):
                    result["skipped_busy"] += 1
                    continue
                targets = profile_cleanup.cleanup_targets(profile, request.mode)
                size = sum(profile_cleanup.tree_size(path) for path in targets)
                has_account = account_file(profile).is_file()
                if not has_account:
                    result["without_account"] += 1
                if execute:
                    if request.mode == "reset":
                        profile_cleanup.preserve_account(profile)
                    size = profile_cleanup.remove_targets(targets)
                result["eligible"] += 1
                result["bytes"] += size
            except (OSError, ValueError) as exc:
                print(f"Không dọn được profile {profile_id}: {type(exc).__name__}", flush=True)
                result["errors"] += 1
    return result


@router.post("/api/profile-cleanup/preview")
def preview_profile_cleanup(request: ProfileCleanupRequest):
    return _cleanup_profiles(request, execute=False)


@router.post("/api/profile-cleanup/run")
def run_profile_cleanup(request: ProfileCleanupRequest):
    return _cleanup_profiles(request, execute=True)

@router.post("/api/profiles/{profile_id}/duplicate")
def duplicate_profile(profile_id: str):
    new_p = manager.duplicate_profile(profile_id)
    if not new_p:
        raise HTTPException(404, "Profile not found")
    return new_p.model_dump()

def _is_manual_launch(req):
    if req is None:
        return False
    supplied = req.model_fields_set
    if "manual_open" in supplied:
        return req.manual_open
    # The original launchProfile handler sent both fields, unlike the separate
    # Check Free Gen, batch-check and Tạo acc + login handlers. Support an old
    # page still open in Chrome without changing those workflows.
    return {"enable_ext_btn2", "keep_open_after_check"}.issubset(supplied)


@router.post("/api/profiles/{profile_id}/launch-manual")
def launch_manual_profile_endpoint(profile_id: str, req: LaunchRequest = None):
    req = req or LaunchRequest()
    req.manual_open = True
    req.keep_open_after_check = True
    return launch_profile_endpoint(profile_id, req)


@router.post("/api/profiles/{profile_id}/launch")
def launch_profile_endpoint(profile_id: str, req: LaunchRequest = None):
    try:
        return _launch_profile_request(profile_id, req)
    except HTTPException:
        raise
    except Exception as exc:
        print(f"Unexpected error launching profile {profile_id}: {exc!r}", flush=True)
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={
                "detail": f"Lỗi máy chủ khi mở profile: {type(exc).__name__}: {exc}",
                "error": type(exc).__name__,
            },
        )


def _launch_profile_request(profile_id: str, req: LaunchRequest = None):
    profile = manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(404, "Profile not found")

        
    _clear_stale_signup_state(profile_id)
    manual_open = _is_manual_launch(req)
    for task in video_tasks.values():
        if task.get("status") in ["running", "pending"]:
            if task.get("params", {}).get("profile_id") == profile_id:
                raise HTTPException(400, f"Profile '{profile.name}' đang chạy ngầm để tạo Video. Vui lòng đợi tạo xong!")
                
    standard = req is not None and req.engine in STANDARD_ENGINES
    if req:
        req.enable_ext = True
    if (req and req.auto_random_fp) or getattr(profile, "auto_random_fp", False):
        profile = manager.randomize_fingerprint(profile_id)

    # Dam bao khong bi chen duong dan WebStore lam loi extension ID
    if profile.extensions:
        for bad_p in (
            "D:/CODE/higgsfield-VIDEOAI/data/extensions/urbanvpn",
            "D:/CODE/higgsfield-VIDEOAI/data/extensions/1clickvpn",
            "https://chromewebstore.google.com/detail/1clickvpn-proxy-for-chrom/pphgdbgldlmicfdkhondlafkiomnelnk",
            "pphgdbgldlmicfdkhondlafkiomnelnk",
            "eppiocemhmnlbhjplcgkofciiegomcon",
        ):
            profile.extensions = profile.extensions.replace(bad_p, "")
        profile.extensions = profile.extensions.strip(";").replace(";;", ";")

    if manual_open:
        req.manual_open = True
        req.keep_open_after_check = True
        if not req.auto_login:
            req.headless = False
            with _signup_lock:
                if profile_id in _running_signups:
                    raise HTTPException(409, "Profile đang đăng nhập. Hãy đợi tác vụ kết thúc rồi mở lại.")
    from app.services import j2proxy
    try:
        pool_key_id = getattr(req, "j2_pool_key_id", None)
        reservation = j2proxy.reserve_pool_launch(profile_id, pool_key_id)
        try:
            profile, j2_enabled = (j2proxy.profile_for_launch(profile, pool_key_id)
                                   if pool_key_id else j2proxy.profile_for_launch(profile))
            if j2_enabled and req:
                req.generate_ip = False
                req.generate_hma = False
            result = launch_profile_with_fallback(profile, req)
        finally:
            j2proxy.release_pool_launch(reservation)
    except j2proxy.J2ProxyError as error:
        _j2_error(error)
    
    if result["status"] in ["launched", "already_running"]:
        if manual_open:
            with _signup_lock:
                _manual_open_sessions[profile_id] = result["pid"]
        if not manual_open or req.auto_login:
            try:
                for attempt in range(11):
                    try:
                        auto_signup_endpoint(
                            profile_id, keep_open=getattr(req, "keep_open_after_check", True),
                            generate_ip=getattr(req, "generate_ip", False),
                            generate_hma=getattr(req, "generate_hma", False),
                            hma_region=getattr(req, "hma_region", "europe"),
                            engine=getattr(req, "engine", "chrome"),
                            manual_open=manual_open,
                            **({'check_free_gen_compact': True} if getattr(req, 'check_free_gen_compact', False) else {}),
                            **({'check_free_gen_steps': req.check_free_gen_steps} if req and req.check_free_gen_steps is not None else {}),
                        )
                        break
                    except HTTPException as login_error:
                        if login_error.status_code != 400 or login_error.detail != "Chưa thấy cổng kết nối Chrome (CDP)" or attempt == 10:
                            raise
                        time.sleep(1)
            except Exception as e:
                print(f"Failed to trigger auto login: {e}")
                detail = getattr(e, "detail", str(e))
                raise HTTPException(
                    503,
                    f"Chrome đã mở nhưng không bắt đầu được Auto LG: {detail}. "
                    "Vui lòng chờ Chrome tải xong rồi bấm Mở Chrome lại.",
                ) from e

    if result["status"] == "launched":
        manager.update_last_used(profile_id)
        return {"ok": True, "pid": result["pid"], "browser": profile.browser,
                "engine": result.get("actual_engine", getattr(req, "engine", None))}
    elif result["status"] == "already_running":
        return {"ok": True, "message": "Already running", "pid": result["pid"]}
    else:
        raise HTTPException(500, result.get("message", "Launch failed"))

@router.post("/api/profiles/{profile_id}/auto-random-fp")
def toggle_auto_random_fp_endpoint(profile_id: str, payload: dict = Body(...)):
    state = payload.get("state", False)
    if manager.toggle_auto_random_fp(profile_id, state):
        return {"ok": True, "auto_random_fp": state}
    raise HTTPException(404, "Profile not found")

@router.post("/api/profiles/{profile_id}/close")
def close_profile_endpoint(profile_id: str):
    result = close_profile(profile_id)
    if result.get("status") in ("closed", "not_running"):
        with _signup_lock:
            _manual_open_sessions.pop(profile_id, None)
    return result

@router.post("/api/profiles/{profile_id}/close-for-video-timer")
def close_profile_for_video_timer_endpoint(profile_id: str):
    result = close_profile(profile_id, stop_video_tasks=False)
    if result.get("status") in ("closed", "not_running"):
        with _signup_lock:
            _manual_open_sessions.pop(profile_id, None)
    return result

@router.put("/api/profiles/{profile_id}/name")
def update_profile_name_endpoint(profile_id: str, payload: dict = Body(...)):
    new_name = payload.get("name")
    if not isinstance(new_name, str) or not new_name.strip():
        raise HTTPException(400, "Missing name")
    new_name = new_name.strip()
    try:
        if manager.update_profile_name(profile_id, new_name):
            return {"ok": True, "name": new_name}
    except Exception as exc:
        print(f"Lỗi lưu tên Profile {profile_id}: {exc!r}", flush=True)
        raise HTTPException(500, "Không thể lưu tên Profile. Kiểm tra quyền ghi data/profiles.json.") from exc
    raise HTTPException(404, "Profile not found")

@router.put("/api/profiles/{profile_id}/notes")
def update_profile_notes_endpoint(profile_id: str, payload: dict = Body(...)):
    new_notes = payload.get("notes", "")
    if manager.update_notes(profile_id, new_notes):
        return {"ok": True, "notes": new_notes}
    raise HTTPException(404, "Profile not found")

@router.post("/api/profiles/{profile_id}/random-fingerprint")
def random_fingerprint(profile_id: str):
    """Nút Random Fingerprint như BitBrowser - đổi ngay lập tức mà vẫn giữ cookie"""
    profile = manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(404, "Profile not found")
    
    was_running = is_running(profile_id)
    with running_lock:
        current_runner = running_browsers.get(profile_id)
        previous_request = getattr(current_runner, "launch_request", None)
    if was_running:
        close_profile(profile_id)
        import time
        time.sleep(1.5)
    
    new_p = manager.randomize_fingerprint(profile_id)
    
    # Nếu đang chạy thì mở lại luôn với fingerprint mới (giữ nguyên cookies)
    if was_running:
        result = launch_profile_with_fallback(new_p, previous_request)
        if result["status"] == "launched":
            return {"ok": True, "message": f"Đã random fingerprint mới ({new_p.os}) và mở lại, cookies vẫn giữ!", "profile": new_p.model_dump(), "pid": result["pid"]}
        else:
            return {"ok": True, "message": f"Đã random fingerprint mới ({new_p.os}) nhưng lỗi mở lại: {result.get('message')}", "profile": new_p.model_dump()}
    
    return {"ok": True, "message": f"Đã random fingerprint mới: {new_p.os} - {new_p.fingerprint.get('random_id')}", "profile": new_p.model_dump()}

@router.post("/api/profiles/{profile_id}/import-cookies")
def import_cookies(profile_id: str, payload: dict = Body(...)):
    """Import cookies từ BitBrowser - dán JSON vào"""
    profile = manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(404, "Profile not found")
    
    cookies_raw = payload.get("cookies") or payload.get("cookie")
    if not cookies_raw:
        raise HTTPException(400, "Thiếu trường 'cookies' - dán JSON array từ BitBrowser")
    
    result = manager.import_cookies(profile_id, cookies_raw)
    if "error" in result:
        raise HTTPException(400, result["error"])
    
    # Nếu đang chạy thì báo cần restart
    if is_running(profile_id):
        result["need_restart"] = True
        result["message"] = f"Đã import {result['imported']}/{result['total']} cookies! Đóng và mở lại profile để cookie có hiệu lực (tabs vẫn giữ)."
    else:
        result["message"] = f"Đã import {result['imported']}/{result['total']} cookies! Mở profile lên là dùng được."
    
    return result

@router.get("/api/profiles/{profile_id}/export-cookies")
def export_cookies_endpoint(profile_id: str):
    profile = manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(404, "Profile not found")
    
    if is_running(profile_id):
        raise HTTPException(400, "Vui lòng ĐÓNG profile trước khi xuất cookie (Playwright đang lock thư mục)!")
    
    try:
        from playwright.sync_api import sync_playwright
        with pw_lock:
            p = sync_playwright().start()
        if True:
            # Mo headless browser de doc cookie
            context = p.chromium.launch_persistent_context(
                profile.user_data_dir, 
                headless=True,
                **browser_launch_options(),
                args=["--disable-blink-features=AutomationControlled"]
            )
            cookies = context.cookies()
            context.close()
            return {"ok": True, "cookies": cookies}
    except Exception as e:
        raise HTTPException(500, f"Lỗi đọc cookies: {e}")

@router.post("/api/export-bundle")
def export_bundle(payload: dict = Body(...)):
    """Xuất bundle JSON gồm nhiều profiles (profile info + ms_account + imported_cookies).
    payload: { profile_ids: [id1, id2, ...] }  - nếu rỗng thì xuất tất cả
    """
    profile_ids = payload.get("profile_ids", [])
    all_p = manager.list_profiles()
    if profile_ids:
        all_p = [p for p in all_p if p.id in profile_ids]
    
    bundle = []
    for p in all_p:
        entry = {
            "name": p.name,
            "os": p.os,
            "proxy": p.proxy,
            "notes": p.notes,
            "fingerprint": p.fingerprint,
            "ms_account": None,
            "imported_cookies": None,
        }
        # Đọc ms_account.txt (kiểm tra cả user_data_dir và chrome136 runtime)
        ms_account_text = None
        for ms_file in (account_file(p),):
            if ms_file.exists():
                try:
                    text_content = ms_file.read_text(encoding="utf-8").strip()
                    if text_content:
                        ms_account_text = text_content
                        break
                except Exception:
                    pass
        entry["ms_account"] = ms_account_text

        # Đọc imported_cookies.json
        cookies_data = None
        for candidate_dir in (Path(p.user_data_dir), BASE_DIR / "data" / "browsers" / f"chrome136_{p.id}"):
            cookie_file = candidate_dir / "imported_cookies.json"
            if cookie_file.exists():
                try:
                    cookies_data = json.loads(cookie_file.read_text(encoding="utf-8"))
                    if cookies_data:
                        break
                except Exception:
                    pass
        entry["imported_cookies"] = cookies_data
        bundle.append(entry)
    
    return {"ok": True, "count": len(bundle), "bundle": bundle}

@router.post("/api/import-bundle")
def import_bundle(payload: dict = Body(...)):
    """Nhập bundle JSON để tự động tạo profiles.
    payload: { bundle: [ {...}, {...} ] }
    """
    bundle = payload.get("bundle", [])
    if not bundle:
        raise HTTPException(400, "Bundle rỗng hoặc không hợp lệ")
    
    created = []
    errors = []
    skipped = []
    with manager._lock:
        existing_emails = _profile_account_emails()
        for entry in bundle:
            try:
                name = entry.get("name", "Profile")
                account_raw = (
                    entry.get("ms_account")
                    or entry.get("email")
                    or entry.get("ms_email")
                    or name
                )
                account_email = _normalize_account_email(account_raw) or _profile_name_email(name)
                if account_email and account_email in existing_emails:
                    skipped.append({
                        "name": name,
                        "email": account_email,
                        "reason": "Email đã tồn tại, bỏ qua để tránh trùng thẻ",
                    })
                    continue

                from app.models import ProfileCreate
            
                pc = ProfileCreate(
                    name=name,
                    os=entry.get("os", "windows"),
                    browser="chromium",
                    proxy=entry.get("proxy"),
                    # Profile nhập cookie chỉ ở trạng thái chờ kiểm tra; không kế
                    # thừa nhãn Free Gen/720p của profile nguồn trong bundle.
                    notes="đã nhập cookie - chưa check",
                    fingerprint_preset=True
                )
                new_p = manager.create_profile(
                    name=pc.name,
                    os=pc.os,
                    browser=pc.browser,
                    proxy=pc.proxy,
                    notes=pc.notes,
                    fingerprint_preset=pc.fingerprint_preset
                )
            
                # Preserve even an email-only bundle entry for later duplicate checks.
                ms_text = entry.get("ms_account") or entry.get("email") or entry.get("ms_email")
                if isinstance(ms_text, dict):
                    ms_text = ms_text.get("email") or ms_text.get("ms_email") or ""
                if ms_text:
                    try:
                        save_account(new_p, str(ms_text))
                    except OSError:
                        manager.delete_profile(new_p.id)
                        raise

                # Lưu imported_cookies.json
                if entry.get("imported_cookies"):
                    manager.import_cookies(new_p.id, entry["imported_cookies"])
                    try:
                        c136_dir = BASE_DIR / "data" / "browsers" / f"chrome136_{new_p.id}"
                        c136_dir.mkdir(parents=True, exist_ok=True)
                        (c136_dir / "imported_cookies.json").write_text(json.dumps(entry["imported_cookies"], ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
            
                # Đánh dấu cờ profile được nhập từ cookie bundle
                try:
                    bundle_flag = Path(new_p.user_data_dir) / "bundle_imported.flag"
                    bundle_flag.write_text("1", encoding="utf-8")
                except Exception:
                    pass
            
                created.append({"id": new_p.id, "name": new_p.name})
                if account_email:
                    existing_emails.add(account_email)
            except Exception as e:
                errors.append({"name": entry.get("name", "?"), "error": str(e)})
    
    return {
        "ok": True,
        "created": len(created),
        "profiles": created,
        "skipped": skipped,
        "errors": errors,
    }

@router.get("/api/profiles/{profile_id}/logs")
def get_logs(profile_id: str):
    log_file = BASE_DIR / "data" / "logs" / f"launch_{profile_id}.log"
    if not log_file.exists():
        return {"log": "Chưa có log"}
    return {"log": log_file.read_text(encoding="utf-8", errors="ignore")[-5000:]}

_running_signups = set()
_signup_options = {}
_signup_runner_owners = {}
_signup_last_results = {}
_manual_open_sessions = {}
_signup_restarting = set()
_signup_lock = threading.Lock()


def _clear_signup_state_for_closed_runner(profile_id, runner):
    with _signup_lock:
        if _manual_open_sessions.get(profile_id) == getattr(runner, "pid", None):
            _manual_open_sessions.pop(profile_id, None)
        if _signup_runner_owners.get(profile_id) is not runner:
            return
        _signup_runner_owners.pop(profile_id, None)
        _running_signups.discard(profile_id)
        options = _signup_options.pop(profile_id, None)
        if options is not None:
            options["keep_open"] = False
            options["manual_open"] = False
            options["cancelled_by_browser_close"] = True


def _clear_stale_signup_state(profile_id):
    with _signup_lock:
        if profile_id in _signup_restarting:
            return
        runner = _signup_runner_owners.get(profile_id)
        if runner is None or runner.poll() is None:
            return
        _signup_runner_owners.pop(profile_id, None)
        _running_signups.discard(profile_id)
        options = _signup_options.pop(profile_id, None)
        if options is not None:
            options["keep_open"] = False
            options["manual_open"] = False
            options["cancelled_by_browser_close"] = True
        if _manual_open_sessions.get(profile_id) == getattr(runner, "pid", None):
            _manual_open_sessions.pop(profile_id, None)


def _on_profile_runner_exit(profile_id, runner):
    _clear_signup_state_for_closed_runner(profile_id, runner)


register_runner_exit_callback(_on_profile_runner_exit)


def _restart_signup_browser(profile, runner, signup_options, engine, pool_key_id, pause_seconds=0):
    """Restart only this worker's browser, keeping signup and proxy ownership."""
    from app.browser import profile_lock
    from app.services import j2proxy

    reservation = j2proxy.reserve_pool_launch(profile.id, pool_key_id)
    try:
        with profile_lock(profile.id):
            with _signup_lock:
                with running_lock:
                    if (_signup_runner_owners.get(profile.id) is not runner
                            or _signup_options.get(profile.id) is not signup_options
                            or running_browsers.get(profile.id) is not runner
                            or runner.poll() is not None):
                        raise RuntimeError("Chrome đã đóng hoặc phiên đăng nhập đã thay đổi.")
                    _signup_restarting.add(profile.id)
            try:
                request = getattr(runner, "launch_request", None)
                if request is None:
                    request = LaunchRequest(engine=engine, auto_login=True, enable_ext=True)
                result = close_profile(profile.id, stop_video_tasks=False)
                if result.get("status") != "closed":
                    raise RuntimeError(result.get("message", "Không đóng được Chrome để mở lại."))
                if pause_seconds:
                    time.sleep(pause_seconds)
                result = launch_profile_with_fallback(profile, request)
                if result.get("status") != "launched":
                    raise RuntimeError(result.get("message", "Không mở lại được Chrome."))
                with _signup_lock:
                    with running_lock:
                        new_runner = running_browsers.get(profile.id)
                        if new_runner is None or new_runner.poll() is not None:
                            raise RuntimeError("Chrome vừa mở lại đã đóng.")
                        _signup_runner_owners[profile.id] = new_runner
                        if signup_options.get("manual_open"):
                            _manual_open_sessions[profile.id] = new_runner.pid
                return new_runner
            finally:
                with _signup_lock:
                    _signup_restarting.discard(profile.id)
    finally:
        j2proxy.release_pool_launch(reservation)


@router.get("/api/profiles/{profile_id}/signup-status")
def get_profile_signup_status(profile_id: str):
    """Kiểm tra trạng thái tạo acc / running của profile phục vụ chế độ Tạo 1:1"""
    _clear_stale_signup_state(profile_id)
    running = is_running(profile_id)
    with _signup_lock:
        signing_up = (profile_id in _running_signups)
        result = _signup_last_results.get(profile_id)
        result_done = bool(result and result.get("result_done"))
        result_tag = result.get("result_tag") if result_done else None
        result_id = result.get("result_id") if result else None
    return {
        "ok": True,
        "profile_id": profile_id,
        "running": running,
        "signing_up": signing_up,
        "result_done": result_done,
        "result_tag": result_tag,
        "result_note": getattr(manager.get_profile(profile_id), "notes", "") if result_done else None,
        "retry_exhausted": bool(result and result.get("retry_exhausted")),
        "result_id": result_id,
    }

def extract_profile_decrypted_cookies(candidate_dirs) -> list:
    """Trích xuất cookies sạch dạng JSON từ profile (đọc imported_cookies.json hoặc giải mã từ SQLite Cookies).
    Đảm bảo sang máy khác nạp vào không bao giờ bị bắt login lại!
    """
    # 1. Thử đọc imported_cookies.json có sẵn
    for c in candidate_dirs:
        ck_f = c / "imported_cookies.json"
        if ck_f.is_file():
            try:
                data = json.loads(ck_f.read_text(encoding="utf-8"))
                if isinstance(data, list) and len(data) > 0:
                    return data
            except Exception:
                pass

    # 2. Thử giải mã trực tiếp từ file SQLite Default/Network/Cookies bằng DPAPI
    import base64
    import sqlite3
    import tempfile
    try:
        import win32crypt
        from Crypto.Cipher import AES
    except ImportError:
        return []

    for c in candidate_dirs:
        cookie_db = c / "Default" / "Network" / "Cookies"
        local_state_file = c / "Local State"
        if not cookie_db.is_file() or not local_state_file.is_file():
            continue

        try:
            ls_data = json.loads(local_state_file.read_text(encoding="utf-8"))
            encrypted_key_b64 = ls_data.get("os_crypt", {}).get("encrypted_key")
            if not encrypted_key_b64:
                continue

            encrypted_key = base64.b64decode(encrypted_key_b64)[5:]
            decrypted_key = win32crypt.CryptUnprotectData(encrypted_key, None, None, None, 0)[1]

            temp_db = Path(tempfile.gettempdir()) / f"tmp_ck_{int(time.time() * 1000)}.db"
            try:
                shutil.copy2(cookie_db, temp_db)
                conn = sqlite3.connect(temp_db)
                cur = conn.cursor()
                cur.execute("SELECT host_key, path, is_secure, is_httponly, expires_utc, name, value, encrypted_value, samesite FROM cookies")
                rows = cur.fetchall()
                conn.close()
            finally:
                temp_db.unlink(missing_ok=True)

            cookies = []
            same_site_map = {0: "None", 1: "Lax", 2: "Strict", -1: "None"}
            for host_key, path, is_secure, is_httponly, expires_utc, name, value, encrypted_value, samesite in rows:
                decrypted_val = value or ""
                if encrypted_value:
                    try:
                        if encrypted_value.startswith(b'v10') or encrypted_value.startswith(b'v11'):
                            iv = encrypted_value[3:15]
                            ciphertext = encrypted_value[15:-16]
                            tag = encrypted_value[-16:]
                            cipher = AES.new(decrypted_key, AES.MODE_GCM, iv)
                            dec = cipher.decrypt_and_verify(ciphertext, tag)
                            try:
                                decrypted_val = dec.decode('utf-8')
                            except UnicodeDecodeError:
                                decrypted_val = dec[32:].decode('utf-8', errors='ignore')
                        else:
                            decrypted_val = win32crypt.CryptUnprotectData(encrypted_value, None, None, None, 0)[1].decode('utf-8', errors='ignore')
                    except Exception:
                        continue

                unix_ts = 0
                if expires_utc and expires_utc > 0:
                    unix_ts = max(0, int((expires_utc / 1000000) - 11644473600))

                c_item = {
                    "name": name,
                    "value": decrypted_val,
                    "domain": host_key,
                    "path": path or "/",
                    "secure": bool(is_secure),
                    "httpOnly": bool(is_httponly),
                }
                if unix_ts > 0:
                    c_item["expires"] = unix_ts
                ss = same_site_map.get(samesite)
                if ss in ("None", "Lax", "Strict"):
                    c_item["sameSite"] = ss
                cookies.append(c_item)

            if cookies:
                return cookies
        except Exception as e:
            print(f"Error decrypting cookies from {c}: {e}")
            continue

    return []

@router.post("/api/export-lite-session")
def export_lite_session_endpoint(payload: dict = Body(default={})):
    """Xuất file zip chứa session tối thiểu (Decrypted JSON Cookies + Local Storage + IndexedDB + ms_account + fingerprint).
    Dung lượng chỉ khoảng 1 - 3 MB/profile. Đảm bảo mang sang máy khác không bị bắt đăng nhập lại!
    """
    import zipfile
    profile_ids = payload.get("profile_ids", [])
    all_p = manager.list_profiles()
    if profile_ids:
        all_p = [p for p in all_p if p.id in profile_ids]

    if not all_p:
        raise HTTPException(400, "Không có profile nào được chọn để xuất")

    export_dir = DATA_DIR / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    zip_filename = f"higgsfield_lite_sessions_{int(time.time())}.zip"
    zip_path = export_dir / zip_filename

    count = 0
    with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zipf:
        for p in all_p:
            p_prefix = f"profile_{p.id}"
            
            # 1. Metadata
            meta = {
                "id": p.id,
                "name": p.name,
                "os": p.os,
                "proxy": p.proxy,
                "notes": p.notes,
                "fingerprint": p.fingerprint
            }
            zipf.writestr(f"{p_prefix}/profile_meta.json", json.dumps(meta, ensure_ascii=False, indent=2))

            # 2. Tìm thư mục nguồn tốt nhất của profile
            candidate_dirs = [
                BASE_DIR / "data" / "browsers" / f"chrome136_{p.id}",
                Path(p.user_data_dir),
                BASE_DIR / "data" / "browsers" / f"profile_{p.id}"
            ]
            source_dir = candidate_dirs[0]
            for c in candidate_dirs:
                if (c / "Default" / "Local Storage").is_dir():
                    source_dir = c
                    break

            # 3. Đọc ms_account.txt, fingerprint.json
            for ms_f in (account_file(p),):
                if ms_f.is_file():
                    try:
                        zipf.writestr(f"{p_prefix}/ms_account.txt", ms_f.read_text(encoding="utf-8"))
                        break
                    except Exception: pass

            for candidate in candidate_dirs:
                fp_f = candidate / "fingerprint.json"
                if fp_f.is_file():
                    try:
                        zipf.writestr(f"{p_prefix}/fingerprint.json", fp_f.read_text(encoding="utf-8"))
                        break
                    except Exception: pass

            # 4. Trích xuất Decrypted Cookies (JSON sạch) để mang sang máy khác không bị bắt login lại
            cookies_data = extract_profile_decrypted_cookies(candidate_dirs)
            if cookies_data:
                cookies_json_str = json.dumps(cookies_data, ensure_ascii=False, indent=2)
                zipf.writestr(f"{p_prefix}/imported_cookies.json", cookies_json_str)
                zipf.writestr(f"{p_prefix}/cookies.json", cookies_json_str)

            # 5. Nén Default/Local Storage và Default/IndexedDB (bỏ qua file lock & bỏ qua file Cookies nhị phân cũ)
            for folder_rel in ("Default/Local Storage", "Default/IndexedDB", "Default/Session Storage"):
                folder_path = source_dir / folder_rel
                if folder_path.is_dir():
                    for root, _, files in os.walk(folder_path):
                        for file in files:
                            if file.lower() in ("lock", "temp_lock"):
                                continue
                            f_full = Path(root) / file
                            try:
                                rel_to_source = f_full.relative_to(source_dir)
                                arcname = f"{p_prefix}/{rel_to_source.as_posix()}"
                                zipf.write(f_full, arcname)
                            except Exception:
                                pass
            count += 1

    return FileResponse(
        path=str(zip_path),
        filename=zip_filename,
        media_type="application/zip"
    )

@router.post("/api/import-lite-session")
async def import_lite_session_endpoint(file: UploadFile = File(...)):
    """Nhập file zip Lite Session để tự động bung session và tạo profile tương ứng.
    Tự động nạp cookies sạch vào profile mới để giữ nguyên phiên đăng nhập giữa các máy!
    """
    import zipfile
    import tempfile

    if not file.filename.lower().endswith(".zip"):
        raise HTTPException(400, "Vui lòng chọn file định dạng .zip")

    temp_zip = Path(tempfile.gettempdir()) / f"upload_lite_{int(time.time())}.zip"
    with open(temp_zip, "wb") as f:
        shutil.copyfileobj(file.file, f)

    created_profiles = []
    errors = []

    try:
        with zipfile.ZipFile(temp_zip, 'r') as zipf:
            namelist = zipf.namelist()
            # Tìm tất cả các folder profile trong zip
            profile_folders = set()
            for name in namelist:
                parts = name.split("/")
                if len(parts) > 1 and parts[0]:
                    profile_folders.add(parts[0])

            with manager._lock:
                existing_emails = _profile_account_emails()

                for p_folder in sorted(profile_folders):
                    try:
                        meta_path = f"{p_folder}/profile_meta.json"
                        meta = {}
                        if meta_path in namelist:
                            try:
                                meta = json.loads(zipf.read(meta_path).decode("utf-8"))
                            except Exception:
                                pass

                        name = meta.get("name") or p_folder
                        account_raw = ""
                        ms_acc_path = f"{p_folder}/ms_account.txt"
                        if ms_acc_path in namelist:
                            try:
                                account_raw = zipf.read(ms_acc_path).decode("utf-8").strip()
                            except Exception:
                                pass

                        account_email = _normalize_account_email(account_raw) or _profile_name_email(name)
                        if account_email and account_email in existing_emails:
                            errors.append(f"{name}: Email {account_email} đã tồn tại, bỏ qua")
                            continue

                        # Tạo profile mới
                        new_p = manager.create_profile(
                            name=name,
                            os=meta.get("os", "windows"),
                            browser="chromium",
                            proxy=meta.get("proxy"),
                            notes="đã nhập lite session",
                            fingerprint_preset=True
                        )

                        target_dirs = [
                            Path(new_p.user_data_dir),
                            BASE_DIR / "data" / "browsers" / f"chrome136_{new_p.id}"
                        ]

                        for tdir in target_dirs:
                            tdir.mkdir(parents=True, exist_ok=True)
                            (tdir / "bundle_imported.flag").write_text("1", encoding="utf-8")

                        # Ghi ms_account.txt
                        if account_raw:
                            save_account(new_p, account_raw)

                        # Ghi fingerprint.json
                        fp_path = f"{p_folder}/fingerprint.json"
                        if fp_path in namelist:
                            try:
                                fp_bytes = zipf.read(fp_path)
                                for tdir in target_dirs:
                                    (tdir / "fingerprint.json").write_bytes(fp_bytes)
                            except Exception:
                                pass

                        # Đọc và nạp Decrypted Cookies vào profile mới
                        cookies_list = []
                        for ck_name in (f"{p_folder}/imported_cookies.json", f"{p_folder}/cookies.json"):
                            if ck_name in namelist:
                                try:
                                    raw_ck = zipf.read(ck_name).decode("utf-8")
                                    cookies_list = json.loads(raw_ck)
                                    if isinstance(cookies_list, list) and cookies_list:
                                        break
                                except Exception:
                                    pass

                        if cookies_list:
                            # Ghi vào imported_cookies.json của cả 2 target dirs
                            cookies_json_bytes = json.dumps(cookies_list, ensure_ascii=False, indent=2).encode("utf-8")
                            for tdir in target_dirs:
                                (tdir / "imported_cookies.json").write_bytes(cookies_json_bytes)
                            # Nạp qua manager.import_cookies
                            manager.import_cookies(new_p.id, cookies_list)

                        # Giải nén các file trong Default/ (Local Storage, IndexedDB, Session Storage)
                        # Bỏ qua file SQLite nhị phân Cookies cũ của máy B để tránh lỗi giải mã DPAPI
                        prefix_match = f"{p_folder}/Default/"
                        for item in namelist:
                            if item.startswith(prefix_match) and not item.endswith("/"):
                                rel_sub = item[len(prefix_match):]
                                if rel_sub.lower().startswith("network/cookies"):
                                    continue
                                content_bytes = zipf.read(item)
                                for tdir in target_dirs:
                                    dest_file = tdir / "Default" / rel_sub
                                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                                    dest_file.write_bytes(content_bytes)

                        created_profiles.append({"id": new_p.id, "name": new_p.name})
                        if account_email:
                            existing_emails.add(account_email)
                    except Exception as ex:
                        errors.append(f"{p_folder}: {str(ex)}")
    finally:
        try: temp_zip.unlink(missing_ok=True)
        except Exception: pass

    return {
        "ok": True,
        "count": len(created_profiles),
        "profiles": created_profiles,
        "errors": errors
    }


FREE_GEN_FIRST_WAIT_MS = 8000
FREE_GEN_RETRY_WAIT_MS = 20000
FREE_GEN_MANUAL_FIRST_WAIT_MS = 12000
FREE_GEN_NEGATIVE_GRACE_MS = 5000
FREE_GEN_OTHER_SETTLE_MS = 1000
FREE_GEN_OTHER_READ_MS = 3000
FREE_GEN_OTHER_GRACE_MS = 750
FREE_GEN_OTHER_NAVIGATION_MS = 8000
FREE_GEN_PAGE_SETTLE_MS = 2000
FREE_GEN_AUTO_FIRST_WAIT_MS = 12000
FREE_GEN_AUTO_RETRY_WAIT_MS = 25000
FREE_GEN_AUTO_SETTLE_MS = 3500
FREE_GEN_AUTO_NEGATIVE_GRACE_MS = 8000
# Give the Genjutsu editor time to finish loading its account allowance.
FREE_GEN_GENJUTSU_SETTLE_MS = 10000
FREE_GEN_GENJUTSU_NEGATIVE_GRACE_MS = 10000


def check_free_gen_full_flow(
    page, profile_id: str, timeout_ms: int = FREE_GEN_RETRY_WAIT_MS,
    fast_first_step_ms: int = FREE_GEN_FIRST_WAIT_MS,
    *, confirm_reload: bool = False, page_settle_ms: int = FREE_GEN_PAGE_SETTLE_MS,
    negative_grace_ms: int = FREE_GEN_NEGATIVE_GRACE_MS,
    compact_view: bool = False, steps: Optional[list[str]] = None,
) -> Optional[str]:
    """Lưu Free Gen đầu tiên tìm thấy, ưu tiên Genjutsu, Happy Wan rồi Kling."""
    HIGGSFIELD_VIP_URL = "https://higgsfield.ai/ai/video?model=genjutsu"
    enabled_steps = set(steps) if steps is not None else {'genjutsu', 'happywan', 'kling', 'genjutsu_final'}
    if not enabled_steps.intersection({'genjutsu', 'happywan', 'kling', 'genjutsu_final'}):
        return None
    if compact_view:
        # Reapply after each navigation/reload; do not change Chrome's saved zoom.
        script = """() => {
            if (location.hostname === 'higgsfield.ai') {
                const apply = () => { if (document.documentElement) document.documentElement.style.zoom = '67%'; };
                if (document.documentElement) apply();
                else document.addEventListener('DOMContentLoaded', apply, {once: true});
            }
        }"""
        page.add_init_script(f"({script})()")
        page.evaluate(script)
    # Shorten Genjutsu's settling and read budgets without changing the other models.
    genjutsu_settle_ms = max(page_settle_ms, FREE_GEN_GENJUTSU_SETTLE_MS) // 2
    genjutsu_grace_ms = max(negative_grace_ms, FREE_GEN_GENJUTSU_NEGATIVE_GRACE_MS) // 2
    genjutsu_first_wait_ms = max(1, max(fast_first_step_ms, max(negative_grace_ms, FREE_GEN_GENJUTSU_NEGATIVE_GRACE_MS) + 1000) // 2)
    genjutsu_retry_wait_ms = max(1, timeout_ms // 2)
    models = (
        (HIGGSFIELD_VIP_URL, ""),
        ("https://higgsfield.ai/ai/video?model=happy-wan", " happy-wan"),
        ("https://higgsfield.ai/ai/video?model=kling_4_5_preview", " kling_4_5_preview"),
    )

    class ModelRedirected(Exception):
        pass

    def _require_requested_model(url):
        from urllib.parse import parse_qs, urlsplit
        actual, expected = urlsplit(page.url), urlsplit(url)
        if (actual.scheme != "https" or actual.hostname != "higgsfield.ai"
                or actual.path.rstrip("/") != expected.path.rstrip("/")
                or parse_qs(actual.query).get("model") != parse_qs(expected.query).get("model")):
            raise ModelRedirected()

    live_profile = manager.get_profile(profile_id)
    if not live_profile:
        return None

    def _save_tag(val: str) -> Optional[str]:
        if hasattr(manager, "update_notes"):
            if not manager.update_notes(profile_id, val):
                return None
        else:
            live_profile.notes = val
            manager._save()
        return val

    def _eval_free_info(info, suffix=""):
        if not info:
            return None
        free_count = info.get("count")
        has_free = not info.get("disabled") and (free_count is None or free_count > 0)
        if not has_free:
            return None
        quality = info.get("quality") or read_quality(
            page, timeout_ms=FREE_GEN_OTHER_READ_MS if suffix else genjutsu_retry_wait_ms,
        ) or ""
        if free_count is not None and quality:
            tag = f"free gen {free_count} {quality}{suffix}"
        elif free_count is not None:
            tag = f"free gen {free_count}{suffix}"
        elif quality:
            tag = f"free gen {quality}{suffix}"
        else:
            tag = f"free gen{suffix}"
        return tag.strip()

    # Chờ trang ổn định trước khi kiểm tra Free Gen
    try:
        page.wait_for_load_state("domcontentloaded", timeout=4000)
    except Exception:
        pass

    incomplete = False
    for url, suffix in models:
        step = {'': 'genjutsu', ' happy-wan': 'happywan', ' kling_4_5_preview': 'kling'}[suffix]
        if step not in enabled_steps:
            continue
        is_genjutsu = url == HIGGSFIELD_VIP_URL
        settle_ms = genjutsu_settle_ms if is_genjutsu else FREE_GEN_OTHER_SETTLE_MS
        grace_ms = genjutsu_grace_ms if is_genjutsu else FREE_GEN_OTHER_GRACE_MS
        try:
            if page.url != url:
                if is_genjutsu:
                    navigate_higgsfield(page, url)
                else:
                    navigate_higgsfield(page, url, attempts=1, timeout_ms=FREE_GEN_OTHER_NAVIGATION_MS)
            page.wait_for_timeout(settle_ms)
            _require_requested_model(url)
            info = read_free_gens(
                page, timeout_ms=genjutsu_first_wait_ms if is_genjutsu else FREE_GEN_OTHER_READ_MS, enable=False,
                negative_grace_ms=grace_ms,
            )
            _require_requested_model(url)
            tag = _eval_free_info(info, suffix)
            if not tag and is_genjutsu:
                page.reload(wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(settle_ms)
                _require_requested_model(url)
                info = read_free_gens(
                    page, timeout_ms=genjutsu_retry_wait_ms, enable=False,
                    negative_grace_ms=grace_ms,
                )
                _require_requested_model(url)
                tag = _eval_free_info(info, suffix)
                if confirm_reload and not tag:
                    page.reload(wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(settle_ms)
                    _require_requested_model(url)
                    info = read_free_gens(
                        page, timeout_ms=genjutsu_retry_wait_ms, enable=False,
                        negative_grace_ms=grace_ms,
                    )
                    _require_requested_model(url)
                    tag = _eval_free_info(info, suffix)
        except ModelRedirected:
            print(f"[{profile_id}] Trang chuyển sang model hoặc trang khác, chưa kiểm tra được {url}.")
            from urllib.parse import urlsplit
            current = urlsplit(page.url)
            if _is_microsoft_auth_url(page.url) or (
                current.hostname == "higgsfield.ai"
                and (current.path.startswith("/auth/") or current.path == "/quiz")
            ):
                return None
            if is_genjutsu:
                return None
            incomplete = True
            continue
        except Exception as e:
            if is_genjutsu:
                print(f"[{profile_id}] Chưa kiểm tra xong Genjutsu, giữ tag hiện tại: {e}")
                return None
            from urllib.parse import urlsplit
            current = urlsplit(page.url)
            if _is_microsoft_auth_url(page.url) or (
                current.hostname == "higgsfield.ai"
                and (current.path.startswith("/auth/") or current.path == "/quiz")
            ):
                return None
            print(f"[{profile_id}] Chưa kiểm tra được {url}; tiếp tục model còn lại: {e}")
            incomplete = True
            continue
        if tag:
            try:
                _require_requested_model(url)
            except ModelRedirected:
                if is_genjutsu:
                    return None
                incomplete = True
                continue
            print(f"[{profile_id}] Đã nhận diện {tag}.")
            return _save_tag(tag)

    # Check Genjutsu once more after the other models before saving a negative.
    if 'genjutsu_final' not in enabled_steps:
        return _save_tag("không free") if not incomplete else None
    try:
        if page.url != HIGGSFIELD_VIP_URL:
            navigate_higgsfield(page, HIGGSFIELD_VIP_URL)
        page.wait_for_timeout(genjutsu_settle_ms)
        _require_requested_model(HIGGSFIELD_VIP_URL)
        info = read_free_gens(
            page, timeout_ms=genjutsu_retry_wait_ms, enable=False,
            negative_grace_ms=genjutsu_grace_ms,
        )
        _require_requested_model(HIGGSFIELD_VIP_URL)
        tag = _eval_free_info(info)
        _require_requested_model(HIGGSFIELD_VIP_URL)
    except Exception as e:
        print(f"[{profile_id}] Chưa kiểm tra lại được Genjutsu, giữ tag hiện tại: {e}")
        return None
    if tag:
        return _save_tag(tag)
    if incomplete:
        print(f"[{profile_id}] Genjutsu không thấy Free Gen; một số model phụ chưa kiểm tra được, gắn không free.")
    return _save_tag("không free")


@router.post("/api/profiles/{profile_id}/auto-signup")
def auto_signup_endpoint(profile_id: str, keep_open: bool = False, generate_ip: bool = False, generate_hma: bool = False, hma_region: str = "europe", engine: str = "chrome", manual_open: bool = False, j2_pool_key_id: Optional[str] = None, check_free_gen_compact: bool = False, check_free_gen_steps: Optional[list[str]] = None):
    from app.services import j2proxy
    try:
        reservation = j2proxy.reserve_pool_launch(profile_id, j2_pool_key_id)
    except j2proxy.J2ProxyError as error:
        _j2_error(error)
    try:
        return _auto_signup_endpoint(profile_id, keep_open, generate_ip, generate_hma,
                                     hma_region, engine, manual_open, j2_pool_key_id, check_free_gen_compact, check_free_gen_steps)
    finally:
        j2proxy.release_pool_launch(reservation)


def _auto_signup_endpoint(profile_id: str, keep_open: bool = False, generate_ip: bool = False, generate_hma: bool = False, hma_region: str = "europe", engine: str = "chrome", manual_open: bool = False, j2_pool_key_id: Optional[str] = None, check_free_gen_compact: bool = False, check_free_gen_steps: Optional[list[str]] = None):
    import threading
    from pathlib import Path

    profile = manager.get_profile(profile_id)
    if not profile: raise HTTPException(404, "Profile not found")
    from app.services import j2proxy
    try:
        profile, j2_enabled = (j2proxy.profile_for_launch(profile, j2_pool_key_id)
                               if j2_pool_key_id else j2proxy.profile_for_launch(profile))
    except j2proxy.J2ProxyError as error:
        _j2_error(error)
    if j2_enabled:
        generate_ip = False
        generate_hma = False
    _clear_stale_signup_state(profile_id)
    from app.browser import profile_debug_ports, profile_runtime_dir
    signup_runner = None

    # Register the worker before allowing cleanup to inspect this profile.
    with profile_lock(profile_id), _signup_lock:
        runtime_dir = profile_runtime_dir(profile, engine)
        manual_pid = _manual_open_sessions.get(profile_id)
        if manual_pid is not None:
            # Protect only this manually opened runner, not a later new session.
            if list_running().get(profile_id) == manual_pid:
                manual_open = True
                keep_open = True
            else:
                _manual_open_sessions.pop(profile_id, None)
        if profile_id in _running_signups:
            # A click on Tạo acc + login may arrive while the automatic login
            # started by /launch is already running. Apply its close preference
            # to that worker instead of discarding the new request.
            options = _signup_options.get(profile_id)
            if options is not None:
                options["manual_open"] = options.get("manual_open", False) or manual_open
                options["keep_open"] = keep_open or options["manual_open"]
                if check_free_gen_steps is not None:
                    options["check_free_gen_steps"] = list(check_free_gen_steps)
            print(f"Bỏ qua: Auto signup cho profile {profile_id} đã đang chạy.")
            return {"ok": True, "message": "Auto Login đã đang chạy."}
        _running_signups.add(profile_id)
        from uuid import uuid4
        signup_options = {"keep_open": keep_open or manual_open, "manual_open": manual_open, "result_id": uuid4().hex, "check_free_gen_steps": check_free_gen_steps}
        _signup_options[profile_id] = signup_options
        _signup_last_results[profile_id] = signup_options

    try:
        ensure_profile_network_mode(profile, generate_ip=generate_ip, engine=engine)
        if not profile_debug_ports(runtime_dir):
            raise HTTPException(400, "Chưa thấy cổng kết nối Chrome (CDP)")
        # Bind this worker to the live runner while holding both locks so its
        # exit callback cannot miss the signup between validation and binding.
        with _signup_lock:
            with running_lock:
                signup_runner = running_browsers.get(profile_id)
                if signup_runner is None or signup_runner.poll() is not None:
                    _running_signups.discard(profile_id)
                    _signup_options.pop(profile_id, None)
                    raise HTTPException(400, "Chrome đã đóng. Hãy mở lại profile rồi thử lại.")
                _signup_runner_owners[profile_id] = signup_runner
    except RuntimeError as network_error:
        with _signup_lock:
            _signup_runner_owners.pop(profile_id, None)
            _running_signups.discard(profile_id)
            _signup_options.pop(profile_id, None)
        raise HTTPException(400, str(network_error)) from network_error
    except HTTPException:
        with _signup_lock:
            _signup_runner_owners.pop(profile_id, None)
            _running_signups.discard(profile_id)
            _signup_options.pop(profile_id, None)
        raise

    def run_auto_signup():
        nonlocal keep_open, signup_runner
        free_gen_tag = None
        login_state = None
        close_after_recovery_retries = False
        needs_manual_login = False
        password_submitted = False
        import random, time
        # --- Tối ưu: Stagger startup (giãn cách thời gian mở) để các luồng không tranh chấp tài nguyên và không spam API cùng 1 miligiây ---
        time.sleep(random.uniform(0.5, 3.5))
        
        try:
            if signup_runner is None or signup_runner.poll() is not None:
                raise RuntimeError("Chrome đã đóng; dừng Auto Login của profile.")
            from playwright.sync_api import sync_playwright
            with pw_lock:
                p = sync_playwright().start()
            if True:
                browser = None
                context = None
                # Thử connect nhiều lần để chờ browser khởi động xong (nếu bị gọi đồng thời với /launch)
                for attempt in range(10):
                    try:
                        for latest_port in profile_debug_ports(runtime_dir):
                            try:
                                browser = connect_profile_browser(p.chromium, f"http://127.0.0.1:{latest_port}")
                                context = browser.contexts[0]
                                break
                            except Exception as port_error:
                                print(f"Waiting for Chrome connection: {type(port_error).__name__}")
                        if context:
                            break
                        time.sleep(2)
                    except Exception as e:
                        print(f"Waiting for CDP port to be ready... ({e})")
                        import time
                        time.sleep(2)
                
                if not browser:
                    print("Auto signup: Không thể kết nối tới Chrome, vui lòng thử lại.")
                    try: p.stop()
                    except: pass
                    return

                install_upgrade_plan_guard(context)

                if generate_ip:
                    try:
                        from app.services.vpn_ip import connect_unique_vpn_ip
                        if generate_hma:
                            vpn_info = connect_unique_vpn_ip(context, profile_id, rotate_hma_first=True, hma_region=hma_region)
                        else:
                            vpn_info = connect_unique_vpn_ip(context, profile_id)
                        if not vpn_info or not vpn_info.get("ip"):
                            raise RuntimeError("Không lấy được IP hợp lệ từ VPN")
                        print(f"Sinh IP thanh cong: {vpn_info['ip']} ({vpn_info['country']})")
                    except Exception as vpn_error:
                        print(f"Sinh IP that bai, dung tao acc de tranh trung IP: {vpn_error}")
                        p_obj = manager.get_profile(profile_id)
                        if p_obj:
                            from app.services.vpn_ip import get_active_vpn
                            vpn_note = f"Lỗi VPN ({get_active_vpn()})"
                            if hasattr(manager, "update_notes"):
                                manager.update_notes(profile_id, vpn_note)
                            p_obj.notes = vpn_note
                            manager._save()
                        with _signup_lock:
                            signup_options["keep_open"] = False
                            signup_options["manual_open"] = False
                        try:
                            context.close()
                        except Exception:
                            pass
                        try:
                            p.stop()
                        except Exception:
                            pass
                        try:
                            close_profile(profile_id)
                        except Exception:
                            pass
                        return
                elif generate_hma:
                    try:
                        from app.services.hma_vpn import rotate_hma_random_country
                        hma_info = rotate_hma_random_country(region=hma_region)
                        if not hma_info or not hma_info.get("ip"):
                            raise RuntimeError("Không lấy được IP hợp lệ từ HMA")
                        print(f"Sinh IP HMA thanh cong: {hma_info.get('ip')} ({hma_info.get('country')})")
                    except Exception as hma_error:
                        print(f"Sinh IP HMA that bai: {hma_error}")
                        p_obj = manager.get_profile(profile_id)
                        if p_obj:
                            if hasattr(manager, "update_notes"):
                                manager.update_notes(profile_id, "Lỗi HMA VPN")
                            p_obj.notes = "Lỗi HMA VPN"
                            manager._save()
                        with _signup_lock:
                            signup_options["keep_open"] = False
                            signup_options["manual_open"] = False
                        try:
                            context.close()
                        except Exception:
                            pass
                        try:
                            p.stop()
                        except Exception:
                            pass
                        try:
                            close_profile(profile_id)
                        except Exception:
                            pass
                        return
                    
                # Tìm tab đang ở trang higgsfield, nếu không có thì mở mới
                HIGGSFIELD_URL = "https://higgsfield.ai/ai/video?model=genjutsu"
                page = None
                try:
                    for pg in context.pages:
                        if not pg.is_closed() and ("higgsfield.ai" in pg.url or "login.microsoft" in pg.url or "login.live.com" in pg.url or "account.live.com" in pg.url):
                            page = pg
                            break
                    if not page:
                        # Thử dùng lại tab about:blank nếu có
                        for pg in context.pages:
                            if not pg.is_closed() and pg.url == "about:blank":
                                page = pg
                                break
                    if not page:
                        page = context.new_page()
                    
                    if page.url != HIGGSFIELD_URL:
                        # Preserve onboarding and Microsoft login already in progress.
                        from urllib.parse import urlsplit
                        current = urlsplit(page.url)
                        login_in_progress = (
                            current.hostname == "higgsfield.ai"
                            and (current.path == "/quiz" or current.path.startswith("/auth/"))
                        ) or current.hostname in ("login.microsoftonline.com", "login.live.com", "account.live.com")
                        if not login_in_progress:
                            navigate_higgsfield(page, HIGGSFIELD_URL)
                    
                    page.bring_to_front()
                    page.wait_for_timeout(2000)
                    

                    
                    if "higgsfield.ai/auth/sign-in" in page.url:
                        print("Phát hiện đang ở trang auth/sign-in, giữ nguyên để tiếp tục...")
                        # Bỏ qua redirect để bấm nút trực tiếp
                except Exception as e:
                    print(f"Lỗi khi lấy/tạo tab Higgsfield: {e}")
                    return
                
                # B1: Click nút Login hoặc Sign up (nếu đang ở trang chủ https://higgsfield.ai)
                # Higgsfield can take tens of seconds to finish its first
                # navigation on a slow connection.  A short timeout here
                # makes a still-loading page look like a broken login flow.
                video_login_timeout_ms = 45000
                initial_login_state = wait_video_login_state(page, timeout_ms=video_login_timeout_ms)
                ms_btn_visible = False
                try:
                    ms_btn_check = page.locator("button:has-text('Continue with Microsoft')")
                    if ms_btn_check.count() > 0 and ms_btn_check.first.is_visible(timeout=500):
                        ms_btn_visible = True
                except: pass

                def accept_cookie_notice():
                    try:
                        dialog = page.locator('div[role="dialog"][aria-label="cookieconsent"]')
                        accept = dialog.locator('a.cc-btn.cc-allow')
                        if not accept.is_visible(timeout=300):
                            return False
                        accept.scroll_into_view_if_needed(timeout=1000)
                        accept.click(timeout=2500, force=True)
                        try:
                            dialog.wait_for(state="hidden", timeout=3000)
                        except Exception:
                            clicked = page.evaluate("""() => {
                                const button = document.querySelector(
                                    'div[role="dialog"][aria-label="cookieconsent"] a.cc-btn.cc-allow'
                                );
                                if (!button) return false;
                                HTMLElement.prototype.click.call(button);
                                return true;
                            }""")
                            if not clicked:
                                return False
                            dialog.wait_for(state="hidden", timeout=3000)
                        print("Accepted cookies with the Accept All Cookies button")
                        return True
                    except Exception as cookie_error:
                        print(f"Cookie consent click failed: {cookie_error}")
                        return False

                def set_watchdog_note(note):
                    try:
                        if hasattr(manager, "update_notes"):
                            manager.update_notes(profile_id, note)
                        live_profile = manager.get_profile(profile_id)
                        if live_profile and live_profile.notes != note:
                            live_profile.notes = note
                            manager._save()
                    except Exception:
                        pass

                def leave_chrome_for_manual_login(reason):
                    nonlocal needs_manual_login
                    needs_manual_login = True
                    set_watchdog_note("⚠️ Cần đăng nhập thủ công")
                    with _signup_lock:
                        leave_open = signup_options.get("keep_open", False) or signup_options.get("manual_open", False)
                    action = "Giữ Chrome mở để đăng nhập thủ công" if leave_open else "Đóng Chrome sau khi dừng tự động"
                    print(f"{reason}. {action}.")

                # A slow Higgsfield response is common during startup.  Do not
                # treat the first missing sign-in button as a terminal failure.
                # The click can also open the Microsoft flow in a new tab, so
                # inspect every page in the context while waiting.
                login_entry_ready = (
                    initial_login_state is True
                    or ms_btn_visible
                    or has_higgsfield_login_dialog(page)
                    or "auth/sign-in" in page.url
                    or _is_higgsfield_sso_callback(page.url)
                    or "higgsfield.ai/quiz" in page.url
                    or _is_microsoft_auth_url(page.url)
                )
                if not login_entry_ready:
                    max_login_entry_retries = 5
                    verification_attempted = False
                    for login_attempt in range(1, max_login_entry_retries + 1):
                        if _handle_login_verification(page):
                            verification_attempted = True
                            page.wait_for_timeout(1000)
                            continue
                        skip_reload = verification_attempted
                        verification_attempted = False
                        if login_attempt > 1 and not skip_reload:
                            print(
                                f"Login entry chưa sẵn sàng; tải lại và thử lại "
                                f"({login_attempt}/{max_login_entry_retries})"
                            )
                            try:
                                page.reload(wait_until="domcontentloaded", timeout=30000)
                            except Exception as reload_error:
                                print(f"Không tải lại được trang đăng nhập: {type(reload_error).__name__}")
                            page.wait_for_timeout(3000)

                        # Follow a popup/new tab created by Get started or
                        # Login.  The old homepage may remain open while the
                        # actual sign-in page is loading in the new tab.
                        for candidate in reversed(context.pages):
                            if candidate.is_closed():
                                continue
                            try:
                                candidate_url = candidate.url.lower()
                                candidate_has_signin = (
                                    _is_microsoft_auth_url(candidate_url)
                                    or "higgsfield.ai/auth" in candidate_url
                                    or "higgsfield.ai/quiz" in candidate_url
                                    or candidate.locator(
                                        'button:has-text("Continue with Microsoft"):visible'
                                    ).count() > 0
                                )
                                if candidate_has_signin:
                                    page = candidate
                                    page.bring_to_front()
                                    break
                            except Exception:
                                continue

                        # The sign-in popup may already be present even when
                        # the navigation buttons are not.  Check it on every
                        # retry so we do not reload away a usable popup.
                        try:
                            if has_higgsfield_login_dialog(page):
                                login_entry_ready = True
                                break
                            microsoft_option = page.locator(
                                'button:has-text("Continue with Microsoft"):visible'
                            )
                            if microsoft_option.count() and microsoft_option.first.is_visible(timeout=300):
                                ms_btn_visible = True
                                login_entry_ready = True
                                break
                        except Exception:
                            pass

                        accept_cookie_notice()
                        for selector, label in (
                            (".hfnav-auth-login", "Login"),
                            (".hfnav-auth-signup", "Sign up"),
                            (VIDEO_GET_STARTED, "Get started"),
                        ):
                            try:
                                auth_button = page.locator(selector).first
                                if not auth_button.is_visible(timeout=500):
                                    continue
                                auth_button.scroll_into_view_if_needed(timeout=1000)
                                auth_button.click(timeout=2500, force=True)
                                print(f"Clicked visible {label} button")
                            except Exception as auth_error:
                                print(f"Could not click {label} button: {auth_error}")
                                continue

                            for _ in range(40):
                                # Re-check newly opened tabs on every poll;
                                # navigation may complete after the click.
                                for candidate in reversed(context.pages):
                                    if candidate.is_closed():
                                        continue
                                    try:
                                        candidate_url = candidate.url.lower()
                                        candidate_has_signin = (
                                            _is_microsoft_auth_url(candidate_url)
                                            or "higgsfield.ai/auth" in candidate_url
                                            or "higgsfield.ai/quiz" in candidate_url
                                            or candidate.locator(
                                                'button:has-text("Continue with Microsoft"):visible'
                                            ).count() > 0
                                        )
                                        if candidate_has_signin:
                                            page = candidate
                                            page.bring_to_front()
                                            break
                                    except Exception:
                                        continue
                                try:
                                    if has_higgsfield_login_dialog(page):
                                        login_entry_ready = True
                                        break
                                    microsoft_option = page.locator(
                                        'button:has-text("Continue with Microsoft"):visible'
                                    )
                                    if microsoft_option.count() and microsoft_option.first.is_visible(timeout=300):
                                        ms_btn_visible = True
                                        break
                                except Exception:
                                    pass
                                if (_is_microsoft_auth_url(page.url) or _is_higgsfield_sso_callback(page.url)
                                        or "higgsfield.ai/quiz" in page.url):
                                    break
                                page.wait_for_timeout(500)
                            if (login_entry_ready or ms_btn_visible or _is_microsoft_auth_url(page.url)
                                    or _is_higgsfield_sso_callback(page.url) or "higgsfield.ai/quiz" in page.url):
                                break
                            print(f"{label} did not open Microsoft sign-in; trying the other button.")
                            accept_cookie_notice()

                        login_entry_ready = (
                            login_entry_ready or ms_btn_visible
                            or "auth/sign-in" in page.url
                            or _is_higgsfield_sso_callback(page.url)
                            or "higgsfield.ai/quiz" in page.url
                            or _is_microsoft_auth_url(page.url)
                        )
                        if login_entry_ready:
                            break

                    if not login_entry_ready:
                        reason = (
                            "Login entry did not reach sign-in sau "
                            f"{max_login_entry_retries} lần thử"
                        )
                        leave_chrome_for_manual_login(
                            f"{reason}; trang có thể vẫn đang tải"
                        )
                        return
                
                # B2: Đợi popup "Welcome to Higgsfield" xuất hiện hoặc phát hiện đã login
                already_logged_in = initial_login_state is True
                try:
                    for _ in range(15):
                        if already_logged_in:
                            break
                        if _is_higgsfield_sso_callback(page.url):
                            break
                        if "quiz" in page.url:
                            print("Đã phát hiện URL login sẵn (quiz), bỏ qua chờ popup!")
                            already_logged_in = True
                            break
                        # Check for logged-in indicators
                        if video_login_state(page) is True:
                            print("Đã phát hiện avatar/free gens, đã login sẵn!")
                            already_logged_in = True
                            break
                        if page.locator('button:has-text("Continue with Microsoft"):visible').count() > 0:
                            break
                        if has_higgsfield_login_dialog(page):
                            break
                        if _is_microsoft_auth_url(page.url):
                            print("Đã phát hiện trang Microsoft sign-in, bỏ qua chờ popup!")
                            break
                        wel_loc = page.locator("text=Welcome to Higgsfield")
                        if wel_loc.count() > 0 and wel_loc.first.is_visible():
                            print("Welcome to Higgsfield popup appeared!")
                            break
                        page.wait_for_timeout(1000)
                except Exception as e:
                    print(f"Lỗi chờ popup: {e}")
                
                page.wait_for_timeout(1000)

                def stop_for_manual_step():
                    if has_security_info_confirmation(page):
                        if click_microsoft_looks_good(page):
                            print("Watchdog: clicked Microsoft security information confirmation")
                            page.wait_for_timeout(1000)
                        else:
                            print("Watchdog: could not click Microsoft security information confirmation; will retry")
                        return False
                    if not has_microsoft_password_lockout(page):
                        return False
                    set_watchdog_note(MICROSOFT_PASSWORD_LOCKOUT_NOTE)
                    print(MICROSOFT_PASSWORD_LOCKOUT_MESSAGE)
                    if signup_options.get("manual_open"):
                        try:
                            page.bring_to_front()
                        except Exception:
                            pass
                    return True

                ms_email = None
                ms_password = None
                recovery_email = None
                recovery_password = None
                is_v2_account = False
                ms_acc_file = account_file(profile)
                if ms_acc_file.exists():
                    try:
                        raw_acc = ms_acc_file.read_text(encoding="utf-8").strip()
                        ms_account = parse_microsoft_account(raw_acc)
                        if ms_account:
                            ms_email = ms_account.email
                            ms_password = ms_account.password
                            recovery_email = ms_account.recovery_email or None
                            recovery_password = ms_account.recovery_password or None
                            is_v2_account = ms_account.is_v2
                            print(f"Loaded MS account: {ms_email}")
                            if ms_account.is_v2:
                                print("Detected MS account V2 with recovery mailbox")
                    except Exception as e:
                        print(f"Error reading ms_account.txt: {e}")
                
                if not already_logged_in:
                    # B3: Click "Continue with Microsoft" nếu chưa chuyển sang Microsoft
                    if not _is_microsoft_auth_url(page.url) and not _is_higgsfield_sso_callback(page.url):
                        try:
                            accept_cookie_notice()
                            consent_checked = _check_higgsfield_signup_consent(page)
                            if consent_checked is False:
                                raise RuntimeError("Could not check the signup Terms of Use consent")
                            if consent_checked is True:
                                print("Checked Higgsfield signup consent")
                            fallback_status = 'not_ready'
                            for _ in range(15):
                                if _is_microsoft_auth_url(page.url) or _is_higgsfield_sso_callback(page.url):
                                    break
                                if _handle_login_verification(page):
                                    page.wait_for_timeout(1000)
                                    continue
                                ms_btn = page.locator('button:has-text("Continue with Microsoft"):visible').first
                                if ms_btn.is_visible(timeout=500):
                                    ms_btn.scroll_into_view_if_needed(timeout=1000)
                                    ms_btn.click(timeout=3000, force=True)
                                    print("Clicked 'Continue with Microsoft'!")
                                    break
                                if _is_microsoft_auth_url(page.url):
                                    break
                                fallback_status = start_higgsfield_microsoft_fallback(page)
                                if fallback_status == 'started':
                                    print("Đã mở đăng nhập Microsoft bằng phiên hiện tại.")
                                    break
                                page.wait_for_timeout(1000)
                            else:
                                raise RuntimeError(f"Không mở được Microsoft (trạng thái: {fallback_status})")
                        except Exception as e:
                            if not _is_microsoft_auth_url(page.url) and not _is_higgsfield_sso_callback(page.url):
                                leave_chrome_for_manual_login(f"Login entry did not reach Microsoft sign-in: {e}")
                                return
                    else:
                        print("Trang đang ở Microsoft sign-in hoặc SSO callback, tiếp tục đăng nhập...")
                    
                    # Đợi chuyển sang trang login.microsoftonline.com / login.live.com hoặc đợi đến khi avatar xuất hiện
                    try:
                        for _ in range(30):
                            if _is_microsoft_auth_url(page.url) or _is_higgsfield_sso_callback(page.url):
                                break
                            if "higgsfield.ai/quiz" in page.url:
                                break
                            if page.locator('button[aria-haspopup="menu"]:has(img.rounded-full)').is_visible():
                                break
                            page.wait_for_timeout(500)
                    except: pass
                    print("Đã kiểm tra chuyển hướng đăng nhập.")

                    from urllib.parse import urlsplit
                    auth_url = urlsplit(page.url)
                    auth_transitioned = (
                        auth_url.hostname in {
                            "login.microsoftonline.com", "login.microsoft.com",
                            "login.live.com", "account.live.com",
                        }
                        or (
                            auth_url.hostname == "higgsfield.ai"
                            and (
                                auth_url.path == "/quiz"
                                or auth_url.path.startswith("/auth/")
                                or auth_url.path == "/auth/sign-in"
                            )
                        )
                    )
                    if not already_logged_in and not auth_transitioned:
                        leave_chrome_for_manual_login("Login chưa chuyển khỏi trang hiện tại")
                        return
                    
                    if ms_email and ms_password:
                        page.wait_for_timeout(500)
                        if stop_for_manual_step():
                            return
                        print("Đang xử lý trang đăng nhập Microsoft.")
                        
                        # Kiểm tra ngay xem có nút "Use your password" / "Sử dụng mật khẩu" không
                        try:
                            if click_use_password(page):
                                print("Đã tự động bấm 'Use your password' ngay khi mở trang đăng nhập!")
                                page.wait_for_timeout(1000)
                        except Exception as e:
                            print(f"Initial use password click check error: {e}")

                        # Điền email vào ô input
                        try:
                            import time
                            if "fido" in page.url: 
                                raise ValueError("Stuck on fido protection page")
                            if page.url.startswith("https://higgsfield.ai") and not page.locator('button:has-text("Continue with Microsoft")').is_visible():
                                raise ValueError("Already logged in or stuck on protection page, skipping email")
                            
                            # Đợi input xuất hiện hoặc nút Sử dụng mật khẩu xuất hiện
                            email_found = False
                            for _ in range(20):
                                try:
                                    if has_microsoft_code_entry(page) or has_microsoft_password_unavailable(page):
                                        break
                                    # Kiểm tra xem có nút "Sử dụng mật khẩu của bạn" không
                                    if click_use_password(page):
                                        print("Bỏ qua chờ nhập email vì đã bấm nút Sử dụng mật khẩu")
                                        raise ValueError("Thấy nút sử dụng mật khẩu")
                                        
                                    if page.locator('#i0116:not([type="hidden"])').is_visible():
                                        email_found = True
                                        break
                                except Exception as e:
                                    if "Thấy nút sử dụng mật khẩu" in str(e):
                                        raise e
                                page.wait_for_timeout(500)
                                
                            if not email_found:
                                raise ValueError("Không thấy ô nhập email")
                            
                            email_input = page.locator('#i0116:not([type="hidden"])').first
                            filled = type_like_human(email_input, ms_email)
                            
                            page.wait_for_timeout(800)
                            print(f"Filled email by keyboard | success={filled}")
                            
                            # Click nút Tiếp theo / Next bằng JS - thử cả 2 kiểu button MS cũ và mới
                            clicked = page.evaluate("""() => {
                                // Trang cũ: input#idSIButton9
                                const btn1 = document.getElementById('idSIButton9');
                                if (btn1) { btn1.click(); return 'idSIButton9'; }
                                // Trang mới Fluent UI: button[data-testid=primaryButton]
                                const btn2 = document.querySelector('button[data-testid="primaryButton"]');
                                if (btn2) { btn2.click(); return 'primaryButton'; }
                                // Fallback: bất kỳ nút submit
                                const btn3 = document.querySelector('button[type="submit"], input[type="submit"]');
                                if (btn3) { btn3.click(); return 'submit'; }
                                return null;
                            }""")
                            print(f"Clicked Next after email via: {clicked}")
                            if not is_v2_account:
                                page.wait_for_timeout(3000)
                            
                        except Exception as e:
                            print(f"Error filling email: {e}")
                        
                        # Microsoft Fluent UI có thể đi qua trang "Verify your
                        # email" trước khi hiện danh sách phương thức. Ở
                        # trang này phải chọn "Other ways to sign in", rồi
                        # chọn "Use your password" ở trang kế tiếp.
                        try:
                            password_deadline = time.monotonic() + 12
                            while time.monotonic() < password_deadline:
                                if page.url.startswith("https://higgsfield.ai") or "fido" in page.url:
                                    break
                                if has_microsoft_code_entry(page) or has_microsoft_password_unavailable(page):
                                    break
                                try:
                                    password_visible = page.locator(
                                        'input[type="password"]:visible, #i0118:visible, '
                                        'input[name="passwd"]:visible, #passwordEntry:visible'
                                    ).count() > 0
                                except Exception:
                                    password_visible = False
                                if password_visible:
                                    break
                                if click_other_ways_to_sign_in(page):
                                    print("Watchdog: clicked 'Other ways to sign in' after email")
                                    page.wait_for_timeout(900)
                                    continue
                                if click_use_password(page):
                                    print("Watchdog: clicked 'Use your password' after email")
                                    page.wait_for_timeout(900)
                                    continue
                                page.wait_for_timeout(300)
                        except Exception as e:
                            print(f"Error advancing Microsoft sign-in method: {e}")
                            pass
                            
                        # Điền mật khẩu
                        try:
                            if "fido" in page.url: 
                                raise ValueError("Stuck on fido protection page")
                            if page.url.startswith("https://higgsfield.ai") and not page.locator('button:has-text("Continue with Microsoft")').is_visible():
                                raise ValueError("Already logged in or stuck on protection page, skipping password")
                            
                            # Đợi ô password xuất hiện (poll click_use_password liên tục nếu chưa thấy ô nhập mật khẩu)
                            password_deadline = time.monotonic() + 10
                            password_ready = False
                            while time.monotonic() < password_deadline:
                                if stop_for_manual_step():
                                    return
                                if has_microsoft_password_unavailable(page) or has_microsoft_code_entry(page):
                                    break
                                if page.locator('input[type="password"]:visible, #i0118:visible, input[name="passwd"]:visible, #passwordEntry:visible').count() > 0:
                                    password_ready = True
                                    break
                                try:
                                    if click_use_password(page):
                                        print("Clicked 'Use your password' while waiting for password input")
                                except Exception:
                                    pass
                                page.wait_for_timeout(200)
                            
                            if not password_ready:
                                raise ValueError("Password form did not appear within 10s")
                            
                            password_input = page.locator(
                                '#i0118:visible, input[name="passwd"]:visible, '
                                'input[type="password"]:not(.moveOffScreen):visible, #passwordEntry:visible'
                            ).first
                            filled_pwd = type_like_human(password_input, ms_password)
                            
                            page.wait_for_timeout(800)
                            if stop_for_manual_step():
                                return
                            print(f"Filled password by keyboard | success={filled_pwd}")
                            if not filled_pwd:
                                raise ValueError("Password was not filled; continue with watchdog")
                            
                            # Click Sign in bằng JS - thử cả 2 kiểu button MS cũ và mới
                            clicked_signin = page.evaluate("""() => {
                                // Trang cũ: input#idSIButton9
                                const btn1 = document.getElementById('idSIButton9');
                                if (btn1) { btn1.click(); return 'idSIButton9'; }
                                // Trang mới Fluent UI: button[data-testid=primaryButton]
                                const btn2 = document.querySelector('button[data-testid="primaryButton"]');
                                if (btn2) { btn2.click(); return 'primaryButton'; }
                                // Fallback
                                const btn3 = document.querySelector('button[type="submit"], input[type="submit"]');
                                if (btn3) { btn3.click(); return 'submit'; }
                                return null;
                            }""")
                            print(f"Clicked Sign in after password via: {clicked_signin}")
                            password_submitted = True
                            page.wait_for_timeout(4000)
                        except Exception as e:
                            print(f"Error filling password: {e}")
                        if stop_for_manual_step():
                            return
                        
                        # === TinyHost API Helpers ===
                        import urllib.request, json as json_mod, re as re_mod, string, random as random_mod
                        
                        def tinyhost_get_random_domain():
                            """Lấy domain ngẫu nhiên từ TinyHost API"""
                            for _ in range(3):
                                try:
                                    req = urllib.request.Request("https://tinyhost.shop/api/random-domains/?limit=10")
                                    with urllib.request.urlopen(req, timeout=10) as resp:
                                        data = json_mod.loads(resp.read().decode())
                                        domains = data.get("domains", [])
                                        if domains:
                                            return random_mod.choice(domains)
                                except Exception as e:
                                    import time
                                    time.sleep(1.5)
                            return "spacezin.space"  # fallback domain
                        
                        def tinyhost_check_inbox(domain, user, keyword="Mã bảo mật"):
                            """Poll inbox tìm email chứa keyword"""
                            try:
                                url = f"https://tinyhost.shop/api/email/{domain}/{user}/?limit=20"
                                req = urllib.request.Request(url)
                                with urllib.request.urlopen(req, timeout=10) as resp:
                                    data = json_mod.loads(resp.read().decode())
                                    emails = data.get("emails", [])
                                    for em in emails:
                                        subj = em.get("subject", "") or ""
                                        body = em.get("body", "") or ""
                                        if keyword.lower() in subj.lower() or keyword.lower() in body.lower() or "microsoft" in subj.lower():
                                            return em
                            except Exception as e:
                                pass
                            return None
                        
                        def extract_otp_code(text):
                            """Trích xuất mã OTP 6 chữ số từ body email"""
                            m = re_mod.search(r'[Mm]ã bảo mật[:\s]+(\d{6})', text)
                            if m: return m.group(1)
                            m = re_mod.search(r'security code[:\s]+(\d{6})', text, re_mod.IGNORECASE)
                            if m: return m.group(1)
                            codes = re_mod.findall(r'\b(\d{6})\b', text)
                            if codes: return codes[0]
                            return None
                    else:
                        print("Không có thông tin tài khoản MS. Vui lòng bấm nút \'Dán mail\' để thêm tài khoản trước!")
                else:
                    print("Đã đăng nhập sẵn, bỏ qua các bước đăng nhập Microsoft.")
                    
                # === Vòng lặp toàn cầu xử lý các trang sau khi đăng nhập (Quiz, Yes/Accept, FIDO, Turnstile) ===
                print("Handling post-login popups...")
                quiz_state = {}
                from app.services.signup_stall import SignupStallTracker
                stall_tracker = SignupStallTracker()
                quiz_retried_steps = set()
                def close_after_stall():
                    nonlocal keep_open
                    if not signup_options.get("manual_open"):
                        keep_open = False
                        with _signup_lock:
                            signup_options["keep_open"] = False
                captcha_active = False
                keep_open_before_captcha = keep_open
                callback_reloads = 0
                last_sso_visual_attempt = 0.0
                watchdog_state = ""
                watchdog_state_since = time.monotonic()
                recovery_known_uids = set()
                recovery_baseline_ready = False
                recovery_code_requested = False
                recovery_last_poll = 0.0
                recovery_api_denied = False
                recovery_last_web_code = ""
                use_password_last_click = 0.0
                rejected_recovery_codes = set()
                # Close only after the fifth visible wrong-code error.  The
                # first four errors still get a fresh mailbox code and a
                # normal retry.
                max_recovery_retries = 4
                recovery_restart_attempts = 0
                recovery_back_attempts = None
                recovery_latest_retry_attempted = False
                wrong_code_error_count = 0
                wrong_code_error_active = False
                original_profile_note = getattr(profile, "notes", "") or ""
                passkey_intro_advanced = False
                passkey_keep_open_before = None
                unavailable_recovery_clicked = False
                unavailable_keep_open_before = None
                unavailable_last_attempt = 0.0
                unavailable_baseline_attempted = False
                microsoft_identifier_attempts = 0

                def restore_watchdog_note():
                    try:
                        live_profile = manager.get_profile(profile_id)
                        if live_profile and (live_profile.notes or "").startswith("⚠️ Xác minh"):
                            if hasattr(manager, "update_notes"):
                                manager.update_notes(profile_id, original_profile_note)
                            live_profile.notes = original_profile_note
                            manager._save()
                    except Exception:
                        pass

                def wait_for_security_key_resolution():
                    nonlocal keep_open
                    _dismiss_microsoft_security_key_challenge(page)
                    if _click_microsoft_kmsi_yes(page):
                        print("Watchdog: Đã bấm 'Yes' tại trang Stay signed in sau khi tắt Security Key!")
                        return True
                    if signup_options.get("manual_open"):
                        keep_open = True
                    set_watchdog_note("⚠️ Xác minh bảo mật Microsoft")
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
                    print("Microsoft yêu cầu xác nhận Security Key/Passkey; thử đóng và tiếp tục...")
                    resolved = _wait_for_microsoft_security_key_resolution(page, max_wait_sec=4)
                    restore_watchdog_note()
                    if _click_microsoft_kmsi_yes(page):
                        print("Watchdog: Đã bấm 'Yes' tại trang Stay signed in!")
                    return True

                def handle_microsoft_credentials():
                    """Handle V1 login and V2 recovery-email verification forms."""
                    nonlocal recovery_known_uids, recovery_baseline_ready
                    nonlocal recovery_code_requested, recovery_last_poll
                    nonlocal recovery_api_denied, recovery_last_web_code, keep_open
                    nonlocal use_password_last_click, recovery_restart_attempts, recovery_back_attempts
                    nonlocal recovery_latest_retry_attempted
                    nonlocal wrong_code_error_count, wrong_code_error_active
                    nonlocal password_submitted
                    nonlocal close_after_recovery_retries
                    nonlocal unavailable_recovery_clicked
                    nonlocal unavailable_keep_open_before
                    nonlocal unavailable_last_attempt, unavailable_baseline_attempted
                    nonlocal microsoft_identifier_attempts
                    if not ms_email or not ms_password:
                        return False
                    try:
                        current_url = page.url.lower()
                        from urllib.parse import urlsplit
                        microsoft_host = urlsplit(current_url).hostname
                        allowed_hosts = {"login.live.com", "login.microsoftonline.com", "login.microsoft.com"}
                        if is_v2_account:
                            allowed_hosts.add("account.live.com")
                        if microsoft_host not in allowed_hosts:
                            return False

                        try:
                            body_lower = page.locator("body").inner_text(timeout=1000).lower()
                        except Exception:
                            body_lower = ""

                        def first_visible(selector):
                            candidates = page.locator(selector)
                            for candidate_index in range(candidates.count()):
                                candidate = candidates.nth(candidate_index)
                                try:
                                    if candidate.is_visible(timeout=200):
                                        return candidate
                                except Exception:
                                    pass
                            return None

                        # Handle the standard Microsoft sign-in form before
                        # probing the recovery mailbox; the latter may block.
                        identifier = first_visible(
                            '#i0116:not([type="hidden"]), input[name="loginfmt"], '
                            'input[autocomplete="username"]'
                        )
                        password_visible = first_visible(
                            '#i0118, input[name="passwd"], #passwordEntry, input[type="password"]'
                        )
                        if identifier is not None and password_visible is None and not any(
                            text in body_lower for text in (
                                "verify your email", "xác minh email", "enter the code",
                                "enter your code", "nhập mã", "alternate email",
                            )
                        ) and not has_microsoft_code_entry(page):
                            if microsoft_identifier_attempts >= 3:
                                leave_chrome_for_manual_login("Microsoft chưa chuyển bước sau 3 lần nhập email")
                                return True
                            if identifier.input_value().strip().lower() != ms_email.strip().lower():
                                type_like_human(identifier, ms_email, timeout=3000, delay=35)
                            next_button = first_visible(
                                '#idSIButton9, button[data-testid="primaryButton"], '
                                'button[type="submit"], input[type="submit"]'
                            )
                            if next_button is not None and next_button.is_enabled():
                                next_button.click(timeout=3000)
                            else:
                                identifier.press("Enter")
                            microsoft_identifier_attempts += 1
                            print("Watchdog: đã nhập email Microsoft và bấm Next")
                            page.wait_for_timeout(1500)
                            return True
                        microsoft_identifier_attempts = 0

                        def otp_rejected():
                            error = first_visible('#iVerifyCodeError') or first_visible(
                                '.alert-error, [role="alert"], .fui-Field__validationMessage, [id$="__validationMessage"]'
                            )
                            if error is None:
                                return False
                            try:
                                message = error.inner_text(timeout=500).lower().replace("’", "'")
                            except Exception:
                                return False
                            return any(text in message for text in (
                                "didn't work", "did not work", "invalid code", "code has expired",
                                "wrong code", "send yourself a new code", "code is incorrect",
                                "không hoạt động", "hết hạn", "không đúng",
                            ))

                        def note_wrong_code_error():
                            """Count each newly displayed Microsoft wrong-code error once."""
                            nonlocal wrong_code_error_count, wrong_code_error_active
                            nonlocal close_after_recovery_retries
                            visible = otp_rejected()
                            if not visible:
                                wrong_code_error_active = False
                                return False
                            if not wrong_code_error_active:
                                wrong_code_error_count += 1
                                wrong_code_error_active = True
                                print(
                                    f"Watchdog: phát hiện lỗi mã Microsoft "
                                    f"({wrong_code_error_count}/5)"
                                )
                            if wrong_code_error_count > max_recovery_retries:
                                close_after_recovery_retries = True
                                set_watchdog_note(
                                    "⚠️ Xác minh Microsoft: mã sai quá 4 lần"
                                )
                                print(
                                    "Watchdog: lỗi mã Microsoft xuất hiện quá 4 lần; "
                                    "đóng Chrome và dừng job"
                                )
                                return True
                            return False

                        if note_wrong_code_error():
                            return True

                        if has_microsoft_password_unavailable(page):
                            # Keep the password error visible until the matching
                            # recovery option is selected or the user intervenes.
                            if unavailable_keep_open_before is None:
                                unavailable_keep_open_before = keep_open
                            keep_open = True
                            now = time.monotonic()
                            if recovery_email and (unavailable_last_attempt == 0.0 or now - unavailable_last_attempt >= 2):
                                unavailable_last_attempt = now

                                def prepare_recovery_mailbox():
                                    nonlocal recovery_known_uids, recovery_baseline_ready
                                    nonlocal recovery_api_denied, unavailable_baseline_attempted
                                    if (unavailable_baseline_attempted or recovery_baseline_ready
                                            or recovery_api_denied or not recovery_password
                                            or recovery_email.lower().endswith("@fviainboxes.com")):
                                        return
                                    unavailable_baseline_attempted = True
                                    try:
                                        recovery_known_uids, _ = fetch_roundcube_messages(
                                            recovery_email, recovery_password, timeout=5
                                        )
                                        recovery_baseline_ready = True
                                    except MailboxAccessDenied:
                                        recovery_api_denied = True
                                        recovery_baseline_ready = False
                                    except Exception as error:
                                        print(f"Recovery mailbox baseline error: {type(error).__name__}")

                                if click_recovery_email_tile(
                                    page, recovery_email, before_click=prepare_recovery_mailbox,
                                    require_unique=True,
                                ):
                                    unavailable_recovery_clicked = True
                                    recovery_code_requested = False
                                    recovery_last_poll = 0.0
                                    recovery_last_web_code = ""
                                    recovery_latest_retry_attempted = False
                                    print("Watchdog: selected recovery email after password sign-in became unavailable")
                                    return True
                            if not unavailable_recovery_clicked:
                                set_watchdog_note("⚠️ Xác minh Microsoft: chọn mail khôi phục")
                            return True
                        if unavailable_keep_open_before is not None:
                            keep_open = unavailable_keep_open_before
                            unavailable_keep_open_before = None
                            restore_watchdog_note()
                        unavailable_recovery_clicked = False
                        unavailable_last_attempt = 0.0
                        unavailable_baseline_attempted = False

                        def submit_recovery_code(code, source, *, force_reenter=False):
                            nonlocal recovery_last_web_code, recovery_code_requested
                            if force_reenter:
                                submitted = fill_and_submit_otp(page, code, first_visible, force_reenter=True)
                            else:
                                submitted = fill_and_submit_otp(page, code, first_visible)
                            if submitted:
                                print(f"Watchdog: submitted OTP ({source}); waiting for Microsoft")
                            page.wait_for_timeout(3000)
                            # Some forms submit automatically when the last digit is entered.
                            if submitted or otp_rejected():
                                recovery_last_web_code = code
                                recovery_code_requested = False
                            return submitted

                        # Microsoft "Stay signed in?" (Duy trì đăng nhập?)
                        if _click_microsoft_kmsi_yes(page):
                            print("Watchdog: Đã bấm 'Yes' tại trang Stay signed in (Duy trì đăng nhập)!")
                            page.wait_for_timeout(1500)
                            return True

                        # On the new Fluent UI flow, the first page after
                        # submitting the email is "Verify your email". It
                        # must go through "Other ways to sign in" before the
                        # password option is available.
                        try:
                            password_already_visible = first_visible(
                                'input[type="password"]:visible, #i0118:visible, '
                                'input[name="passwd"]:visible, #passwordEntry:visible'
                            ) is not None
                        except Exception:
                            password_already_visible = False

                        # The Almost there screen can show several masked email
                        # options, including duplicate-looking recovery addresses.
                        if (
                            not password_already_visible
                            and "almost there" in body_lower
                            and click_almost_there_email_option(
                                page, recovery_email
                            )
                        ):
                            recovery_code_requested = False
                            recovery_last_poll = 0.0
                            recovery_last_web_code = ""
                            recovery_latest_retry_attempted = False
                            print("Watchdog: selected an email-code option on 'Almost there'")
                            return True
                        code_entry_visible = has_microsoft_code_entry(page)
                        if (
                            not password_already_visible
                            and not code_entry_visible
                            and (
                                "verify your email" in body_lower
                                or "xác minh email" in body_lower
                                or "other ways to sign in" in body_lower
                                or "các cách khác để đăng nhập" in body_lower
                            )
                            and click_other_ways_to_sign_in(page)
                        ):
                            print("Watchdog: clicked 'Other ways to sign in'")
                            return True

                        # Microsoft may show a method picker while a generic email
                        # input is also present. Always choose password first.
                        if (
                            not code_entry_visible
                            and time.monotonic() - use_password_last_click >= 2
                            and click_use_password(page)
                        ):
                            use_password_last_click = time.monotonic()
                            print("Watchdog: clicked 'Use your password'")
                            page.wait_for_timeout(1000)
                            return True
                        use_password = None if code_entry_visible else first_visible(
                            'a#iUsePasswordLink, a#idA_PWD_SwitchToPassword, '
                            'span[role="button"]:has-text("Use your password"), '
                            'span[role="button"]:has-text("Sử dụng mật khẩu của bạn"), '
                            '[role="button"]:has-text("Use your password"), '
                            'a:has-text("Use your password"), '
                            '[role="button"]:has-text("Sử dụng mật khẩu")'
                        )
                        if use_password is not None:
                            use_password.click(timeout=3000, force=True)
                            print("Watchdog: clicked 'Use your password'")
                            page.wait_for_timeout(1000)
                            return True

                        # V2: after password Microsoft asks which recovery address
                        # should receive the code. Click the row matching its domain
                        # (the local part is normally masked in the UI).
                        if (
                            is_v2_account and recovery_email
                            and page.locator('input[type="password"]:visible').count() == 0
                        ):
                            recovery_domain = recovery_email.rsplit("@", 1)[-1].lower()
                            recovery_prefix = recovery_email.split("@", 1)[0][:2].lower()
                            exact_recovery_input = first_visible(
                                'input#iProofEmail, #iProofEmail:not([type="radio"]):not([type="checkbox"]), input[name="ProofConfirmation"]:not([type="radio"]), input[name="iProofEmail"]:not([type="radio"])'
                            )
                            exact_otp_input = first_visible(
                                '#codeEntry-0, input[id^="codeEntry-"], div[data-testid="codeEntry"] input, '
                                'div[data-testid="codeInputWrapper"] input, input[aria-label*="Enter code digit" i], '
                                '#iOttText, input[name="otc"], input[autocomplete="one-time-code"], '
                                'input[id^="idTxtBx_SAOTCC_OTC"], input[id*="otc" i]'
                            )
                            if exact_otp_input is None:
                                try:
                                    _seg = page.locator('input[id^="codeEntry-"], div[data-testid="codeEntry"] input')
                                    if _seg.count() > 0 and _seg.first.is_visible(timeout=200):
                                        exact_otp_input = _seg.first
                                except Exception:
                                    pass

                            is_otp_stage = (
                                exact_otp_input is not None
                                or "enter the code" in body_lower
                                or "enter code" in body_lower
                                or "enter your code" in body_lower
                                or "enter your security code" in body_lower
                                or "nhập mã" in body_lower
                            )
                            if is_otp_stage and not recovery_code_requested and not recovery_last_web_code:
                                recovery_code_requested = True
                                print("Watchdog: detected Microsoft OTP screen (codeEntry / Enter the code)")

                            proof_radios = page.locator('input[type="radio"][name="proof"]')
                            if exact_recovery_input is None and exact_otp_input is None and not is_otp_stage:
                                for proof_index in range(proof_radios.count()):
                                    proof_radio = proof_radios.nth(proof_index)
                                    proof_value = (proof_radio.get_attribute("value") or "").lower()
                                    if (
                                        "||email||" in proof_value
                                        and recovery_option_matches(proof_value, recovery_email)
                                        and proof_radio.is_visible()
                                    ):
                                        proof_radio.check(timeout=3000)
                                        recovery_code_requested = False
                                        recovery_baseline_ready = False
                                        recovery_latest_retry_attempted = False
                                        print("Watchdog: selected recovery email radio")
                                        return True

                                # New Fluent UI screens ("Almost there" /
                                # "Sign in another way") render the recovery
                                # method as a data-testid=tile card instead
                                # of a radio or a plain link.
                                try:
                                    if recovery_api_denied:
                                        raise MailboxAccessDenied("API disabled after access denial")
                                    recovery_known_uids, _ = fetch_roundcube_messages(
                                        recovery_email, recovery_password
                                    )
                                    recovery_baseline_ready = True
                                except MailboxAccessDenied:
                                    recovery_api_denied = True
                                    recovery_baseline_ready = False
                                except Exception as baseline_error:
                                    recovery_baseline_ready = False
                                    print(f"Recovery mailbox baseline error: {baseline_error}")
                                if click_recovery_email_tile(page, recovery_email):
                                    recovery_code_requested = False
                                    recovery_last_poll = 0.0
                                    recovery_last_web_code = ""
                                    recovery_latest_retry_attempted = False
                                    print("Watchdog: selected V2 recovery email tile")
                                    return True

                            recovery_choice = page.evaluate_handle(r"""([domain, prefix]) => {
                                const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                                const nodes = [...document.querySelectorAll('button, a, [role="button"], [role="option"], div')];
                                const addressPattern = /([a-z0-9._%+-]+)(?:[*•.…·]+)?@([a-z0-9.-]+\.[a-z]{2,})/ig;
                                const matches = nodes.filter(el => {
                                    if (!visible(el)) return false;
                                    const text = (el.innerText || '').replace(/\s+/g, ' ').trim().toLowerCase();
                                    if (
                                        text.includes('matches the email') ||
                                        text.includes('send you a code') ||
                                        text.includes('gửi mã cho bạn') ||
                                        text.includes('enter the code') ||
                                        text.includes('nhập mã')
                                    ) return false;
                                    const hasMatchingAddress = [...text.matchAll(addressPattern)].some(match =>
                                        match[1].startsWith(prefix) && match[2] === domain
                                    );
                                    addressPattern.lastIndex = 0;
                                    return text.length < 180 && text.includes('email') && hasMatchingAddress;
                                });
                                return matches.sort((a, b) => a.childElementCount - b.childElementCount)[0] || null;
                            }""", [recovery_domain, recovery_prefix])
                            choice_element = recovery_choice.as_element()
                            if (
                                choice_element is not None
                                and exact_recovery_input is None
                                and exact_otp_input is None
                                and not is_otp_stage
                                and "send code" not in body_lower
                            ):
                                try:
                                    if recovery_api_denied:
                                        raise MailboxAccessDenied("API disabled after access denial")
                                    recovery_known_uids, _ = fetch_roundcube_messages(
                                        recovery_email, recovery_password
                                    )
                                    recovery_baseline_ready = True
                                except MailboxAccessDenied:
                                    recovery_api_denied = True
                                    recovery_baseline_ready = False
                                except Exception as baseline_error:
                                    recovery_baseline_ready = False
                                    print(f"Recovery mailbox baseline error: {baseline_error}")
                                choice_element.click(timeout=3000, force=True)
                                recovery_code_requested = False
                                recovery_latest_retry_attempted = False
                                print("Watchdog: selected V2 recovery email method")
                                return True

                            has_use_password = not is_otp_stage and (
                                "use your password" in body_lower
                                or "sử dụng mật khẩu" in body_lower
                                or "dùng mật khẩu" in body_lower
                            )
                            if has_use_password:
                                if click_use_password(page):
                                    use_password_last_click = time.monotonic()
                                    print("Watchdog: clicked 'Use your password' instead of requesting recovery code")
                                    page.wait_for_timeout(1000)
                                    return True

                            recovery_input = first_visible(
                                'input#iProofEmail, #iProofEmail:not([type="radio"]):not([type="checkbox"]), '
                                'input[name="ProofConfirmation"]:not([type="radio"]):not([type="checkbox"]), '
                                'input[name="iProofEmail"]:not([type="radio"]):not([type="checkbox"]), '
                                'input[type="email"]:not([type="radio"]):not([type="checkbox"]), '
                                'input[autocomplete="email"]:not([type="radio"]):not([type="checkbox"]), '
                                'input[placeholder*="email" i]:not([type="radio"]):not([type="checkbox"]), '
                                'input[aria-label*="email" i]:not([type="radio"]):not([type="checkbox"]), '
                                'input[name*="Proof" i]:not([type="radio"]):not([type="checkbox"]):not([type="hidden"]), '
                                'input[id*="Proof" i]:not([type="radio"]):not([type="checkbox"]):not([type="hidden"])'
                            )
                            is_recovery_confirmation = (
                                not has_use_password
                                and not is_otp_stage
                                and recovery_input is not None
                                and (
                                    exact_recovery_input is not None
                                    or
                                    "send code" in body_lower
                                    or "gửi mã" in body_lower
                                    or "verify your email" in body_lower
                                    or "xác minh email" in body_lower
                                    or "enter the email address" in body_lower
                                    or "nhập địa chỉ email" in body_lower
                                    or "alternate email" in body_lower
                                )
                            )
                            if not is_recovery_confirmation and not has_use_password and (
                                "verify your email" in body_lower
                                or "xác minh email" in body_lower
                                or "send code" in body_lower
                                or "gửi mã" in body_lower
                                or "alternate email" in body_lower
                            ) and exact_otp_input is None and not is_otp_stage:
                                recovery_input = first_visible(
                                    'input[type="text"]:not([type="hidden"]), input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="radio"]):not([type="checkbox"])'
                                )
                                if recovery_input is not None:
                                    is_recovery_confirmation = True

                            if is_recovery_confirmation:
                                # Always type the complete recovery address.  Some
                                # account.live.com variants render the domain as a
                                # separate suffix next to the input, but the field
                                # still accepts/validates the complete address.  The
                                # old branch stripped everything after '@', which
                                # left only the local part and caused the temporary
                                # service error shown by Microsoft.
                                proof_text = recovery_email
                                print("Watchdog: điền email khôi phục vào ô xác minh...")
                                try:
                                    recovery_input.click(timeout=1000)
                                except Exception:
                                    pass
                                type_like_human(recovery_input, proof_text)

                                if not recovery_baseline_ready and not recovery_api_denied:
                                    try:
                                        recovery_known_uids, _ = fetch_roundcube_messages(
                                            recovery_email, recovery_password, timeout=5
                                        )
                                        recovery_baseline_ready = True
                                    except MailboxAccessDenied:
                                        recovery_api_denied = True
                                        print("smail1s denied API access; stopped API retries")
                                    except Exception:
                                        print("Recovery mailbox unavailable; continuing Send code")
                                send_button = first_visible(
                                    '#iSelectProofAction, #idSubmit_SAOTCS_SendCode, #idSIButton9, '
                                    'button[data-testid="primaryButton"], '
                                    'button:has-text("Send code"), button:has-text("Gửi mã"), input[type="submit"]'
                                )
                                if send_button is not None and send_button.is_enabled():
                                    send_button.click(timeout=3000)
                                else:
                                    recovery_input.press("Enter")
                                recovery_code_requested = True
                                recovery_last_poll = 0.0
                                recovery_last_web_code = ""
                                recovery_back_attempts = None
                                recovery_latest_retry_attempted = False
                                print("Watchdog: entered recovery email and requested code")
                                return True

                            otp_input = (
                                exact_otp_input
                                if exact_otp_input is not None
                                else first_visible(
                                    '#codeEntry-0, input[id^="codeEntry-"], div[data-testid="codeEntry"] input, '
                                    'div[data-testid="codeInputWrapper"] input, input[aria-label*="Enter code digit" i], '
                                    'input[inputmode="numeric"], input[name="otc"], #iOttText, input[autocomplete="one-time-code"]'
                                )
                            )
                            if otp_input is not None or is_otp_stage:
                                if otp_rejected():
                                    if recovery_back_attempts is None and not recovery_latest_retry_attempted:
                                        # The code may have been typed incorrectly. Refresh the
                                        # mailbox and retry its latest code once on this same page.
                                        recovery_latest_retry_attempted = True
                                        prior_code = recovery_last_web_code
                                        if prior_code:
                                            rejected_recovery_codes.add(prior_code)
                                        excluded = rejected_recovery_codes - {prior_code}
                                        original_url = page.url
                                        page.wait_for_timeout(1500)
                                        if page.url != original_url or not otp_rejected():
                                            return True
                                        set_watchdog_note("📧 Đang tải lại mã OTP mới nhất...")
                                        print("Watchdog: thử lại mã mới nhất trước khi nhập lại mail khôi phục")
                                        latest_code = None
                                        try:
                                            if recovery_email.lower().endswith("@fviainboxes.com"):
                                                latest_code = read_code_in_fviainboxes_tab(
                                                    context, recovery_email, timeout_ms=20000, refresh=True,
                                                    exclude_codes=excluded, return_to=page,
                                                )
                                            elif recovery_api_denied:
                                                latest_code = read_code_in_smail_tab(
                                                    context, recovery_email, recovery_password, timeout_ms=20000,
                                                    refresh=True, exclude_codes=excluded,
                                                )
                                            else:
                                                _, latest_code = fetch_roundcube_messages(
                                                    recovery_email, recovery_password, timeout=15
                                                )
                                        except Exception as retry_error:
                                            print(f"Watchdog: không lấy được mã để thử lại: {type(retry_error).__name__}")
                                        finally:
                                            try:
                                                if not page.is_closed():
                                                    page.bring_to_front()
                                            except Exception:
                                                pass
                                        if page.is_closed() or page.url != original_url or not otp_rejected():
                                            return True
                                        current_otp_input = first_visible(
                                            '#codeEntry-0, input[id^="codeEntry-"], div[data-testid="codeEntry"] input, '
                                            'div[data-testid="codeInputWrapper"] input, input[aria-label*="Enter code digit" i], '
                                            'input[inputmode="numeric"], input[name="otc"], #iOttText, input[autocomplete="one-time-code"]'
                                        )
                                        if latest_code and latest_code not in excluded and current_otp_input is not None:
                                            wrong_code_error_active = False
                                            recovery_last_web_code = ""
                                            submit_recovery_code(latest_code, "thử lại mã mới nhất", force_reenter=True)
                                        else:
                                            print("Watchdog: không có mã phù hợp để thử lại; sẽ nhập lại mail khôi phục")
                                        return True
                                    if recovery_back_attempts is None:
                                        if wrong_code_error_count > max_recovery_retries:
                                            close_after_recovery_retries = True
                                            set_watchdog_note("⚠️ Xác minh Microsoft: mã sai quá 4 lần")
                                            print("Watchdog: Microsoft vẫn từ chối mã quá 4 lần; đóng Chrome")
                                            return True
                                        if recovery_last_web_code:
                                            rejected_recovery_codes.add(recovery_last_web_code)
                                        elif otp_input is not None:
                                            try:
                                                rejected_code = otp_input.input_value(timeout=500).strip()
                                                if rejected_code.isdigit() and len(rejected_code) >= 4:
                                                    rejected_recovery_codes.add(rejected_code)
                                            except Exception:
                                                pass
                                        recovery_restart_attempts += 1
                                        recovery_back_attempts = 0
                                        recovery_code_requested = False
                                        recovery_baseline_ready = False
                                        recovery_last_poll = 0.0
                                        recovery_last_web_code = ""
                                    retry_wait_ms = random.randint(2500, 6500)
                                    print(
                                        f"Watchdog: mã Microsoft không đúng; đợi "
                                        f"{retry_wait_ms / 1000:.1f} giây trước khi thử lại "
                                        f"({recovery_restart_attempts}/{max_recovery_retries})"
                                    )
                                    current_page_url = page.url
                                    page.wait_for_timeout(retry_wait_ms)
                                    if page.url != current_page_url or not otp_rejected():
                                        return True
                                    if recovery_back_attempts >= max_recovery_retries:
                                        close_after_recovery_retries = True
                                        set_watchdog_note("⚠️ Xác minh Microsoft: không quay lại được bước yêu cầu mã")
                                        print("Watchdog: không quay lại được bước xác minh sau 3 lần; đóng Chrome")
                                        return True
                                    recovery_back_attempts += 1
                                    try:
                                        previous_step = first_visible(
                                            'a:has-text("Use a different verification option"), '
                                            'button:has-text("Use a different verification option"), '
                                            '[role="button"]:has-text("Use a different verification option"), '
                                            'a:has-text("Sử dụng tùy chọn xác minh khác"), '
                                            'button:has-text("Sử dụng tùy chọn xác minh khác")'
                                        )
                                        if previous_step is not None and recovery_back_attempts == 1:
                                            previous_step.click(timeout=3000)
                                        else:
                                            page.go_back(wait_until="domcontentloaded", timeout=10000)
                                        page.wait_for_timeout(800)
                                    except Exception as restart_error:
                                        print(f"Watchdog: chưa quay lại được bước xác minh: {type(restart_error).__name__}")
                                    return True

                                if recovery_last_web_code:
                                    return True  # Wait for the submitted code to be accepted or rejected.
                                if not recovery_code_requested:
                                    recovery_code_requested = True

                            if (otp_input is not None or is_otp_stage) and recovery_code_requested:
                                now = time.monotonic()
                                if now - recovery_last_poll < 4:
                                    return True
                                recovery_last_poll = now
                                if recovery_email.lower().endswith("@fviainboxes.com"):
                                    if signup_options.get("manual_open"):
                                        keep_open = True
                                    set_watchdog_note("📧 Đang lấy mã OTP từ fviainboxes.com...")
                                    try:
                                        web_code = read_code_in_fviainboxes_tab(
                                            context, recovery_email, refresh=True,
                                            exclude_codes=rejected_recovery_codes | {recovery_last_web_code},
                                            return_to=page,
                                        )
                                    except Exception as web_mail_error:
                                        print(f"fviainboxes tab: {web_mail_error}")
                                        return False
                                    if (
                                        web_code and page.url.lower() == current_url
                                        and otp_input is not None and otp_input.is_visible()
                                    ):
                                        return submit_recovery_code(web_code, "fviainboxes")
                                    return False

                                if recovery_api_denied:
                                    if signup_options.get("manual_open"):
                                        keep_open = True
                                    set_watchdog_note("⚠️ Xác minh OTP: smail1s chặn API")
                                    try:
                                        web_code = read_code_in_smail_tab(
                                            context, recovery_email, recovery_password,
                                            refresh=True,
                                            exclude_codes=rejected_recovery_codes | {recovery_last_web_code},
                                        )
                                    except Exception as web_mail_error:
                                        print(f"Mailbox tab: {web_mail_error}")
                                        return False
                                    if web_code:
                                        return submit_recovery_code(web_code, "smail1s")
                                    return False
                                try:
                                    current_uids, otp_code = fetch_roundcube_messages(
                                        recovery_email, recovery_password
                                    )
                                    has_new_message = bool(current_uids - recovery_known_uids)
                                    if otp_code and otp_code not in rejected_recovery_codes and (has_new_message or not recovery_baseline_ready):
                                        handled = submit_recovery_code(otp_code, "Roundcube")
                                        if recovery_last_web_code == otp_code:
                                            recovery_known_uids.update(current_uids)
                                        return handled
                                    recovery_known_uids.update(current_uids)
                                    print("Watchdog: waiting for a new recovery code")
                                except MailboxAccessDenied:
                                    recovery_api_denied = True
                                    print("smail1s denied API access; enter OTP in Microsoft to continue")
                                    page.bring_to_front()
                                except Exception as otp_error:
                                    print(f"Recovery mailbox poll error: {otp_error}")
                                return False

                        if (
                            "verify your email" in body_lower
                            or "xác minh email" in body_lower
                            or "send code" in body_lower
                            or "gửi mã" in body_lower
                            or "enter the code" in body_lower
                            or "enter code" in body_lower
                            or "enter your code" in body_lower
                            or "nhập mã" in body_lower
                            or "alternate email" in body_lower
                        ):
                            email_input = None
                        else:
                            email_input = first_visible(
                                '#i0116:not([type="hidden"]), input[name="loginfmt"], '
                                'input[autocomplete="username"]'
                            )
                        if email_input is not None:
                            if email_input.input_value() != ms_email:
                                type_like_human(email_input, ms_email, timeout=3000, delay=35)
                            page.wait_for_timeout(250)
                            next_button = first_visible(
                                '#idSIButton9, button[data-testid="primaryButton"], '
                                'button[type="submit"], input[type="submit"]'
                            )
                            if next_button is not None and next_button.is_enabled():
                                next_button.click(timeout=3000)
                            else:
                                email_input.press("Enter")
                            print("Watchdog: đã điền lại email Microsoft")
                            return True

                        password_input = first_visible(
                            '#i0118, input[name="passwd"], #passwordEntry, '
                            'input[type="password"]'
                        )
                        if password_input is not None:
                            if not password_input.input_value():
                                type_like_human(password_input, ms_password, timeout=3000, delay=40)
                            page.wait_for_timeout(250)
                            submit_button = first_visible(
                                '#idSIButton9, button[data-testid="primaryButton"], '
                                'button[type="submit"], input[type="submit"]'
                            )
                            if submit_button is not None and submit_button.is_enabled():
                                submit_button.click(timeout=3000)
                            else:
                                password_input.press("Enter")
                            print("Watchdog: đã điền lại mật khẩu Microsoft")
                            return True
                    except Exception as credential_error:
                        print(f"Watchdog Microsoft form: {credential_error}")
                    return False

                login_restarts = 0
                video_login_reloaded = False
                known_login_pages = list(context.pages)

                def prepare_login_retry():
                    nonlocal login_restarts, signup_runner, browser, context, page
                    nonlocal known_login_pages, video_login_reloaded
                    nonlocal watchdog_state, watchdog_state_since
                    nonlocal recovery_code_requested, recovery_baseline_ready
                    nonlocal recovery_last_web_code, recovery_back_attempts
                    if login_restarts >= 6:
                        signup_options["retry_exhausted"] = True
                        leave_chrome_for_manual_login("Không mở được đăng nhập sau 6 lần thử")
                        return False
                    if login_restarts in (2, 4):
                        print(f"Đăng nhập chưa thành công sau {login_restarts} lần; đóng và mở lại Chrome để thử thêm 2 lần.")
                        if login_restarts == 4:
                            signup_runner = _restart_signup_browser(profile, signup_runner, signup_options, engine, j2_pool_key_id, pause_seconds=3)
                        else:
                            signup_runner = _restart_signup_browser(profile, signup_runner, signup_options, engine, j2_pool_key_id)
                        browser = None
                        context = None
                        for attempt in range(10):
                            for port in profile_debug_ports(runtime_dir):
                                try:
                                    browser = connect_profile_browser(p.chromium, f"http://127.0.0.1:{port}")
                                    context = browser.contexts[0]
                                    break
                                except Exception:
                                    continue
                            if context:
                                break
                            time.sleep(2)
                        if context is None:
                            raise RuntimeError("Không kết nối được Chrome sau khi mở lại.")
                        install_upgrade_plan_guard(context)
                        page = next((pg for pg in context.pages if not pg.is_closed()), None) or context.new_page()
                        navigate_higgsfield(page, HIGGSFIELD_URL)
                        known_login_pages = list(context.pages)
                        watchdog_state = ""
                        watchdog_state_since = time.monotonic()
                        video_login_reloaded = False
                        recovery_code_requested = False
                        recovery_baseline_ready = False
                        recovery_last_web_code = ""
                        recovery_back_attempts = None
                    login_restarts += 1
                    print(f"Tự đăng nhập lại lần {login_restarts}/6")
                    return True

                for watchdog_iteration in range(1440):
                    if watchdog_iteration == 720 and not signup_options.get("manual_open"):
                        print("Watchdog: hết lượt chờ, tải lại trang và kiểm tra lại trước khi dừng.")
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=30000)
                        except Exception as reload_error:
                            print(f"Watchdog: tải lại chưa hoàn tất: {reload_error}")
                        quiz_state.clear()
                    next_page = _new_sso_callback_page(page, context, known_login_pages)
                    if next_page is not page:
                        page = next_page
                        known_login_pages = list(context.pages)
                        print("Watchdog: chuyển sang tab SSO callback đang hiển thị hoặc mới mở.")
                        try:
                            page.bring_to_front()
                        except Exception:
                            pass
                    # Poll quickly so three concurrent browsers do not sit on a stale step.
                    try:
                        _is_quiz = "higgsfield.ai/quiz" in page.url
                    except Exception:
                        _is_quiz = False
                    page.wait_for_timeout(500 if _is_quiz else 800)
                    if stop_for_manual_step():
                        return

                    # Detect a screen that stays unchanged even when its handler
                    # keeps returning early. Manual sessions remain user-controlled.
                    if not signup_options.get("manual_open") and not passkey_intro_advanced:
                        try:
                            signature = page.evaluate("""() => {
                                const text = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim();
                                return location.href + '|' + text.replace(/\\d+/g, '#').slice(0, 500);
                            }""")
                            action = stall_tracker.check(signature, time.monotonic())
                            if action == "reload":
                                print("Watchdog: màn hình bị treo, tải lại trang và kiểm tra lại.")
                                try:
                                    page.reload(wait_until="domcontentloaded", timeout=30000)
                                except Exception as reload_error:
                                    print(f"Watchdog: tải lại chưa hoàn tất: {reload_error}")
                                continue
                            if action == "stop":
                                set_watchdog_note("⚠️ Hết giờ chờ sau khi tải lại trang")
                                print("Watchdog: vẫn bị treo sau khi tải lại và kiểm tra lại; dừng tự động.")
                                close_after_stall()
                                return
                        except Exception as stall_error:
                            print(f"Watchdog: chưa kiểm tra được trạng thái trang: {stall_error}")
                    
                    # Vòng lặp chính xử lý các form bật lên
                    
                    # Luôn kiểm tra và đóng popup Cookie nếu xuất hiện bất cứ lúc nào
                    try:
                        # Thẻ "Chấp nhận tất cả Cookies" là <a role="button" class="cc-allow"> — phải dùng JS click
                        cookie_clicked = page.evaluate("""() => {
                            const el = document.querySelector('a.cc-allow, .cc-allow, a.cc-btn.cc-allow');
                            if (el && el.offsetParent !== null) {
                                el.click();
                                return true;
                            }
                            return false;
                        }""")
                        if cookie_clicked:
                            print("Đã tự động click tắt thông báo Cookie!")
                    except: pass
                    
                    # Đóng popup quảng cáo Higgsfield "Plans with up to..." (nút X góc trên phải)
                    try:
                        promo_closed = page.evaluate("""() => {
                            // Chỉ tìm và click nút X nếu có chữ "Plans with up to" trên màn hình
                            if (!document.body.innerText.includes('Plans with up to')) {
                                return false;
                            }
                            
                            // Tìm nút X đóng popup (chứa SVG với path chéo X)
                            const btns = document.querySelectorAll('button, [role="button"]');
                            for (const btn of btns) {
                                const svg = btn.querySelector('svg');
                                if (!svg) continue;
                                const paths = svg.querySelectorAll('path');
                                for (const p of paths) {
                                    const d = p.getAttribute('d') || '';
                                    // Path của nút X: M7.75 7.75L16.25 16.25M16.25 7.75L7.75 16.25
                                    if (d.includes('7.75') && d.includes('16.25')) {
                                        btn.click();
                                        return true;
                                    }
                                }
                            }
                            // Fallback: tìm theo aria-label hoặc text gần "Plans with up to"
                            const overlay = document.querySelector('[data-testid="modal-close"], button[aria-label*="close"], button[aria-label*="Close"], button[aria-label*="Đóng"]');
                            if (overlay && overlay.offsetParent !== null) {
                                overlay.click();
                                return true;
                            }
                            return false;
                        }""")
                        if promo_closed:
                            print("Đã tắt popup quảng cáo Higgsfield!")
                    except: pass

                    
                    # ⚠️ LUÔN ĐỂ Ý: Nếu gặp thông báo lỗi "Couldn't save your answer" -> reload và làm tiếp
                    try:
                        error_texts = [
                            "Couldn't save your answer",
                            "Please try again",
                            "Something went wrong"
                        ]
                        for err_text in error_texts if "higgsfield.ai/quiz" in page.url else []:
                            err_el = page.locator(f'text="{err_text}"')
                            if err_el.count() > 0 and err_el.first.is_visible(timeout=300):
                                print(f"⚠️ Phát hiện lỗi Quiz: '{err_text}' — Đang reload trang và làm tiếp...")
                                page.reload(wait_until="domcontentloaded", timeout=20000)
                                page.wait_for_timeout(3000)
                                continue
                    except: pass
                    
                    # Fix: Ngăn việc click đúp mở quá nhiều tab bằng cách chuyển sang tab mới nếu nó vừa được tạo ra
                    if len(context.pages) > 1 and not (
                        _is_microsoft_auth_url(page.url)
                        or "/auth/" in page.url or "higgsfield.ai/quiz" in page.url
                    ):
                        for pg in context.pages:
                            if not pg.is_closed() and pg != page:
                                if "higgsfield.ai" in pg.url:
                                    if signup_options["manual_open"]:
                                        print("Mở Chrome: chuyển sang tab mới, giữ nguyên tab cũ.")
                                    else:
                                        print("Phát hiện tab mới được mở, chuyển sang tab mới và đóng tab cũ...")
                                        try: page.close()
                                        except: pass
                                    page = pg
                                    page.bring_to_front()
                                    break
                                    
                    cur_url = page.url

                    # The passkey introduction may use /interrupt. Handle it before
                    # either the add-email branch or the FIDO cancellation logic.
                    if _is_microsoft_passkey_intro(page):
                        if not passkey_intro_advanced:
                            try:
                                passkey_intro_advanced = _click_microsoft_passkey_intro_next(page)
                                if passkey_intro_advanced:
                                    passkey_keep_open_before = keep_open
                                    keep_open = True
                                    print("Watchdog: clicked Next on Microsoft passkey introduction")
                            except Exception as passkey_error:
                                print(f"Watchdog: could not click passkey Next: {passkey_error}")
                        page.wait_for_timeout(1000)
                        continue
                    if passkey_intro_advanced and _is_microsoft_security_key_challenge(cur_url):
                        # Next can open Windows Hello. Leave it for the user rather
                        # than cancelling the enrollment they asked to continue.
                        keep_open = True
                        set_watchdog_note("⚠️ Xác minh bảo mật Microsoft")
                        page.wait_for_timeout(1000)
                        continue
                    if passkey_intro_advanced:
                        passkey_intro_advanced = False
                        keep_open = passkey_keep_open_before
                        passkey_keep_open_before = None
                        restore_watchdog_note()

                    # Ưu tiên kiểm tra và tự động bấm "Yes" tại trang "Stay signed in?" (Duy trì đăng nhập)
                    if _click_microsoft_kmsi_yes(page):
                        print("Watchdog: Đã bấm 'Yes' tại trang Stay signed in (Duy trì đăng nhập)!")
                        page.wait_for_timeout(2000)
                        continue

                    if _is_microsoft_security_key_challenge(cur_url) or _send_escape_to_foreground_security_prompt():
                        _dismiss_microsoft_security_key_challenge(page)
                        page.wait_for_timeout(800)
                        if _click_microsoft_kmsi_yes(page):
                            print("Watchdog: Đã tắt Security Key và bấm 'Yes' tại trang Stay signed in!")
                            page.wait_for_timeout(2000)
                            continue
                        if not wait_for_security_key_resolution():
                            return
                        continue

                    # Cloudflare Turnstile cannot be safely completed by DOM clicking.
                    # Detect it immediately, surface the affected window, then resume as
                    # soon as the user has completed the verification.
                    try:
                        body_text = page.locator("body").inner_text(timeout=1000)
                    except Exception:
                        body_text = ""
                    # Full-page Cloudflare challenges can hide their iframe
                    # from the CDP frame tree. Use the visible widget only on
                    # the Higgsfield callback, with a pause between attempts.
                    if (_is_higgsfield_sso_callback(cur_url)
                            and time.monotonic() - last_sso_visual_attempt >= 2):
                        last_sso_visual_attempt = time.monotonic()
                        from app.services.stealth import click_full_page_sso_checkbox
                        if click_full_page_sso_checkbox(page):
                            watchdog_state_since = time.monotonic()
                            page.wait_for_timeout(1500)
                            continue
                    try:
                        has_turnstile_frame = page.locator(
                            'iframe[src*="challenges.cloudflare.com"], '
                            'iframe[src*="turnstile"], iframe[title*="Cloudflare"]'
                        ).count() > 0
                    except Exception:
                        has_turnstile_frame = False
                    has_turnstile_frame = has_turnstile_frame or _has_visible_turnstile_frame(page)
                    has_clerk_widget = _has_visible_clerk_verification(page)
                    captcha_detected = (
                        "Verify you are human" in body_text
                        or "Xác minh bạn là con người" in body_text
                        or has_turnstile_frame
                        or has_clerk_widget
                    )
                    if captcha_detected:
                        # A nested iframe can be found before the Clerk wrapper.
                        # Handle the wrapper first, just as on the login screen.
                        if has_clerk_widget:
                            if not captcha_active:
                                captcha_active = True
                                if signup_options.get("manual_open"):
                                    keep_open = True
                                set_watchdog_note("⚠️ Xác minh người")
                                try:
                                    page.bring_to_front()
                                except Exception:
                                    pass
                            _handle_login_verification(page)
                            page.wait_for_timeout(1000)
                            continue
                        # Tự động di chuyển chuột và click Turnstile chuẩn người thật
                        try:
                            from app.services.stealth import solve_cloudflare_turnstile
                            if solve_cloudflare_turnstile(page, timeout_sec=10):
                                captcha_active = False
                                keep_open = keep_open_before_captcha
                                restore_watchdog_note()
                                watchdog_state = ""
                                watchdog_state_since = time.monotonic()
                                print("Watchdog: Cloudflare Turnstile đã tự động xác minh thành công như người thật!")
                                page.wait_for_timeout(1500)
                                continue
                        except Exception as cf_solve_err:
                            print(f"Watchdog Turnstile solver: {cf_solve_err}")

                        if not captcha_active:
                            captcha_active = True
                            if signup_options.get("manual_open"):
                                keep_open = True
                            set_watchdog_note("⚠️ Xác minh người")
                            try:
                                page.bring_to_front()
                            except Exception:
                                pass
                            print("Watchdog: phát hiện Verify you are human; đã thử click tự động nhưng chưa xong, chờ người dùng xác minh...")
                        continue
                    elif captcha_active:
                        captcha_active = False
                        keep_open = keep_open_before_captcha
                        restore_watchdog_note()
                        watchdog_state = ""
                        watchdog_state_since = time.monotonic()
                        print("Watchdog: Cloudflare đã xác minh xong, tiếp tục tự động.")

                    if handle_microsoft_credentials():
                        if close_after_recovery_retries or needs_manual_login:
                            return
                        watchdog_state = ""
                        watchdog_state_since = time.monotonic()
                        page.wait_for_timeout(700)
                        continue

                    # Recover a Higgsfield SSO callback that remains on "Wait just a moment".
                    # Tự động click Cloudflare Turnstile nếu gặp
                    try:
                        cf_clicked = False
                        
                        # 1. Clerk Captcha (Bọc trong shadow DOM khép kín)
                        clerk_wrapper = page.locator('#clerk-captcha')
                        if clerk_wrapper.count() > 0 and clerk_wrapper.first.is_visible(timeout=500):
                            print("Watchdog: Phát hiện hộp kiểm Cloudflare (Clerk), đang click chuột vật lý (lệch trái)...")
                            box = clerk_wrapper.first.bounding_box()
                            if box:
                                # Hộp kiểm Cloudflare thường nằm ở góc trái của khung (khoảng x + 35px)
                                offset_x = min(45, max(8, box["width"] * 0.2))
                                page.mouse.move(box["x"] + offset_x, box["y"] + box["height"] / 2)
                                page.wait_for_timeout(300)
                                page.mouse.down()
                                page.wait_for_timeout(150)
                                page.mouse.up()
                            else:
                                clerk_wrapper.first.click(position={"x": 45, "y": 30}, force=True)
                            page.wait_for_timeout(3000)
                            watchdog_state_since = time.monotonic()
                            cf_clicked = True
                            
                        # 2. Cloudflare Turnstile độc lập (dùng hàm người thật)
                        if not cf_clicked:
                            from app.services.stealth import solve_cloudflare_turnstile
                            if solve_cloudflare_turnstile(page, timeout_sec=8):
                                watchdog_state_since = time.monotonic()
                                cf_clicked = True
                                    
                        # 3. Label dự phòng
                        if not cf_clicked:
                            cf_label_page = page.locator('label:has(input[type="checkbox"])').filter(has_text="Verify")
                            if cf_label_page.count() > 0 and cf_label_page.first.is_visible(timeout=500):
                                print("Watchdog: Phát hiện Cloudflare (Label), đang tự động click...")
                                cf_label_page.first.click(timeout=1000, force=True)
                                page.wait_for_timeout(3000)
                                watchdog_state_since = time.monotonic()
                    except Exception:
                        pass
                        
                    callback_waiting = (
                        "/auth/sso-callback" in cur_url
                        or "Wait just a moment" in body_text
                        or "Vui lòng chờ trong giây lát" in body_text
                    )
                    current_state = (
                        f"{cur_url}|callback={callback_waiting}|"
                        f"email={'i0116' in body_text}|password={'Enter your password' in body_text}"
                    )
                    if current_state != watchdog_state:
                        watchdog_state = current_state
                        watchdog_state_since = time.monotonic()
                    elif callback_waiting and time.monotonic() - watchdog_state_since >= 45:
                        callback_reloads += 1
                        print(f"Watchdog: SSO callback treo, tự khôi phục lần {callback_reloads}/3")
                        print(f"Watchdog SSO diagnostic: {_sso_verification_diagnostics(page, context)}", flush=True)
                        try:
                            if callback_reloads <= 2:
                                page.reload(wait_until="domcontentloaded", timeout=30000)
                            else:
                                page.goto(HIGGSFIELD_URL, wait_until="domcontentloaded", timeout=30000)
                        except Exception as callback_error:
                            print(f"Watchdog callback reload: {type(callback_error).__name__}")
                        watchdog_state = ""
                        watchdog_state_since = time.monotonic()
                        continue

                    # A login click can open a separate Higgsfield sign-in tab.
                    # Keep working on it while its provider buttons are loading.
                    from urllib.parse import urlsplit
                    signin_url = urlsplit(cur_url)
                    if (signin_url.scheme == 'https' and signin_url.hostname == 'higgsfield.ai'
                            and signin_url.path.rstrip('/') == '/auth/sign-in'):
                        if not prepare_login_retry():
                            return
                        page, restart_status = restart_higgsfield_login(page, context)
                        if restart_status == 'navigated':
                            recovery_code_requested = False
                            recovery_baseline_ready = False
                            recovery_last_web_code = ""
                            recovery_back_attempts = None
                        elif restart_status == 'closed':
                            leave_chrome_for_manual_login("Tab đăng nhập đã đóng")
                            return
                        elif restart_status == 'waiting':
                            print("Bảng đăng nhập đang tải; giữ nguyên trang và thử lại.")
                        continue
                    
                    # Nếu trang đang ở bất kỳ trang nào của Higgsfield (trang chủ, explore, home, feed...) ngoài quiz và auth:
                    # Chuyển hướng ngay tới HIGGSFIELD_URL để kiểm tra đăng nhập và Free Gen
                    is_higgs_main = (
                        "higgsfield.ai" in cur_url
                        and "quiz" not in cur_url
                        and "/auth/" not in cur_url
                        and not _is_microsoft_auth_url(cur_url)
                    )
                    if is_higgs_main:
                        if page.url != HIGGSFIELD_URL and "genjutsu" not in page.url and "/ai/video" not in page.url:
                            print(f"Phát hiện đang ở {page.url}; tự động chuyển đến {HIGGSFIELD_URL} để check Free Gen...")
                            navigate_higgsfield(page, HIGGSFIELD_URL)
                            page.wait_for_timeout(2000)
                            cur_url = page.url

                    # The callback's redirect query often contains "genjutsu".
                    # Classify only the Higgsfield page path so the watchdog
                    # continues handling verification on /auth/sso-callback.
                    content_path = urlsplit(cur_url).path.lower()
                    if (is_higgs_main and any(s in content_path for s in [
                            "/ai/video", "genjutsu", "/supercomputer", "/canvas",
                            "/cinema", "/marketing", "/shorts", "/mcp"])):
                        login_state = wait_video_login_state(page, timeout_ms=video_login_timeout_ms)
                        if page.url != cur_url:
                            continue  # The tab may have moved to sign-in or onboarding while we waited.
                        if login_state is True:
                            try:
                                page.wait_for_url(lambda u: "quiz" in u, timeout=2000)
                                print("Đã đăng nhập nhưng bị đẩy sang trang Quiz, tiếp tục xử lý...")
                                continue
                            except:
                                print("Đã đăng nhập thành công vào Higgsfield! Tiến hành check Free Gen...")
                                break
                        if login_state is None:
                            if video_login_reloaded:
                                set_watchdog_note("⚠️ Higgsfield: trang video chưa tải xong")
                                print(f"Higgsfield ({engine}): vẫn đang tải trang video sau khi chờ và tải lại một lần.")
                                return
                            video_login_reloaded = True
                            page.reload(wait_until="domcontentloaded", timeout=30000)
                            continue
                        video_login_reloaded = False
                        if not prepare_login_retry():
                            return
                        accept_cookie_notice()
                        page, restart_status = restart_higgsfield_login(page, context)
                        if restart_status == 'navigated':
                            recovery_code_requested = False
                            recovery_baseline_ready = False
                            recovery_last_web_code = ""
                            recovery_back_attempts = None
                        elif restart_status == 'closed':
                            leave_chrome_for_manual_login("Tab đăng nhập đã đóng")
                            return
                        elif restart_status == 'waiting':
                            print("Chưa thấy bước Microsoft; giữ nguyên trang đăng nhập và thử lại.")
                        continue
                        
                    # 0.5 Kiểm tra popup Congratulations (Upgrade promotion)
                    try:
                        has_congrats = "higgsfield.ai/quiz" not in cur_url and page.evaluate("""() => {
                            const html = document.body ? document.body.innerText : '';
                            return html.includes('Congratulations!') || html.includes('55% OFF') || html.includes('promocode is applied');
                        }""")
                        if has_congrats:
                            print("Đã gặp popup Congratulations! Đăng ký hoàn tất.")
                            try:
                                closed = page.evaluate("""() => {
                                    const dialogs = document.querySelectorAll('[role="dialog"]');
                                    for (const d of dialogs) {
                                        const btns = d.querySelectorAll('button');
                                        for (const b of btns) {
                                            const txt = (b.innerText || b.textContent || '').trim();
                                            if (txt === '' || txt === '×' || txt === 'X' || txt === '✕') {
                                                b.click();
                                                return true;
                                            }
                                        }
                                        const firstBtn = d.querySelector('button');
                                        if (firstBtn) { firstBtn.click(); return true; }
                                    }
                                    return false;
                                }""")
                                if closed:
                                    print("Đã đóng popup Congratulations qua JS.")
                                else:
                                    page.keyboard.press("Escape")
                            except:
                                page.keyboard.press("Escape")
                            page.wait_for_timeout(1500)
                            break
                    except: pass
                        
                    # Xử lý trang Quiz (Khảo sát người dùng mới)
                    if "higgsfield.ai/quiz" in cur_url:

                        # 0. Kiểm tra lỗi "Couldn't save your answer"
                        try:
                            error_toast = page.locator('text="Couldn\'t save your answer"')
                            if error_toast.count() > 0 and error_toast.first.is_visible():
                                print("Quiz: Bị lỗi 'Couldn't save your answer', đang tải lại trang...")
                                page.reload()
                                page.wait_for_timeout(3000)
                                continue
                        except: pass

                        # 1. Bấm nút Chấp nhận Cookie nếu có
                        try:
                            page.evaluate("""() => {
                                const btns = document.querySelectorAll('button');
                                for(let b of btns) {
                                    if (b.innerText.includes('Chấp nhận tất cả') || b.innerText.includes('Accept all')) {
                                        b.click();
                                    }
                                }
                            }""")
                        except: pass
                        
                        handle_quiz_step(page, quiz_state)
                        if "higgsfield.ai/quiz" not in page.url:
                            continue  # Let the site's own navigation finish.
                        if quiz_state.get("completed"):
                            print("Quiz: đã hiện màn hình hoàn tất, chuyển sang trang Video.")
                            navigate_higgsfield(page, HIGGSFIELD_URL)
                            continue

                        quiz_elapsed = time.monotonic() - quiz_state.get("step_since", time.monotonic())
                        if quiz_elapsed >= 45:
                            quiz_step = quiz_state.get("step", page.url)
                            if quiz_step not in quiz_retried_steps:
                                quiz_retried_steps.add(quiz_step)
                                print("Quiz: hết thời gian chờ, tải lại trang và kiểm tra lại.")
                                try:
                                    page.reload(wait_until="domcontentloaded", timeout=30000)
                                except Exception as reload_error:
                                    print(f"Quiz: tải lại chưa hoàn tất: {reload_error}")
                                quiz_state.clear()
                                continue
                            set_watchdog_note("⚠️ Higgsfield: quiz chưa hoàn tất")
                            print(f"Quiz: hết thời gian chờ ({int(quiz_elapsed)}s) khi vẫn đang ở bước onboarding.")
                            close_after_stall()
                            return
                        continue

                    # 0.3 Xử lý form Passkey/FIDO2 (Windows Security popup)
                    if _is_microsoft_security_key_challenge(cur_url):
                        _dismiss_microsoft_security_key_challenge(page)
                        page.wait_for_timeout(800)
                        if _click_microsoft_kmsi_yes(page):
                            print("Watchdog: Đã tắt Security Key và bấm 'Yes' tại trang Stay signed in!")
                            page.wait_for_timeout(2000)
                            continue
                        if not wait_for_security_key_resolution():
                            return
                        continue

                    # 0.3.5 Xử lý trang "Cho rằng chúng tôi bảo vệ quá mức..." (Bỏ qua cập nhật email bảo vệ)
                    if "account.live.com/proofs/Verify" in cur_url or "account.live.com/proofs" in cur_url:
                        try:
                            skip_link = page.locator('#iShowSkip, a:has-text("Bỏ qua"), a:has-text("Skip")')
                            if skip_link.count() > 0 and skip_link.first.is_visible():
                                skip_link.first.click(force=True)
                                print("Đã click 'Bỏ qua bây giờ' (Skip) trên trang bảo vệ tài khoản.")
                                page.wait_for_timeout(2000)
                                continue
                        except Exception as e:
                            pass

                    # 0.4 Xử lý trang "Giúp bảo vệ tài khoản của bạn"
                    if "account.live.com/interrupt" in cur_url or "credentialaction" in cur_url:
                        print("Trang bao ve tai khoan detected!")
                        try:
                            # Click nút "Thêm email"
                            # Mở rộng selector để bắt chính xác hơn
                            them_email_btn = page.locator('button:has-text("Thêm email"), input[value="Thêm email"], a:has-text("Thêm email"), #idSubmit_SAOTCS_SendCode, [data-testid="AddEmailButton"]')
                            if them_email_btn.count() > 0 and them_email_btn.first.is_visible():
                                them_email_btn.first.click(force=True)
                                print("Clicked 'Thêm email' via locator!")
                            else:
                                clicked_add_email = page.evaluate("""() => {
                                    const all = document.querySelectorAll('button, input[type=submit], a, div[role="button"]');
                                    for (let el of all) {
                                        const t = (el.innerText || el.value || '').trim().toLowerCase();
                                        if ((t === 'thêm email' || t.includes('them email') || t.includes('add email')) && el.getClientRects().length && !el.disabled) {
                                            el.click();
                                            return true;
                                        }
                                    }
                                    return false;
                                }""")
                                if not clicked_add_email:
                                    print("No visible Add email button; waiting for the correct Microsoft screen")
                                    page.wait_for_timeout(1000)
                                    continue
                                print("Clicked 'Thêm email' via JS fallback")
                            page.wait_for_timeout(3000)
                            
                            # Tạo email temp ngẫu nhiên
                            temp_domain = tinyhost_get_random_domain()
                            temp_user = ''.join(random_mod.choices(string.ascii_lowercase, k=6)) + ''.join(random_mod.choices(string.digits, k=4))
                            temp_email = f"{temp_user}@{temp_domain}"
                            print(f"Temp email for verification: {temp_email}")
                            
                            # Cập nhật email khôi phục vào ms_account.txt và notes
                            try:
                                live_profile = manager.get_profile(profile_id)
                                if live_profile:
                                    ms_acc_file = account_file(live_profile)
                                    if ms_acc_file.exists():
                                        old_acc = ms_acc_file.read_text(encoding="utf-8").strip()
                                        if old_acc and "|" in old_acc:
                                            # Tránh nối chuỗi nếu đã có email khôi phục này
                                            if temp_email not in old_acc:
                                                new_acc = old_acc + f"|{temp_email}"
                                                ms_acc_file.write_text(new_acc, encoding="utf-8")
                                    
                                    # Thêm vào thẻ notes
                                    old_notes = live_profile.notes or ""
                                    if temp_email not in old_notes:
                                        live_profile.notes = (old_notes + f"\nMail khôi phục: {temp_email}").strip()
                                        manager._save()
                            except Exception as e:
                                print(f"Lỗi khi lưu temp_email: {e}")
                            
                            
                            # Trang "Thêm địa chỉ email" - điền email temp vào
                            email_filled = False
                            try:
                                # Đợi trang "Thêm địa chỉ email" load
                                email_selector = 'input[type="email"], input[name="EmailAddress"], input#iProofEmail, input[name="Email"], input#Email, input.fui-Input__input, input[type="text"]'
                                page.wait_for_selector(email_selector, timeout=10000)
                                email_field = page.locator(email_selector).first
                                email_field.wait_for(state="visible", timeout=5000)
                                type_like_human(email_field, temp_email, timeout=3000, delay=35)
                                page.wait_for_timeout(500)
                                print(f"Filled temp email: {temp_email}")
                                
                                # Click Tiếp theo
                                next_btn = page.locator('input[type="submit"], button[type="submit"], button:has-text("Tiếp theo"), button:has-text("Next")')
                                if next_btn.count() > 0:
                                    next_btn.first.click()
                                else:
                                    page.keyboard.press("Enter")
                                print("Clicked Next after temp email")
                                page.wait_for_timeout(3000)
                                email_filled = True
                            except Exception as e:
                                print(f"Error filling temp email: {e}")
                            
                            # CHỈ poll TinyHost API nếu đã điền email thành công
                            if email_filled:
                                otp_code = None
                                print(f"Polling TinyHost inbox for OTP... ({temp_email})")
                                for attempt in range(5):  # thử 5 lần, mỗi lần cách 5 giây = 25s
                                    page.wait_for_timeout(5000)
                                    em = tinyhost_check_inbox(temp_domain, temp_user)
                                    if em:
                                        body_text = em.get("body", "") or ""
                                        otp_code = extract_otp_code(body_text)
                                        if otp_code:
                                            print("OTP found")
                                            break
                                        else:
                                            print(f"Email found but no OTP in body: {body_text[:100]}")
                                    else:
                                        print(f"Waiting for OTP email... attempt {attempt+1}/5")
                                
                                if not otp_code:
                                    print("OTP not received after 5 attempts. Clicking back to retry with new email...")
                                    try:
                                        # Click nút Quay lại
                                        back_clicked = page.evaluate("""() => {
                                            const b = document.querySelector('button#back-button, button[data-testid="leftArrowIcon"], button[aria-label="Quay lại"], button[aria-label="Back"]');
                                            if (b) { b.click(); return true; }
                                            return false;
                                        }""")
                                        if back_clicked:
                                            print("Clicked back button!")
                                        else:
                                            back_btn = page.locator('button#back-button, button[aria-label="Quay lại"], button[aria-label="Back"]')
                                            if back_btn.count() > 0:
                                                back_btn.first.click(force=True)
                                                print("Clicked back button via locator!")
                                        page.wait_for_timeout(3000)
                                        
                                        # Bây giờ ta ở trang "Thêm địa chỉ email" - điền email temp MỚI
                                        email_selector2 = 'input[type="email"], input[name="EmailAddress"], input#iProofEmail, input[name="Email"], input#Email, input.fui-Input__input, input[type="text"]'
                                        page.wait_for_selector(email_selector2, timeout=8000)
                                        email_field2 = page.locator(email_selector2).first
                                        
                                        # Tạo email temp mới
                                        temp_domain2 = tinyhost_get_random_domain()
                                        temp_user2 = ''.join(random_mod.choices(string.ascii_lowercase, k=6)) + ''.join(random_mod.choices(string.digits, k=4))
                                        temp_email2 = f"{temp_user2}@{temp_domain2}"
                                        print(f"Retrying with new temp email: {temp_email2}")
                                        
                                        # Cập nhật email khôi phục thứ 2 vào ms_account.txt và notes
                                        try:
                                            live_profile = manager.get_profile(profile_id)
                                            if live_profile:
                                                ms_acc_file = account_file(live_profile)
                                                if ms_acc_file.exists():
                                                    old_acc = ms_acc_file.read_text(encoding="utf-8").strip()
                                                    if old_acc and "|" in old_acc:
                                                        if temp_email2 not in old_acc:
                                                            new_acc = old_acc + f"|{temp_email2}"
                                                            ms_acc_file.write_text(new_acc, encoding="utf-8")
                                                
                                                old_notes = live_profile.notes or ""
                                                if temp_email2 not in old_notes:
                                                    live_profile.notes = (old_notes + f"\nMail khôi phục (2): {temp_email2}").strip()
                                                    manager._save()
                                        except Exception as e:
                                            print(f"Lỗi khi lưu temp_email2: {e}")
                                        
                                        
                                        # Xóa email cũ và điền mới
                                        type_like_human(email_field2, temp_email2, timeout=3000, delay=35)
                                        page.wait_for_timeout(500)
                                        
                                        # Click Tiếp theo
                                        next_btn2 = page.locator('input[type="submit"], button[type="submit"], button:has-text("Tiếp theo"), button:has-text("Next")')
                                        if next_btn2.count() > 0:
                                            next_btn2.first.click()
                                        else:
                                            page.keyboard.press("Enter")
                                        print("Clicked Next after new temp email")
                                        page.wait_for_timeout(3000)
                                        
                                        # Poll lại với email mới (10 lần nữa)
                                        print(f"Polling TinyHost for OTP with new email... ({temp_email2})")
                                        for attempt2 in range(10):
                                            page.wait_for_timeout(5000)
                                            em2 = tinyhost_check_inbox(temp_domain2, temp_user2)
                                            if em2:
                                                body_text2 = em2.get("body", "") or ""
                                                otp_code = extract_otp_code(body_text2)
                                                if otp_code:
                                                    print("OTP found on retry")
                                                    break
                                                else:
                                                    print(f"Email found but no OTP: {body_text2[:100]}")
                                            else:
                                                print(f"Waiting for OTP (retry)... attempt {attempt2+1}/10")
                                    except Exception as e_back:
                                        print(f"Error on back/retry: {e_back}")
                                
                                if otp_code:
                                    # Điền mã OTP vào trang "Nhập mã của bạn"
                                    try:
                                        if fill_and_submit_otp(page, otp_code):
                                            print("Submitted OTP code")
                                            page.wait_for_timeout(3000)
                                    except Exception as e:
                                        print(f"Error filling OTP: {e}")
                                else:
                                    print("OTP not received after all retries. Moving on...")
                        except Exception as e:
                            print(f"Error handling protection page: {e}")
                        
                        continue
                        
                    # 0.5. Popup "Chúng tôi đang cập nhật các điều khoản của mình" (account.live.com/tou/accrue)
                    # Phải click nút "Tiếp theo" (data-testid=primaryButton) để tiếp tục
                    try:
                        if "account.live.com/tou" in cur_url or "tou/accrue" in cur_url:
                            tiep_theo_btn = page.locator('button[data-testid="primaryButton"], input[type="submit"][value="Tiếp theo"], input[type="submit"][value="Next"], button:has-text("Tiếp theo"), button:has-text("Next")')
                            if tiep_theo_btn.count() > 0 and tiep_theo_btn.first.is_visible():
                                tiep_theo_btn.first.click()
                                print("Clicked 'Tiếp theo' on Microsoft ToS update page!")
                                page.wait_for_timeout(1500)
                                _send_escape_to_foreground_security_prompt()
                                if _click_microsoft_kmsi_yes(page):
                                    print("Watchdog: Đã bấm 'Yes' tại trang Stay signed in ngay sau ToS!")
                                page.wait_for_timeout(1000)
                                continue
                            else:
                                clicked = page.evaluate("""() => {
                                    const btns = document.querySelectorAll('button, input[type="submit"]');
                                    for(let b of btns) {
                                        const t = (b.innerText || b.value || '').trim().toLowerCase();
                                        if(t === 'tiếp theo' || t === 'next') {
                                            b.click();
                                            return true;
                                        }
                                    }
                                    return false;
                                }""")
                                if clicked:
                                    print("Clicked 'Tiếp theo' on Microsoft ToS via JS!")
                                    page.wait_for_timeout(1500)
                                    _send_escape_to_foreground_security_prompt()
                                    if _click_microsoft_kmsi_yes(page):
                                        print("Watchdog: Đã bấm 'Yes' tại trang Stay signed in ngay sau ToS!")
                                    page.wait_for_timeout(1000)
                                    continue
                    except Exception as e:
                        pass

                    if stop_for_manual_step():
                        return
                    # 1.5. Đóng popup Cookie nếu che mất giao diện
                    try:
                        cookie_btn = page.locator('button:has-text("Chấp nhận tất cả Cookies"), button:has-text("Accept all Cookies")').first
                        if cookie_btn.is_visible(timeout=500):
                            cookie_btn.click(force=True)
                    except: pass

                    # 2. Trang chủ Higgsfield bắt đăng nhập lại
                    if "higgsfield.ai/auth/sign-in" in cur_url or ("higgsfield.ai" in cur_url and "login.microsoftonline" not in cur_url):
                        ms_btn = page.locator('button:has-text("Continue with Microsoft")')
                        if ms_btn.count() > 0 and ms_btn.first.is_visible():
                            ms_btn.first.click(force=True)
                            print("Clicked 'Continue with Microsoft' again after redirect")
                            page.wait_for_timeout(3000)
                            continue
                            
                    # 3. Form nhập email lại (nếu có)
                    try:
                        email_el_exists = page.evaluate("""() => {
                            const el = document.getElementById('i0116');
                            return el && el.offsetParent !== null;
                        }""")
                        if email_el_exists:
                            email_input = page.locator('#i0116:visible').first
                            type_like_human(email_input, ms_email, timeout=3000, delay=35)
                            next_button = page.locator(
                                '#idSIButton9:visible, button[data-testid="primaryButton"]:visible, '
                                'button[type="submit"]:visible, input[type="submit"]:visible'
                            )
                            if next_button.count() > 0:
                                next_button.first.click(timeout=3000)
                            else:
                                email_input.press("Enter")
                            print("Filled email again by keyboard")
                            page.wait_for_timeout(3000)
                            continue
                    except Exception as e:
                        print(f"Error re-filling email: {e}")
                        
                    # 4. Form nhập password lại (nếu có)
                    try:
                        pwd_el_exists = page.evaluate("""() => {
                            const sels = ['#i0118', 'input[name="passwd"]', 'input[type="password"]:not(.moveOffScreen)', '#passwordEntry'];
                            for (const s of sels) {
                                const el = document.querySelector(s);
                                if (el && el.offsetParent !== null) return true;
                            }
                            return false;
                        }""")
                        if pwd_el_exists:
                            password_input = page.locator(
                                '#i0118:visible, input[name="passwd"]:visible, '
                                'input[type="password"]:not(.moveOffScreen):visible, #passwordEntry:visible'
                            ).first
                            type_like_human(password_input, ms_password, timeout=3000, delay=40)
                            submit_button = page.locator(
                                '#idSIButton9, button[data-testid="primaryButton"], '
                                'button[type="submit"], input[type="submit"]'
                            ).first
                            if submit_button.count() > 0 and submit_button.is_enabled():
                                submit_button.click(timeout=3000)
                            else:
                                password_input.press("Enter")
                            print("Filled password again by keyboard")
                            page.wait_for_timeout(4000)
                            continue
                    except Exception as e:
                        print(f"Error re-filling password: {e}")
                        
                    # 5. Trang thiết lập Security Key (bảng đen FIDO2) -> Bấm Hủy (Cancel)
                    if _is_microsoft_security_key_challenge(cur_url):
                        _dismiss_microsoft_security_key_challenge(page)
                        page.wait_for_timeout(800)
                        if _click_microsoft_kmsi_yes(page):
                            print("Watchdog: Đã tắt Security Key và bấm 'Yes' tại trang Stay signed in!")
                            page.wait_for_timeout(2000)
                            continue
                        if not wait_for_security_key_resolution():
                            return
                        continue
                            
                    # 7. Nút Có (Yes) / Chấp nhận (Accept) - Duy trì đăng nhập / Cho phép ứng dụng
                    if _click_microsoft_kmsi_yes(page):
                        print("Watchdog: Đã bấm 'Yes' tại trang Stay signed in!")
                        continue
                    yes_btn = page.locator('button[data-testid="appConsentPrimaryButton"], input#idSIButton9, button#idSIButton9, button#acceptButton, input#acceptButton, button#idBtn_Accept, input#idBtn_Accept, input[value*="Có"], input[value*="Yes"], input[value*="Chấp nhận"], input[value*="Accept"], button:has-text("Có"), button:has-text("Yes"), button:has-text("Chấp nhận")')
                    if yes_btn.count() > 0 and yes_btn.first.is_visible():
                        yes_btn.first.click(force=True)
                        print("Clicked Yes / Accept")
                        continue
                    else:
                        clicked_yes_js = page.evaluate("""() => {
                            const btns = document.querySelectorAll('button, input[type="submit"], input[type="button"], a');
                            for (let b of btns) {
                                if (b.getAttribute('data-testid') === 'appConsentPrimaryButton') {
                                    b.click();
                                    return true;
                                }
                                const t = (b.innerText || b.value || '').trim().toLowerCase();
                                const tn = t.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
                                if (t === 'có' || tn === 'co' || t === 'yes' || tn.includes('chap nhan') || t === 'accept' || b.id === 'idSIButton9' || b.id === 'acceptButton' || b.id === 'idBtn_Accept') {
                                    // Kiểm tra xem nút có đang bị ẩn không
                                    const style = window.getComputedStyle(b);
                                    if (style.display !== 'none' && style.visibility !== 'hidden') {
                                        b.click();
                                        return true;
                                    }
                                }
                            }
                            return false;
                        }""")
                        if clicked_yes_js:
                            print("Clicked Yes / Accept via JS fallback")
                            continue

                else:
                    if not captcha_active and not signup_options.get("manual_open"):
                        set_watchdog_note("⚠️ Hết giờ chờ sau khi tải lại trang")
                        print("Watchdog: không hoàn tất sau khi tải lại và kiểm tra lại.")
                        close_after_stall()
                        return

                if captcha_active:
                    if signup_options.get("manual_open"):
                        keep_open = True
                        print("Watchdog: hết thời gian chờ Cloudflare; giữ Chrome mở để người dùng xác minh.")
                    else:
                        keep_open = False
                        with _signup_lock:
                            signup_options["keep_open"] = False
                        print("Watchdog: hết thời gian chờ Cloudflare; đóng Chrome để tránh treo profile.")
                    set_watchdog_note("⚠️ Hết giờ chờ xác minh người" if not signup_options.get("manual_open") else "⚠️ Xác minh người")
                    try:
                        page.bring_to_front()
                    except Exception:
                        pass
                    return

                restore_watchdog_note()

                if signup_options["manual_open"]:
                    free_gen_tag = check_free_gen_full_flow(
                        page, profile_id, fast_first_step_ms=FREE_GEN_MANUAL_FIRST_WAIT_MS,
                        **({'compact_view': True} if check_free_gen_compact else {}),
                        **({'steps': signup_options['check_free_gen_steps']} if signup_options.get('check_free_gen_steps') is not None else {}),
                    )
                    return

                # Login status comes only from the rendered video navigation.
                try:
                    if page.url != HIGGSFIELD_URL and "genjutsu" not in page.url:
                        navigate_higgsfield(page, HIGGSFIELD_URL)
                    login_state = wait_video_login_state(page, timeout_ms=video_login_timeout_ms)
                    if login_state is not True:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                        login_state = wait_video_login_state(page, timeout_ms=video_login_timeout_ms)
                    if login_state is True:
                        print("Đã đăng nhập: trang video đã hiển thị menu tài khoản.")
                        free_gen_tag = check_free_gen_full_flow(
                            page, profile_id, timeout_ms=FREE_GEN_AUTO_RETRY_WAIT_MS,
                            fast_first_step_ms=FREE_GEN_AUTO_FIRST_WAIT_MS,
                            confirm_reload=True, page_settle_ms=FREE_GEN_AUTO_SETTLE_MS,
                            negative_grace_ms=FREE_GEN_AUTO_NEGATIVE_GRACE_MS,
                            **({'compact_view': True} if check_free_gen_compact else {}),
                            **({'steps': signup_options['check_free_gen_steps']} if signup_options.get('check_free_gen_steps') is not None else {}),
                        )
                        if free_gen_tag == "không free":
                            keep_open = False
                            with _signup_lock:
                                signup_options["keep_open"] = False
                    else:
                        set_watchdog_note("lỗi login" if login_state is False else "chưa xác định đăng nhập")
                        print("Chưa xác nhận đăng nhập sau các lần tự thử lại; đã đưa về trang video.")
                except Exception as login_error:
                    print(f"Lỗi kiểm tra đăng nhập: {login_error}")
        except Exception as e:
            if signup_options.get("cancelled_by_browser_close") or (signup_runner is not None and signup_runner.poll() is not None):
                print("Chrome đã đóng; dừng luồng tạo acc của phiên đó.")
            else:
                print(f"Auto signup FATAL err: {e}")
        finally:
            # Publish this worker's own result, never the profile's old tag.
            # A newer signup replaces this object and cannot be overwritten by
            # a late worker finishing after its browser was closed.
            with _signup_lock:
                if _signup_last_results.get(profile_id) is signup_options:
                    signup_options["result_tag"] = free_gen_tag
                    signup_options["result_done"] = True
            if signup_runner is not None and signup_runner.poll() is not None:
                keep_open = False
            elif close_after_recovery_retries:
                keep_open = False
            elif signup_options.get("manual_open"):
                keep_open = True
            else:
                with _signup_lock:
                    keep_open = signup_options.get("keep_open", False)

            try:
                if not keep_open:
                    p.stop()
            except: pass
            try:
                if not keep_open:
                    # Serialize cleanup with a new launch and never close its runner.
                    from app.browser import profile_lock
                    with profile_lock(profile.id):
                        with running_lock:
                            current_runner = running_browsers.get(profile.id)
                        if current_runner is signup_runner:
                            close_result = close_profile(profile.id)
                        else:
                            close_result = {"status": "superseded"}
                    if close_result.get("status") == "closed":
                        if free_gen_tag is not None or login_state is True:
                            print(f"Đã đóng Chrome cho profile {profile.name} sau khi hoàn tất cập nhật.")
                        else:
                            print(f"Đã đóng Chrome cho profile {profile.name} sau khi dừng luồng tự động.")
                    elif close_result.get("status") == "not_running":
                        print(f"Chrome cho profile {profile.name} đã đóng trước đó.")
                    elif close_result.get("status") == "superseded":
                        print("Phiên Chrome cũ đã kết thúc; không đóng phiên mới.")
                    else:
                        print(f"Không đóng được Chrome cho profile {profile.name}: {close_result.get('message', close_result)}")
                else:
                    print(f"Giữ Chrome mở cho profile {profile.name} theo yêu cầu.")
            except Exception as close_error:
                print(f"Lỗi đóng Chrome cho profile {profile.name}: {close_error}")
            finally:
                with _signup_lock:
                    if _signup_runner_owners.get(profile_id) is signup_runner:
                        _signup_runner_owners.pop(profile_id, None)
                        _running_signups.discard(profile_id)
                        _signup_options.pop(profile_id, None)

    threading.Thread(target=run_auto_signup, daemon=True).start()
    return {"ok": True, "message": "Bắt đầu Auto Login Higgsfield (Microsoft)..."}

@router.post("/api/profiles/{profile_id}/set-ms-account")
def set_ms_account(profile_id: str, payload: dict = Body(...)):
    """Lưu thông tin tài khoản Microsoft vào profile. Format: email|password|token|guid"""
    raw = payload.get("raw", "").strip()
    if not raw:
        raise HTTPException(400, "Thiếu dữ liệu tài khoản")
    
    parts = raw.split("|")
    if len(parts) < 2:
        raise HTTPException(400, "Sai định dạng. Cần: email|password hoặc email|password|token|guid")
    
    email = parts[0].strip()
    normalized_email = _normalize_account_email(email)
    if not normalized_email or '\n' in raw or '\r' in raw:
        raise HTTPException(400, "Email hoặc định dạng tài khoản không hợp lệ")
    with manager._lock:
        profile = manager.get_profile(profile_id)
        if not profile: raise HTTPException(404, "Profile not found")
        if normalized_email in _profile_account_emails(exclude_profile_id=profile_id):
            raise HTTPException(409, f"Email {email} đã tồn tại ở profile khác, không lưu trùng")

        save_account(profile, raw)
    
    return {"ok": True, "email": email, "message": f"Đã lưu tài khoản {email}"}

@router.post("/api/settings/max_retries")
def set_max_retries(val: int = Form(...)):
    global GLOBAL_MAX_RETRIES
    if val > 0:
        GLOBAL_MAX_RETRIES = val
    return {"ok": True}


class ExtensionApplyReq(BaseModel):
    profile_id: Optional[str] = None
    extensions: str

@router.post("/api/extensions/apply")
def apply_extensions(req: ExtensionApplyReq):
    ext_str = req.extensions.replace("\n", ";").strip(";")
    if req.profile_id:
        p = manager.get_profile(req.profile_id)
        if p:
            p.extensions = ext_str
            manager._save()
    else:
        for p in manager.list_profiles():
            p.extensions = ext_str
        manager._save()
    return {"ok": True, "message": "Đã lưu tiện ích thành công!"}

@router.post('/api/profiles/{profile_id}/reload_tab')
def reload_profile_tab(profile_id: str):
    p = manager.get_profile(profile_id)
    if not p:
        raise HTTPException(404, 'Not found')
    with running_lock:
        runner = running_browsers.get(profile_id)
        active_dir = getattr(runner, "profile_dir", p.user_data_dir)
    port_file = Path(active_dir) / 'cdp_port.txt'
    if not port_file.exists():
        return {'ok': False, 'message': 'Chrome chua mo'}
    port = port_file.read_text().strip()
    if not port:
        return {'ok': False, 'message': 'Chrome chua mo'}
    def _do_reload():
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            try:
                browser = connect_profile_browser(pw.chromium, f'http://localhost:{port}')
                ctx = browser.contexts[0]
                target_page = None
                for page in ctx.pages:
                    if 'higgsfield.ai' in page.url:
                        target_page = page
                        break
                if not target_page and ctx.pages:
                    target_page = ctx.pages[0]
                if target_page:
                    target_page.reload(timeout=15000)
            except Exception as e:
                print('Loi reload CDP:', e)
    import threading
    threading.Thread(target=_do_reload, daemon=True).start()
    return {'ok': True}


@router.post('/api/profiles/{profile_id}/create-acc-br')
def create_acc_br_endpoint(
    profile_id: str,
    engine: str = "cloakbrowser",
    generate_ip: bool = False,
    generate_hma: bool = False,
    hma_region: str = "europe",
    headless: bool = False,
):
    profile = manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(404, "Profile not found")

    import time
    from pathlib import Path
    from app.browser import is_running, launch_profile_with_fallback, profile_runtime_dir
    from app.models import LaunchRequest

    # 1. Khởi động Chrome nếu chưa chạy
    if not is_running(profile_id):
        req = LaunchRequest(
            headless=headless,
            manual_open=True,
            keep_open_after_check=True,
            enable_ext=True,
            engine=engine,
            generate_ip=generate_ip,
            generate_hma=generate_hma,
            hma_region=hma_region,
        )
        res = launch_profile_with_fallback(profile, req)
        if res.get("status") not in ("launched", "already_running"):
            raise HTTPException(500, f"Không thể mở Chrome: {res.get('message')}")
        time.sleep(2.0)

    # 2. Lấy CDP port
    runtime_dir = profile_runtime_dir(profile, engine)
    target_dirs = [Path(runtime_dir), Path(profile.user_data_dir)]

    port = None
    for attempt in range(30):
        for pdir in target_dirs:
            for fname in ("cdp_port.txt", "DevToolsActivePort"):
                fpath = pdir / fname
                if fpath.exists():
                    try:
                        lines = fpath.read_text(encoding="utf-8").strip().splitlines()
                        if lines and lines[0].strip().isdigit():
                            port = int(lines[0].strip())
                            break
                    except Exception:
                        pass
            if port:
                break
        if port:
            break
        time.sleep(0.5)

    if not port:
        raise HTTPException(400, "Không tìm thấy CDP port của Chrome profile này. Hãy thử mở Chrome trước!")

    # 3. Kết nối Playwright CDP, mở trang Browserling và chờ hiện chữ remaining
    TARGET_URL = "https://www.browserling.com/browse/win10/chrome156/https://higgsfield.ai/genjutsu-create"

    from playwright.sync_api import sync_playwright
    with pw_lock:
        pw = sync_playwright().start()

    try:
        browser = connect_profile_browser(pw.chromium, f"http://localhost:{port}")
        context = browser.contexts[0]

        # Tìm tab đang ở Browserling hoặc dùng tab có sẵn
        page = None
        for pg in context.pages:
            if not pg.is_closed() and "browserling.com" in pg.url:
                page = pg
                break

        if not page:
            for pg in context.pages:
                if not pg.is_closed() and pg.url in ("about:blank", "chrome://newtab/"):
                    page = pg
                    break

        if not page:
            page = context.new_page()

        if "browserling.com/browse" not in page.url:
            print(f"[{profile_id}] Đang mở trang: {TARGET_URL}")
            page.goto(TARGET_URL, timeout=60000)

        try:
            page.bring_to_front()
        except Exception:
            pass

        # Đợi xíu thấy nó hiện chữ remaining (<span class="notice-title">remaining</span>)
        print(f"[{profile_id}] Đang đợi chữ 'remaining' xuất hiện...")
        try:
            page.wait_for_selector("span.notice-title", timeout=45000)
        except Exception:
            page.wait_for_selector("text=remaining", timeout=20000)

        found_text = ""
        for _ in range(30):
            el = page.locator("span.notice-title").first
            if el.count() > 0:
                txt = el.inner_text().strip()
                if "remaining" in txt.lower():
                    found_text = txt
                    break
            if page.locator("text=remaining").count() > 0:
                found_text = page.locator("text=remaining").first.inner_text().strip()
                break
            time.sleep(1)

        if not found_text:
            found_text = "remaining"

        print(f"[{profile_id}] ✅ TẠO ACC BR: Đã thấy chữ remaining ({found_text}) tại {page.url}!")
        return {
            "ok": True,
            "message": f"Đã mở Browserling & thấy '{found_text}'",
            "text": found_text,
            "url": page.url
        }
    except Exception as e:
        print(f"[{profile_id}] ❌ Lỗi TẠO ACC BR: {e}")
        raise HTTPException(500, f"Lỗi TẠO ACC BR: {str(e)}")
    finally:
        # Ngắt kết nối Playwright client, giữ nguyên Chrome và các tab mở
        try:
            pw.stop()
        except Exception:
            pass

