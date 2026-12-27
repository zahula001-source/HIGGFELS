from app.downloads import configure_browser_downloads, connect_profile_browser, downloads_folder, save_video_file
from app.services.video_history import confirm_generation, get_recheck_video, open_video_generations, refresh_video_history, schedule_video_recheck, set_status_zoom_80
import asyncio
import threading
import time
import os
import json
import shutil
from pathlib import Path
from typing import Optional, List, Dict
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Body, Request, Form
from fastapi.responses import FileResponse, JSONResponse

from app.core.state import pw_lock, video_tasks, video_tasks_chat, check_video_task_ids, MAX_RETRIES
from app.core.config import BASE_DIR, STATIC_DIR, DATA_DIR, PROFILES_FILE
from app.models import ProfileCreate, LaunchRequest
from app.manager import manager
from app.browser import launch_profile_with_fallback, close_profile, is_running, list_running, profile_debug_ports
from app.browser_sessions import BROWSER_LABELS, STANDARD_ENGINES, record_browser_open, record_higgsfield_login
from app import standard_browsers
from app.browser_settings import browser_launch_options
from app.services.browser_navigation import install_vpn_welcome_guard, navigate_higgsfield
from app.services.higgsfield_popups import install_upgrade_plan_guard
from app.services.higgsfield_login import open_video_login_state, read_free_gens

def run_check_video_automation(task_id: str, profile_id: str, is_headless: bool = False, _already_tried_login: bool = False, cancel_first: bool = False, engine: str = "chrome", generate_ip: bool = False, higgs_model: str = "vip"):
    import time, os
    from pathlib import Path
    
    # Giữ metadata của task (đặc biệt profile_id) để nút Cancel + gen có thể
    # tìm đúng task kể cả khi giao diện bị khôi phục lại.
    browser_label = BROWSER_LABELS.get(engine, "Chrome")
    standard = engine in STANDARD_ENGINES
    video_tasks[task_id] = {
        **video_tasks.get(task_id, {}),
        "status": "running",
        "message": f"Đang mở {browser_label} để kiểm tra...",
        "params": {
            **video_tasks.get(task_id, {}).get("params", {}),
            "profile_id": profile_id, "check_task": True, "browser_engine": engine,
            "is_headless": is_headless,
        },
    }
    video_tasks[task_id].pop("browser_opened_at_ts", None)
    video_tasks[task_id].pop("browser_last_seen_ts", None)
    profile = manager.get_profile(profile_id)
    if not profile:
        video_tasks[task_id].update(status="error", message="Profile not found")
        return

    from app.services import j2proxy
    try:
        profile, j2_enabled = j2proxy.profile_for_launch(profile)
    except j2proxy.J2ProxyError as error:
        video_tasks[task_id].update(status="error", message=str(error))
        return
    if j2_enabled:
        generate_ip = False
        if cancel_first:
            video_tasks[task_id].update(status="error", message="Chưa hỗ trợ Cancel + Gen khi bật J2Proxy; hãy tắt tùy chọn này.")
            return
        
    p = context = None
    connected_via_cdp = False
    try:
        from playwright.sync_api import sync_playwright

        with pw_lock:
            p = sync_playwright().start()
        if True:
            # Nếu chrome đang mở, ưu tiên dùng chrome đó
            from app.browser import profile_runtime_dir
            from app.browser import ensure_profile_network_mode
            ensure_profile_network_mode(profile, generate_ip=generate_ip, engine=engine, keep_other_engine=True)
            runtime_dir = profile_runtime_dir(profile, engine)
            browser_was_already_open = False
            # A previous run may have left a port file now belonging to a different app.
            ports = profile_debug_ports(runtime_dir) if not standard or profile_id in list_running() else []
            for port in ports:
                try:
                    browser = connect_profile_browser(p.chromium, f"http://127.0.0.1:{port}", timeout=3000)
                    context = browser.contexts[0]
                    connected_via_cdp = True
                    browser_was_already_open = True
                    record_browser_open(runtime_dir)
                    print(f"Check Video: đã kết nối Chrome đang mở ({engine})", flush=True)
                    break
                except Exception:
                    continue
            
            if not context:
                args = [
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--restore-last-session",
                    "--lang=vi-VN",
                    "--accept-lang=vi-VN,vi",
                ]
                # AliasMode can crash during startup when given saved device
                # overrides. Open the same persistent profile with its defaults.
                if engine == "cloakbrowser":
                    args.append("--fingerprint=" + str(profile.fingerprint.get("random_id", 123456)))
                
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
                for vpn_name in ("1clickvpn", "urbanvpn"):
                    vpn_dir = Path(DATA_DIR) / "extensions" / vpn_name
                    if (vpn_dir / "manifest.json").is_file():
                        extension_dirs.append(str(vpn_dir.resolve()))
                from app.browser_settings import filter_proxy_extensions
                profile_proxy = getattr(profile, "proxy", None)
                extension_dirs = filter_proxy_extensions(extension_dirs, generate_ip=generate_ip, profile_proxy=bool(profile_proxy))
                from app.extensions import pin_oneclick_extension
                pin_oneclick_extension(runtime_dir)
                if not generate_ip and not profile_proxy:
                    from app.extensions import direct_connection_extension
                    extension_dirs.append(direct_connection_extension(runtime_dir))
                if extension_dirs:
                    joined_extensions = ",".join(extension_dirs)
                    args.append(f"--disable-extensions-except={joined_extensions}")
                    args.append(f"--load-extension={joined_extensions}")
                
                
                if is_headless:
                    args.append("--window-position=-32000,-32000")
                    args.append("--window-size=1366,768")
                    
                from app.browser_settings import get_algo_proxy
                if profile_proxy:
                    from app.fingerprint import get_proxy_dict
                    raw_proxy = get_proxy_dict(profile_proxy)
                    algo_proxy = raw_proxy
                else:
                    raw_proxy = get_algo_proxy(profile.name)
                if raw_proxy and not profile_proxy:
                    from app.proxy_forwarder import start_forwarder
                    local_server = start_forwarder(raw_proxy)
                    algo_proxy = {"server": local_server}
                elif not raw_proxy:
                    algo_proxy = None

                try:
                    from app.browser_settings import browser_launch_options, get_global_args
                    args.extend(get_global_args(raw_proxy, engine=engine, generate_ip=generate_ip, profile_proxy=bool(profile_proxy)))
                    if engine == "cloakbrowser":
                        from app.browser_settings import BINARY
                        b_opts = {"executable_path": str(BINARY)}
                    elif engine == "aliasmode":
                        from app.aliasmode import ensure_binary
                        b_opts = {"executable_path": str(ensure_binary())}
                    elif standard:
                        b_opts = {"executable_path": str(standard_browsers.executable(p.chromium, engine))}
                    else:
                        b_opts = browser_launch_options()
                except Exception:
                    if engine == "aliasmode" or standard:
                        raise
                    b_opts = {}

                args.append("--remote-debugging-port=0")
                
                # Xoá file port cũ để tránh đọc nhầm
                try:
                    active_port_file = Path(runtime_dir) / "DevToolsActivePort"
                    if active_port_file.exists(): active_port_file.unlink()
                    cdp_file = Path(runtime_dir) / "cdp_port.txt"
                    if cdp_file.exists(): cdp_file.unlink()
                except: pass
                
                print(f"Check Video: đang mở Chrome ({engine})", flush=True)
                context = p.chromium.launch_persistent_context(
                    runtime_dir,
                    headless=False,
                    timeout=30000,
                    proxy=algo_proxy,
                    channel="chrome" if not b_opts else None,
                    ignore_default_args=ignore_args,
                    args=args,
                    **b_opts
                )
                record_browser_open(runtime_dir)
                configure_browser_downloads(context)
                try:
                    from app.extensions import install_account_badge
                    install_account_badge(context, profile.name)
                except Exception as e:
                    print(f"Err installing account badge: {e}")
                from app.services.stealth import install_stealth_guard
                install_stealth_guard(context)
                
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
            
            video_tasks[task_id]["browser_opened_at_ts"] = time.time()
            print(f"Check Video: Chrome đã sẵn sàng ({engine})", flush=True)
            if not standard:
                install_vpn_welcome_guard(context)
                install_upgrade_plan_guard(context)

            # Tìm tab higgsfield.ai đã mở sẵn, nếu không có thì lấy tab đầu tiên
            page = None
            for pg in context.pages:
                if "higgsfield.ai" in pg.url:
                    page = pg
                    break
                    
            if standard and connected_via_cdp:
                page = context.new_page()
            if not page:
                if context.pages:
                    page = context.pages[0]
                else:
                    page = context.new_page()
                    
            # Đóng tất cả các tab khác (bao gồm cả about:blank hoặc tab khôi phục)
            for pg in context.pages:
                if pg != page and not standard:
                    try: pg.close()
                    except: pass
            
            try: page.bring_to_front()
            except: pass
            
            # Thêm script tự động đóng popup liên tục
            try:
                page.evaluate("""() => {
                    if (window._popupIntervalId) return;
                    window._popupIntervalId = setInterval(() => {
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
                }""")
            except: pass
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
            
            p_prof = profile or manager.get_profile(profile_id)
            is_lite = (higgs_model and "lite" in str(higgs_model).lower()) or (p_prof and getattr(p_prof, "notes", None) and "lite" in str(p_prof.notes).lower())
            check_model_url = "https://higgsfield.ai/ai/video?model=genjutsu-lite" if is_lite else "https://higgsfield.ai/ai/video?model=genjutsu"
            video_tasks[task_id]["message"] = f"Đang vào trang {'Genjutsu-lite' if is_lite else 'Genjutsu'} bằng {browser_label}..."
            navigate_higgsfield(page, check_model_url, attempts=2)
            
            # Wait a bit
            page.wait_for_timeout(5000)
            record_higgsfield_login(runtime_dir, open_video_login_state([page]))
            
            # CHECK CHƯA LOGIN -> GỌI AUTO LOGIN
            is_not_logged_in = False
            if "auth/sign-in" in page.url or "login" in page.url:
                is_not_logged_in = True
            elif page.locator("a:has-text('Login'), button:has-text('Login'), a:has-text('Log In'), button:has-text('Log In')").count() > 0:
                is_not_logged_in = True
            elif page.locator("button:has-text('Continue with Microsoft')").count() > 0:
                is_not_logged_in = True
                
            if is_not_logged_in:
                # Nếu đã thử login 1 lần rồi mà vẫn chưa login → báo lỗi, không retry nữa
                if _already_tried_login:
                    video_tasks[task_id]["status"] = "error"
                    video_tasks[task_id]["message"] = "❌ Đã thử Auto Login nhưng vẫn chưa đăng nhập được!"
                    try: context.close()
                    except: pass
                    return

                video_tasks[task_id]["message"] = "Chưa login, đang tự động đăng nhập..."
                video_tasks[task_id].pop("browser_opened_at_ts", None)
                video_tasks[task_id].pop("browser_last_seen_ts", None)
                try: context.close()
                except: pass
                with pw_lock: p.stop()
                p = None
                
                import requests as _req
                try:
                    video_tasks[task_id]["message"] = "🔑 Đang chạy Auto Login, vui lòng chờ..."
                    _req.post(
                        f"http://127.0.0.1:5333/api/profiles/{profile_id}/launch",
                        json={"headless": False, "engine": engine},
                    )
                    time.sleep(8)
                    _req.post(
                        f"http://127.0.0.1:5333/api/profiles/{profile_id}/auto-signup",
                        params={"engine": engine},
                    )
                except Exception as e:
                    video_tasks[task_id]["status"] = "error"
                    video_tasks[task_id]["message"] = f"Lỗi gọi auto login: {e}"
                    return

                # Chờ auto login hoàn tất (tối đa 3 phút)
                video_tasks[task_id]["message"] = "⏳ Đang chờ đăng nhập hoàn tất..."
                waited = 0
                while waited < 180:
                    time.sleep(5)
                    waited += 5
                    # Kiểm tra xem task auto-signup đã báo login xong chưa
                    # (profile sẽ được đóng Chrome sau khi auto-signup xong)
                    p_obj = manager.get_profile(profile_id)
                    if p_obj and getattr(p_obj, 'notes', None) in ("không free", "free gen", "đã ra video"):
                        # Profile đã được cập nhật → login xong
                        break
                    # Cũng thoát nếu bị force stop
                    if video_tasks.get(task_id, {}).get("force_stop"):
                        video_tasks[task_id]["status"] = "error"
                        video_tasks[task_id]["message"] = "🛑 Đã dừng theo yêu cầu!"
                        return

                # Sau khi login xong → tiếp tục check video (đánh dấu đã thử login để tránh loop)
                video_tasks[task_id]["message"] = "✅ Đăng nhập xong! Đang tiếp tục kiểm tra video..."
                time.sleep(3)
                run_check_video_automation(
                    task_id,
                    profile_id,
                    is_headless,
                    _already_tried_login=True,
                    engine=engine,
                    cancel_first=cancel_first,
                    generate_ip=generate_ip,
                    higgs_model=higgs_model,
                )
                return
            
            video_tasks[task_id]["message"] = "⏳ Đang chờ trang tải ổn định để mở My generations..."
            try:
                opened_tab = open_video_generations(
                    page, timeout=None,
                    should_stop=lambda: video_tasks.get(task_id, {}).get("force_stop", False),
                )
                video_tasks[task_id]["message"] = f"Đã mở tab {opened_tab}, đang kiểm tra video..."
            except InterruptedError:
                video_tasks[task_id].update(status="error", message="🛑 Đã dừng theo yêu cầu!")
                return
            except Exception as e:
                print("Lỗi mở tab My generations:", e, flush=True)
                video_tasks[task_id].update(
                    status="error",
                    message=f"Không mở được tab My generations để tìm video: {e}",
                )
                return
                
            # XEM RA VIDEO CHUA
            video_tasks[task_id]["message"] = "Đang kiểm tra trạng thái video..."
            
            generating_start_time = None  # Thời điểm bắt đầu Generating
            generating_countdown_done = False  # Đã qua 15 phút chưa
            buffer_countdown_done = False  # Đã qua 5 phút bù chưa
            processing_start_time = None
            
            import random, time
            next_reload_time = time.time() + random.randint(240, 420)
            task = video_tasks[task_id]
            recheck = task.get("video_recheck")
            recheck_deadline = time.monotonic() + 12 if task["params"].get("recheck_again") else None
            video_urls = None
            
            if cancel_first:
                video_tasks[task_id]["cancel_and_gen_requested"] = True
                video_tasks[task_id]["generate_ip_before_cancel"] = generate_ip
                video_tasks[task_id].setdefault("restart_browser_before_cancel", browser_was_already_open)
                
            while True:
                try:
                    # Kiểm tra cờ dừng
                    task = video_tasks[task_id]
                    if task.get("force_stop"):
                        if task["status"] != "error":
                            task.update(status="error", message="🛑 Đã dừng theo yêu cầu!")
                        if not (standard and connected_via_cdp):
                            try: context.close()
                            except: pass
                        return
                    if video_tasks.get(task_id, {}).get("cancel_and_gen_requested"):
                        if j2_enabled:
                            video_tasks[task_id].update(status="error", cancel_and_gen_requested=False,
                                message="Cancel + Gen chưa hỗ trợ J2Proxy; hãy xoay thủ công và thử lại.")
                            return
                        print(f"--- Task {task_id} (Check) nhận lệnh Cancel + Gen. Thực thi thao tác...")
                        generate_ip_before_cancel = bool(
                            video_tasks[task_id].get("generate_ip_before_cancel")
                        )
                        video_tasks[task_id]["cancel_and_gen_requested"] = False
                        video_tasks[task_id] = {
                            **video_tasks.get(task_id, {}),
                            "status": "running",
                            "message": "Đang thao tác Cancel & Gen lại...",
                        }
                    
                        try:
                            # Mỗi lệnh gửi vào task đang chạy phải reset Chrome.
                            # Chỉ bỏ reset cho lệnh khởi tạo vừa mở Chrome mới.
                            resume_url = page.url
                            if video_tasks[task_id].pop("restart_browser_before_cancel", True):
                                video_tasks[task_id]["message"] = "Đang đóng Chrome trước khi đổi IP..."
                                video_tasks[task_id].pop("browser_opened_at_ts", None)
                                video_tasks[task_id].pop("browser_last_seen_ts", None)
                                old_context = context
                                if connected_via_cdp:
                                    old_context.browser.new_browser_cdp_session().send("Browser.close")
                                try:
                                    close_profile(profile_id)
                                except Exception as close_error:
                                    print(f"Cancel + Gen (Check): lỗi đóng Chrome cũ: {close_error}")
                                try:
                                    old_context.close()
                                except Exception:
                                    pass
                                time.sleep(2)

                                video_tasks[task_id]["message"] = "Đang mở lại Chrome..."
                                from app.services.video_gen import _open_browser_with_fp
                                context, connected_via_cdp = _open_browser_with_fp(
                                    p, profile, None, attempt=1,
                                    enable_ext_btn2=False, is_headless=is_headless,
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
                            if task_gen_hma:
                                vpn_info = connect_unique_vpn_ip(context, profile_id, rotate_hma_first=True)
                            else:
                                vpn_info = connect_unique_vpn_ip(context, profile_id)
                            print(f"Cancel + Gen (Check) đổi IP thành công: {vpn_info['ip']} ({vpn_info['country']})")
                            page.goto(resume_url or check_model_url, timeout=30000)
                            page.wait_for_load_state("domcontentloaded")
                            page.wait_for_timeout(5000)

                            # Nếu job đã tự chuyển sang Generating thì không được
                            # Cancel/Generate lần nữa, chỉ tiếp tục chờ video.
                            resumed_status = None
                            try:
                                body_text = page.locator("body").inner_text(timeout=3000)
                                if any(line.strip() == "Generating" for line in body_text.splitlines()):
                                    resumed_status = "Generating"
                            except Exception:
                                pass
                            if resumed_status == "Generating":
                                video_tasks[task_id]["message"] = "Video đang Generating sau khi đổi IP, tiếp tục chờ..."
                                print(f"--- Task {task_id} (Check): đã thấy Generating, bỏ qua Cancel + Gen lần nữa.")
                                continue

                            # 1. Click Copy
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
                        
                            # 2. Click Cancel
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
                                refresh_video_history(page)
                                print(f"--- Task {task_id} (Cancel+Gen): Đợi thêm 5s sau khi reload cho web load hẳn...")
                                page.wait_for_timeout(5000)

                                # Higgsfield can reject the selected reference
                                # video when its duration is outside 4..30s.
                                # Remove that media, reopen the picker, and use
                                # the first available video before retrying Gen.
                                duration_error = page.get_by_text(
                                    "Video duration must be between 4 and 30 seconds",
                                    exact=True,
                                )
                                if duration_error.count() and duration_error.last.is_visible(timeout=800):
                                    print(f"--- Task {task_id} (Cancel+Gen): Phát hiện video sai thời lượng, đang xóa video và chọn lại...")
                                    remove_video = page.locator('button[aria-label="Remove video"]:visible').last
                                    if remove_video.count():
                                        remove_video.click(timeout=3000, force=True)
                                        page.wait_for_timeout(800)

                                    add_reference = page.locator(
                                        'text=/Add a reference video to (extract motion|edit)/i'
                                    ).last
                                    if add_reference.count() and add_reference.is_visible(timeout=3000):
                                        add_reference.click(timeout=3000, force=True)
                                        page.wait_for_timeout(1500)

                                        # The first tile is often "Upload media";
                                        # choose the first actual asset tile after it.
                                        tiles = page.locator('div[data-assets-picker-selectable-card="true"]')
                                        chosen = False
                                        for tile_index in range(tiles.count()):
                                            tile = tiles.nth(tile_index)
                                            tile_text = (tile.inner_text(timeout=500) or "").lower()
                                            if "upload media" in tile_text:
                                                continue
                                            try:
                                                tile.click(timeout=2000, force=True)
                                                chosen = True
                                                break
                                            except Exception:
                                                pass
                                        if not chosen:
                                            # Fallback for the current picker markup:
                                            # skip the Upload media card and click
                                            # the next visible button/card.
                                            page.evaluate("""() => {
                                                const candidates = [...document.querySelectorAll(
                                                    'button, [role="button"], div[tabindex="0"]'
                                                )].filter(el => el.getClientRects().length);
                                                const asset = candidates.find(el => {
                                                    const text = (el.innerText || '').trim().toLowerCase();
                                                    return text && !text.includes('upload media') &&
                                                        (el.querySelector('video') || el.querySelector('img') ||
                                                         el.querySelector('[data-testid*="video"]'));
                                                });
                                                if (asset) HTMLElement.prototype.click.call(asset);
                                            }""")
                                        page.wait_for_timeout(1500)
                                        print(f"--- Task {task_id} (Cancel+Gen): Đã chọn lại video đầu tiên trong thư viện.")
                            
                                # 5. Find and enable Use free gens before Generate.
                                print(f"--- Task {task_id} (Cancel+Gen): Kiểm tra công tắc 'Use free gens'...")
                                free_info = read_free_gens(page, timeout_ms=5000)
                                switch_state = {
                                    "found": free_info is not None,
                                    "enabled": bool(free_info and free_info.get("enabled")),
                                    "count": free_info.get("count") if free_info else None,
                                }
                                if not switch_state["found"]:
                                    print(f"--- Task {task_id} (Cancel+Gen): Chưa thấy Use free gens, đợi giao diện render thêm...")
                                    page.wait_for_timeout(4000)
                                    free_info = read_free_gens(page, timeout_ms=3000)
                                    switch_state = {
                                        "found": free_info is not None,
                                        "enabled": bool(free_info and free_info.get("enabled")),
                                        "count": free_info.get("count") if free_info else None,
                                    }

                                if not switch_state.get("found"):
                                    print(f"--- Task {task_id} (Cancel+Gen): ❌ Không tìm thấy Use free gens, bỏ qua Generate và reload lại...")
                                    continue
                                if switch_state["count"] != 0 and not switch_state["enabled"]:
                                    print(f"--- Task {task_id} (Cancel+Gen): ❌ Free gen còn nhưng chưa bật được, không bấm Generate để tránh trừ credit.")
                                    continue

                                # 6. Click Generate only after the switch has been handled.
                                print(f"--- Task {task_id} (Cancel+Gen): Đang bấm nút Generate và chuyển về chế độ chờ...")
                                page.evaluate("""() => {
                                    const genBtn = document.querySelector('[data-tour-anchor="tour-generate-button"] button[type="submit"]') ||
                                        [...document.querySelectorAll('button[type="submit"]')].find(b =>
                                            !!b.getClientRects().length && !b.disabled &&
                                            /^Generate\\b/i.test((b.innerText || '').trim())
                                        );
                                    if (genBtn) HTMLElement.prototype.click.call(genBtn);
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
                                
                            video_tasks[task_id].update(status="running", message="✅ Đã Cancel và Generate lại! Đang chờ...")
                            recheck = None
                        except Exception as ex:
                            print(f"Lỗi khi thực thi Cancel + Gen trong Check: {ex}")
                            video_tasks[task_id].update(status="running", message=f"⚠️ Lỗi Cancel + Gen: {ex}")
                    
                        continue
                
                    # Lấy trạng thái hiện tại
                    # Kiểm tra thời gian để tải lại trang định kỳ
                    if time.time() > next_reload_time:
                        print(f"--- Task {task_id}: Cập nhật Motion Library → My generations định kỳ...")
                        video_tasks[task_id]["message"] = "🔄 Đang chuyển Motion Library → My generations để cập nhật tiến trình..."
                        try:
                            refresh_video_history(page)
                            page.wait_for_load_state('domcontentloaded')
                            page.wait_for_timeout(5000)
                        except Exception as refresh_error:
                            print(f"Check Video: refresh failed: {str(refresh_error).encode('ascii', errors='backslashreplace').decode('ascii')}", flush=True)
                            video_tasks[task_id]["message"] = "Chưa mở được My generations, đang chờ để thử lại..."
                            page.wait_for_timeout(3000)
                            next_reload_time = time.time()
                            continue
                        next_reload_time = time.time() + random.randint(240, 420)
                        processing_start_time = time.time()
                        continue
                        
                    if recheck:
                        video_url = get_recheck_video(page, recheck)
                        if video_url:
                            video_urls = [video_url]
                            break
                        if recheck_deadline is not None and time.monotonic() >= recheck_deadline:
                            schedule_video_recheck(context, profile_id, video_tasks[task_id], 5)
                            return
                        video_tasks[task_id]["message"] = "⏳ Đang chờ video vừa tạo xuất hiện trong My generations…"
                        page.wait_for_timeout(2000)
                        continue

                    status_info = page.evaluate("""() => {
                        // Kiểm tra Processing
                        let spans = document.querySelectorAll('span');
                        for(let s of spans) {
                            if(s.innerText && s.innerText.trim() === 'Processing') return 'processing';
                        }
                        // Kiểm tra Generating
                        for(let s of spans) {
                            if(s.innerText && s.innerText.trim() === 'Generating') return 'generating';
                        }
                        // Kiểm tra video đã xong chưa (trong assets-grid)
                        let grid = document.getElementById('assets-grid');
                        if(grid) {
                            let completed = grid.querySelector('[data-job-status="completed"] video');
                            if (completed && (completed.currentSrc || completed.src || completed.querySelector('source[src]')?.src)) return 'done';
                        }
                        return 'unknown';
                    }""")
                
                    now = time.time()
                
                    if status_info == 'processing':
                        if processing_start_time is None:
                            processing_start_time = now
                        elapsed_proc = now - processing_start_time
                        generating_start_time = None
                        generating_countdown_done = False
                        buffer_countdown_done = False
                    
                        if video_tasks[task_id].get("message", "").startswith("✅ Đã Cancel"):
                            video_tasks[task_id]["message"] = f"✅ Đã Cancel & Gen! Đang chờ Processing ({int(elapsed_proc)}s)..."
                        else:
                            video_tasks[task_id]["message"] = f"Đang chờ video tạo xong (Processing... {int(elapsed_proc)}s)"
                    
                        p_obj = manager.get_profile(profile_id)
                        if p_obj and p_obj.notes != "free gen":
                            if hasattr(manager, "update_notes"):
                                manager.update_notes(profile_id, "free gen")
                            p_obj.notes = "free gen"
                            manager._save()
                        
                        page.wait_for_timeout(3000)
                    
                    elif status_info == 'generating':
                        # Trạng thái Generating → bắt đầu đếm ngược
                        if generating_start_time is None:
                            generating_start_time = now
                            generating_countdown_done = False
                            buffer_countdown_done = False
                    
                        elapsed = now - generating_start_time
                    
                        if not generating_countdown_done:
                            # Đếm ngược 15 phút (900 giây)
                            remaining = max(0, 900 - elapsed)
                            mins = int(remaining // 60)
                            secs = int(remaining % 60)
                            video_tasks[task_id]["message"] = f'<span style="color: #c084fc; font-weight: bold;">⏳ Sắp ra rồi! Còn khoảng {mins} phút {secs} giây nữa... ( sắp ra rồi nhé )</span>'
                            if elapsed >= 900:
                                generating_countdown_done = True
                        else:
                            video_tasks[task_id]["message"] = f'<span style="color: #c084fc; font-weight: bold;">⏳ Đang chờ video... (Đã chờ {int(elapsed // 60)} phút) ( sắp ra rồi nhé )</span>'
                    
                        page.wait_for_timeout(3000)
                    
                    elif status_info == 'done':
                        # Video đã xong!
                        from datetime import datetime
                        now_str = datetime.now().strftime("%H:%M %d/%m")
                        done_note = f"đã ra video ({now_str})"
                        video_tasks[task_id]["message"] = "✅ Video đã sẵn sàng, đang tải xuống..."
                        p_obj = manager.get_profile(profile_id)
                        if p_obj:
                            if hasattr(manager, "update_notes"):
                                manager.update_notes(profile_id, done_note)
                            p_obj.notes = done_note
                            manager._save()
                        break
                    else:
                        # Không rõ trạng thái → kiểm tra thêm xem có video chưa
                        has_video = page.evaluate("""() => {
                            let grid = document.getElementById('assets-grid');
                            if(grid) {
                                let completed = grid.querySelector('[data-job-status="completed"] video');
                                if(completed && completed.src && completed.src.includes('http')) return true;
                            }
                            return false;
                        }""")
                        if has_video:
                            from datetime import datetime
                            now_str = datetime.now().strftime("%H:%M %d/%m")
                            done_note = f"đã ra video ({now_str})"
                            video_tasks[task_id]["message"] = "✅ Video đã sẵn sàng, đang tải xuống..."
                            p_obj = manager.get_profile(profile_id)
                            if p_obj:
                                if hasattr(manager, "update_notes"):
                                    manager.update_notes(profile_id, done_note)
                                p_obj.notes = done_note
                                manager._save()
                            break
                        else:
                            video_tasks[task_id]["message"] = "Đang chờ video tạo xong..."
                            page.wait_for_timeout(3000)
                        
                except Exception as ex:
                    err_str = str(ex)
                    if "Execution context was destroyed" in err_str:
                        page.wait_for_timeout(3000)
                        continue
                    elif "Target closed" in err_str or "Browser closed" in err_str or "has been closed" in err_str:
                        print(f"--- Task {task_id}: Trình duyệt đã bị đóng, ngưng chờ video.")
                        task = video_tasks[task_id]
                        if task["status"] != "error":
                            task.update(status="error", message="Chrome đã đóng trong lúc kiểm tra. Bấm Check để thử lại.")
                        return
                    else:
                        print(f"--- Task {task_id}: Lỗi khi kiểm tra video: {ex}")
                        page.wait_for_timeout(3000)
                        continue
                        
            if video_urls is None:
                page.wait_for_timeout(2000)
                # Get Video URLs - CHỈ LẤY VIDEO TRONG assets-grid (video kết quả thật)
                video_urls = page.evaluate("""() => {
                    let urls = [];
                    // Ưu tiên lấy từ #assets-grid với data-job-status="completed"
                    let grid = document.getElementById('assets-grid');
                    if(grid) {
                        let cells = grid.querySelectorAll('[data-job-status="completed"]');
                        for(let cell of cells) {
                            let v = cell.querySelector('video');
                            const src = v?.currentSrc || v?.src || v?.querySelector('source[src]')?.src;
                            if (src && /^(https?:|blob:)/.test(src)) urls.push(src);
                        }
                    }
                    // Nếu không tìm được trong grid, fallback lấy video từ history có URL cloudfront/cdn
                    if(urls.length === 0) {
                        document.querySelectorAll('video').forEach(v => {
                            if(v.src && v.src.includes('cloudfront.net')) urls.push(v.src);
                            if(v.src && v.src.includes('higgsfield') && v.src.includes('.mp4')) urls.push(v.src);
                        });
                    }
                    return [...new Set(urls)];
                }""")
            
            if video_urls:
                import urllib.parse
                try:
                    out_file = downloads_folder() / f"{task_id}.mp4"
                    video_tasks[task_id]["message"] = "✅ Video đã sẵn sàng, đang tải xuống..."
                    save_video_file(page, video_urls[0], out_file)
                    try:
                        from app.services.telegram import get_telegram_config, send_video_to_telegram_async
                        cfg = get_telegram_config()
                        if cfg.get("enabled", False):
                            p_title = manager.get_profile(profile_id)
                            p_name = p_title.name if p_title else profile_id
                            send_video_to_telegram_async(
                                str(out_file), cfg.get("bot_token"), cfg.get("chat_id"),
                                caption=f"🎬 Video AI kiểm tra hoàn tất!\n📁 Profile: {p_name}"
                            )
                    except Exception as _tg_err:
                        print(f"[Telegram] Lỗi gửi video sau khi check: {_tg_err}")

                    video_tasks[task_id].update(
                        result_urls=[f"/api/video/download/{task_id}?path={urllib.parse.quote(str(out_file))}"],
                        status="success", message=f"Đã lưu {out_file.name} vào Downloads.",
                    )
                    # Cập nhật tag thành 'đã ra video' sau khi tải thành công
                    p_obj = manager.get_profile(profile_id)
                    if p_obj:
                        if hasattr(manager, "update_notes"):
                            manager.update_notes(profile_id, "đã ra video")
                        p_obj.notes = "đã ra video"
                        manager._save()
                except Exception as e:
                    video_tasks[task_id].update(status="error", message=f"Lỗi khi tải video: {e}")
            else:
                video_tasks[task_id].update(status="error", message="Không tìm thấy video nào!")
                
            page.wait_for_timeout(2000)
            if not standard and not connected_via_cdp:
                try: context.close()
                except: pass
    except Exception as e:
        import traceback
        traceback.print_exc()
        message = str(e).splitlines()[0] if str(e) else type(e).__name__
        if context is None:
            message = f"Không mở được {browser_label}: {message}" if standard else f"Không mở được Chrome ({engine}): {message}"
        task = video_tasks[task_id]
        if task["status"] != "error":
            task.update(status="error", message=message)
        if not standard and context is not None and not connected_via_cdp:
            try: context.close()
            except: pass
    finally:
        if standard and context is not None:
            try:
                if connected_via_cdp:
                    if 'page' in locals() and not page.is_closed():
                        page.close()
                else:
                    context.close()
            except Exception:
                pass
        if p is not None:
            try: p.stop()
            except Exception: pass

