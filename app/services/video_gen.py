from app.downloads import configure_browser_downloads, connect_profile_browser, downloads_folder, save_video_file
from app.services.video_history import confirm_generation, refresh_video_history, schedule_video_recheck, set_status_zoom_80
import asyncio
import threading
import time
import os
import json
import re
import shutil
from pathlib import Path
from typing import Optional, List, Dict
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Body, Request, Form
from fastapi.responses import FileResponse, JSONResponse

from app.core.state import pw_lock, video_tasks, video_tasks_chat, check_video_task_ids, MAX_RETRIES, save_video_tasks_cache
from app.core.config import BASE_DIR, STATIC_DIR, DATA_DIR, PROFILES_FILE
from app.models import ProfileCreate, LaunchRequest
from app.manager import manager
from app.browser_sessions import BROWSER_LABELS, STANDARD_ENGINES, record_browser_open, record_higgsfield_login
from app import standard_browsers
from app.browser import launch_profile_with_fallback, close_profile, is_running, list_running, profile_debug_ports
from app.browser_settings import browser_launch_options
from app.services.browser_navigation import install_higgsfield_pricing_guard, install_vpn_welcome_guard
from app.services.higgsfield_popups import install_upgrade_plan_guard
from app.services.higgsfield_quiz import handle_quiz_step
from app.services.higgsfield_login import (
    VIDEO_GET_STARTED, has_higgsfield_login_dialog, is_microsoft_login_page, read_free_gens,
    start_higgsfield_microsoft_fallback, video_login_state,
)
from app.services.microsoft_recovery import (
    MICROSOFT_PASSWORD_LOCKOUT_MESSAGE,
    click_microsoft_looks_good,
    has_microsoft_password_lockout,
)

def _send_reference_images(page, paths):
    """Send files from the opened image picker only."""
    button = page.get_by_role("button", name="Upload media", exact=True)
    try:
        button.wait_for(state="visible", timeout=5000)
    except Exception:
        # Some pickers use an unlabelled "+" tile with an image input inside the dialog.
        image_input = page.locator('[role="dialog"]:visible input[type="file"][accept*="image/" i]:not([accept*="video/" i])')
        if image_input.count() != 1:
            raise RuntimeError("Không xác định được ô tải ảnh tham chiếu.")
        image_input.set_input_files(paths)
        return

    with page.expect_file_chooser(timeout=10000) as opened:
        button.click(timeout=10000)
    chooser = opened.value
    accepted = {item.strip().lower() for item in (chooser.element.get_attribute("accept") or "").split(",") if item.strip()}
    image_extensions = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".heic", ".heif"}
    if accepted and "*/*" not in accepted and not (accepted & image_extensions) and not any(item.startswith("image/") for item in accepted):
        raise RuntimeError("Ô tải tệp đang mở không nhận ảnh tham chiếu.")
    chooser.set_files(paths)


def _select_images_and_close_picker(page, cards, image_button, needed):
    """Close the picker only after the requested images are marked or attached."""
    card_states = """(cards, needed) => cards.slice(0, needed).map(card => {
        const marked = '[aria-pressed="true"], [aria-selected="true"], [aria-checked="true"], '
            + '[data-selected="true"], [data-state="selected"], [data-state="checked"]';
        return card.matches(marked) || !!card.querySelector(marked + ', input:checked') ||
            [...card.querySelectorAll('svg[class*="check" i]')].some(icon => icon.getClientRects().length);
    })"""
    # Some versions only expose selection through thumbnails next to the image button.
    image_field = image_button.locator(
        "xpath=ancestor::*[.//button[@aria-label='Preview' and @data-multiplier-field-action='true']]"
        "[not(.//button[contains(@aria-label, 'reference video')])][1]"
    )
    previews = image_field.locator('button[aria-label="Preview"][data-multiplier-field-action="true"]:visible')
    for index in range(needed):
        states = cards.evaluate_all(card_states, needed)
        if len(states) < needed:
            raise RuntimeError(f"Thư viện chỉ có {len(states)}/{needed} ảnh.")
        if all(states) or previews.count() == needed:
            break
        if not states[index]:
            cards.nth(index).click(timeout=5000)

    deadline = time.monotonic() + 5
    while True:
        marked_count = sum(cards.evaluate_all(card_states, needed))
        attached_count = previews.count()
        if marked_count == needed or attached_count == needed:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Chưa xác nhận đủ {needed} ảnh (đã đánh dấu {marked_count}, đã gắn {attached_count}).")
        page.wait_for_timeout(100)

    close = page.get_by_role("button", name="Close assets picker", exact=True)
    close.click(timeout=5000)
    close.wait_for(state="hidden", timeout=5000)


def _return_to_genjutsu_composer(page, *, is_lite=False, gen_mode="motion_transfer", timeout_ms=15000):
    """Return from Edit Video to the requested Genjutsu composer after uploading."""
    model_pattern = re.compile(
        r"^Higgsfield\s+Genjutsu\s*(?:\(\s*Lite\s*\)|Lite)$" if is_lite
        else r"^Higgsfield\s+Genjutsu$",
        re.I,
    )
    model_name = "Higgsfield Genjutsu Lite" if is_lite else "Higgsfield Genjutsu"

    def wait_until(predicate, message):
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return
            except Exception:
                if page.is_closed():
                    raise
            page.wait_for_timeout(100)
        raise RuntimeError(message)

    create_tab = page.get_by_role("tab", name=re.compile(r"^Create video$", re.I)).last
    create_tab.wait_for(state="visible", timeout=timeout_ms)
    if create_tab.get_attribute("aria-selected") != "true":
        create_tab.click(timeout=timeout_ms)
    wait_until(
        lambda: create_tab.get_attribute("aria-selected") == "true",
        "Không chuyển được sang tab Create video sau khi tải video.",
    )

    model_trigger = page.locator(
        'button[data-model-select-trigger="true"]:visible, button[aria-label="Model"]:visible'
    ).last

    def model_is_selected():
        if model_trigger.count() and model_trigger.is_visible():
            if model_trigger.get_by_text(model_pattern, exact=True).count():
                return True
            label = re.sub(r"^\s*Model\s*", "", model_trigger.inner_text(timeout=1000), flags=re.I).strip()
            return bool(model_pattern.fullmatch(label))
        # Some Genjutsu composers replace the Model trigger after selection.
        # Require both the model URL and its reference-video field in that case.
        from urllib.parse import parse_qs, urlsplit
        model = parse_qs(urlsplit(page.url).query).get("model", [])
        target = "genjutsu-lite" if is_lite else "genjutsu"
        reference = page.locator(
            'button[aria-label*="Add a reference video" i]:visible'
        ).last
        has_reference = reference.count() > 0
        if is_lite:
            return model == [target] and has_reference
        has_genjutsu_tabs = (
            page.get_by_role("tab", name=re.compile(r"^Motion transfer$", re.I)).count() > 0
            and page.get_by_role("tab", name=re.compile(r"^Objects swap$", re.I)).count() > 0
        )
        if not has_reference or not has_genjutsu_tabs:
            return False
        if model == [target]:
            return True
        # Older composers may not update the URL. In that case, the visible
        # model button must share a panel with the reference field, not merely
        # be an unrelated button elsewhere on the page.
        selected_buttons = page.locator('button:visible').filter(
            has=page.get_by_text(model_pattern, exact=True)
        )
        reference_element = reference.element_handle(timeout=1000)
        return any(
            selected_buttons.nth(i).evaluate("""(button, reference) => {
                if (button.closest('[role=dialog], [role=menu], [role=listbox]')) return false;
                for (let parent = button.parentElement; parent && parent !== document.body; parent = parent.parentElement)
                    if (parent.contains(reference)) return true;
                return false;
            }""", reference_element) for i in range(selected_buttons.count())
        )

    wait_until(
        lambda: model_trigger.count() > 0 or model_is_selected(),
        "Không thấy nút Model hoặc giao diện Genjutsu sau khi mở Create video.",
    )

    if not model_is_selected():
        # A menu may already be open; do not toggle it closed in that case.
        matching_text = page.get_by_text(model_pattern, exact=True)
        all_options = page.locator(
            'button:visible:not([data-model-select-trigger="true"]):not([aria-label="Model"])'
        ).filter(has=matching_text)
        prior_options = all_options.element_handles()
        opened_menu = False

        def menu_options():
            dialogs = page.locator('[role="dialog"]:visible')
            dialog_options = dialogs.locator(
                'button:visible:not([data-model-select-trigger="true"]):not([aria-label="Model"])'
            ).filter(has=matching_text)
            if dialogs.count():
                return dialog_options.all()
            if not opened_menu:
                return []
            # Fallback for a menu without role=dialog: only consider options
            # that became visible when the model menu was opened.
            fresh = []
            for candidate in all_options.all():
                try:
                    if not any(candidate.evaluate("(el, old) => el === old", old) for old in prior_options):
                        fresh.append(candidate)
                except Exception:
                    continue
            return fresh

        visible_dialog_option = page.locator(
            '[role="dialog"]:visible button:visible:not([data-model-select-trigger="true"])'
        ).filter(has=matching_text)
        if visible_dialog_option.count() == 0:
            model_trigger.click(timeout=timeout_ms)
            opened_menu = True
        try:
            wait_until(
                lambda: bool(menu_options()),
                f"Không thấy {model_name} trong menu Model.",
            )
        except RuntimeError:
            if not is_lite:
                raise
            # Older Lite layouts have no separate Lite menu entry. The app
            # already opens this URL at the start of the same task; returning
            # to it keeps Lite distinct from the regular Genjutsu model.
            print("  -> Không thấy Lite trong menu; trở lại trang Genjutsu Lite.", flush=True)
            page.goto(
                "https://higgsfield.ai/ai/video?model=genjutsu-lite",
                wait_until="domcontentloaded", timeout=30000,
            )
            wait_until(model_is_selected, "Không xác nhận được giao diện Genjutsu Lite.")
        else:
            options = menu_options()
            if len(options) != 1:
                raise RuntimeError(f"Không xác định được duy nhất mục {model_name} trong menu Model.")
            option = options[0]
            if not option.is_enabled():
                raise RuntimeError(f"Model {model_name} đang bị vô hiệu hóa.")
            option.click(timeout=timeout_ms)
            wait_until(model_is_selected, f"Đã chọn {model_name} nhưng chưa xác nhận được model.")
            print(f"  -> Đã chọn model {model_name}.", flush=True)
    else:
        print(f"  -> Model {model_name} đã được chọn.", flush=True)

    if not is_lite:
        mode_name = "Objects swap" if gen_mode == "objects_swap" else "Motion transfer"
        mode_tab = page.get_by_role("tab", name=re.compile(rf"^{re.escape(mode_name)}$", re.I)).last
        mode_tab.wait_for(state="visible", timeout=timeout_ms)
        if mode_tab.get_attribute("aria-selected") != "true":
            mode_tab.click(timeout=timeout_ms)
        wait_until(
            lambda: mode_tab.get_attribute("aria-selected") == "true",
            f"Không chuyển được sang chế độ {mode_name}.",
        )
        print(f"  -> Đã chọn chế độ {mode_name}.", flush=True)

    reference_button = page.locator('button[aria-label*="Add a reference video" i]:visible').last
    reference_button.wait_for(state="visible", timeout=timeout_ms)
    return reference_button


def _select_uploaded_reference_video(page, reference_button, file_name):
    """Select the newly uploaded video from the Create Video asset library."""
    reference_button.click(timeout=5000, force=True)
    print("  -> Đã mở Add a reference video trong Create Video.", flush=True)

    all_tab = page.get_by_role("tab", name="All", exact=True).last
    all_tab.wait_for(state="visible", timeout=15000)
    all_tab.click(timeout=5000, force=True)
    print("  -> Đã mở tab All; tìm video vừa upload.", flush=True)

    # Upload media is not a selectable card. New uploads appear first in All.
    asset_cards = page.locator('div[data-assets-picker-selectable-card="true"]:visible')
    asset_count = 0
    for _ in range(30):
        asset_count = asset_cards.count()
        if asset_count > 0:
            break
        page.wait_for_timeout(1000)
    if asset_count == 0:
        raise RuntimeError("Tab All chưa có card thư viện để chọn")
    print(f"  -> Tab All có {asset_count} card thư viện.", flush=True)

    # Video previews may only mount on hover. Otherwise retain the existing
    # fallback to the first card, where the newest upload is expected.
    newest_asset = None
    for card_index in range(asset_count):
        candidate = asset_cards.nth(card_index)
        try:
            candidate.scroll_into_view_if_needed(timeout=3000)
            candidate.hover(timeout=3000)
            candidate.locator("video").wait_for(state="attached", timeout=1200)
            newest_asset = candidate
            break
        except Exception:
            continue
    if newest_asset is None:
        newest_asset = asset_cards.first
        print("  -> Preview video chưa mount trong DOM; sẽ chọn card đầu tiên của All.", flush=True)
    newest_asset_id = newest_asset.get_attribute("aria-label") or "(không có ID)"
    print(f"  -> Đang chọn card video trong All: {newest_asset_id}.", flush=True)
    newest_asset.scroll_into_view_if_needed(timeout=5000)
    newest_asset.click(timeout=5000, force=True)
    page.wait_for_timeout(800)

    attached_video = page.locator('button[aria-label="Remove video"]:visible').last
    try:
        attached_video.wait_for(state="visible", timeout=8000)
    except Exception:
        try:
            if newest_asset.get_attribute("aria-pressed") != "true":
                newest_asset.press("Enter", timeout=3000)
                print("  -> Card chưa gắn video; gửi Enter để chọn card.", flush=True)
        except Exception:
            pass

    try:
        picker_close = page.locator('button[aria-label="Close assets picker"]:visible').last
        if picker_close.is_visible(timeout=1200):
            picker_close.click(timeout=5000, force=True)
            print("  -> Đã đóng picker sau khi chọn video.", flush=True)
    except Exception:
        pass

    try:
        attached_video.wait_for(state="visible", timeout=15000)
    except Exception as e:
        raise RuntimeError(
            f"Đã chọn video trong thư viện nhưng chưa thấy video gắn vào Create Video: {e}"
        )
    print(f"  -> Đã gắn video mới nhất ({file_name}) vào Create Video.", flush=True)


def _close_blank_tabs(context, keep_page=None):
    """Close stray about:blank/new-tab pages while preserving one useful browser tab."""
    try:
        pages = [page for page in context.pages if not page.is_closed()]
        if not pages:
            return
        keep = keep_page if keep_page in pages else None
        useful_pages = [
            page for page in pages
            if page.url and page.url not in ("about:blank", "chrome://newtab/")
        ]
        if keep is None and useful_pages:
            keep = useful_pages[0]
        if keep is None:
            keep = pages[0]

        for page in pages:
            if page is keep:
                continue
            if page.url in ("about:blank", "chrome://newtab/"):
                try:
                    page.close()
                except Exception:
                    pass
    except Exception:
        pass

def _open_browser_with_fp(p, profile, ext_path, attempt=1, enable_ext_btn2=False, is_headless=False, engine="chrome", generate_ip=False, reuse_existing=True):
    """Mở trình duyệt với Random FP và kích hoạt extension
    only_navigator=True: chỉ bật nút 1 (Spoof Navigator) - dùng khi cần tải ảnh
    close_old_tabs=True: đóng hết các tab cũ khi mở lên (chỉ dùng cho video creation)
    """
    # Nếu chrome đang mở, ưu tiên dùng chrome đó
    from app.browser import profile_runtime_dir
    from app.browser import ensure_profile_network_mode
    from app.fingerprint import get_proxy_dict
    ensure_profile_network_mode(profile, generate_ip=generate_ip, engine=engine)
    runtime_dir = profile_runtime_dir(profile, engine)
    if reuse_existing and p is not None:
        for port in profile_debug_ports(runtime_dir):
            try:
                browser = connect_profile_browser(p.chromium, f"http://127.0.0.1:{port}", timeout=3000)
                context = browser.contexts[0]
            except Exception:
                continue
            install_vpn_welcome_guard(context)
            install_upgrade_plan_guard(context)
            install_higgsfield_pricing_guard(context)
            _close_blank_tabs(context)
            record_browser_open(runtime_dir)
            return context, True
            
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        "--restore-last-session",
        "--lang=vi-VN",
        "--accept-lang=vi-VN,vi",
    ]
    # AliasMode starts with its default device settings, as in Check Video.
    if engine == "cloakbrowser":
        args.append("--fingerprint=" + str(profile.fingerprint.get("random_id", 123456)))
    # Bỏ tải extension và cờ automation mặc định của Playwright để tránh lộ bot
    ignore_args = ["--disable-extensions", "--enable-automation", "--enable-unsafe-swiftshader"]
    extension_dirs = []
    
    # Tao extension badge ten tai khoan (ACC) o goc tren ben trai
    try:
        from app.extensions import ensure_account_badge_extension
        badge_dir = ensure_account_badge_extension(runtime_dir, profile.name)
        if badge_dir and badge_dir not in extension_dirs:
            extension_dirs.append(badge_dir)
    except Exception as e:
        print(f"Err creating account badge ext: {e}")

    try:
        from app.extensions import resolve_extension_paths
        extension_dirs.extend(resolve_extension_paths(profile.extensions, Path(runtime_dir)))
    except Exception as e:
        print(f"Err loading profile extensions: {e}")
    if generate_ip:
        oneclick_dir = Path(DATA_DIR) / "extensions" / "1clickvpn"
        urban_dir = Path(DATA_DIR) / "extensions" / "urbanvpn"
        has_any_vpn = (oneclick_dir / "manifest.json").is_file() or (urban_dir / "manifest.json").is_file()
        if not has_any_vpn:
            raise RuntimeError("Sinh IP: chưa cài tiện ích 1ClickVPN hoặc UrbanVPN cho trình duyệt")
        # Add both candidates temporarily; filter_proxy_extensions() keeps exactly
        # one provider, selected by active_vpn.txt, before Chrome is launched.
        for vpn_dir in (oneclick_dir, urban_dir):
            if (vpn_dir / "manifest.json").is_file():
                resolved = str(vpn_dir.resolve())
                if resolved not in extension_dirs:
                    extension_dirs.append(resolved)
    try:
        global_ext_dir = Path(DATA_DIR) / "extensions"
        if global_ext_dir.exists():
            for ext_folder in global_ext_dir.iterdir():
                if ext_folder.is_dir() and str(ext_folder.resolve()) not in extension_dirs:
                    extension_dirs.append(str(ext_folder.resolve()))
    except Exception as e:
        print(f"Global extension load err: {e}")
        
    from app.browser_settings import filter_proxy_extensions
    profile_proxy = getattr(profile, "proxy", None)
    extension_dirs = filter_proxy_extensions(
        extension_dirs, generate_ip=generate_ip, profile_proxy=bool(profile_proxy)
    )
    try:
        from app.extensions import pin_active_vpn_extension
        pin_active_vpn_extension(runtime_dir)
    except Exception as exc:
        print(f"VPN pin update failed: {exc}")
    if not generate_ip and not profile_proxy:
        from app.extensions import direct_connection_extension
        extension_dirs.append(direct_connection_extension(runtime_dir))
    if extension_dirs:
        joined_extensions = ",".join(extension_dirs)
        args.append(f"--disable-extensions-except={joined_extensions}")
        args.append(f"--load-extension={joined_extensions}")
        
    if is_headless:
        pass
        
    from app.browser_settings import get_algo_proxy
    if profile_proxy:
        raw_proxy = get_proxy_dict(profile_proxy)
        algo_proxy = raw_proxy
    else:
        raw_proxy = get_algo_proxy(profile.name)
        if raw_proxy:
            from app.proxy_forwarder import start_forwarder
            local_server = start_forwarder(raw_proxy)
            algo_proxy = {"server": local_server}
        else:
            algo_proxy = None

    try:
        from app.browser_settings import get_global_args
        args.extend(get_global_args(raw_proxy, engine=engine, generate_ip=generate_ip, profile_proxy=bool(profile_proxy)))
    except Exception as e:
        pass
        
    args.append("--remote-debugging-port=0")
    
    # Xoá file port cũ để tránh đọc nhầm
    try:
        active_port_file = Path(runtime_dir) / "DevToolsActivePort"
        if active_port_file.exists(): active_port_file.unlink()
        cdp_file = Path(runtime_dir) / "cdp_port.txt"
        if cdp_file.exists(): cdp_file.unlink()
    except: pass
        
    if engine == "cloakbrowser":
        from cloakbrowser import launch_persistent_context
        # CloakBrowser tự động xử lý extension_paths và ignore_default_args
        cloak_args = [a for a in args if not a.startswith("--load-extension=") and not a.startswith("--disable-extensions-except=")]
        cloak_kwargs = {
            "user_data_dir": runtime_dir,
            "headless": False,
            "args": cloak_args,
            "proxy": algo_proxy
        }
        
        if extension_dirs:
            cloak_kwargs["extension_paths"] = extension_dirs
            
        if p is None:
            context = launch_persistent_context(**cloak_kwargs)
        else:
            # Dùng Playwright hiện tại; không khởi tạo Sync API lần hai.
            from app.browser_settings import BINARY
            context = p.chromium.launch_persistent_context(
                runtime_dir, executable_path=str(BINARY), headless=False,
                proxy=algo_proxy, ignore_default_args=ignore_args, args=args,
            )
    else:
        if engine == "aliasmode":
            from app.aliasmode import ensure_binary
            browser_options = {"executable_path": str(ensure_binary())}
        elif engine in STANDARD_ENGINES:
            browser_options = {"executable_path": str(standard_browsers.executable(p.chromium, engine))}
        else:
            browser_options = browser_launch_options()
        context = p.chromium.launch_persistent_context(
            runtime_dir,
            headless=False,
            timeout=30000,
            proxy=algo_proxy,
            **browser_options,
            ignore_default_args=ignore_args,
            args=args,
        )
    configure_browser_downloads(context)
        
    try:
        import json
        cfg = json.loads((Path(__file__).parent.parent.parent / 'data' / 'config.json').read_text())
        if cfg.get('block_media'):
            def block_media_route(route, request):
                if request.resource_type in ['image', 'media', 'font'] and request.method == 'GET':
                    route.abort()
                else:
                    route.fallback()
            context.route('**/*', block_media_route)
    except: pass

    install_vpn_welcome_guard(context)
    install_upgrade_plan_guard(context)
    install_higgsfield_pricing_guard(context)
    from app.services.stealth import install_stealth_guard
    install_stealth_guard(context)
    try:
        from app.extensions import install_account_badge
        install_account_badge(context, profile.name)
    except Exception as e:
        print(f"Err installing account badge: {e}")

    # Chrome tự xử lý download 100% native - Không chặn, không xử lý bằng Playwright để tránh crash/lỗi .crdownload

    try:
        import time
        for _ in range(20):
            active_port_file = Path(runtime_dir) / "DevToolsActivePort"
            if active_port_file.exists():
                lines_port = active_port_file.read_text().splitlines()
                if lines_port:
                    Path(runtime_dir, "cdp_port.txt").write_text(lines_port[0])
                    break
            time.sleep(0.5)
    except: pass


    record_browser_open(runtime_dir)
    return context, False

def _activate_canvas_spoof(context, ext_path):
    """Kích hoạt Spoof Canvas SAU khi đã upload ảnh thành công"""
    return # Không mở popup extension này nữa theo yêu cầu
    try:
        ext_page = context.new_page()
        ext_page.goto("chrome-extension://facgnnelgcipeopfbjcajpaibhhdjgcp/popup.html", wait_until="load", timeout=5000)
        ext_page.wait_for_timeout(500)
        try:
            ext_page.evaluate("""() => {
                const btns = Array.from(document.querySelectorAll('*'));
                const canOff = btns.find(e => e.innerText === 'Spoof Canvas');
                if (canOff) canOff.click();
            }""")
        except:
            pass
        ext_page.close()
    except:
        pass

def _handle_auto_login(page, video_tasks, task_id):
    if "auth.bfl.ai" in page.url:
        if video_tasks and task_id:
            video_tasks[task_id]["message"] = "Trang yêu cầu đăng nhập. Đang tự động điền mật khẩu..."
        try:
            page.wait_for_timeout(3000)
            email = page.evaluate("""() => {
                const el = document.querySelector('input[type="email"], input[name="email"], input[name="identifier"]');
                if (el && el.value) return el.value;
                const match = document.body.innerText.match(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}/);
                return match ? match[0] : null;
            }""")
            
            if email:
                pwd = email.split('@')[0] + '@H1'
                
                page.wait_for_timeout(500)
                try:
                    import random
                    import time
                    p_loc = page.locator('input[type="password"], input[name="password"]')
                    p_loc.wait_for(state="visible", timeout=5000)
                    p_loc.click()
                    time.sleep(0.5)
                    for char in pwd:
                        p_loc.press_sequentially(char)
                        time.sleep(random.uniform(0.05, 0.25))
                except:
                    # Fallback nếu click/type lỗi
                    page.evaluate(f"""(pwd) => {{
                        const pEl = document.querySelector('input[type="password"], input[name="password"]');
                        if (pEl) {{
                            const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                            nativeSetter.call(pEl, pwd);
                            pEl.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            pEl.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        }}
                    }}""", pwd)
                
                page.wait_for_timeout(500)
                
                page.evaluate("""() => {
                    const btns = document.querySelectorAll('button');
                    for (let b of btns) {
                        const t = (b.innerText || "").toLowerCase();
                        if (t.includes('sign in') || t.includes('continue')) {
                            b.click();
                            break;
                        }
                    }
                }""")
                
                try:
                    page.wait_for_url("**/dashboard.bfl.ai/**", timeout=15000)
                except: pass
                
                page.wait_for_timeout(3000)
        except:
            pass

def _fill_form(page, context, ext_path, prompt, img1_path, img2_path, video_tasks, task_id, is_retry=False):
    """Điền prompt + upload ảnh vào bfl.ai. Trả về True nếu OK."""
    _handle_auto_login(page, video_tasks, task_id)
    
    # Đợi textarea
    try:
        page.wait_for_selector("textarea[placeholder*='Describe']", timeout=15000)
    except:
        return False

    # Điền prompt bằng JS (tránh overlay chặn)
    page.evaluate("""(text) => {
        const ta = document.querySelector("textarea[placeholder*='Describe']");
        if (ta) {
            const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
            nativeSetter.call(ta, text);
            ta.dispatchEvent(new Event('input', { bubbles: true }));
            ta.dispatchEvent(new Event('change', { bubbles: true }));
        }
    }""", prompt)
    page.wait_for_timeout(800)

    if is_retry:
        # Nếu là retry, ảnh đã được lưu ở session bfl.ai nên KHÔNG CẦN TẢI LẠI
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Form đã sẵn sàng (bỏ qua bước tải ảnh)."}
        return True

    # Bỏ ảnh cũ trước khi tải ảnh mới (kể cả khi không có ảnh mới cũng bỏ)
    try:
        page.evaluate("""() => {
            const removeBtns = document.querySelectorAll("button[aria-label^='Remove']");
            removeBtns.forEach(b => b.click());
        }""")
        page.wait_for_timeout(1000)
    except:
        pass

    # Click nút "All parameters" để hiện phần tải ảnh (giao diện bfl.ai mới cập nhật)
    try:
        page.evaluate("""() => {
            const btns = document.querySelectorAll("button");
            for (let b of btns) {
                if (b.innerText && b.innerText.toUpperCase().includes('ALL PARAMETERS')) {
                    b.click();
                    break;
                }
            }
        }""")
        page.wait_for_timeout(1000)
    except:
        pass

    img1_ok = False
    if img1_path and Path(img1_path).exists():
        # Upload ảnh 1 - Start frame (Spoof Canvas CHƯA được bật ở bước này)
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang tải ảnh 1 (Start frame)..."}
        try:
            with page.expect_file_chooser(timeout=5000) as fc_info:
                page.locator("button[aria-label='Attach start frame']").click()
            fc_info.value.set_files(img1_path)
            page.wait_for_timeout(2000)
            img1_ok = True
        except:
            try:
                page.locator("input[type='file']").first.set_input_files(img1_path)
                page.wait_for_timeout(2000)
                img1_ok = True
            except Exception as e:
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": f"Cảnh báo tải ảnh 1: {e}"}

    # ✅ Ảnh 1 đã upload thành công → Giờ mới bật Spoof Canvas an toàn
    if img1_ok:
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Ảnh 1 OK! Đang kích hoạt Spoof Canvas..."}
        _activate_canvas_spoof(context, ext_path)
        page.wait_for_timeout(500)

    # Upload ảnh 2 - End frame (optional)
    if img2_path and Path(img2_path).exists():
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang tải ảnh 2 (End frame)..."}
        try:
            with page.expect_file_chooser(timeout=5000) as fc_info:
                page.locator("button[aria-label='Attach end frame']").click()
            fc_info.value.set_files(img2_path)
            page.wait_for_timeout(2000)
        except:
            try:
                page.locator("input[type='file']").nth(1).set_input_files(img2_path)
                page.wait_for_timeout(2000)
            except:
                pass
    return True

def _get_generating_status(page, target_prompt=None) -> str:
    """Kiểm tra xem có xuất hiện 'GENERATING' hoặc 'QUEUED' ở giữa màn hình không và lấy text"""
    try:
        snippet = ""
        if target_prompt:
            snippet = " ".join(target_prompt.split())[:30].strip()
            
        result = page.evaluate("""(snippet) => {
            function findStatusText(container) {
                const allElements = Array.from(container.querySelectorAll('*'));
                for (let el of allElements) {
                    if (el.children.length === 0) {
                        const txt = (el.innerText || "").toUpperCase().trim();
                        if (txt.startsWith('QUEUED') || txt.startsWith('GENERATING')) {
                            if (txt.includes('VOLUME')) continue;
                            const parent = el.parentElement;
                            if (parent) {
                                const pText = parent.innerText.replace(/\\n/g, ' ');
                                if (pText.length < 50 && pText.match(/\\d/)) {
                                    return pText;
                                }
                            }
                        }
                    }
                }
            }
            
            if (snippet) {
                const articles = document.querySelectorAll('article');
                for (let a of articles) {
                    if (a.textContent.includes(snippet)) {
                        return findStatusText(a);
                    }
                }
            } else {
                return findStatusText(document);
            }
        }""", snippet)
        return result
    except:
        return None

def _is_rate_limited(page) -> bool:
    """Kiểm tra xem có bị lỗi hệ thống (Rate limited, 503, Over capacity) không"""
    try:
        result = page.evaluate("""() => {
            const allText = (document.body.innerText || "").toUpperCase();
            return allText.includes('RATE LIMITED') || 
                   allText.includes('SYSTEM_ERROR') ||
                   allText.includes('SERVICE ISSUE') ||
                   allText.includes('STATUS 503') ||
                   allText.includes('OVER CAPACITY');
        }""")
        return result
    except:
        return False

def _get_new_video_url(page, target_prompt: str):
    """Lấy URL video MỚI nhất có chứa prompt tương ứng. Đảm bảo 100% không bắt nhầm video cũ."""
    try:
        snippet = " ".join(target_prompt.split())[:30].strip()
        result = page.evaluate("""(snippet) => {
            const articles = document.querySelectorAll('article');
            for (let a of articles) {
                if (a.textContent.includes(snippet)) {
                    const videos = a.querySelectorAll('video');
                        if (v.src && v.src.startsWith('http')) return v.src;
                        if (s && s.src && s.src.startsWith('http')) return s.src;
                    }
                }
            }
        }""", snippet)
        
        if result:
            return result
    except:
        pass
    return None

def _send_video_to_telegram(video_path, token=None, chat_id=None, caption=""):
    try:
        from app.services.telegram import send_video_to_telegram
        send_video_to_telegram(video_path, token, chat_id, caption)
    except Exception as e:
        print(f"[Telegram] Lỗi gọi module gửi Telegram: {e}")

def _prepare_video_network(context, task_id, profile_id, generate_ip, generate_hma=False, hma_region="europe"):
    if generate_ip:
        from app.services.vpn_ip import connect_unique_vpn_ip
        video_tasks[task_id].update(
            status="running", vpn_enabled=True,
            message="Đang kết nối Sinh IP EXTVPN (1Click -> HMA -> Urban -> HMA)..."
        )
        print(f"Task {task_id}: Sinh IP EXTVPN ON - bat dau quy trinh 1Click -> HMA -> Urban -> HMA", flush=True)
        if generate_hma:
            vpn_info = connect_unique_vpn_ip(context, profile_id, rotate_hma_first=True, hma_region=hma_region)
        else:
            vpn_info = connect_unique_vpn_ip(context, profile_id)
        video_tasks[task_id].update(
            vpn_ip=vpn_info["ip"], vpn_country=vpn_info["country"],
            message=f"Đã kết nối VPN: {vpn_info['country']} — IP {vpn_info['ip']}",
        )
        return

    if generate_hma:
        video_tasks[task_id].update(
            status="running", vpn_enabled=True,
            message="Đang đổi sang quốc gia ngẫu nhiên qua HMA VPN (Logic nút 6)..."
        )
        print(f"Task {task_id}: Sinh IP HMA ON - rotating country via HMA VPN", flush=True)
        from app.services.hma_vpn import rotate_hma_random_country
        hma_info = rotate_hma_random_country(region=hma_region)
        ip_str = hma_info.get("ip", "")
        country_str = hma_info.get("country", "HMA")
        video_tasks[task_id].update(
            vpn_ip=ip_str, vpn_country=country_str,
            message=f"Đã đổi IP HMA: {country_str} — IP {ip_str}",
        )
        return

    video_tasks[task_id].update(
        vpn_enabled=False,
        message="Sinh IP đang tắt: mở Chrome bằng kết nối hiện tại.",
    )
    print(f"Task {task_id}: Sinh IP OFF - skip VPN", flush=True)


def _existing_generation_status(context):
    """Return an already-running generation label found in the opened profile."""
    for page in list(getattr(context, "pages", [])):
        if page.is_closed():
            continue
        try:
            text = page.locator("body").inner_text(timeout=2500)
        except Exception:
            continue
        for label in ("Generating", "Processing"):
            if any(line.strip() == label for line in text.splitlines()):
                return label
    return None


def run_video_automation(task_id, prompt, media_paths, profile_id, save_path, is_headless=False, enable_ext=False, enable_ext_btn2=False, tg_enabled=False, tg_token="", tg_chat_id="", gen_mode="motion_transfer", engine="chrome", generate_ip=False, generate_hma=False, hma_region="europe", higgs_model="vip"):
    """Background thread: mở higgsfield.ai, đăng nhập Microsoft, upload ảnh, nhập prompt và tạo video."""
    from playwright.sync_api import sync_playwright
    import urllib.parse
    import uuid
    import time
    from pathlib import Path

    if not save_path:
        save_path = str(downloads_folder())
    else:
        save_path = str(Path(save_path))

    standard = engine in STANDARD_ENGINES
    if engine != "aliasmode":
        manager.randomize_fingerprint(profile_id)
    profile = manager.get_profile(profile_id)
    if not profile:
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": "Profile not found"}
        return

    from app.services import j2proxy
    try:
        profile, j2_enabled = j2proxy.profile_for_launch(profile)
    except j2proxy.J2ProxyError as error:
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": str(error)}
        return
    if j2_enabled:
        generate_ip = False
        generate_hma = False

    if enable_ext:
        ext_path = str((Path(BASE_DIR) / "data" / "extensions" / "fingerprint_spoofer").absolute())
    else:
        ext_path = None
    global GLOBAL_MAX_RETRIES

    browser_label = BROWSER_LABELS.get(engine, "Chrome")
    video_tasks.setdefault(task_id, {}).update(
        status="running",
        message=f"Đang mở {browser_label}...",
        recheck_after_minutes=None,
        video_recheck=None,
    )
    video_tasks_chat[task_id] = {"messages": [], "queue": []}
    is_retrying = False

    try:
        from datetime import datetime
        opened_at = datetime.now().strftime("%H:%M %d/%m")
        note = f"Đang tạo video ({opened_at})"
        if manager.update_notes(profile_id, note):
            profile.notes = note
    except Exception as error:
        print(f"Lỗi cập nhật ghi chú lúc bắt đầu tạo video: {error}")

    def sync_chat(pg):
        if task_id not in video_tasks_chat: return
        try:
            msgs = pg.evaluate("""() => {
                try {
                    // CÁCH CHẮC CHẮN NHẤT: Bắt thẳng vào trái tim của mọi tin nhắn (khung chứa chữ)
                    let textContainers = Array.from(document.querySelectorAll('.container-enLQFx, .container-fBOrXO, [data-message-id]'));
                    
                    if (textContainers.length === 0) return [{role: "bot", text: "DEBUG: Không tìm thấy bất kỳ thẻ text nào trong DOM!"}];

                    const results = textContainers.map(node => {
                        // Tránh lấy trùng lặp nếu querySelectorAll lấy cả cha lẫn con
                        // Ưu tiên lấy text từ container trong cùng
                        let txt = node.innerText || node.textContent || "";
                        txt = txt.replace('Tải về cho Windows', '').trim();
                        
                        // Xác định User/Bot bằng cách dò ngược lên các thẻ cha xem có đặc điểm của User không
                        const isUser = node.classList.contains('justify-end') || 
                                       (node.closest && node.closest('.justify-end') !== null) ||
                                       (node.parentElement && node.parentElement.classList.contains('justify-end'));
                                       
                        return { role: isUser ? "user" : "bot", text: txt };
                    }).filter(Boolean);
                    
                    if (results.length === 0) return [{role: "bot", text: `DEBUG: Tìm thấy ${textContainers.length} thẻ nhưng bị filter do rỗng!`}];
                    
                    // Lọc bỏ các tin nhắn bị trùng lặp (giữ lại cái dài nhất nếu bị lồng nhau)
                    const uniqueResults = [];
                    for(let r of results) {
                        const existing = uniqueResults.find(x => x.text === r.text || x.text.includes(r.text) || r.text.includes(x.text));
                        if(!existing) {
                            uniqueResults.push(r);
                        } else if (r.text.length > existing.text.length) {
                            // Cập nhật lại nếu tìm thấy chuỗi bao hàm dài hơn
                            existing.text = r.text;
                        }
                    }
                    return uniqueResults;
                } catch(e) {
                    return [{role: "bot", text: "Lỗi bóc tách: " + e.message}];
                }
            }""")
            if msgs is not None:
                video_tasks_chat[task_id]["messages"] = msgs
            
            while len(video_tasks_chat[task_id]["queue"]) > 0:
                msg = video_tasks_chat[task_id]["queue"].pop(0)
                try:
                    input_loc = pg.locator("div[contenteditable='true']").first
                    input_loc.fill(msg)
                    pg.wait_for_timeout(500)
                    input_loc.press("Enter")
                except: pass
        except: pass

    p = context = None
    try:
        if engine == "cloakbrowser":
            p = None
            context, connected_via_cdp = _open_browser_with_fp(p, profile, ext_path, attempt=1, enable_ext_btn2=enable_ext_btn2, is_headless=is_headless, engine=engine, generate_ip=generate_ip)
        else:
            with pw_lock:
                p = sync_playwright().start()
            context, connected_via_cdp = _open_browser_with_fp(p, profile, ext_path, attempt=1, enable_ext_btn2=enable_ext_btn2, is_headless=is_headless, engine=engine, generate_ip=generate_ip)

        video_tasks[task_id]["browser_opened_at_ts"] = time.time()
        print(f"Create Video: Chrome đã sẵn sàng ({engine})", flush=True)

        existing_status = _existing_generation_status(context)
        if existing_status:
            video_tasks[task_id].update(
                status="done",
                existing_generation=True,
                message=f"Đã thấy video đang làm từ trước (trạng thái {existing_status}); đã đóng Chrome, không đổi IP.",
            )
            print(f"Task {task_id}: found existing {existing_status}; close Chrome without VPN", flush=True)
            return
        
        # Ưu tiên tab Higgsfield/login đang mở; nếu không có thì dùng tab nội dung
        # đầu tiên, cuối cùng mới dùng about:blank để tránh bỏ nhầm tab chính.
        page = None
        for _ in range(5):
            pages = [candidate for candidate in context.pages if not candidate.is_closed()]
            page = next((candidate for candidate in pages if any(host in candidate.url for host in (
                "higgsfield.ai", "login.microsoftonline.com", "login.live.com", "account.live.com"
            ))), None)
            if page is None:
                page = next((candidate for candidate in pages if candidate.url not in (
                    "about:blank", "chrome://newtab/"
                )), None)
            if page is None and pages:
                page = pages[0]
            if page is not None:
                break
            try:
                page = context.new_page()
                break
            except Exception as e:
                print(f"Lỗi lấy page, thử lại sau 1s: {e}")
                time.sleep(1)
        
        if not page:
            raise Exception("Không thể khởi tạo tab Chrome. Vui lòng tắt thủ công Chrome của profile này và thử lại!")
            
        # Đóng tab trắng và tab dư; giữ lại đúng tab sẽ dùng cho tác vụ.
        _close_blank_tabs(context, keep_page=page)
        for extra_page in list(context.pages):
            if extra_page is not page:
                try:
                    extra_page.close()
                except Exception:
                    pass

        # (ĐÃ BỎ CẮT COOKIE HIGGSFIELD ĐỂ GIỮ TRẠNG THÁI LOGIN TỪ PROFILE)
        # video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang giả lập máy tính hoàn toàn mới (Clear Cookies)..."}
        # ... đoạn code xóa cookie đã bị vô hiệu hóa ...

        # Thêm script tự động đóng popup liên tục
        page.add_init_script("""
            setInterval(() => {
                const dialogs = document.querySelectorAll('div[role="dialog"]');
                for (let dialog of dialogs) {
                    const text = dialog.innerText || "";
                    if (text.includes('Claim Free Generation') || text.includes('Explore styles') || text.includes('RESTYLE') || text.includes('New in Genjutsu') || text.includes('Restyle')) {
                        const closeBtn = dialog.querySelector('button[aria-label="Close"], button[aria-label*="close"], button svg.lucide-x') || dialog.querySelector('button.absolute');
                        if (closeBtn) {
                            try { closeBtn.click(); } catch(e) {}
                        }
                    }
                }
            }, 1000);
        """)

        # ── BƯỚC 1: Mở higgsfield.ai/chat ──────────────────────────────────
        is_lite = (higgs_model and "lite" in str(higgs_model).lower()) or (profile and getattr(profile, "notes", None) and "lite" in str(profile.notes).lower())
        video_model_url = "https://higgsfield.ai/ai/video?model=genjutsu-lite" if is_lite else "https://higgsfield.ai/ai/video?model=genjutsu"
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": f"Đang mở higgsfield.ai ({'LITE' if is_lite else 'VIP'})..."}
        page.goto(video_model_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)

        # OAuth có thể mở Microsoft ở tab/popup mới. Luôn thao tác trên trang
        # đăng nhập hiện hành thay vì mặc định giữ tab Higgsfield ban đầu.
        higgsfield_page = page

        def select_login_page():
            try:
                open_pages = [candidate for candidate in context.pages if not candidate.is_closed()]
            except Exception:
                return higgsfield_page
            auth_page = next((candidate for candidate in reversed(open_pages) if any(
                host in candidate.url for host in (
                    "login.microsoftonline.com", "login.live.com", "account.live.com"
                )
            )), None)
            if auth_page is not None:
                return auth_page
            app_page = next((candidate for candidate in reversed(open_pages) if "higgsfield.ai" in candidate.url), None)
            return app_page or higgsfield_page

        def wait_for_login_page(milliseconds):
            """Allow OAuth popups to close while continuing on a surviving page."""
            deadline = time.monotonic() + milliseconds / 1000
            while time.monotonic() < deadline:
                candidate = select_login_page()
                if candidate.is_closed():
                    time.sleep(0.2)
                    continue
                try:
                    candidate.wait_for_timeout(min(500, max(1, int((deadline - time.monotonic()) * 1000))))
                except Exception:
                    if not candidate.is_closed():
                        raise
            candidate = select_login_page()
            if candidate.is_closed():
                raise RuntimeError("Chrome đã đóng trong lúc đăng nhập.")
            return candidate

        def has_higgsfield_login_button(pg):
            try:
                return bool(pg.evaluate("""() => {
                    const visible = el => {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
                    };
                    return Array.from(document.querySelectorAll('button, a, [role="button"]')).some(el =>
                        visible(el) && /^(log in|login|sign in|đăng nhập)$/i.test((el.innerText || el.getAttribute('aria-label') || '').trim())
                    );
                }"""))
            except Exception:
                return False
        
        # Xử lý trang lỗi "This page is temporarily unavailable"
        try:
            if page.locator("text='This page is temporarily unavailable'").is_visible(timeout=3000):
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "higgsfield bị lỗi tạm thời, đang ấn Refresh..."}
                page.locator("button:has-text('Refresh')").click(timeout=3000)
                page.wait_for_timeout(5000)
        except:
            pass

        def wait_for_manual_slider_challenge(pg, checkpoint=""):
            """Pause and wait while a visual challenge is present in any page/frame."""
            challenge_selectors = (
                "#ddv1-captcha-container, #captcha__frame__bottom .sliderContainer, .sliderContainer"
            )

            def find_visible_challenge():
                try:
                    frames = list(pg.frames)
                except Exception:
                    frames = [pg.main_frame]
                for frame in frames:
                    try:
                        loc = frame.locator(challenge_selectors)
                        for index in range(loc.count()):
                            candidate = loc.nth(index)
                            if candidate.is_visible():
                                return frame, candidate
                    except Exception:
                        continue
                return None, None

            frame, challenge = find_visible_challenge()
            if challenge is None:
                return False

            if is_headless:
                raise RuntimeError(
                    "Trang đang yêu cầu CAPTCHA nhưng Chrome chạy ẩn nên không thể xác minh thủ công. "
                    "Hãy tắt Chạy ẩn Chrome và chạy lại tác vụ."
                )

            message = (
                "⚠️ Đang chờ xác minh CAPTCHA trên Chrome. "
                "Hãy tự hoàn tất thử thách trong cửa sổ Chrome; tác vụ sẽ tiếp tục khi CAPTCHA đóng."
            )
            video_tasks[task_id] = {
                **video_tasks.get(task_id, {}),
                "status": "running",
                "message": message,
            }
            print(
                f"Task {task_id}: phát hiện CAPTCHA ({frame.url if frame else 'frame chưa rõ'})"
                f"{f' tại {checkpoint}' if checkpoint else ''}; tạm dừng chờ xác minh thủ công.",
                flush=True,
            )

            for waited in range(300):
                task = video_tasks.get(task_id, {})
                if task.get("force_stop"):
                    raise RuntimeError("Đã dừng trong lúc chờ người dùng xác minh CAPTCHA.")
                try:
                    frame, challenge = find_visible_challenge()
                    if challenge is None:
                        video_tasks[task_id] = {
                            **video_tasks.get(task_id, {}),
                            "status": "running",
                            "message": "✅ Đã xác minh xong CAPTCHA; tiếp tục tạo video...",
                        }
                        print(f"Task {task_id}: slider CAPTCHA đã đóng; tiếp tục automation.", flush=True)
                        return True
                except Exception:
                    video_tasks[task_id] = {
                        **video_tasks.get(task_id, {}),
                        "status": "running",
                        "message": "✅ Đã xác minh xong CAPTCHA; tiếp tục tạo video...",
                    }
                    print(f"Task {task_id}: không còn thấy slider CAPTCHA; tiếp tục automation.", flush=True)
                    return True
                if waited and waited % 15 == 0:
                    print(f"Task {task_id}: vẫn đang chờ xác minh CAPTCHA thủ công...", flush=True)
                pg.wait_for_timeout(1000)

            raise RuntimeError("Hết 5 phút chờ xác minh CAPTCHA thủ công trên Chrome.")

        def check_popups(pg):
            wait_for_manual_slider_challenge(pg, "check_popups")
            try:
                pg.evaluate("""() => {
                    // Xóa popup Confirm Age
                    const btns = Array.from(document.querySelectorAll('button, div[role="button"], span'));
                    const confirmBtn = btns.reverse().find(el => el.innerText && (
                        el.innerText.trim() === 'Confirm' || 
                        el.innerText.trim() === 'Xác nhận' ||
                        el.innerText.trim() === 'OK' ||
                        el.innerText.trim() === 'Ok'
                    ));
                    if (confirmBtn) {
                        confirmBtn.click();
                    }
                    
                    // Xóa popup Upgrade Ads
                    const adsCloseBtn = document.querySelector('button.fixed.z-40.rounded-full');
                    if (adsCloseBtn) {
                        adsCloseBtn.click();
                    }
                }""")
            except:
                pass

        # Đăng ký handoff cho cả CAPTCHA nằm trong iframe (DataDome) lẫn DOM chính.
        # Khi locator xuất hiện, Playwright dừng trước thao tác tiếp theo để người dùng xử lý.
        captcha_handler_frames = set()

        def install_captcha_locator_handler(frame):
            frame_key = id(frame)
            if frame_key in captcha_handler_frames or not hasattr(page, "add_locator_handler"):
                return
            try:
                for selector in (
                    "#ddv1-captcha-container:visible",
                    "#captcha__frame__bottom .sliderContainer:visible",
                    ".sliderContainer:visible",
                ):
                    page.add_locator_handler(
                        frame.locator(selector).first,
                        lambda _locator: wait_for_manual_slider_challenge(page, "locator handler"),
                    )
                captcha_handler_frames.add(frame_key)
            except Exception as handler_error:
                print(
                    f"Task {task_id}: không cài được CAPTCHA handler cho frame {frame.url}: {handler_error}",
                    flush=True,
                )

        try:
            for frame in list(page.frames):
                install_captcha_locator_handler(frame)
            page.on("frameattached", install_captcha_locator_handler)
            page.on("framenavigated", install_captcha_locator_handler)
        except Exception as handler_error:
            print(f"Task {task_id}: không cài được CAPTCHA handoff handler: {handler_error}", flush=True)

        wait_for_manual_slider_challenge(page, "sau khi mở trang Higgsfield")

        # ── BƯỚC 2: Kiểm tra đã login chưa (Dựa vào sự tồn tại của nút Log In) ──
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Kiểm tra trạng thái đăng nhập..."}
        already_logged_in = False
        try:
            # Đợi cho trang load xong và các phần tử ổn định
            try:
                page.wait_for_load_state("load", timeout=10000) # Dùng load thay vì networkidle cho lẹ
            except:
                pass
            
            # ── BƯỚC 2: Kiểm tra đã login chưa (Chờ giao diện load xong chữ 'Use free gens' hoặc nút 'Log In') ──
            is_logged_in = False
            try:
                # Vòng lặp chờ thông minh (tối đa 15 giây) để React load xong dữ liệu
                for _ in range(30):
                    # CTA đăng nhập là dấu hiệu dứt khoát: các nút menu chung
                    # trên header không được xem nhầm là avatar tài khoản.
                    if has_higgsfield_login_button(page):
                        print("--- Trang vẫn hiện nút Login -> Chưa đăng nhập.")
                        is_logged_in = False
                        break

                    # 0. Quét xem có Modal Login mở sẵn không
                    try:
                        has_welcome = page.evaluate("""() => {
                            const html = document.body.innerText.toLowerCase();
                            return html.includes('welcome to higgsfield') || html.includes('continue with microsoft') || html.includes('log in to unlock more features');
                        }""")
                        if has_welcome:
                            print("--- Đã thấy bảng Login/Welcome -> Chưa login!")
                            is_logged_in = False
                            break
                    except: pass
                    
                    # 1. Quét tìm công tắc free generations (dấu hiệu chắc chắn đã login)
                    try:
                        has_free_gens = page.locator(
                            '[data-generation-free-gens="true"], '
                            '[role="switch"][aria-label="Use free gens"], '
                            '[role="switch"][aria-label="Use free generations"]'
                        ).first.is_visible(timeout=500)
                        if has_free_gens:
                            is_logged_in = True
                            print("--- Đã thấy công tắc free generations -> Đã login!")
                            break
                    except: pass
                    
                    # 2. Quét tìm nút Avatar đã đăng nhập
                    try:
                        avatar_loc = page.locator('button[aria-label="Account menu"]')
                        if avatar_loc.count() > 0 and avatar_loc.first.is_visible():
                            is_logged_in = True
                            print("--- Đã thấy nút Account menu (Avatar) -> Đã login!")
                            break
                    except: pass

                    # 3. Quét tìm nút Log In (nếu thấy nút này nghĩa là chắc chắn CHƯA login)
                    try:
                        login_btn = page.locator("button, a").filter(has_text=re.compile(r"^(Đăng nhập|Log In|Login|Sign In)$", re.IGNORECASE))
                        if login_btn.count() > 0 and login_btn.first.is_visible():
                            print("--- Đã thấy nút Log In -> Chưa login!")
                            break # Thoát vòng lặp, is_logged_in vẫn là False
                    except: pass
                    
                    page.wait_for_timeout(500)
                    
            except Exception as inner_e:
                print(f"Lỗi soi trạng thái login: {inner_e}")
                pass
            
            already_logged_in = is_logged_in
            print(f"--- [BƯỚC 2] Kết quả quét trạng thái: {'ĐÃ LOGIN TỪ TRƯỚC' if already_logged_in else 'CHƯA LOGIN (Sẽ chạy Bước 3 & 4)'}")
        except Exception as e:
            print(f"--- Lỗi kiểm tra login: {e}")
            already_logged_in = False

        if not already_logged_in:
            # Quét xem có modal "Log In to Unlock More Features" đang mở sẵn không
            is_modal_open = False
            try:
                is_modal_open = page.evaluate("""() => {
                    const html = document.body.innerText.toLowerCase();
                    return html.includes('log in to unlock more features') || html.includes('welcome to higgsfield') || html.includes('continue with microsoft');
                }""")
            except:
                pass
            try:
                is_modal_open = is_modal_open or has_higgsfield_login_dialog(page)
            except Exception:
                pass
            
            if not is_modal_open:
                # ── BƯỚC 3: Ấn "Đăng nhập" / "Log In" ───────────────────────
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang mở bảng Đăng nhập..."}
                
                try:
                    # Vòng lặp ấn nút Log In cho đến khi bảng hiện ra (tối đa 5 lần)
                    for _ in range(5):
                        if has_higgsfield_login_dialog(page):
                            break
                        get_started = page.locator(VIDEO_GET_STARTED).first
                        if get_started.is_visible(timeout=500):
                            get_started.click(timeout=3000)
                            page.wait_for_timeout(2000)
                            if has_higgsfield_login_dialog(page):
                                break
                        # Tìm nút Log In (thường nằm góc phải trên cùng)
                        login_btn = page.locator("button, a").filter(has_text=re.compile(r"^(Đăng nhập|Log In|Login|Sign In)$", re.IGNORECASE)).first
                        if login_btn.is_visible():
                            box = login_btn.bounding_box()
                            if box:
                                page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                                page.wait_for_timeout(300)
                                page.mouse.down()
                                page.wait_for_timeout(150)
                                page.mouse.up()
                                page.wait_for_timeout(500)
                                # Fallback click JS nếu mouse click bị xịt
                                page.evaluate("""(btn) => { if(btn) btn.click(); }""", login_btn.element_handle())
                        else:
                            # Nếu không thấy nút Log In, thử tìm nút bất kỳ ở góc trên bên phải
                            page.evaluate("""() => {
                                const btns = Array.from(document.querySelectorAll('button'));
                                const loginBtn = btns.find(b => b.innerText && b.innerText.toLowerCase().includes('log'));
                                if(loginBtn) loginBtn.click();
                            }""")
                        
                        page.wait_for_timeout(2000) # Đợi 2s để bảng bung ra rồi check lại
                        
                        try:
                            is_modal = page.locator("text='Log In to Unlock More Features'").is_visible(timeout=1000)
                            if is_modal:
                                print("--- Đã thấy bảng Log In to Unlock More Features!")
                                break
                        except:
                            pass
                except Exception as e:
                    print(f"--- Lỗi khi ấn nút Log In: {e}")
            else:
                print("--- Bảng đăng nhập đã mở sẵn!")

            # ── BƯỚC 4: Ấn "Continue with Microsoft" / "Tiếp tục bằng Microsoft" ──
            try:
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang dò tọa độ nút Microsoft để click thật..."}
                
                # Chờ 3s cho popup có thời gian bung ra hoàn chỉnh
                page.wait_for_timeout(3000)
                
                # Dùng JS lấy tọa độ (x, y, width, height) của nút thay vì click ảo bằng JS (vì JS click ảo bị web bỏ qua)
                js_get_rect = """
                () => {
                    let btn = document.evaluate(
                      "//button[.//*[normalize-space()='Continue with Microsoft']]",
                      document,
                      null,
                      XPathResult.FIRST_ORDERED_NODE_TYPE,
                      null
                    ).singleNodeValue;
                    
                    if (!btn) {
                        const btns = Array.from(document.querySelectorAll('button'));
                        btn = btns.find(b => b.innerText && b.innerText.includes('Microsoft'));
                    }
                    
                    if (btn) {
                        const rect = btn.getBoundingClientRect();
                        return {
                            x: rect.x,
                            y: rect.y,
                            width: rect.width,
                            height: rect.height,
                            found: true
                        };
                    }
                    return { found: false };
                }
                """
                
                success_click = False
                for i in range(15): # Lặp 15 lần (tối đa 30s)
                    try:
                        rect_info = page.evaluate(js_get_rect)
                        if rect_info and rect_info.get("found"):
                            # Dùng Playwright di chuột VẬT LÝ đến tọa độ tâm nút và nhấp đúp như người thật
                            center_x = rect_info["x"] + rect_info["width"] / 2
                            center_y = rect_info["y"] + rect_info["height"] / 2
                            
                            page.mouse.move(center_x, center_y, steps=10)
                            page.wait_for_timeout(500)
                            
                            # Click once; wait for the actual Microsoft page or logged-in state.
                            page.mouse.down()
                            page.wait_for_timeout(100)
                            page.mouse.up()
                            page.wait_for_timeout(3000)
                        else:
                            fallback_status = start_higgsfield_microsoft_fallback(page)
                            if fallback_status == 'started':
                                print("--- [BƯỚC 4] Đã mở Microsoft bằng phiên profile hiện tại.")
                                success_click = True
                                break
                            print(f"--- [BƯỚC 4] Chờ đăng nhập Microsoft ({fallback_status}), lần {i+1}.")
                            try:
                                # Tìm nút bằng nhiều cách để chắc chắn không trượt
                                login_btn = page.locator('button:has-text("Log In"), button:has-text("Login"), .login-btn-header-CTKsn1').first
                                if login_btn.is_visible(timeout=500):
                                    box = login_btn.bounding_box()
                                    if box:
                                        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                                        page.wait_for_timeout(200)
                                        page.mouse.down()
                                        page.wait_for_timeout(100)
                                        page.mouse.up()
                            except:
                                pass
                    except Exception:
                        print(f"--- [BƯỚC 4] Trang đang chuyển hoặc chưa sẵn sàng, thử lại lần {i+1}.")
                    
                    # Ngoài ra, nếu URL đã nhảy sang trang login Microsoft thì cũng coi như thành công
                    login_page = select_login_page()
                    if is_microsoft_login_page(login_page) or video_login_state(higgsfield_page, include_lite=True) is True:
                        print("--- [BƯỚC 4] Đã phát hiện chuyển hướng thành công qua URL!")
                        success_click = True
                        break
                    
                    page.wait_for_timeout(2000)
                
                if not success_click:
                    # CHẶN CHẠY MÙ QUÁNG: Báo lỗi và dừng tiến trình
                    video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": "Lỗi: Quá thời gian chờ nút Continue with Microsoft."}
                    print("====== [LỖI] KHÔNG THỂ ẤN NÚT MICROSOFT, DỪNG TIẾN TRÌNH TRÁNH CHẠY MÙ QUÁNG ======")
                    return
                
                # Đã click thành công, chờ Microsoft Auth xử lý
                page = wait_for_login_page(6000)
                if page is not higgsfield_page:
                    print("--- OAuth mở trang đăng nhập riêng.")
            except Exception as e:
                print(f"Lỗi bước đăng nhập Microsoft: {type(e).__name__}")
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": "Lỗi ở bước mở đăng nhập Microsoft; vui lòng thử lại."}
                return # Ngăn chạy tiếp xuống các bước tạo video

            # ── BƯỚC 5 & 6: Xử lý Xác nhận tuổi (nếu có) và Chờ đăng nhập thành công ──
            video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang chờ đăng nhập hoàn tất..."}
            try:
                page = wait_for_login_page(4000)

                def stop_for_password_lockout():
                    if not has_microsoft_password_lockout(page):
                        return False
                    video_tasks[task_id].update(status="limit", message=MICROSOFT_PASSWORD_LOCKOUT_MESSAGE)
                    return True

                login_success = False
                for _ in range(15): # Lặp tối đa ~30s
                    try:
                        # Theo dõi cả popup OAuth và tab Higgsfield. Microsoft có
                        # thể đăng nhập ở popup rồi đóng/điều hướng popup về app.
                        try:
                            if not higgsfield_page.is_closed():
                                if has_higgsfield_login_button(higgsfield_page):
                                    page = select_login_page()
                                else:
                                    logged_marker = higgsfield_page.locator(
                                        '[data-generation-free-gens="true"]:visible, '
                                        '[role="switch"][aria-label="Use free gens"]:visible, '
                                        '[role="switch"][aria-label="Use free generations"]:visible, '
                                        'button[aria-label="Account menu"]:visible'
                                    ).first
                                    if logged_marker.is_visible(timeout=250):
                                        page = higgsfield_page
                                        login_success = True
                                        print("--- Higgsfield xác nhận đã đăng nhập sau OAuth.")
                                        break
                        except Exception:
                            pass
                        page = select_login_page()
                        if stop_for_password_lockout():
                            return

                        # 0. Quét xem có bị báo lỗi Limit từ server higgsfield không
                        try:
                            limit_msg = page.evaluate("""() => {
                                const texts = ['Maximum number of attempts reached', "Couldn't load", 'experiencing high demand'];
                                return texts.find(t => document.body && document.body.innerText.includes(t));
                            }""")
                            if limit_msg:
                                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "limit", "message": f"Tài khoản đã bị Limit: {limit_msg}"}
                                print(f"====== [LIMIT] TÀI KHOẢN BỊ GIỚI HẠN: {limit_msg} ======")
                                return
                        except: pass
                    
                        # 1. Quét xem có dialog xác nhận tuổi không, nếu có thì click
                        check_popups(page)

                        if click_microsoft_looks_good(page):
                            print("Clicked Microsoft security-info confirmation: Looks good")
                            page.wait_for_timeout(1500)
                            continue
                    
                        # 1.1 Xử lý Login Microsoft nếu nó bắt nhập lại email/mật khẩu hoặc hiện bảng báo/yes
                        try:
                            # Điền form email nếu có
                            email_input = page.locator('input[type="email"], input[name="loginfmt"], input[id="i0116"]')
                            if email_input.count() > 0 and email_input.first.is_visible():
                                p_obj = manager.get_profile(profile_id)
                                if p_obj:
                                    ms_acc_file = Path(p_obj.user_data_dir) / "ms_account.txt"
                                    if ms_acc_file.exists():
                                        parts = ms_acc_file.read_text(encoding="utf-8").strip().split("|")
                                        if len(parts) >= 2:
                                            print("Đang điền lại email Microsoft vì phiên bị đăng xuất...")
                                            email_input.first.fill(parts[0].strip())
                                            page.wait_for_timeout(1000)
                                            next_btn = page.locator('#idSIButton9, input[type="submit"]')
                                            if next_btn.count() > 0 and next_btn.first.is_visible():
                                                next_btn.first.click()
                                            else:
                                                page.keyboard.press("Enter")
                                            page.wait_for_timeout(3000)
                                            if stop_for_password_lockout():
                                                return

                                            pwd_input = page.locator('input[type="password"], input[name="passwd"], input[id="i0118"]')
                                            if pwd_input.count() > 0 and pwd_input.first.is_visible():
                                                pwd_input.first.fill(parts[1].strip())
                                                page.wait_for_timeout(1000)
                                                if stop_for_password_lockout():
                                                    return
                                                next_btn = page.locator('#idSIButton9, input[type="submit"]')
                                                if next_btn.count() > 0 and next_btn.first.is_visible():
                                                    next_btn.first.click()
                                                else:
                                                    page.keyboard.press("Enter")
                                                page.wait_for_timeout(4000)
                                                if stop_for_password_lockout():
                                                    return
                                            
                            # Click "Có" / "Yes" / "Chấp nhận" / "Looks good" nếu nó hiện ra
                            yes_btn = page.locator('input#idSIButton9, button#idSIButton9, button#acceptButton, input#acceptButton, input[value*="Có"], input[value*="Yes"], input[value*="Chấp nhận"], input[value*="Accept"], input[value*="Trông rất được"], input[value*="Looks good"]')
                            if yes_btn.count() > 0 and yes_btn.first.is_visible():
                                yes_btn.first.click(force=True)
                                print("Clicked Yes / Accept / Stay signed in")
                                page.wait_for_timeout(2000)
                        except Exception as e:
                            print(f"Lỗi khi điền lại thông tin MS login: {e}")
                    
                        # 1.2 Xử lý Cloudflare Turnstile.
                        # CAPTCHA verification is intentionally manual.  Clicking
                        # its hidden iframe/input programmatically is unreliable
                        # and attempts to bypass the anti-bot challenge.
                        try:
                            cf_checkbox = page.locator(
                                'input[type="checkbox"][aria-label*="human" i], '
                                'input[type="checkbox"][aria-label*="người" i]'
                            )
                            cf_frame = page.locator(
                                'iframe[src*="challenges.cloudflare.com"], '
                                'iframe[src*="turnstile"], iframe[title*="Cloudflare"]'
                            )
                            if cf_checkbox.count() > 0 or cf_frame.count() > 0:
                                page.bring_to_front()
                                print("Turnstile detected; waiting for manual verification")
                        except Exception:
                            pass

                        # 1.3 Xử lý Quiz
                        cur_url = page.url
                        if "higgsfield.ai/quiz" in cur_url:
                            if not hasattr(page, '_higgsfield_quiz_state'):
                                page._higgsfield_quiz_state = {}
                            try:
                                error_toast = page.locator('text="Couldn\'t save your answer"')
                                if error_toast.count() > 0 and error_toast.first.is_visible():
                                    page.reload()
                                    page.wait_for_timeout(3000)
                            except: pass
                        
                            handle_quiz_step(page, page._higgsfield_quiz_state)
                            continue

                        # 1.35. Xử lý popup "Chúng tôi đang cập nhật các điều khoản" (account.live.com/tou/accrue)
                        try:
                            if "account.live.com/tou" in page.url or "tou/accrue" in page.url:
                                tiep_theo_btn = page.locator('button[data-testid="primaryButton"], input[type="submit"][value="Tiếp theo"], input[type="submit"][value="Next"], button:has-text("Tiếp theo"), button:has-text("Next")')
                                if tiep_theo_btn.count() > 0 and tiep_theo_btn.first.is_visible():
                                    tiep_theo_btn.first.click()
                                    print("Clicked 'Tiếp theo' on Microsoft ToS update page!")
                                    page.wait_for_timeout(2000)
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
                                        page.wait_for_timeout(2000)
                        except: pass

                        page.wait_for_timeout(1000)
                    
                        # 2. Bấm vào nút Avatar bằng Playwright (như người thật) thay vì JS
                        try:
                            # Nút button có aria-haspopup="menu" và chứa thẻ img.rounded-full
                            avatar_loc = page.locator('button[aria-label="Account menu"]:has(img.rounded-full)').first
                            if avatar_loc.count() > 0:
                                avatar_loc.click(timeout=2000)
                        except:
                            pass
                        
                        page.wait_for_timeout(1000)
                    
                        # 3. Kiểm tra xem menu Settings có xổ ra không
                        has_settings = page.evaluate("""() => {
                            const allBtns = Array.from(document.querySelectorAll('button, p, div, span'));
                            return allBtns.some(b => b.innerText && (b.innerText.includes('Settings') || b.innerText.includes('Cài đặt')));
                        }""")
                    
                        if has_settings:
                            login_success = True
                            # Click ra ngoài để đóng menu Settings
                            page.mouse.click(0, 0)
                            page.wait_for_timeout(500)
                            break
                        
                        page.wait_for_timeout(1000)

                    except Exception as login_step_error:
                        if "closed" not in str(login_step_error).lower():
                            raise
                        open_pages = [candidate for candidate in context.pages if not candidate.is_closed()]
                        if not open_pages:
                            raise RuntimeError("Chrome đã đóng trong lúc đăng nhập.") from login_step_error
                        print("OAuth tab closed; waiting for the remaining login page.", flush=True)
                        page = wait_for_login_page(2000)
                        continue

                if login_success:
                    video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "✅ Đăng nhập thành công! Đang chuẩn bị tạo video..."}
                else:
                    if "quiz" in page.url:
                        raise Exception("Trình duyệt kẹt ở Quiz! Vui lòng hoàn thành Quiz bằng tay và thử lại.")
                    ms_acc_file = Path(profile.user_data_dir) / "ms_account.txt"
                    if not ms_acc_file.exists():
                        raise Exception(
                            "Profile chưa lưu tài khoản Microsoft (ms_account.txt). "
                            "Hãy thêm email|password cho Profile rồi thử lại."
                        )
                    raise Exception(
                        "Chưa xác nhận được đăng nhập Higgsfield sau khi thử tự đăng nhập. "
                        "Nếu Microsoft yêu cầu mã OTP, xác minh bảo mật hoặc CAPTCHA, "
                        "hãy hoàn tất trên Chrome rồi chạy lại."
                    )
                    
            except Exception as e:
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": f"Đăng nhập thất bại: {e}"}
                try: context.close()
                except: pass
                return
        else:
            video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "✅ Đã đăng nhập sẵn! Đang chuẩn bị tạo video..."}

        page.wait_for_timeout(1500)

        # ĐỀ PHÒNG WEB TỰ VĂNG (LOGOUT)
        if "from_logout=1" in page.url or page.evaluate("() => Array.from(document.querySelectorAll('button')).some(b => b.innerText && b.innerText.includes('Continue with Microsoft'))"):
            raise Exception("Tài khoản higgsfield bị văng (Logout) giữa chừng. Vui lòng tắt và CHẠY LẠI profile này!")


        # ĐỀ PHÒNG WEB TỰ VĂNG (LOGOUT)
        if "from_logout=1" in page.url or page.evaluate("() => Array.from(document.querySelectorAll('button')).some(b => b.innerText && b.innerText.includes('Continue with Microsoft'))"):
            raise Exception("higgsfield_logout")

        from app.browser import profile_runtime_dir
        record_higgsfield_login(profile_runtime_dir(profile, engine, prepare=False), True)

        # Đóng popup quảng cáo "Plans with up to..." nếu có
        try:
            promo_closed = page.evaluate("""() => {
                // Chỉ tìm và click nút X nếu có chữ "Plans with up to" trên màn hình
                if (!document.body.innerText.includes('Plans with up to')) {
                    return false;
                }
                
                const btns = document.querySelectorAll('button, [role="button"]');
                for (const btn of btns) {
                    const svg = btn.querySelector('svg');
                    if (!svg) continue;
                    const paths = svg.querySelectorAll('path');
                    for (const p of paths) {
                        const d = p.getAttribute('d') || '';
                        if (d.includes('7.75') && d.includes('16.25')) {
                            btn.click();
                            return true;
                        }
                    }
                }
                const overlay = document.querySelector('[data-testid="modal-close"], button[aria-label*="close"], button[aria-label*="Close"]');
                if (overlay && overlay.offsetParent !== null) { overlay.click(); return true; }
                return false;
            }""")
            if promo_closed:
                print("Đã tắt popup quảng cáo Higgsfield!")
                page.wait_for_timeout(500)
        except: pass

        images_uploaded = False
        videos_uploaded = False
        
        for master_attempt in range(3):
            try:
                # ── BƯỚC 8: Upload ảnh & Video theo giao diện MỚI ─────────────────────────────
                images_to_upload = []
                videos_to_upload = []
        
                if media_paths:
                    for path in media_paths:
                        if path and Path(path).exists():
                            stem = Path(path).stem
                            if stem.endswith("_vid") or (
                                not re.search(r"_img\d+$", stem)
                                and Path(path).suffix.lower() in {'.mp4', '.mov', '.avi', '.webm', '.mkv', '.m4v', '.mpeg', '.mpg', '.3gp'}
                            ):
                                videos_to_upload.append(path)
                            else:
                                images_to_upload.append(path)

                def handle_media_upload_modal(pg):
                    # Xử lý modal "Media upload agreement" nếu hiện ra (Non-blocking)
                    try:
                        agree_btn = pg.locator('button:has-text("I agree, continue")')
                        if agree_btn.count() > 0 and agree_btn.first.is_visible():
                            agree_btn.first.click(timeout=1000, force=True)
                            pg.wait_for_timeout(1000)
                            print("  -> Đã click nút 'I agree, continue' (bằng Playwright Locator)")
                            return True
                        
                        clicked = pg.evaluate("""() => {
                            const btns = Array.from(document.querySelectorAll('button'));
                            const btn = btns.find(b => b.innerText && b.innerText.includes('I agree, continue'));
                            if (btn && window.getComputedStyle(btn).display !== 'none') { btn.click(); return true; }
                            return false;
                        }""")
                        if clicked:
                            pg.wait_for_timeout(1000)
                            print("  -> Đã click nút 'I agree, continue' (bằng JS fallback)")
                            return True
                    except Exception as e:
                        print(f"  -> Lỗi khi check modal I agree: {e}")
                    return False

                def clear_existing_composer_media(pg):
                    """Remove old image/video references from the Create Video composer before upload."""
                    remove_selector = (
                        'button[aria-label="Remove media"], '
                        'button[aria-label="Remove video"], '
                        'button[aria-label="Remove reference"]'
                    )
                    removed = 0
                    print("  -> Kiểm tra ảnh/video cũ đang gắn trên form Create Video...", flush=True)

                    for _ in range(30):
                        remove_buttons = pg.locator(remove_selector)
                        target = None
                        try:
                            for index in range(remove_buttons.count()):
                                candidate = remove_buttons.nth(index)
                                if candidate.is_visible():
                                    target = candidate
                                    break
                        except Exception:
                            target = None

                        if target is None:
                            # Nút X của media chỉ hiện khi rê chuột lên thumbnail.
                            # Preview là nút phủ thumbnail, không click nó; chỉ dùng hover
                            # để làm lộ nút Remove nằm cạnh/trong cùng thẻ media.
                            previews = pg.locator(
                                'button[aria-label="Preview"][data-multiplier-field-action="true"]'
                            )
                            try:
                                for index in range(previews.count()):
                                    preview = previews.nth(index)
                                    if not preview.is_visible():
                                        continue
                                    try:
                                        preview.hover(timeout=1500)
                                        pg.wait_for_timeout(180)
                                    except Exception:
                                        continue
                                    for depth in range(1, 6):
                                        try:
                                            ancestor = preview.locator("xpath=" + "/".join([".."] * depth))
                                            local_remove = ancestor.locator(
                                                'button[aria-label*="remove" i], button[title*="remove" i]'
                                            )
                                            for remove_index in range(local_remove.count()):
                                                candidate = local_remove.nth(remove_index)
                                                if candidate.is_visible():
                                                    target = candidate
                                                    break
                                            if target is not None:
                                                break
                                        except Exception:
                                            continue
                                    if target is not None:
                                        break
                            except Exception:
                                pass

                        if target is None:
                            # Thử hover trực tiếp lên nút Remove (có thể bắt đầu opacity=0).
                            try:
                                candidate = pg.locator('button[aria-label*="remove" i]:visible').first
                                if candidate.count() > 0:
                                    target = candidate
                            except Exception:
                                pass

                        if target is None:
                            break

                        try:
                            target.hover(timeout=2000)
                            pg.wait_for_timeout(150)
                            target.click(timeout=3000, force=True)
                            removed += 1
                            print(f"  -> Đã xóa media cũ trên form ({removed}).", flush=True)
                            pg.wait_for_timeout(350)
                        except Exception as remove_error:
                            print(f"  -> Không xóa được media cũ đang hover: {remove_error}", flush=True)
                            break

                    if removed:
                        pg.wait_for_timeout(500)
                        print(f"  -> Đã dọn {removed} ảnh/video cũ trước khi tải file mới.", flush=True)
                    else:
                        print("  -> Form không có nút xóa media cũ đang hiển thị.", flush=True)
                    try:
                        remaining = pg.locator(remove_selector)
                        still_attached = any(
                            remaining.nth(index).is_visible()
                            for index in range(remaining.count())
                        )
                        if still_attached:
                            raise RuntimeError(
                                "Vẫn còn ảnh/video cũ trên form; không upload đè lên media cũ được."
                            )
                    except RuntimeError:
                        raise
                    except Exception:
                        pass
                    return removed

                def upload_and_select(pg, btn_aria_label, file_paths):
                    if not file_paths:
                        return
                    try:
                        image_card = pg.get_by_role("button", name=re.compile(
                            r"^(?:Add (?:a |your )?reference images?|Add your characters)$", re.I
                        ))
                        image_card.click(timeout=12000)
                        handle_media_upload_modal(pg)
                        _send_reference_images(pg, file_paths)
                        pg.wait_for_timeout(1000)
                        handle_media_upload_modal(pg)

                        # 3. Chờ quá trình upload xong (Mất chữ Uploading...)
                        try:
                            uploading_indicator = pg.locator('text="Uploading..."').first
                            # Đợi chữ Uploading... xuất hiện trước (đề phòng mạng nhanh/chậm)
                            try:
                                uploading_indicator.wait_for(state="visible", timeout=4000)
                                print("  -> Đang tải file lên (Uploading...), vui lòng chờ...")
                            except:
                                pass
                    
                            # Đợi nó biến mất (Tối đa 2 phút)
                            uploading_indicator.wait_for(state="hidden", timeout=120000)
                            print("  -> Đã tải xong (Mất chữ Uploading...)")
                        except Exception as wait_e: 
                            print(f"  -> Lỗi trong lúc chờ Uploading: {wait_e}")
                            pass
                
                        pg.wait_for_timeout(3000) # Đợi thêm tí cho list update mượt mà
                        
                        # Xử lý popup Media upload agreement có thể hiện ra sau khi upload xong
                        handle_media_upload_modal(pg)
                
                        # Kiểm tra lỗi Failed to upload media
                        if pg.locator('text="Failed to upload media"').is_visible(timeout=1000):
                            print("  -> CẢNH BÁO: Bị lỗi 'Failed to upload media'!")
                            raise Exception("ReloadRequired")
                
                        # Xử lý popup Media upload agreement lần nữa cho chắc
                        handle_media_upload_modal(pg)
                        
                        # 4. Chọn các file vừa upload — PHẢI CHỌN ĐỦ N file mới được sang bước sau
                        # ⭐ FIX: trước đây list asset load chậm, đếm thấy mấy card là chọn
                        #    bấy nhiêu (thường 1/3 ảnh) rồi vẫn bấm Select và chuyển sang bước video.
                        needed = len(file_paths)
                        print(f"  -> Đang chọn {needed} file vừa upload...")

                        # 4.1 Đợi thư viện HIỂN THỊ ĐỦ số card vừa upload (tối đa ~30s)
                        items = pg.locator('div[data-assets-picker-selectable-card="true"]:visible:not(:has(video))')
                        count = 0
                        for _wait_round in range(20):
                            try:
                                items.first.wait_for(state="visible", timeout=3000)
                            except Exception:
                                pass
                            try:
                                count = items.count()
                            except Exception:
                                count = 0
                            if count >= needed:
                                break
                            pg.wait_for_timeout(1200)
                        if count == 0:
                            # Thử locator khác nếu UI thay đổi
                            items = pg.locator('[role="dialog"]:visible :is(button, [role="button"]):has(img):not(:has(video))')
                            try:
                                count = items.count()
                            except Exception:
                                count = 0
                        print(f"  -> Tìm thấy {count} card trong thư viện (cần chọn đủ {needed}).")
                        if count < needed:
                            # CHƯA ĐỦ card → không chọn dối; raise cho master loop reload + làm lại
                            raise Exception(f"ReloadRequired: Thư viện chỉ hiển thị {count}/{needed} file sau khi upload")
                
                        _select_images_and_close_picker(pg, items, image_card, needed)
                        print(f"  -> Đã chọn đủ {needed} ảnh và đóng bảng chọn ảnh.")


                    except Exception as e:
                        print(f"Lỗi upload {btn_aria_label}: {e}")
                        raise e

                def upload_video_through_edit_mode(pg, file_path):
                    """Upload video in Edit Video first, then attach that library asset in Create Video."""
                    file_name = Path(file_path).name
                    print(f"--- Upload video qua Edit Video: {file_name}", flush=True)

                    def accept_media_upload_agreement():
                        legal_input = pg.locator('input[name="confirm-legal-right"]').last
                        try:
                            legal_input.wait_for(state="attached", timeout=5000)
                        except Exception:
                            return False

                        for name in ("confirm-legal-right", "acknowledge-screening"):
                            checkbox = pg.locator(
                                f'label:has(input[name="{name}"]) button[role="checkbox"]'
                            ).last
                            checkbox.wait_for(state="visible", timeout=5000)
                            if checkbox.get_attribute("aria-checked") != "true":
                                checkbox.click(timeout=3000, force=True)
                            if checkbox.get_attribute("aria-checked") != "true":
                                raise RuntimeError(f"Chưa xác nhận được điều khoản {name}")

                        submit = pg.locator(
                            'button[type="submit"]:has-text("I agree, continue")'
                        ).last
                        submit.click(timeout=5000, force=True)
                        legal_input.wait_for(state="detached", timeout=15000)
                        print("  -> Đã xác nhận hai mục trong Media upload agreement.", flush=True)
                        return True

                    # Bước 1: chuyển sang tab Edit video ở thanh trên.
                    # data-text là nhãn ổn định trên span trong button[role=tab],
                    # không phụ thuộc id Base UI sinh ngẫu nhiên.
                    edit_tab = pg.locator(
                        'button.q-tabs-tab[role="tab"]:visible:has('
                        'span.q-tabs-tab-text[data-text="Edit video"])'
                    ).last
                    print("  -> Đang tìm button[role=tab] có nhãn chính xác Edit video.", flush=True)
                    edit_tab.wait_for(state="visible", timeout=15000)
                    edit_tab.scroll_into_view_if_needed(timeout=5000)
                    if edit_tab.get_attribute("aria-disabled") == "true":
                        raise RuntimeError("Tab Edit video đang bị vô hiệu hóa")
                    if edit_tab.get_attribute("aria-selected") != "true":
                        print("  -> Đã thấy tab Edit video, đang click.", flush=True)
                        edit_tab.click(timeout=8000)
                        # Chờ Base UI cập nhật aria-selected thay vì kiểm tra quá
                        # sớm sau một khoảng delay cố định.
                        selection_deadline = time.monotonic() + 8
                        while time.monotonic() < selection_deadline:
                            if edit_tab.get_attribute("aria-selected") == "true":
                                break
                            pg.wait_for_timeout(150)
                    if edit_tab.get_attribute("aria-selected") != "true":
                        raise RuntimeError("Đã thấy tab Edit video nhưng bấm không chuyển được tab")
                    print("  -> Đã bấm tab Edit video ở thanh trên.", flush=True)

                    # Trong trang /ai/video/edit còn một thao tác riêng để mở
                    # công cụ chỉnh sửa: nút sidebar "Edit Video / Make targeted changes".
                    # Phải bấm nút này sau tab Edit video; nếu bỏ qua sẽ đứng ở
                    # trang giới thiệu công cụ và không có nút Add a video to edit.
                    edit_tool = pg.get_by_role(
                        "button",
                        name=re.compile(r"^Edit Video\s+Make targeted changes$", re.I),
                    ).last
                    print("  -> Đang tìm nút Edit Video / Make targeted changes ở thanh bên.", flush=True)
                    edit_tool.wait_for(state="visible", timeout=15000)
                    edit_tool.scroll_into_view_if_needed(timeout=5000)
                    edit_tool.click(timeout=8000)
                    print("  -> Đã bấm nút Edit Video lần hai để mở công cụ.", flush=True)

                    add_video = pg.locator('button[aria-label="Add a video to edit"]').last
                    add_video.wait_for(state="visible", timeout=15000)
                    add_video.click(timeout=5000, force=True)
                    print("  -> Đã mở ô Add a video to edit.", flush=True)

                    upload_tile = pg.get_by_text("Upload file", exact=True).last
                    upload_tile.wait_for(state="visible", timeout=15000)
                    file_sent = False
                    try:
                        with pg.expect_file_chooser(timeout=8000) as chooser_info:
                            upload_tile.click(timeout=5000, force=True)
                        chooser_info.value.set_files(file_path)
                        file_sent = True
                    except Exception as chooser_error:
                        print(f"  -> Upload file chooser không mở được, thử input file: {chooser_error}", flush=True)
                        file_input = pg.locator('input[type="file"][accept*="video" i]').last
                        if file_input.count() > 0:
                            file_input.set_input_files(file_path)
                            file_sent = True
                    if not file_sent:
                        raise RuntimeError("Không mở được nút Upload file trong Edit Video")
                    print(f"  -> Đã gửi file {file_name} vào Upload file.", flush=True)

                    # Popup này có thể xuất hiện theo từng profile. Chỉ tick khi nó thực sự hiện.
                    agreement_accepted = accept_media_upload_agreement()
                    if not agreement_accepted:
                        print("  -> Không hiện Media upload agreement; tiếp tục chờ upload.", flush=True)

                    uploading = pg.get_by_text("Uploading...", exact=True).last
                    try:
                        uploading.wait_for(state="visible", timeout=12000)
                        print("  -> Video đang upload, chờ hoàn tất...", flush=True)
                    except Exception:
                        # Upload có thể hoàn tất nhanh trước khi trạng thái Uploading được render.
                        uploading = None
                    if uploading is not None:
                        try:
                            uploading.wait_for(state="hidden", timeout=180000)
                        except Exception as e:
                            raise RuntimeError(f"Upload video chưa hoàn tất: {e}")
                        print("  -> Upload video hoàn tất; không upload lại trong Create Video.", flush=True)
                    else:
                        print("  -> Không thấy trạng thái Uploading; kiểm tra thư viện sau upload.", flush=True)
                    pg.wait_for_timeout(1200)
                    accept_media_upload_agreement()

                    failed_upload = pg.get_by_text("Failed to upload media", exact=True).last
                    if failed_upload.count() > 0 and failed_upload.is_visible():
                        raise RuntimeError("Higgsfield báo Failed to upload media")

                    # Đóng picker Edit Video sau khi upload xong.
                    picker_close = pg.locator('button[aria-label="Close assets picker"]:visible').last
                    try:
                        if picker_close.is_visible(timeout=2500):
                            picker_close.click(timeout=5000, force=True)
                            print("  -> Đã đóng picker Edit Video.", flush=True)
                    except Exception:
                        pg.keyboard.press("Escape")
                    pg.wait_for_timeout(800)

                    # The new Create Video UI can reopen on Seedance. Restore the
                    # requested Genjutsu model and mode before selecting the asset.
                    reference_button = _return_to_genjutsu_composer(
                        pg, is_lite=bool(is_lite), gen_mode=gen_mode,
                    )
                    print("  -> Đã quay lại Create Video với model Genjutsu.", flush=True)
                    _select_uploaded_reference_video(pg, reference_button, file_name)

                def replace_invalid_reference_video(pg):
                    """Xóa video đang chọn, rồi chọn lại video đã có trong thư viện Recent."""
                    try:
                        remove_btn = pg.locator('button[aria-label="Remove video"]:visible').last
                        remove_btn.wait_for(state="visible", timeout=5000)
                        remove_btn.click(timeout=3000, force=True)
                        pg.wait_for_timeout(1000)
                    except Exception as e:
                        print(f"  -> Không xóa được video đang chọn: {e}")
                        return False

                    try:
                        add_btn = pg.locator(
                            'button[aria-label="Add a reference video to edit"]:visible, '
                            'button[aria-label="Add a reference video to extract motion"]:visible, '
                            'button[aria-label*="reference video" i]:visible'
                        ).last
                        add_btn.wait_for(state="visible", timeout=10000)
                        add_btn.click(timeout=3000, force=True)
                        pg.wait_for_timeout(1500)

                        # Video vừa upload nằm ở đầu danh sách Recent. Chỉ chọn card
                        # asset, không chọn nút Upload media.
                        cards = pg.locator('div[data-assets-picker-selectable-card="true"]:visible')
                        cards.first.wait_for(state="visible", timeout=15000)
                        if cards.count() == 0:
                            raise RuntimeError("Không tìm thấy video đã có trong thư viện Recent")
                        cards.first.click(timeout=3000, force=True)
                        pg.wait_for_timeout(1000)

                        # Một số phiên bản UI có nút xác nhận sau khi chọn asset.
                        confirm = pg.locator(
                            'button:has-text("Select"):visible, '
                            'button:has-text("Apply"):visible, '
                            'button:has-text("Add"):visible'
                        ).first
                        try:
                            if confirm.is_visible(timeout=1500):
                                confirm.click(timeout=3000, force=True)
                                pg.wait_for_timeout(1000)
                        except: pass

                        print("  -> Đã xóa video lỗi và chọn lại video từ thư viện Recent.")
                        return True
                    except Exception as e:
                        print(f"  -> Không chọn lại được video từ thư viện: {e}")
                        return False

                # 1. Chuyển sang Tab đúng dựa trên gen_mode (chỉ chạy khi không phải trang Lite)
                try:
                    if not is_lite:
                        if gen_mode == "objects_swap":
                            tab = page.locator('button[role="tab"]:has-text("Objects swap")').first
                        else:
                            tab = page.locator('button[role="tab"]:has-text("Motion transfer")').first
                            
                        if tab.is_visible(timeout=3000):
                            tab.click(timeout=3000)
                            page.wait_for_timeout(1000)
                except: pass

                if master_attempt == 0 and (images_to_upload or videos_to_upload):
                    clear_existing_composer_media(page)
                
                # 2. Upload video first: switching away from Edit Video and back
                # to Genjutsu can reset media already attached to the composer.
                if videos_to_upload and not videos_uploaded:
                    for attempt in range(3):
                        try:
                            print(f"=== BẮT ĐẦU UPLOAD VIDEO ({len(videos_to_upload)} file) (Lần {attempt+1}) ===")
                            video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": f"Đang tải {len(videos_to_upload)} video lên..."}
                            # Higgsfield cần video được đưa vào thư viện từ Edit Video trước,
                            # rồi mới chọn lại trong Create Video > Add a reference video > All.
                            upload_video_through_edit_mode(page, videos_to_upload[0])
                            videos_uploaded = True
                            break # Thành công thì thoát loop video
                        except Exception as e:
                            if "ReloadRequired" in str(e):
                                # Raise lên master_attempt để reload và làm lại cả ảnh + video từ đầu
                                # (Không retry nội bộ vì sau reload ảnh bị mất, video vẫn fail)
                                print("  -> Lỗi upload video (ReloadRequired), chuyển lên master loop để retry toàn bộ...")
                                raise e
                            raise e

                # 3. Attach images after the requested model has been restored.
                if images_to_upload and not images_uploaded:
                    for attempt in range(3):
                        try:
                            print(f"=== BẮT ĐẦU UPLOAD ẢNH ({len(images_to_upload)} file) (Lần {attempt+1}) ===")
                            video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": f"Đang tải {len(images_to_upload)} ảnh lên..."}
                            # The library shows newest first; reverse the upload order
                            # so the selected images retain the original order.
                            upload_and_select(page, "Add reference images", list(reversed(images_to_upload)))

                            images_uploaded = True
                            break
                        except Exception as e:
                            if "ReloadRequired" in str(e):
                                print("  -> Lỗi upload ảnh (ReloadRequired), chuyển lên master loop để retry toàn bộ...")
                                raise e
                            raise e

                # ĐỀ PHÒNG WEB TỰ VĂNG (LOGOUT)
                if "from_logout=1" in page.url or page.evaluate("() => Array.from(document.querySelectorAll('button')).some(b => b.innerText && b.innerText.includes('Continue with Microsoft'))"):
                    raise Exception("Tài khoản higgsfield bị văng (Logout) giữa chừng. Vui lòng tắt và CHẠY LẠI profile này!")
            
                check_popups(page)
                # ── BƯỚC 9: Bật công tắc Prompt và điền ──────────────
                if prompt:
                    print(f"=== ĐIỀN PROMPT: {prompt[:30]}... ===")
                    video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang nhập prompt..."}
                    try:
                        # Bật công tắc "Prompt"
                        prompt_toggle = page.locator('span[aria-label="Toggle prompt"]')
                        prompt_toggle.wait_for(state="visible", timeout=15000)
                        if prompt_toggle.is_visible(timeout=1000):
                            if prompt_toggle.get_attribute("aria-checked") == "false":
                                print("  -> Bật công tắc Prompt")
                                prompt_toggle.click(timeout=3000, force=True)
                                page.wait_for_timeout(1000)
                
                        # Điền prompt
                        prompt_input = page.locator('div[aria-label="Prompt"][contenteditable="true"]').last
                        prompt_input.wait_for(state="visible", timeout=15000)
                        if prompt_input.is_visible(timeout=1000):
                            print("  -> Thấy ô điền Prompt, tiến hành nhập text bằng cách Paste...")
                            prompt_input.click(timeout=3000, force=True)
                            page.wait_for_timeout(500)
                    
                            # Xóa text cũ nếu có
                            page.keyboard.press("Control+A")
                            page.keyboard.press("Backspace")
                            page.wait_for_timeout(200)
                    
                            # Paste bằng clipboard event thẳng vào thẻ (cách an toàn nhất cho Lexical Editor)
                            clean_prompt = prompt.replace("`", "'").replace("\\", "\\\\")
                            page.evaluate(f"""(el) => {{
                                const dt = new DataTransfer();
                                dt.setData('text/plain', `{clean_prompt}`);
                                const event = new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }});
                                el.dispatchEvent(event);
                            }}""", prompt_input.element_handle())
                            page.wait_for_timeout(500)
                    
                            # Nếu paste event không ăn, gõ thêm dấu cách để kích hoạt
                            prompt_input.type(" ")
                            print("  -> Đã Paste Prompt thành công!")
                        else:
                            print("  -> CẢNH BÁO: Không tìm thấy ô nhập Prompt!")
                    except Exception as e:
                        print(f"Lỗi nhập prompt: {e}")

                # Ghi lại các video đã có trước khi gửi yêu cầu mới.
                previous_asset_ids = page.locator('#assets-grid [data-asset-id]').evaluate_all(
                    "cards => cards.map(card => card.getAttribute('data-asset-id'))"
                )

                # ── BƯỚC 10: Đổi IP, Kiểm tra Prompt, bật Use free gens và nhấn Generate ──────────────
                print("=== ĐỔI IP, BẬT FREE GENS VÀ NHẤN GENERATE ===")
                
                if generate_hma or generate_ip:
                    print("  -> Bắt đầu đổi IP trước khi Generate...")
                    _prepare_video_network(context, task_id, profile_id, generate_ip, generate_hma=generate_hma, hma_region=hma_region)
                    print("  -> Đổi IP thành công, tải lại trang để nhận IP mới...")
                    video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đã kết nối IP mới, đang tải lại trang..."}
                    page.reload(timeout=30000)
                    page.wait_for_load_state("domcontentloaded")
                    page.wait_for_timeout(5000)
                
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang bật Free gens và nhấn Generate..."}
        
                generate_success = False
                generate_attempt_limit = 2 if master_attempt == 0 else 1
                for gen_attempt in range(generate_attempt_limit):
                    try:
                        # 1. Kiểm tra xem ô Prompt còn text không, nếu mất thì điền lại
                        if prompt:
                            prompt_input = page.locator('div[aria-label="Prompt"][contenteditable="true"]').last
                            prompt_input.wait_for(state="visible", timeout=15000)
                            if prompt_input.is_visible(timeout=1000):
                                current_text = prompt_input.text_content()
                                if not current_text or len(current_text.strip()) < 2:
                                    print(f"  -> Prompt bị mất (Lần thử {gen_attempt+1}), tiến hành dán lại...")
                                    prompt_input.click(timeout=3000, force=True)
                                    page.wait_for_timeout(200)
                                    page.keyboard.press("Control+A")
                                    page.keyboard.press("Backspace")
                                    page.wait_for_timeout(200)
                                    clean_prompt = prompt.replace("`", "'").replace("\\", "\\\\")
                                    page.evaluate(f"""(el) => {{
                                        const dt = new DataTransfer();
                                        dt.setData('text/plain', `{clean_prompt}`);
                                        const event = new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }});
                                        el.dispatchEvent(event);
                                    }}""", prompt_input.element_handle())
                                    page.wait_for_timeout(500)
                                    prompt_input.type(" ")
                
                        # 2. Enable free generations only when the current UI reports any remaining.
                        print(f"  -> Đang kiểm tra công tắc/free gen (Lần thử {gen_attempt+1})...")
                        free_info = read_free_gens(page, timeout_ms=8000)
                        if free_info is None:
                            print("  -> Không thấy công tắc free generations; tiếp tục theo chế độ Generate thường.")
                        elif free_info.get("count") != 0 and not free_info.get("enabled"):
                            raise RuntimeError("Không bật được Use free generations; dừng để tránh trừ credit.")
                        elif free_info.get("enabled"):
                            print(f"  -> Free generations đã bật ({free_info.get('count')} left).")
                        else:
                            print(f"  -> Không còn free generations ({free_info.get('count', 0)} left).")
                            
                
                        # 3. Nhấn nút Generate như người thật
                        page.wait_for_timeout(2000) # Đợi giao diện ổn định
                        generate_btn = page.locator('button[type="submit"]:has-text("Generate")').last
                        generate_btn.wait_for(state="visible", timeout=20000)
                        if generate_btn.is_visible(timeout=1000):
                            print(f"  -> Đã thấy nút Generate, tiến hành click (Lần thử {gen_attempt+1})...")
                            try:
                                generate_btn.scroll_into_view_if_needed()
                                page.wait_for_timeout(500)
                                # Click bằng Playwright (có scroll & kiểm tra)
                                generate_btn.click(timeout=3000, force=True)
                            except:
                                print("  -> Click thường bị lỗi, thử click bằng JavaScript...")
                                try:
                                    page.evaluate("(btn) => btn.click()", generate_btn.element_handle())
                                except:
                                    pass
                            set_status_zoom_80(page)
                            page.wait_for_timeout(2000)
                    
                        # 4. Kiểm tra lỗi "Add one source video" sau khi nhấn Generate
                        if page.locator('text="Add one source video"').is_visible(timeout=2000) or \
                           page.locator('text="source video"').is_visible(timeout=1000):
                            print("  -> LỖI TẠO VIDEO: Web báo thiếu 'Add one source video'!")
                            raise Exception("ReloadRequired")
                            
                        duration_error = page.locator(
                            'div[id="higgsfield-multiplier-motion-control-validation"]'
                        )
                        if duration_error.is_visible(timeout=1000):
                            print("  -> Higgsfield báo sai thời lượng: xóa video, chọn lại video trong Recent và thử Generate lại...")
                            if replace_invalid_reference_video(page):
                                # Quay lại đầu lần thử để kiểm tra Use free gens rồi Generate.
                                continue
                            raise Exception("ReloadAndCheck")

                        if page.locator('text="Something went wrong"').is_visible(timeout=1000) or \
                           page.locator('text="please try again"').is_visible(timeout=1000) or \
                           page.locator('text="Failed to fetch"').is_visible(timeout=1000):
                            print("  -> LỖI TẠO VIDEO: Web báo lỗi (Failed to fetch / Something went wrong / Video duration...)!")
                            # Ném Exception để master loop reload và check history
                            raise Exception("ReloadAndCheck")
                    
                        # 5. Kiểm tra xem có thấy "Processing" không
                        try:
                            print(f"  -> Đang chờ Processing/Generating (lần {gen_attempt+1})...")
                            confirm_generation(page)
                            print("  -> Đã thấy Processing/Generating, video đang được tạo!")
                            generate_success = True
                            break # Thoát vòng lặp retry Generate
                        except Exception as status_error:
                            if gen_attempt + 1 < generate_attempt_limit:
                                remaining_free = read_free_gens(page, immediate=True)
                                if (
                                    remaining_free
                                    and remaining_free.get("enabled")
                                    and (remaining_free.get("count") or 0) > 0
                                ):
                                    print("  -> Chưa thấy Processing và vẫn còn free gen; thử bấm Generate thêm một lần.")
                                    continue
                            print("  -> Chưa xác nhận được Processing; reload trang và kiểm tra History trước lần thử tiếp theo.")
                            raise RuntimeError("NoProcessing: ReloadAndCheck") from status_error
                    
                    except Exception as e:
                        if "History:" in str(e): raise e
                        if "ReloadRequired" in str(e) or "ReloadAndCheck" in str(e): raise e
                        print(f"Lỗi nhấn Generate (Lần thử {gen_attempt+1}): {e}")
                
                if not generate_success:
                    raise RuntimeError("No Processing/Generating after History refresh; check the submitted job before retrying.")

                break # Thoát vòng lặp master_attempt nếu mọi thứ thành công
            except Exception as e:
                if "ReloadRequired" in str(e) or "ReloadAndCheck" in str(e):
                    print(f"--- Lỗi Upload/Generate, tải lại trang và làm lại từ đầu (Lần {master_attempt+1}/3) ---")
                    video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Bị lỗi web, đang tải lại trang để thử lại..."}
                    page.reload()
                    page.wait_for_load_state('domcontentloaded')
                    page.wait_for_timeout(5000)
                    
                    if "ReloadAndCheck" in str(e):
                        try:
                            print("  -> Kiểm tra xem video có đang được tạo không sau khi tải lại trang...")
                            confirm_generation(page)
                            print("  -> Tuy có thông báo lỗi trước đó, nhưng video ĐÃ ĐƯỢC TẠO VÀ ĐANG PROCESSING!")
                            break # Thành công! Thoát master loop!
                        except:
                            print("  -> Không thấy Processing/Generating, sẽ làm lại từ đầu (bật free và tạo lại)...")
                            pass
                            
                    if "NoProcessing" in str(e) and master_attempt > 0:
                        raise RuntimeError("Không thấy Processing sau lần Generate cuối và đã kiểm tra lại History.") from e
                    if master_attempt == 2:
                        raise Exception("Đã thử tải lại trang 3 lần nhưng vẫn thất bại!")
                    # Reload clears the composer even when media was uploaded
                    # successfully during the previous attempt.
                    images_uploaded = False
                    videos_uploaded = False
                    continue
                raise e

        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "✅ Đã gửi yêu cầu! Đang chờ higgsfield.ai tạo video..."}

        # ── BƯỚC 11: Đợi video xuất hiện (tối đa 30 phút) ───────────────
        video_url = None
        video_urls = []
        
        import random
        # Random thời gian reload lần tiếp theo (từ 4 đến 7 phút -> 240 đến 420 giây)
        next_reload_target = random.randint(240, 420)
        processing_wait_time = 0
        
        for i in range(1800):
            page.wait_for_timeout(1000)
            
            # Kiểm tra thời gian để tải lại trang định kỳ
            if i > 0 and i >= next_reload_target:
                print(f"--- Task {task_id}: Đã chờ {i}s, cập nhật Motion Library → History...")
                video_tasks[task_id]["message"] = "🔄 Đang chuyển Motion Library → History để cập nhật tiến trình..."
                try:
                    refresh_video_history(page)
                    page.wait_for_timeout(5000)
                except Exception as ex:
                    print(f"Lỗi cập nhật History định kỳ: {ex}")
                # Đặt lại mục tiêu reload tiếp theo (thêm 240-420s tính từ i hiện tại)
                next_reload_target = i + random.randint(240, 420)
            
            # Cập nhật log chat
            sync_chat(page)
            
            # CHÚ Ý: Đề phòng web tự văng acc giữa chừng (như lúc đang chờ video)
            if "from_logout=1" in page.url:
                raise Exception("higgsfield_logout")
                
            check_popups(page)
                
            if video_tasks.get(task_id, {}).get("force_stop"):
                print(f"--- Task {task_id} bị force_stop. Thoát vòng lặp chờ video.")
                break
                
            if video_tasks.get(task_id, {}).get("cancel_and_gen_requested"):
                if j2_enabled:
                    video_tasks[task_id].update(status="error", cancel_and_gen_requested=False,
                        message="Cancel + Gen chưa hỗ trợ J2Proxy; hãy xoay thủ công và bắt đầu lại.")
                    return
                print(f"--- Task {task_id} nhận lệnh Cancel + Gen. Thực thi thao tác...")
                # Nút Cancel + gen luôn chạy theo quy trình reset toàn bộ browser
                # và đổi IP trên browser mới, không phụ thuộc checkbox Sinh IP chung.
                generate_ip_before_cancel = True
                video_tasks[task_id]["cancel_and_gen_requested"] = False
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "Đang thao tác Cancel & Gen lại..."}
                
                try:
                    # Task đang chạy nghĩa là Chrome đã mở khi nhận lệnh.
                    resume_url = page.url
                    if video_tasks[task_id].pop("restart_browser_before_cancel", True):
                        video_tasks[task_id]["message"] = "Đang đóng Chrome để reset trước khi đổi IP..."
                        video_tasks[task_id].pop("browser_opened_at_ts", None)
                        video_tasks[task_id].pop("browser_last_seen_ts", None)
                        if connected_via_cdp:
                            context.browser.new_browser_cdp_session().send("Browser.close")
                        try:
                            close_profile(profile_id)
                        except Exception as close_error:
                            print(f"Cancel + Gen: lỗi khi đóng Chrome cũ: {close_error}")
                        try:
                            context.close()
                        except Exception:
                            pass
                        time.sleep(2)

                        video_tasks[task_id]["message"] = "Đang mở lại Chrome..."
                        context, connected_via_cdp = _open_browser_with_fp(
                            p, profile, ext_path, attempt=1,
                            enable_ext_btn2=enable_ext_btn2, is_headless=is_headless,
                            engine=engine, generate_ip=True,
                            reuse_existing=False,
                        )
                        video_tasks[task_id]["browser_opened_at_ts"] = time.time()
                        page = context.pages[0] if context.pages else context.new_page()
                    else:
                        video_tasks[task_id]["message"] = "Chrome vừa mở xong, đang đổi IP mới..."

                    video_tasks[task_id]["message"] = "Chrome đã mở, đang đổi IP mới..."
                    from app.services.vpn_ip import connect_unique_vpn_ip
                    task_gen_hma = bool(video_tasks.get(task_id, {}).get("params", {}).get("generate_hma", False))
                    task_hma_region = video_tasks.get(task_id, {}).get("params", {}).get("hma_region", "europe")
                    if task_gen_hma:
                        vpn_info = connect_unique_vpn_ip(context, profile_id, rotate_hma_first=True, hma_region=task_hma_region)
                    else:
                        vpn_info = connect_unique_vpn_ip(context, profile_id)
                    print(f"Cancel + Gen đổi IP thành công: {vpn_info['ip']} ({vpn_info['country']})")
                    page.goto(resume_url or video_model_url, timeout=30000)
                    page.wait_for_load_state("domcontentloaded")
                    page.wait_for_timeout(5000)

                    # Job cũ có thể đã tiếp tục chạy trong lúc reset Chrome.
                    # Nếu đã là Generating thì chỉ chờ kết quả, không Cancel/Gen lại.
                    resumed_status = _existing_generation_status(context)
                    if resumed_status == "Generating":
                        video_tasks[task_id]["message"] = "✅ Video đang Generating sau khi đổi IP, tiếp tục chờ video..."
                        print(f"--- Task {task_id}: đã thấy Generating sau khi đổi IP, bỏ qua Cancel + Gen và tiếp tục chờ.")
                        continue

                    # 3. Click Copy
                    print(f"--- Task {task_id} (Cancel+Gen): Đang tìm thẻ Processing và ép hiện nút Copy/Cancel...")
                    page.evaluate("""() => {
                        const procSpans = Array.from(document.querySelectorAll('span, div'));
                        const proc = procSpans.find(el => el.innerText && el.innerText.trim() === 'Processing');
                        if (proc) {
                            let card = proc.closest('div.group\\\\/card');
                            if (!card) card = proc.closest('section');
                            if (!card) card = proc.closest('.v_list_row');
                            if (card) {
                                // Ép hiển thị thanh công cụ
                                const style = document.createElement('style');
                                style.innerHTML = 'div[id^="action-panel"], div[class*="opacity-0"] { opacity: 1 !important; pointer-events: auto !important; }';
                                document.head.appendChild(style);
                                
                                const actionPanel = card.querySelector('#action-panel-bottom');
                                if (actionPanel) {
                                    // Tìm tất cả các nút button bên trong bảng action-panel-bottom
                                    const btns = actionPanel.querySelectorAll('button');
                                    // Theo HTML user: btns[0] là Cancel, btns[1] là Copy, btns[2] là Trash
                                    if (btns.length >= 2) {
                                        const copyBtn = btns[1];
                                        copyBtn.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
                                        copyBtn.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
                                        copyBtn.dispatchEvent(new PointerEvent('pointerup', {bubbles: true}));
                                        copyBtn.click();
                                    }
                                }
                            }
                        }
                    }""")
                    print(f"--- Task {task_id} (Cancel+Gen): Đã click Copy prompt, đang đợi 3s để web nhận thông số...")
                    page.wait_for_timeout(3000)
                    
                    # 4. Click Cancel
                    print(f"--- Task {task_id} (Cancel+Gen): Đang click Cancel tiến trình...")
                    page.evaluate("""() => {
                        const procSpans = Array.from(document.querySelectorAll('span, div'));
                        const proc = procSpans.find(el => el.innerText && el.innerText.trim() === 'Processing');
                        if (proc) {
                            let card = proc.closest('div.group\\\\/card');
                            if (!card) card = proc.closest('section');
                            if (!card) card = proc.closest('.v_list_row');
                            if (card) {
                                const actionPanel = card.querySelector('#action-panel-bottom');
                                if (actionPanel) {
                                    const btns = actionPanel.querySelectorAll('button');
                                    if (btns.length >= 1) {
                                        const cancelBtn = btns[0];
                                        cancelBtn.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
                                        cancelBtn.dispatchEvent(new PointerEvent('pointerup', {bubbles: true}));
                                        cancelBtn.click();
                                    }
                                }
                            }
                        }
                    }""")
                    page.wait_for_timeout(2000)
                    
                    # 3. Click Confirm
                    print(f"--- Task {task_id} (Cancel+Gen): Đang click Confirm xác nhận huỷ...")
                    page.evaluate("""() => {
                        const btns = Array.from(document.querySelectorAll('button'));
                        const confirm = btns.find(b => b.innerText && b.innerText.includes('Confirm'));
                        if (confirm) confirm.click();
                    }""")
                    page.wait_for_timeout(4000)
                    
                    # 4. Tải lại trang, Check Free Gens, và Click Generate (Có retry)
                    for retry_gen in range(3):
                        print(f"--- Task {task_id} (Cancel+Gen): Đang reload lại trang (Lần {retry_gen + 1}/3)...")
                        page.reload(timeout=30000)
                        page.wait_for_load_state('domcontentloaded')
                        print(f"--- Task {task_id} (Cancel+Gen): Đợi thêm 5s sau khi reload cho web load hẳn...")
                        page.wait_for_timeout(5000)
                        
                        # 5. Check Use free gens
                        print(f"--- Task {task_id} (Cancel+Gen): Kiểm tra công tắc 'Use free gens'...")
                        free_info = read_free_gens(page, timeout_ms=8000)
                        if free_info and free_info.get("count") != 0 and not free_info.get("enabled"):
                            print(f"--- Task {task_id} (Cancel+Gen): Free gen còn nhưng chưa bật được; bỏ lần thử này để tránh trừ credit.")
                            continue
                        
                        # 6. Click Generate
                        print(f"--- Task {task_id} (Cancel+Gen): Đang bấm nút Generate và chuyển về chế độ chờ...")
                        page.evaluate("""() => {
                            const btns = Array.from(document.querySelectorAll('button'));
                            const genBtn = btns.find(b => b.innerText && (b.innerText.includes('Generate') || b.innerText.includes('Tạo video')));
                            if (genBtn && !genBtn.disabled) {
                                genBtn.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
                                genBtn.dispatchEvent(new PointerEvent('pointerup', {bubbles: true}));
                                genBtn.click();
                            }
                        }""")
                        set_status_zoom_80(page)
                        page.wait_for_timeout(4000)
                        
                        # Kiểm tra xem có Processing chưa
                        try:
                            confirm_generation(page)
                            has_processing = True
                        except Exception:
                            has_processing = False

                        if has_processing:
                            print(f"--- Task {task_id} (Cancel+Gen): ✅ Đã thấy thẻ Processing xuất hiện, quá trình tạo bắt đầu thành công!")
                            break
                        else:
                            print(f"--- Task {task_id} (Cancel+Gen): ❌ Chưa thấy thẻ Processing, thử lại quá trình tải trang và ấn Generate...")
                            
                    video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": "✅ Đã Cancel và Generate lại! Đang chờ..."}
                except Exception as ex:
                    print(f"Lỗi khi thực thi Cancel + Gen: {ex}")
                    video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "running", "message": f"⚠️ Lỗi Cancel + Gen: {str(ex)}"}
                
                # Reset i (bộ đếm thời gian) về 0 để chờ thêm 10 phút nữa
                i = 0
                processing_wait_time = 0
                continue
            
            try:
                # Quét xem có popup Log In bất ngờ hiện lên không
                has_login_modal = page.evaluate("""() => {
                    const btns = Array.from(document.querySelectorAll('button'));
                    return btns.some(b => b.innerText && b.innerText.includes('Continue with Microsoft'));
                }""")
                if has_login_modal:
                    raise Exception("higgsfield_logout")
            except Exception as eval_e:
                if "higgsfield_logout" in str(eval_e):
                    raise
            
            try:
                # Cuộn xuống cuối và Hover để ép higgsfield tải thẻ video (Lazy load)
                page.evaluate("""() => {
                    // 1. Cuộn màn hình xuống cuối cùng
                    const scrollers = document.querySelectorAll('.v_list_row, .container-enLQFx, .block-video-MzfWVN, [data-message-id]');
                    if (scrollers.length > 0) {
                        scrollers[scrollers.length - 1].scrollIntoView({behavior: 'smooth', block: 'end'});
                    }
                    
                    // 2. Hover vào tất cả các vùng có khả năng chứa video
                    const targets = document.querySelectorAll('.v_list_row, .block-video-MzfWVN, .image-box-grid-EYaIcP, .video-player-wrapper-IZ7Zoq, .xgplayer');
                    targets.forEach(t => {
                        try { t.dispatchEvent(new MouseEvent('mouseover', {bubbles: true})); } catch(e){}
                    });
                    
                    // 3. Click thẳng vào nút Play hoặc ảnh đại diện để ÉP nó tải luồng video (Bắt buộc phải Play mới lấy được link)
                    const playBtns = document.querySelectorAll('.play-icon-gWzeeV, .xg-icon-play, [aria-label="play"], .video-hover-button-group-container-mh06XY, .image-box-grid-EYaIcP img');
                    playBtns.forEach(b => {
                        if (b.dataset.clicked) return; // Tránh spam click làm crash browser
                        try { 
                            b.dispatchEvent(new MouseEvent('mouseover', {bubbles: true})); 
                            b.click(); // Phải CLICK thì xgplayer mới bơm link vào thẻ <video>
                            b.dataset.clicked = "true";
                        } catch(e){}
                    });
                }""")
                page.wait_for_timeout(1000) # Chờ 1 giây để nó nạp link sau khi click
            except:
                pass

            try:
                eval_res = page.evaluate("""(previousAssetIds) => {
                    const result = { urls: [], status: '', assetId: null };
                    // CHỈ lấy video đầu tiên trong danh sách assets-grid (thẻ div chứa video vừa gen xong)
                    const firstItem = document.querySelector('#assets-grid > div:first-child');
                    
                    const assetId = firstItem?.getAttribute('data-asset-id');
                    if (assetId && !previousAssetIds.includes(assetId)) {
                        result.assetId = assetId;
                        result.status = firstItem.getAttribute('data-job-status') || '';
                        // Kiểm tra trạng thái completed và đảm bảo không lấy nhầm video cũ
                        if (result.status === 'completed') {
                            const video = firstItem.querySelector('video');
                            if (video) {
                                if (video.src && (video.src.startsWith('http') || video.src.startsWith('blob'))) {
                                    result.urls.push(video.src);
                                } else {
                                    const s = video.querySelector('source');
                                    if (s && s.src && (s.src.startsWith('http') || s.src.startsWith('blob'))) {
                                        result.urls.push(s.src);
                                    }
                                }
                            }
                        }
                    }
                    
                    if (result.status !== 'completed') {
                        const spans = Array.from(document.querySelectorAll('span, div'));
                        if (spans.some(el => el.innerText && el.innerText.trim() === 'Generating')) {
                            result.status = 'generating';
                        }
                    }
                    return result;
                }""", previous_asset_ids)
                new_url = eval_res.get('urls', [])
                current_job_status = eval_res.get('status', '')
                if new_url and len(new_url) > 0:
                    video_urls = new_url
                    video_url = new_url[0]
                    break
            except:
                current_job_status = ''

            task = video_tasks[task_id]
            if current_job_status == 'generating' and not (task.get("force_stop") or task.get("cancel_and_gen_requested")):
                task["video_recheck"] = {
                    "asset_id": eval_res.get("assetId"),
                    "previous_asset_ids": previous_asset_ids,
                }
                schedule_video_recheck(context, profile_id, task, 10)
                return
                
            if current_job_status != 'generating':
                processing_wait_time += 1
            else:
                processing_wait_time = 0

            processing_timeout = int(video_tasks.get(task_id, {}).get("params", {}).get("processing_timeout", 120))
            if processing_wait_time >= processing_timeout:
                print(f"--- Task {task_id}: Đợi Processing quá {processing_timeout}s mà chưa Generating, tự động Cancel+Gen!")
                video_tasks[task_id]["cancel_and_gen_requested"] = True
                processing_wait_time = 0

            mins = i // 60
            secs = i % 60
            
            base_msg = f"Đang chờ higgsfield.ai tạo video... {mins:02d}:{secs:02d}"
            if video_tasks[task_id].get("message", "").startswith("✅ Đã Cancel") or "Cancel & Gen" in video_tasks[task_id].get("message", ""):
                base_msg = f"✅ Đã Cancel & Gen! Đang chờ video... {mins:02d}:{secs:02d}"
                
            if current_job_status == 'generating':
                video_tasks[task_id]["message"] = f'<span style="color: #c084fc; font-weight: bold;">{base_msg} ( sắp ra rồi nhé )</span>'
            else:
                video_tasks[task_id]["message"] = base_msg

        if video_urls:
            out_dir = Path(save_path)
            out_dir.mkdir(parents=True, exist_ok=True)
            all_result_urls = []
            try:
                for v_idx, v_url in enumerate(video_urls):
                    video_url = v_url
                    out_file = out_dir / (f"{task_id}.mp4" if len(video_urls) == 1 else f"{task_id}_{v_idx+1}.mp4")
                    save_video_file(page, video_url, out_file)
                    # Phần này chạy chung cho cả 2 trường hợp tải thành công (blob hoặc http)
                    try:
                        from app.services.telegram import get_telegram_config, send_video_to_telegram_async
                        cfg = get_telegram_config()
                        should_send = tg_enabled or cfg.get("enabled", False)
                        if should_send:
                            used_token = tg_token or cfg.get("bot_token")
                            used_chat = tg_chat_id or cfg.get("chat_id")
                            prompt_short = prompt[:100] if prompt else "Video AI mới"
                            send_video_to_telegram_async(
                                str(out_file),
                                used_token,
                                used_chat,
                                caption=f"🎬 Video AI đã tạo xong!\n📝 Prompt: {prompt_short}"
                            )
                    except Exception as _tg_err:
                        print(f"[Telegram] Lỗi gửi video sau khi tạo: {_tg_err}")
                    all_urls = [f"/api/video/download/{task_id}?path={urllib.parse.quote(str(out_file))}"]
                    all_result_urls.extend(all_urls)
                video_tasks[task_id]["result_urls"] = all_result_urls
                video_tasks[task_id]["message"] = f"🎉 {len(video_urls)} Video tạo xong! Đang hiển thị lên Tool..."
                video_tasks[task_id]["status"] = "done"
                save_video_tasks_cache()
                
                # Cập nhật thẻ profile thành "đã ra video (giờ:phút ngày/tháng)"
                try:
                    from datetime import datetime
                    now_str = datetime.now().strftime("%H:%M %d/%m")
                    done_note = f"đã ra video ({now_str})"
                    if hasattr(manager, "update_notes"):
                        manager.update_notes(profile_id, done_note)
                    p_obj = manager.get_profile(profile_id)
                    if p_obj:
                        p_obj.notes = done_note
                        manager._save()
                except Exception as ex:
                    print(f"Lỗi cập nhật thẻ profile: {ex}")
                
                page.wait_for_timeout(3000)
            except Exception as e:
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": f"Tạo thành công nhưng tải video thất bại: {e}"}
        else:
            if video_tasks.get(task_id, {}).get("force_stop"):
                video_tasks[task_id]["message"] = "Đã hủy tiến trình!"
                # Không set status = done ở đây, để UI tiếp tục cập nhật tiến trình xóa acc
            else:
                video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": "Timeout 10 phút: Video không xuất hiện trên higgsfield.ai."}

        if standard:
            return

        # ── BƯỚC 12: Xóa tài khoản (Delete Account) ─────────
        video_tasks[task_id]["message"] = video_tasks[task_id].get("message", "") + "\nĐang hủy hoạt động và Xóa tài khoản..."
        
        # Thoát khỏi chế độ xem video (Modal/Fullscreen) do lúc nãy ta đã click Play
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)
            page.keyboard.press("Escape")
            # Click chuột ra một góc trống để đảm bảo các menu/modal đang mở sẽ bị đóng
            page.mouse.click(10, 10)
            page.wait_for_timeout(1000)
        except: pass
        
        try:
            # Nếu bị force stop, tải lại trang để HỦY NGAY LẬP TỨC các file đang upload
            if video_tasks.get(task_id, {}).get("force_stop"):
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(2000)
                
            # 1. Bấm Avatar (Sử dụng locator chính xác theo DOM của higgsfield)
            page.locator("button[aria-haspopup='menu']").filter(has=page.locator("img.rounded-full")).click(timeout=8000)
            
            def click_by_coords(texts, selector='button, p, div, span, a', retries=10):
                import json, random
                for _ in range(retries):
                    box = page.evaluate(f"""() => {{
                        const texts = {json.dumps(texts)};
                        const allBtns = Array.from(document.querySelectorAll('{selector}'));
                        const btn = allBtns.reverse().find(b => {{
                            if (!b.innerText) return false;
                            const rect = b.getBoundingClientRect();
                            if (rect.width === 0 || rect.height === 0) return false;
                            const style = window.getComputedStyle(b);
                            if (style.opacity === '0' || style.visibility === 'hidden' || style.display === 'none') return false;
                            const text = b.innerText.trim();
                            return texts.includes(text) || texts.some(t => text === t + ' >' || text === t + ' ❯' || text === t + ' 〉') || texts.some(t => text.includes(t) && text.length <= t.length + 5);
                        }});
                        
                        let clickable = btn;
                        while(clickable && clickable !== document.body) {{
                            const style = window.getComputedStyle(clickable);
                            if (style.cursor === 'pointer' || clickable.tagName === 'BUTTON' || clickable.tagName === 'A') {{
                                break;
                            }}
                            clickable = clickable.parentElement;
                        }}
                        if (!clickable || clickable === document.body) clickable = btn;
                        
                        if (clickable.scrollIntoView) {{
                            clickable.scrollIntoView({{block: 'center', inline: 'center'}});
                        }}
                        const rect = clickable.getBoundingClientRect();
                        return {{
                            x: rect.x + rect.width / 2,
                            y: rect.y + rect.height / 2
                        }};
                    }}""")
                    if box:
                        tx = box['x'] + random.uniform(-2, 2)
                        ty = box['y'] + random.uniform(-2, 2)
                        page.mouse.move(tx, ty)
                        page.wait_for_timeout(100)
                        # Thực hiện click bằng hàm click chuẩn
                        page.mouse.click(tx, ty)
                        return True
                    page.wait_for_timeout(1000) # Đợi lâu hơn xíu giữa các lần thử
                return False

            # 2. Bấm Settings / Cài đặt
            page.wait_for_timeout(2000)
            if not click_by_coords(['Settings', 'Cài đặt']): raise Exception("Không tìm thấy nút Settings / Cài đặt")
            
            # 3. Bấm Account / Tài khoản
            page.wait_for_timeout(2000)
            if not click_by_coords(['Account', 'Tài khoản']): raise Exception("Không tìm thấy nút Account / Tài khoản")
            
            # 4. Bấm Delete Account / Xóa tài khoản
            page.wait_for_timeout(2000)
            if not click_by_coords(['Delete Account', 'Xóa tài khoản']): raise Exception("Không tìm thấy nút Delete Account / Xóa tài khoản")
            
            # 5. Bấm Delete / Xóa
            page.wait_for_timeout(2000)
            if not click_by_coords(['Delete', 'Xóa'], 'button'): raise Exception("Không tìm thấy nút Delete / Xóa (Lần 1)")
            
            # 5.5. Bấm Xóa trong modal xác nhận nhỏ (Hủy / Xóa)
            page.wait_for_timeout(2000)
            print("[XoaNgay] Đang bấm nút Xóa màu đỏ trong modal xác nhận...")
            try:
                clicked_modal = page.evaluate("""() => {
                    const btns = Array.from(document.querySelectorAll('button'));
                    // Tìm các nút có chữ Xóa hoặc Delete chính xác
                    const deleteBtns = btns.filter(b => b.innerText.trim() === 'Xóa' || b.innerText.trim() === 'Delete');
                    if (deleteBtns.length > 0) {
                        // Click nút cuối cùng (thường là nút trong modal vừa hiện ra)
                        deleteBtns[deleteBtns.length - 1].click();
                        return true;
                    }
                    return false;
                }""")
                if clicked_modal:
                    print("[XoaNgay] Đã click nút Xóa trong modal thành công!")
                else:
                    print("[XoaNgay] Không tìm thấy nút Xóa trong modal bằng JS, thử Playwright...")
                    page.locator('button:has-text("Xóa"), button:has-text("Delete")').last.click(timeout=2000, force=True)
            except Exception as e:
                print(f"[XoaNgay] Lỗi click nút Xóa trong modal: {e}")
            
            # 5.6. Bấm Xác nhận (nếu có popup Xác nhận tuổi)
            page.wait_for_timeout(2000)
            try:
                clicked_confirm = page.evaluate("""() => {
                    const btns = Array.from(document.querySelectorAll('button'));
                    const confirmBtns = btns.filter(b => b.innerText.trim() === 'Xác nhận' || b.innerText.trim() === 'Confirm');
                    if (confirmBtns.length > 0) {
                        confirmBtns[confirmBtns.length - 1].click();
                        return true;
                    }
                    return false;
                }""")
                if clicked_confirm:
                    print("[XoaNgay] Đã click nút Xác nhận tuổi!")
            except Exception as e:
                pass
            
            # 6. Bấm Xóa ngay - Dùng kịch bản ElementFromPoint siêu việt của User
            print("[XoaNgay] Đang bắt đầu bấm Xóa ngay bằng kịch bản ElementFromPoint...")
            
            success = False
            for attempt in range(6):
                page.wait_for_timeout(2000)
                frames_list = page.frames
                print(f"[XoaNgay] Attempt {attempt+1}: Bơm mã JS vào tất cả {len(frames_list)} frames (như Extension)...")
                
                js_code = """
                    async () => {
                      const logo = document.querySelector("img.icon-ieQdCp");
                      if (!logo) return "KhongThayLogo";

                      // Vị trí: dưới logo 30px
                      const r = logo.getBoundingClientRect();
                      const size = 50;
                      const x = r.left + (r.width - size) / 2;
                      const y = r.bottom + 30;

                      // Tạo highlight
                      document.getElementById("test-square-highlight")?.remove();

                      const square = document.createElement("div");
                      square.id = "test-square-highlight";

                      Object.assign(square.style, {
                        position: "fixed",
                        left: `${x}px`,
                        top: `${y}px`,
                        width: `${size}px`,
                        height: `${size}px`,
                        boxSizing: "border-box",
                        border: "4px solid #ff0033",
                        borderRadius: "4px",
                        background: "rgba(255, 0, 51, .18)",
                        boxShadow: "0 0 18px 7px rgba(255, 0, 51, .75)",
                        zIndex: "2147483647",
                        pointerEvents: "none"
                      });

                      document.body.appendChild(square);
                      console.log("Đã highlight. Sẽ click sau 1.5 giây.");

                      await new Promise(resolve => setTimeout(resolve, 1500));

                      // Ẩn overlay để lấy chính phần tử phía dưới tâm ô
                      square.style.display = "none";
                      const target = document.elementFromPoint(x + size / 2, y + size / 2);
                      square.remove();

                      if (!target) return "KhongCoPhanTu";

                      const clickable = target.closest(
                        ".confirm-button-ZuDQ59, [role='button'], button, a, [onclick]"
                      ) || target;

                      console.log("Đang click phần tử:", clickable);
                      clickable.click();
                      
                      return "DaClick";
                    }
                """
                
                clicked_this_round = False
                for f in frames_list:
                    try:
                        result = f.evaluate(js_code)
                        if result == "DaClick":
                            print(f"     -> [Tuyệt vời] Đã vẽ highlight và CLICK TRÚNG ĐÍCH trong frame: {f.name or f.url}")
                            clicked_this_round = True
                            break
                    except Exception:
                        # Frame có thể bị huỷ hoặc lỗi kết nối, bỏ qua
                        pass
                        
                if clicked_this_round:
                    page.wait_for_timeout(3000)
                    # Kiểm tra xem logo có biến mất khỏi tất cả frames chưa
                    still_there = False
                    for f in page.frames:
                        try:
                            has_logo = f.evaluate('() => !!document.querySelector("img.icon-ieQdCp")')
                            if has_logo:
                                still_there = True
                                break
                        except: pass
                        
                    if not still_there:
                        success = True
                        print("[XoaNgay] Xác nhận cửa sổ Xóa ngay đã đóng -> THÀNH CÔNG!")
                        break
                    else:
                        print("[XoaNgay] Vẫn còn thấy Logo, click chưa ăn hoặc mạng lag...")
            
            if not success:
                print("[XoaNgay] Cảnh báo: Vượt quá số lần thử click Xóa ngay!")
            
            page.wait_for_timeout(2000)


            
            # Đợi web load và kiểm tra trạng thái Đăng xuất (chứng tỏ đã xóa thành công)
            try:
                page.wait_for_timeout(3000)
                # Kiểm tra xem có xuất hiện nút "Đăng nhập" (Login) hoặc có chuyển hướng URL from_logout không
                page.evaluate("""() => {
                    const all = document.body.innerText;
                    const hasLoginBtn = all.includes('Đăng nhập') || all.includes('Log in') || all.includes('Sign in');
                    const isLoggedOutUrl = window.location.href.includes('from_logout');
                    
                    if (!hasLoginBtn && !isLoggedOutUrl && !all.includes('Account deleted') && !all.includes('đã xóa') && !all.includes('deleted')) {
                        throw new Error('Chưa thấy dấu hiệu đăng xuất/xóa tài khoản');
                    }
                }""")
                page.wait_for_timeout(1000) # Thêm 1 giây cho chắc cú sau khi thông báo hiện
            except Exception as e:
                print(f"Chưa thấy dấu hiệu xóa thành công, đợi thêm 5s: {e}")
                page.wait_for_timeout(5000)
                # Lần 2 bắt buộc phải có, nếu không có quăng lỗi để ra catch
                page.evaluate("""() => {
                    const all = document.body.innerText;
                    const hasLoginBtn = all.includes('Đăng nhập') || all.includes('Log in') || all.includes('Sign in');
                    const isLoggedOutUrl = window.location.href.includes('from_logout');
                    
                    if (!hasLoginBtn && !isLoggedOutUrl && !all.includes('Account deleted') && !all.includes('đã xóa') && !all.includes('deleted')) {
                        throw new Error('Timeout: Không thấy thông báo hoặc dấu hiệu xóa thành công (chưa thấy nút Đăng nhập)!');
                    }
                }""")
            video_tasks[task_id]["message"] = video_tasks[task_id]["message"].replace("Đang hủy hoạt động và Xóa tài khoản...", "Đã xóa Account thành công!")
        except Exception as del_err:
            print(f"Lỗi khi xóa account: {del_err}")
            video_tasks[task_id]["message"] = video_tasks[task_id]["message"].replace("Đang hủy hoạt động và Xóa tài khoản...", "Gặp lỗi khi xóa Account!")
            
        # Đánh dấu done ở bước cuối cùng
        video_tasks[task_id]["status"] = "done"

        try:
            if not connected_via_cdp:
                context.close()
        except: pass

    except Exception as e:
        if context is None:
            message = str(e).splitlines()[0] if str(e) else type(e).__name__
            video_tasks[task_id].update(status="error", message=f"Không mở được {browser_label}: {message}")
            return

        if standard and "higgsfield_logout" in str(e):
            video_tasks[task_id].update(status="error", message=standard_browsers.MANUAL_LOGIN)
            return
        if "higgsfield_logout" in str(e):
            print(f"--- Bị văng! Báo cho frontend tự động thử lại task {task_id}...")
            video_tasks[task_id] = {**video_tasks.get(task_id, {}), 
                "status": "higgsfield_logout", 
                "message": "Bị văng khỏi tài khoản, đang tự động thử lại bằng vân tay (Fingerprint) Chrome hoàn toàn mới..."
            }
            return
        video_tasks[task_id] = {**video_tasks.get(task_id, {}), "status": "error", "message": f"Lỗi hệ thống: {e}"}

    finally:
        # Tự động xóa ảnh upload sau khi task xong để tiết kiệm dung lượng
        # Nếu đang báo frontend retry thì KHÔNG xóa ảnh
        if video_tasks.get(task_id, {}).get("status") != "higgsfield_logout":
            media_paths_cleanup = media_paths if 'media_paths' in locals() else []
            for img_path in media_paths_cleanup:
                if img_path:
                    try:
                        p_file = Path(img_path)
                        if p_file.exists():
                            p_file.unlink()
                    except: pass

        if 'context' in locals() and context is not None:
            try: context.close()
            except: pass
        if 'p' in locals() and p is not None:
            try: p.stop()
            except: pass

