from . import browser_settings
"""
V19 - DAI TU THAT SU - Fix tab xoay 100%
- Xoa sach session + Preferences de khong bao gio restore 3 tab
- Chi mo 1 tab Google duy nhat, khong extension, khong proxy, khong gi het
- De test cho chac, sau do moi them IP + extension lai
"""
import os, sys, json, time, threading, subprocess, shutil, random
from pathlib import Path
from typing import Dict
from .browser_sessions import BROWSER_LABELS, STANDARD_ENGINES, browser_last_opened, record_browser_open
from . import standard_browsers
from .fingerprint import get_proxy_dict
from .models import BrowserProxyConfig

BASE_DIR = Path(__file__).parent.parent
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = DATA_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

running_browsers: Dict[str, subprocess.Popen] = {}
running_lock = threading.RLock()
profile_locks = {}
_latest_runners = {}
_runner_exit_callbacks = set()
_runner_exit_lock = threading.Lock()
_suppressed_runner_exit_callbacks = set()
_window_layout_lock = threading.Lock()
_window_layout_timer = None
_window_layout_timer_lock = threading.Lock()


def _schedule_window_layout():
    """Debounce concurrent launches and resize only visible tool browsers."""
    if os.name != 'nt':
        return
    global _window_layout_timer

    def arrange():
        with _window_layout_lock:
            with running_lock:
                visible = [(profile_id, runner) for profile_id, runner in running_browsers.items()
                           if runner.poll() is None
                           and not getattr(getattr(runner, 'launch_request', None), 'headless', False)]
            def still_current(profile_id, runner):
                with running_lock:
                    return running_browsers.get(profile_id) is runner and runner.poll() is None
            try:
                from app.services.window_layout import arrange_visible_browsers
                arrange_visible_browsers(visible, still_current)
            except Exception as error:
                print(f'Không thể sắp xếp cửa sổ Chrome: {type(error).__name__}', flush=True)

    with _window_layout_timer_lock:
        if _window_layout_timer is not None:
            _window_layout_timer.cancel()
        _window_layout_timer = threading.Timer(1.0, arrange)
        _window_layout_timer.daemon = True
        _window_layout_timer.start()


def register_runner_exit_callback(callback):
    with _runner_exit_lock:
        _runner_exit_callbacks.add(callback)


def _watch_runner_exit(profile_id, proc):
    try:
        proc.wait()
    except Exception:
        return

    # Serialize cleanup with launches so an old runner cannot cancel work
    # belonging to a new Chrome session for the same profile.
    with profile_lock(profile_id):
        with running_lock:
            if _latest_runners.get(profile_id) is not proc:
                return
            if running_browsers.get(profile_id) is proc:
                running_browsers.pop(profile_id, None)
            _latest_runners.pop(profile_id, None)

        _schedule_window_layout()

        with _runner_exit_lock:
            suppressed = proc in _suppressed_runner_exit_callbacks
            _suppressed_runner_exit_callbacks.discard(proc)
            callbacks = tuple(_runner_exit_callbacks) if not suppressed else ()
        if suppressed:
            return

        try:
            from app.core.state import video_tasks, check_video_task_ids
            for task_id, task in list(video_tasks.items()):
                if not isinstance(task, dict):
                    continue
                if task.get("params", {}).get("profile_id") != profile_id:
                    continue
                if task.get("status") not in ("running", "pending"):
                    continue
                task["force_stop"] = True
                task["status"] = "cancelled"
                task["message"] = "Đã dừng vì Chrome của profile đã đóng"
                check_video_task_ids.discard(task_id)
        except Exception as exc:
            print(f"Không dừng được tác vụ nền của profile {profile_id}: {exc}", flush=True)

        try:
            from app.services.vpn_ip import release_vpn_ip
            release_vpn_ip(profile_id)
        except Exception:
            pass

        for callback in callbacks:
            try:
                callback(profile_id, proc)
            except Exception as exc:
                print(f"Runner-exit callback lỗi cho profile {profile_id}: {exc}", flush=True)


def profile_lock(profile_id):
    with running_lock:
        return profile_locks.setdefault(profile_id, threading.RLock())

def clean_session_hard(user_data_dir):
    """Xoa TANH BANGH session cu"""
    try:
        default_dir = Path(user_data_dir) / "Default"
        # Xoa het file session
        patterns = ["Current Tabs", "Last Tabs", "Current Session", "Last Session", "Tabs", "Tab Groups", "Sessions", "Session Storage", "Local Storage"]
        if default_dir.exists():
            for item in default_dir.iterdir():
                try:
                    # Xoa bat ky file nao chua Session hoac Tabs
                    if "Session" in item.name or "Tabs" in item.name:
                        if item.is_file():
                            item.unlink()
                        else:
                            shutil.rmtree(item, ignore_errors=True)
                except:
                    pass
            # Xoa thu muc Sessions
            for d in ["Sessions", "Session Storage", "Local Storage"]:
                p = default_dir / d
                if p.exists():
                    try:
                        shutil.rmtree(p, ignore_errors=True)
                    except:
                        pass
        
        # Tao Preferences moi tinh - KHONG restore
        pref_file = default_dir / "Preferences"
        default_dir.mkdir(parents=True, exist_ok=True)
        prefs = {
            "session": {
                "restore_on_startup": 0,
                "startup_urls": ["https://higgsfield.ai/ai/video?model=genjutsu"]
            },
            "startup_pages_migration_time": 0,
            "browser": {
                "has_seen_welcome_page": True
            }
        }
        try:
            pref_file.write_text(json.dumps(prefs), encoding="utf-8")
        except:
            pass
        print(f"Cleaned hard session at {user_data_dir}")
    except Exception as e:
        print(f"Clean hard err {e}")

def get_chromium_runner_simple(profile_id, profile_name, user_data_dir, proxy_dict, fingerprint, startup_urls=None, startup_mode="once", port=None, enable_ext_btn2=False, enable_ext=True, profile_extensions="", headless=False, engine="cloakbrowser", generate_ip=False, profile_proxy=False):
    proxy_str = 'json.loads(os.environ.pop("HIGGSFIELD_PROFILE_PROXY"))' if profile_proxy else repr(proxy_dict)
    user_data_dir_fs = user_data_dir.replace("\\", "/")
    log_path = str((LOGS_DIR / f"launch_{profile_id}.log").as_posix())
    cookie_file = str((Path(user_data_dir) / "imported_cookies.json").as_posix())

    screen_str = fingerprint.get("screen", "1920x1080") if fingerprint else "1920x1080"
    try:
        sw, sh = map(int, screen_str.split("x"))
    except:
        sw, sh = 1920, 1080
    random_id = fingerprint.get("random_id", random.randint(100000,999999)) if fingerprint else random.randint(100000,999999)

    lines = []
    lines.append("import sys, time, json, traceback, random, os")
    lines.append("from pathlib import Path")
    lines.append(f'log_file = Path(r"{log_path}")')
    lines.append(f'cookie_path = Path(r"{cookie_file}")')
    lines.append('log_file.parent.mkdir(parents=True, exist_ok=True)')
    lines.append("def log(m):")
    # The parent process redirects stdout to a UTF-8 log file. Some embedded
    # Python builds still initialize stdout as cp1252, so write UTF-8 bytes
    # directly instead of relying on the console stream's encoding.
    lines.append("    try:")
    lines.append("        sys.stdout.buffer.write((str(m) + '\\n').encode('utf-8', errors='replace'))")
    lines.append("        sys.stdout.buffer.flush()")
    lines.append("    except Exception:")
    lines.append("        pass")
    lines.append("")
    lines.append(f'project_root = {str(BASE_DIR)!r}')
    lines.append(f'profile_id = "{profile_id}"')
    lines.append(f'profile_name = {json.dumps(profile_name)}')
    lines.append(f'user_data_dir = r"{user_data_dir_fs}"')
    lines.append(f'proxy = {proxy_str}')
    lines.append(f'profile_proxy = {profile_proxy!r}')
    lines.append(f'generate_ip = {bool(generate_ip)!r}')
    lines.append(f'sw = {sw}')
    lines.append(f'sh = {sh}')
    lines.append(f'random_id = {random_id}')

    lines.append(f'startup_urls_str = {json.dumps(startup_urls if startup_urls else "")}')
    lines.append(f'startup_mode = {json.dumps(startup_mode if startup_mode else "once")}')
    lines.append(f'cdp_port = {port}')
    lines.append(f'enable_ext_btn2 = {"True" if enable_ext_btn2 else "False"}')
    lines.append(f'enable_ext = {"True" if enable_ext else "False"}')
    lines.append(f'profile_extensions = {json.dumps(profile_extensions)}')
    
    lines.append(f'log("[{profile_id}] Chrome profile runner ID={random_id}")')
    lines.append("")
    lines.append("context = None")
    lines.append("playwright = None")
    lines.append("runner_lock = None")
    lines.append("try:")
    lines.append("    import msvcrt")
    lines.append("    lock_file = Path(user_data_dir) / 'runner.lock'")
    lines.append("    pid_file = Path(user_data_dir) / 'runner.pid'")
    lines.append("    for _lock_attempt in range(5):")
    lines.append("        try:")
    lines.append("            runner_lock = open(lock_file, 'a+b')")
    lines.append("            runner_lock.seek(0)")
    lines.append("            msvcrt.locking(runner_lock.fileno(), msvcrt.LK_NBLCK, 1)")
    lines.append("            break")
    lines.append("        except (PermissionError, OSError):")
    lines.append("            if runner_lock is not None:")
    lines.append("                try: runner_lock.close()")
    lines.append("                except Exception: pass")
    lines.append("                runner_lock = None")
    lines.append("            time.sleep(0.5)")
    lines.append("    else:")
    lines.append("        if pid_file.exists():")
    lines.append("            try:")
    lines.append("                _old_pid = int(pid_file.read_text(encoding='utf-8').strip())")
    lines.append("                if _old_pid != os.getpid():")
    lines.append("                    import subprocess")
    lines.append("                    subprocess.run(['taskkill', '/PID', str(_old_pid), '/T', '/F'], capture_output=True, creationflags=0x08000000)")
    lines.append("                    time.sleep(0.5)")
    lines.append("            except Exception: pass")
    lines.append("        try:")
    lines.append("            runner_lock = open(lock_file, 'a+b')")
    lines.append("            runner_lock.seek(0)")
    lines.append("            msvcrt.locking(runner_lock.fileno(), msvcrt.LK_NBLCK, 1)")
    lines.append("        except (PermissionError, OSError):")
    lines.append("            log('WARNING: runner.lock is busy; continuing launch')")
    lines.append("    try:")
    lines.append("        pid_file.write_text(str(os.getpid()), encoding='utf-8')")
    lines.append("    except Exception: pass")
    lines.append("    stop_file = Path(user_data_dir) / 'runner.stop'")
    lines.append("    stop_file.unlink(missing_ok=True)")
    lines.append("    sys.path.insert(0, project_root)")
    lines.append("    from app.search_settings import google_search_extension")
    lines.append("    from app.downloads import configure_browser_downloads")
    lines.append("    from app.browser_sessions import record_higgsfield_login")
    lines.append("    from app.services.higgsfield_login import open_video_login_state")
    lines.append("    runtime_temp = Path(user_data_dir) / 'automation_tmp'")
    lines.append("    runtime_temp.mkdir(exist_ok=True)")
    lines.append("    os.environ['TEMP'] = os.environ['TMP'] = str(runtime_temp)")
    lines.append(f"    engine = '{engine}'")
    lines.append("    if engine == 'cloakbrowser':")
    lines.append("        from cloakbrowser import launch_persistent_context")
    lines.append("    elif engine in ('chrome', 'aliasmode', 'playwright', 'brave'):")
    lines.append("        from playwright.sync_api import sync_playwright")
    lines.append("        playwright = sync_playwright().start()")
    lines.append("        launch_persistent_context = playwright.chromium.launch_persistent_context")
    lines.append("    else:")
    lines.append("        raise ValueError('HIGGSFIELD_BROWSER_ENGINE must be chrome or cloakbrowser')")
    lines.append("    args = [")
    lines.append('        "--disable-blink-features=AutomationControlled",')
    lines.append('        "--no-first-run",')
    lines.append('        "--no-default-browser-check",')
    lines.append('        "--restore-last-session",')
    lines.append(f'        "--window-size={{sw}},{{sh}}",')
    lines.append('        "--remote-debugging-port=0",')
    
    # WebRTC Protection
    lines.append('        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",')
    lines.append('        "--enforce-webrtc-ip-permission-check",')

    # Timezone mapping (keeping locale as vi-VN for user convenience)
    tz = "Asia/Ho_Chi_Minh"
    if proxy_dict and "username" in proxy_dict:
        if "__cr.de" in proxy_dict["username"]:
            tz = "Europe/Berlin"
        elif "__cr.us" in proxy_dict["username"]:
            tz = "America/New_York"
        elif "__cr.jp" in proxy_dict["username"]:
            tz = "Asia/Tokyo"
        elif "__cr.kr" in proxy_dict["username"]:
            tz = "Asia/Seoul"

    lines.append(f'        "--lang=vi",')
    lines.append(f'        "--accept-lang=en-US,en,vi",')
    lines.append(f'        "--fingerprint={random_id}",')
    lines.append(f'        "--fingerprint-timezone={tz}",')
    lines.append(f'        "--fingerprint-locale=en-US",')
    fp_os = (fingerprint or {}).get("os", "windows")
    if fp_os not in ("windows", "macos", "linux"):
        fp_os = "windows"
    lines.append(f'        "--fingerprint-platform={fp_os if engine == "aliasmode" else "windows"}",')
    lines.append("    ]")
    
    if headless:
        lines.append("    args.append('--window-position=-32000,-32000')")

    lines.append("    launch_args = dict(")
    lines.append("        user_data_dir=user_data_dir,")
    lines.append("        headless=False,")
    lines.append("        args=args,")
    lines.append("    )")
    code_no_ext = """
    from app.browser_settings import filter_proxy_extensions, get_global_args
    if not profile_proxy:
        proxy = None
    launch_args["args"].extend(get_global_args(proxy, engine=engine, generate_ip=generate_ip, profile_proxy=profile_proxy))
    try:
        from app.extensions import ensure_account_badge_extension
        badge_ext = ensure_account_badge_extension(user_data_dir, profile_name)
        if badge_ext and badge_ext not in launch_args.get("extension_paths", []):
            launch_args.setdefault("extension_paths", []).append(badge_ext)
    except Exception as e:
        log(f"Err creating account badge ext: {e}")

    # Tải extensions cá nhân của profile
    if enable_ext and profile_extensions:
        import sys
        sys.path.insert(0, str(Path(__file__).parent.parent / "app"))
        try:
            from extensions import resolve_extension_paths
            exts = resolve_extension_paths(profile_extensions, Path(user_data_dir))
            if exts:
                launch_args.setdefault("extension_paths", []).extend(exts)
        except Exception as e:
            log(f"Extension resolve err: {e}")
            
    # Nạp các tiện ích toàn cục rồi lọc quyền proxy theo lựa chọn mạng.
    try:
        global_ext_dir = Path(__file__).parent.parent / "data" / "extensions"
        if global_ext_dir.exists():
            oneclick_dir = global_ext_dir / "1clickvpn"
            oneclick_manifest = oneclick_dir / "manifest.json"
            oneclick_loaded = oneclick_manifest.is_file()

            for ext_folder in global_ext_dir.iterdir():
                if not ext_folder.is_dir():
                    continue

                manifest_path = ext_folder / "manifest.json"
                if not manifest_path.is_file():
                    continue

                resolved = str(ext_folder.resolve())
                if resolved not in launch_args.get("extension_paths", []):
                    launch_args.setdefault("extension_paths", []).append(resolved)
    except Exception as e:
        log(f"Global extension load err: {e}")

    launch_args["extension_paths"] = filter_proxy_extensions(launch_args.get("extension_paths", []), generate_ip=generate_ip, profile_proxy=profile_proxy)
    if not profile_proxy:
        from app.extensions import pin_active_vpn_extension
        pin_active_vpn_extension(user_data_dir)

    if profile_proxy:
        launch_args["proxy"] = proxy

    # Công cụ tìm kiếm cần được nạp cho cả Chrome và CloakBrowser,
    # kể cả khi người dùng tắt các extension tùy chọn.
    search_ext = google_search_extension(user_data_dir)
    if search_ext not in launch_args.get("extension_paths", []):
        launch_args.setdefault("extension_paths", []).append(search_ext)
    if not generate_ip and not profile_proxy:
        from app.extensions import direct_connection_extension
        launch_args.setdefault("extension_paths", []).append(direct_connection_extension(user_data_dir))

    log("Launching browser...")
    exts = launch_args.get("extension_paths", [])
    if exts and engine in ("chrome", "aliasmode", "playwright", "brave"):
        launch_args.pop("extension_paths", None)
        launch_args.setdefault("args", []).extend(["--disable-extensions-except=" + ",".join(exts), "--load-extension=" + ",".join(exts)])

    if engine in ("chrome", "aliasmode", "playwright", "brave"):
        launch_args["ignore_default_args"] = ["--disable-extensions", "--enable-automation", "--enable-unsafe-swiftshader"]
        if engine == "aliasmode":
            from app.aliasmode import ensure_binary
            chrome_136 = ensure_binary()
        elif engine in ("playwright", "brave"):
            from app.standard_browsers import executable
            chrome_136 = executable(playwright.chromium, engine)
        else:
            chrome_136 = Path(project_root) / "data" / "browser_bins" / "chrome-136" / "chrome-win64" / "chrome.exe"
        if not chrome_136.is_file():
            raise RuntimeError(f"Chrome co extension khong ton tai: {chrome_136}")
        launch_args["executable_path"] = str(chrome_136)
        launch_args["no_viewport"] = True
        launch_args.setdefault("args", []).extend([
            "--disable-features=DisableLoadExtensionCommandLineSwitch",
            "--enable-features=ExtensionManifestV2",
        ])
        if engine in ("chrome", "playwright", "brave"):
            launch_args["args"] = [arg for arg in launch_args["args"] if not arg.startswith("--fingerprint")]
        log(f"Engine=chrome {chrome_136}; extension command line enabled")
    else:
        log("Engine=cloakbrowser; Google address-bar search enabled")
        try:
            import cloakbrowser.browser
            for flag in ["--disable-extensions", "--disable-background-networking"]:
                if flag not in cloakbrowser.browser.IGNORE_DEFAULT_ARGS:
                    cloakbrowser.browser.IGNORE_DEFAULT_ARGS.append(flag)
        except:
            pass

    if exts and not profile_proxy:
        launch_args["args"] = [arg for arg in launch_args["args"] if not "webrtc" in arg]

    try:
        context = launch_persistent_context(**launch_args)
    except Exception:
        if profile_proxy:
            raise RuntimeError("Không mở được trình duyệt với proxy của profile.") from None
        raise
    configure_browser_downloads(context)
    
    try:
        import json
        from pathlib import Path
        cfg = json.loads((Path(__file__).parent / 'config.json').read_text())
        if cfg.get('block_media'):
            def block_media_route(route, request):
                if request.url.startswith("chrome-extension://"):
                    route.fallback()
                    return
                if request.resource_type in ['image', 'media', 'font'] and request.method == 'GET':
                    route.abort()
                else:
                    route.fallback()
            context.route('http*://**/*', block_media_route)
            log('Media blocking is ENABLED via route intercept (GET requests only).')
    except Exception as e:
        log(f'Media route block err: {e}')
        
    closed = [False]
    context.on("close", lambda *_: closed.__setitem__(0, True))

    from app.services.browser_navigation import install_vpn_welcome_guard
    install_vpn_welcome_guard(context, log)
    from app.services.higgsfield_popups import install_upgrade_plan_guard
    install_upgrade_plan_guard(context)
    from app.services.stealth import install_stealth_guard
    install_stealth_guard(context)
    try:
        from app.extensions import install_account_badge
        install_account_badge(context, profile_name)
    except Exception as e:
        log(f"Err installing account badge: {e}")

    try:
        import time
        for _ in range(20):
            active_port_file = Path(user_data_dir) / "DevToolsActivePort"
            if active_port_file.exists():
                lines_port = active_port_file.read_text().splitlines()
                if lines_port:
                    Path(user_data_dir, "cdp_port.txt").write_text(lines_port[0])
                    break
            time.sleep(0.5)
    except: pass

    log(f"Launched, pages={len(context.pages)}")
    
    try:
        # Playwright tự động nhét 1 tab about:blank vào, mình sẽ xóa nó đi nếu có tab cũ được khôi phục
        if context.pages:
            context.pages[0].wait_for_timeout(1000) # Đợi tab cũ khôi phục

        # Đóng các tab lỗi extension hoặc tab ERR_BLOCKED_BY_CLIENT / chrome-error
        for pg in list(context.pages):
            try:
                pg_url = pg.url.lower()
                if (
                    ("chrome-extension://" in pg_url and ("popup/index.html" in pg_url or "eppiocemhmnlbhjplcgkofciiegomcon" in pg_url))
                    or pg_url.startswith("chrome-error://")
                ):
                    if len(context.pages) > 1:
                        pg.close()
            except Exception:
                pass
        
        # Xóa tab about:blank nhưng KHÔNG BAO GIỜ đóng hết sạch tab
        pages = context.pages
        if len(pages) > 1:
            blank_pages = [pg for pg in pages if pg.url == "about:blank"]
            if len(blank_pages) == len(pages):
                # Tất cả đều là blank, giữ lại 1 cái
                try: pages[0].goto("https://higgsfield.ai/ai/video?model=genjutsu", wait_until="domcontentloaded")
                except: pass
                for pg in blank_pages[1:]:
                    try: pg.close()
                    except: pass
            else:
                # Có tab khác blank, đóng hết blank
                for pg in blank_pages:
                    try: pg.close()
                    except: pass
        elif len(pages) == 1 and pages[0].url == "about:blank":
            try:
                pages[0].goto("https://higgsfield.ai/ai/video?model=genjutsu", wait_until="domcontentloaded")
            except:
                pass
    except:
        pass

    try:
        if startup_urls_str:
            urls = [u.strip() for u in startup_urls_str.splitlines() if u.strip()]
            urls = [u for u in urls if not (u.startswith("chrome-extension://") and "popup/index.html" in u)]
            if startup_mode == 'once':
                flag_file = Path(user_data_dir) / 'startup_once.flag'
                if not flag_file.exists():
                    for u in urls:
                        try: context.new_page().goto(u, timeout=10000)
                        except: pass
                    flag_file.touch()
            else: # always
                existing_urls = [pg.url for pg in context.pages]
                for u in urls:
                    u_norm = u.replace("https://", "").replace("http://", "").strip("/")
                    if not any(u_norm in eu for eu in existing_urls):
                        try: context.new_page().goto(u, timeout=10000)
                        except: pass
    except Exception as e:
        log(f"Startup urls err {e}")

    # Cookie
    if cookie_path.exists():
        try:
            cookies = json.loads(cookie_path.read_text(encoding="utf-8"))
            for i in range(0, len(cookies), 30):
                chunk = cookies[i:i+30]
                try:
                    context.add_cookies(chunk)
                except:
                    for c in chunk:
                        try:
                            context.add_cookies([c])
                        except:
                            pass
            log(f"Cookies {len(cookies)} OK")
        except Exception as e:
            log(f"Cookie err {e}")



    # Tu dong click Extension Fingerprint Spoofer neu co cai
    try:
        if not enable_ext:
            raise RuntimeError("Extension configuration disabled")
        ext_page = context.new_page()
        ext_page.goto("chrome-extension://facgnnelgcipeopfbjcajpaibhhdjgcp/popup.html", wait_until="load", timeout=5000)
        ext_page.wait_for_timeout(1000)
        
        import random
        # Nút 1 (Navigator) luôn bật, nút 2 (Canvas) chỉ bật nếu enable_ext_btn2
        buttons_to_click = ["Spoof Navigator"]
        if enable_ext_btn2:
            if random.random() > 0.5:
                buttons_to_click.append("Spoof Canvas")
        else:
            # Đảm bảo tắt nút 2 nếu nó đang bật (click để toggle off)
            try:
                canvas_btn = ext_page.locator("text='Spoof Canvas'")
                # Nếu nút đang được kích hoạt (màu đỏ) thì click để tắt
                cls = canvas_btn.get_attribute("class") or ""
                style = canvas_btn.evaluate("el => el.style.background + el.style.backgroundColor + window.getComputedStyle(el).backgroundColor")
                if "red" in str(style).lower() or "rgb(239" in str(style) or "active" in cls.lower():
                    canvas_btn.click(timeout=1000)
            except: pass
        for btn in buttons_to_click:
            try:
                ext_page.locator(f"text='{btn}'").click(timeout=1000)
                ext_page.wait_for_timeout(300)
            except:
                pass
        
        ext_page.close()
        log("Extension Fingerprint Spoofer auto-configured!")
    except Exception:
        try:
            ext_page.close()
        except:
            pass

    # Dọn các about:blank phát sinh khi mở startup URL/extension. Chỉ chạy một lần
    # trước khi báo sẵn sàng để không đóng nhầm tab mới mà automation đang điều hướng.
    try:
        live_pages = [pg for pg in context.pages if not pg.is_closed()]
        useful_pages = [pg for pg in live_pages if pg.url.lower() not in ("about:blank", "chrome://newtab/")]
        if useful_pages:
            for blank_page in live_pages:
                if blank_page.url.lower() in ("about:blank", "chrome://newtab/"):
                    try: blank_page.close()
                    except: pass
        elif len(live_pages) > 1:
            for blank_page in live_pages[1:]:
                try: blank_page.close()
                except: pass
        elif len(live_pages) == 1:
            try: live_pages[0].goto("https://higgsfield.ai/ai/video?model=genjutsu", wait_until="domcontentloaded", timeout=15000)
            except: pass
    except Exception as e:
        log(f"Blank tab cleanup err {e}")

    # Giữ browser sống cho đến khi đóng HẾT SẠCH tab
    # Quan trọng: dùng biến 'page_item' thay vì 'p' để tránh shadow biến 'p' của playwright!
    # Pump events so closing Chrome also ends the runner and updates the UI.
    pages = [pg for pg in context.pages if not pg.is_closed()]
    if closed[0] or not pages:
        raise RuntimeError("Browser closed before it became ready")
    pages[0].wait_for_timeout(500)
    if closed[0]:
        raise RuntimeError("Browser closed during startup")
    log("BROWSER_READY")
    last_login_state = candidate_login_state = None
    next_login_check = 0
    while not closed[0] and not stop_file.exists():
        pages = [pg for pg in context.pages if not pg.is_closed()]
        if not pages:
            break
        if time.monotonic() >= next_login_check:
            next_login_check = time.monotonic() + 2
            state = open_video_login_state(pages)
            if state is not None and state == candidate_login_state and state != last_login_state:
                record_higgsfield_login(user_data_dir, state)
                last_login_state = state
            candidate_login_state = state
        try:
            pages[0].wait_for_timeout(500)
        except Exception as exc:
            if type(exc).__name__ == "CloakBrowserLicenseError":
                raise
            if closed[0] or not context.pages:
                break
            if pages[0].is_closed():
                continue
            raise
    log("BROWSER_CLOSED")
except Exception as e:
    log(f"FATAL {e}")
    log(traceback.format_exc())
    sys.exit(1)
finally:
    if context is not None:
        try: context.close()
        except Exception: pass
    if playwright is not None:
        try: playwright.stop()
        except Exception: pass
    if runner_lock is not None:
        try:
            runner_lock.seek(0)
            msvcrt.locking(runner_lock.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception: pass
        try: runner_lock.close()
        except Exception: pass
    try:
        pid_file = Path(user_data_dir) / 'runner.pid'
        pid_file.unlink(missing_ok=True)
    except Exception: pass
"""
    # The runner is saved as UTF-8 and executed as a standalone script. Dedent
    # this embedded block before joining it to the generated top-level lines;
    # otherwise its leading indentation makes Python treat it as an unexpected
    # indented block. Keep the source text Unicode (write_text below is UTF-8).
    import textwrap
    lines.extend(textwrap.dedent(code_no_ext).strip("\n").splitlines())
    return "\n".join(lines)

allocated_ports = set()
def get_free_port():
    import socket
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('', 0))
            port = s.getsockname()[1]
            if port not in allocated_ports:
                allocated_ports.add(port)
                return port


def prepare_chrome_136_profile(source_dir: str) -> str:
    """Tao profile rieng cho Chrome 136 de tranh crash khi ha tu Chrome 146/154."""
    source = Path(source_dir)
    profile_key = source.name.removeprefix("profile_")
    target = source.with_name("chrome136_" + profile_key)
    marker = target / ".migrated_from_main_profile"
    if marker.exists():
        return str(target)

    source_default = source / "Default"
    target_default = target / "Default"
    target_default.mkdir(parents=True, exist_ok=True)

    # Chi sao chep du lieu dang nhap/site can thiet. Khong sao chep Local State,
    # cache va metadata phien ban moi vi chung lam Chrome 136 crash.
    for name in ("Network", "Local Storage", "IndexedDB", "Session Storage", "Service Worker"):
        src = source_default / name
        dst = target_default / name
        if src.exists() and not dst.exists():
            try:
                shutil.copytree(src, dst)
            except OSError as exc:
                print(f"Chrome 136 migrate {name}: {exc}")

    for name in ("Preferences", "Secure Preferences", "Login Data", "Login Data For Account"):
        src = source_default / name
        dst = target_default / name
        if src.is_file() and not dst.exists():
            try:
                shutil.copy2(src, dst)
            except OSError as exc:
                print(f"Chrome 136 migrate {name}: {exc}")

    marker.write_text(str(source), encoding="utf-8")
    return str(target)

def profile_runtime_dir(profile, engine, *, prepare=True):
    source = Path(profile.user_data_dir)
    if engine == "aliasmode" or engine in STANDARD_ENGINES:
        target = source.with_name(f"{engine}_{profile.id}")
        if prepare:
            target.mkdir(parents=True, exist_ok=True)
        return str(target)
    if engine == "chrome":
        if prepare:
            return prepare_chrome_136_profile(profile.user_data_dir)
        return str(source.with_name(f"chrome136_{source.name.removeprefix('profile_')}"))
    return profile.user_data_dir


def last_profile_engine(profile):
    """Find the latest observed browser without creating or modifying a profile."""
    if not profile.user_data_dir:
        return None
    candidates = []
    for engine in BROWSER_LABELS:
        runtime = Path(profile_runtime_dir(profile, engine, prepare=False))
        opened_at = browser_last_opened(runtime)
        if opened_at:
            candidates.append((opened_at, engine))
    return max(candidates)[1] if candidates else None

def profile_debug_ports(runtime_dir):
    """Read the current DevTools port and the app's saved fallback, in that order."""
    ports = []
    for name in ("DevToolsActivePort", "cdp_port.txt"):
        try:
            port = int((Path(runtime_dir) / name).read_text(encoding="utf-8").splitlines()[0])
        except (OSError, ValueError, IndexError):
            continue
        if 1 <= port <= 65535 and port not in ports:
            ports.append(port)
    return ports

def launch_profile(profile, req=None):
    # Different profiles launch concurrently; same-profile operations serialize.
    with profile_lock(profile.id):
        try:
            return _launch_profile(profile, req)
        except Exception as exc:
            return {"status": "error", "message": str(exc)}


def _launch_profile(profile, req=None):
    engine = req.engine if req else os.environ.get("HIGGSFIELD_BROWSER_ENGINE", "chrome")
    saved_proxy = getattr(profile, "proxy", None)
    desired_network_mode = "profile_proxy" if saved_proxy else browser_settings.network_mode(getattr(req, "generate_ip", False))
    restart_for_network = False
    with running_lock:
        if profile.id in running_browsers:
            proc = running_browsers[profile.id]
            if proc.poll() is None:
                previous_engine = getattr(getattr(proc, "launch_request", None), "engine", engine)
                if previous_engine != engine:
                    return {"status": "error", "message": "Đóng cửa sổ đang mở của profile trước khi đổi trình duyệt."}
                same_network = getattr(proc, "network_mode", None) == desired_network_mode
                if saved_proxy and saved_proxy.model_dump() != getattr(proc, "saved_proxy", None):
                    same_network = False
                if same_network:
                    return {"status": "already_running", "pid": proc.pid}
                restart_for_network = True
            else:
                del running_browsers[profile.id]

    if restart_for_network:
        print(f"Cau hinh mang da doi; mo lai Chrome cua profile {profile.id} de ap dung.", flush=True)
        result = close_profile(profile.id)
        if result["status"] not in ("closed", "not_running"):
            return result

    profile_name = getattr(profile, "name", profile.id)

    from app.browser_settings import get_algo_proxy, ensure_chrome_extension_binary
    if saved_proxy:
        try:
            config = BrowserProxyConfig.model_validate(saved_proxy.model_dump())
        except ValueError:
            return {"status": "error", "message": "Proxy đã lưu không hợp lệ. Hãy sửa proxy trên thẻ."}
        if config.password and not config.username:
            return {"status": "error", "message": "Proxy có mật khẩu nhưng thiếu tên đăng nhập."}
        if engine not in ("chrome", "cloakbrowser", "aliasmode", *STANDARD_ENGINES):
            return {"status": "error", "message": "Hãy chọn Chrome hoặc CloakBrowser để dùng proxy của profile."}
        if engine in ("chrome", "aliasmode", *STANDARD_ENGINES) and config.type.startswith("socks") and (config.username or config.password):
            return {"status": "error", "message": "Chrome không hỗ trợ proxy SOCKS có tên đăng nhập hoặc mật khẩu."}
        proxy_dict = get_proxy_dict(config)
    else:
        proxy_dict = get_algo_proxy(profile_name)
    user_data_dir = profile.user_data_dir
    if engine == "chrome":
        ensure_chrome_extension_binary()
        user_data_dir = prepare_chrome_136_profile(user_data_dir)
    elif engine == "aliasmode" or engine in STANDARD_ENGINES:
        if engine == "aliasmode":
            from .aliasmode import ensure_binary
            ensure_binary()
        user_data_dir = profile_runtime_dir(profile, engine)
        imported = Path(profile.user_data_dir) / "imported_cookies.json"
        if imported.is_file():
            shutil.copy2(imported, Path(user_data_dir) / imported.name)
    os.makedirs(user_data_dir, exist_ok=True)
    os.makedirs(LOGS_DIR, exist_ok=True)

    # Kiểm tra xem runner.lock có đang bị chiếm giữ bởi tiến trình mồ côi không
    lock_file = Path(user_data_dir) / "runner.lock"
    if lock_file.exists():
        import msvcrt
        is_locked = False
        try:
            f = open(lock_file, "a+b")
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except (PermissionError, OSError):
                is_locked = True
            finally:
                f.close()
        except Exception:
            is_locked = True
        
        if is_locked:
            print(f"[{profile.id}] runner.lock đang bị giữ bởi tiến trình cũ; tự động dọn dẹp trước khi mở...", flush=True)
            kill_profile_processes(profile.id)
            time.sleep(0.5)

    # Dọn dẹp log trước khi mở
    log_file = LOGS_DIR / f"launch_{profile.id}.log"
    if log_file.exists():
        try:
            log_file.unlink()
        except:
            pass

    fp_path = Path(user_data_dir) / "fingerprint.json"
    if not fp_path.exists():
        try:
            fp_path.write_text(json.dumps(profile.fingerprint, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        except:
            pass
            
    # Ghi tên profile vào file Preferences để Chrome hiển thị ở góc trên bên phải
    try:
        default_dir = Path(user_data_dir) / "Default"
        default_dir.mkdir(parents=True, exist_ok=True)
        pref_file = default_dir / "Preferences"
        
        prefs = {}
        if pref_file.exists():
            try:
                prefs = json.loads(pref_file.read_text(encoding="utf-8"))
            except:
                pass
        
        if "profile" not in prefs:
            prefs["profile"] = {}
        prefs["profile"]["name"] = profile_name

        # Account credentials used by the tool are already stored with the profile.
        # Do not show Chrome's separate save-password prompt during auto login.
        prefs["credentials_enable_service"] = False
        prefs["profile"]["password_manager_enabled"] = False

        pref_file.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"Error setting profile name in Preferences: {e}")

    startup_urls = req.startup_urls if req else None
    startup_mode = req.startup_mode if req else None
    enable_ext_btn2 = req.enable_ext_btn2 if req else False
    enable_ext = req.enable_ext if req else False
    profile_extensions = getattr(profile, "extensions", "") if profile else ""
    port = get_free_port()
    headless = getattr(req, 'headless', False) if req else False
    
    if engine == "camoufox":
        from app.browser_v2 import get_camoufox_python_code_fast, ensure_camoufox_once, is_camoufox_binary_ready
        if not is_camoufox_binary_ready():
            ensure_camoufox_once()
        py_code = get_camoufox_python_code_fast(profile.id, user_data_dir, getattr(profile, "os", "windows"), proxy_dict, getattr(profile, "fingerprint_preset", True))
    else:
        py_code = get_chromium_runner_simple(profile.id, profile_name, user_data_dir, proxy_dict, profile.fingerprint, startup_urls, startup_mode, port, enable_ext_btn2, enable_ext, profile_extensions, headless=headless, engine=engine, generate_ip=getattr(req, "generate_ip", False), profile_proxy=bool(saved_proxy))

    tmp_script = DATA_DIR / f"runner_{profile.id}.py"
    tmp_script.write_text(py_code, encoding="utf-8")

    cmd = [sys.executable, str(tmp_script)]
    return _start_runner(profile, req, engine, user_data_dir, cmd, desired_network_mode, saved_proxy,
                         proxy_dict, engine in ("cloakbrowser", "chrome", "aliasmode", *STANDARD_ENGINES) and bool(enable_ext and profile_extensions.strip()))


def _start_runner(profile, req, engine, user_data_dir, cmd, desired_network_mode, saved_proxy, proxy_dict, extension_compatible):
    log_file = LOGS_DIR / f"launch_{profile.id}.log"
    try:
        log_file_handle = open(log_file, "w", encoding="utf-8", errors="ignore")
        try:
            runner_env = {**os.environ, "HIGGSFIELD_PROFILE_PROXY": json.dumps(proxy_dict)} if saved_proxy else None
            if engine in STANDARD_ENGINES:
                runner_env = {
                    **os.environ,
                    "HIGGSFIELD_PROFILE_PROXY": json.dumps(proxy_dict),
                    "HIGGSFIELD_STARTUP": json.dumps({
                        "urls": getattr(req, "startup_urls", None),
                        "mode": getattr(req, "startup_mode", None),
                    }),
                }
            proc = subprocess.Popen(cmd, stdout=log_file_handle, stderr=subprocess.STDOUT,
                                    creationflags=0x08000000, cwd=str(BASE_DIR), env=runner_env)
        finally:
            log_file_handle.close()
        ready = False
        for _ in range(180):
            time.sleep(0.5)
            if proc.poll() is not None:
                try:
                    log_file_handle.close()
                except:
                    pass
                txt = log_file.read_text(encoding="utf-8", errors="ignore")[-5000:] if log_file.exists() else "No log"
                return {"status": "error", "message": f"Exit {proc.returncode}\n{txt}"}
            if log_file.exists():
                try:
                    if "BROWSER_READY" in log_file.read_text(encoding="utf-8", errors="ignore"):
                        ready = True
                        break
                except:
                    pass
        if not ready or proc.poll() is not None:
            if proc.poll() is None:
                Path(user_data_dir, "runner.stop").touch()
                try: proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   capture_output=True, creationflags=0x08000000)
            txt = log_file.read_text(encoding="utf-8", errors="ignore")[-5000:]
            return {"status": "error", "message": "Browser did not become ready.\n" + txt}
        proc.profile_dir = str(user_data_dir)
        with running_lock:
            proc.network_mode = desired_network_mode
            proc.saved_proxy = saved_proxy.model_dump() if saved_proxy else None
            proc.launch_request = req.model_copy() if req is not None else None
            running_browsers[profile.id] = proc
            _latest_runners[profile.id] = proc
        record_browser_open(user_data_dir)
        threading.Thread(
            target=_watch_runner_exit,
            args=(profile.id, proc),
            name=f"profile-runner-watch-{profile.id}",
            daemon=True,
        ).start()
        _schedule_window_layout()
        return {
            "status": "launched",
            "pid": proc.pid,
            "requested_engine": engine,
            "actual_engine": engine,
            "extension_compatible": extension_compatible,
        }
    except Exception as e:
        import traceback
        return {"status": "error", "message": f"{e}\n{traceback.format_exc()}"}

def launch_profile_with_fallback(profile, req=None):
    return launch_profile(profile, req)

def ensure_profile_network_mode(profile, generate_ip=False, engine="chrome", *, keep_other_engine=False):
    """A requested login must not reuse a runner with the old proxy settings."""
    saved_proxy = getattr(profile, "proxy", None)
    desired_mode = "profile_proxy" if saved_proxy else browser_settings.network_mode(generate_ip)
    with running_lock:
        proc = running_browsers.get(profile.id)
        active_engine = getattr(getattr(proc, "launch_request", None), "engine", engine)
        if active_engine != engine and proc is not None and proc.poll() is None:
            raise RuntimeError("Đóng cửa sổ của profile trước khi đổi trình duyệt.")
        restart = proc is not None and proc.poll() is None and (
            getattr(proc, "network_mode", None) != desired_mode
            or (saved_proxy and saved_proxy.model_dump() != getattr(proc, "saved_proxy", None))
        )
        previous_request = getattr(proc, "launch_request", None)
    if restart:
        from app.models import LaunchRequest
        request = (previous_request.model_copy(update={"engine": engine, "generate_ip": generate_ip, "auto_login": True})
                   if previous_request is not None else LaunchRequest(engine=engine, generate_ip=generate_ip, enable_ext=True))
        result = launch_profile_with_fallback(profile, request)
        if result["status"] not in ("launched", "already_running"):
            raise RuntimeError(result.get("message", "Không mở lại được Chrome để áp dụng cài đặt proxy"))

def kill_profile_processes(profile_id: str):
    """Buộc dừng triệt để các tiến trình Chrome hoặc Python runner mồ côi của profile_id."""
    data_dir = BASE_DIR / "data" / "browsers"
    for engine in STANDARD_ENGINES:
        root = data_dir / f"{engine}_{profile_id}"
        if (root / "runner.pid").is_file():
            (root / "runner.stop").touch()
    possible_dirs = [
        data_dir / f"profile_{profile_id}",
        data_dir / f"chrome136_{profile_id}",
        data_dir / f"aliasmode_{profile_id}"
    ]

    # 1. Tìm và diệt Chrome thông qua CDP Port từ cdp_port.txt hoặc DevToolsActivePort
    cdp_ports = set()
    for pdir in possible_dirs:
        for fname in ("cdp_port.txt", "DevToolsActivePort"):
            fpath = pdir / fname
            if fpath.exists():
                try:
                    content = fpath.read_text(encoding="utf-8").strip().splitlines()
                    if content:
                        port_candidate = int(content[0].strip())
                        if 1000 < port_candidate < 65535:
                            cdp_ports.add(port_candidate)
                except Exception:
                    pass

    # Nếu có port CDP, dùng netstat tìm PID Chrome đang lắng nghe port đó và taskkill /T /F
    for port in cdp_ports:
        try:
            ns_proc = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"],
                capture_output=True, text=True, creationflags=0x08000000
            )
            for line in (ns_proc.stdout or "").splitlines():
                if f":{port}" in line and "LISTENING" in line:
                    parts = line.strip().split()
                    if parts:
                        pid_str = parts[-1]
                        if pid_str.isdigit() and int(pid_str) != os.getpid():
                            subprocess.run(["taskkill", "/PID", pid_str, "/T", "/F"],
                                           capture_output=True, creationflags=0x08000000)
        except Exception:
            pass

    # 2. Đọc runner.pid và kill
    for pdir in possible_dirs:
        pid_file = pdir / "runner.pid"
        if pid_file.exists():
            try:
                raw_pid = int(pid_file.read_text(encoding="utf-8").strip())
                if raw_pid != os.getpid():
                    subprocess.run(["taskkill", "/PID", str(raw_pid), "/T", "/F"],
                                   capture_output=True, creationflags=0x08000000)
            except Exception:
                pass
            try:
                pid_file.unlink(missing_ok=True)
            except Exception:
                pass

    # 3. Quét tiến trình hệ thống qua psutil: lọc Chrome và Python có commandline chứa profile_id
    try:
        import psutil
        target_pids = set()
        p_id_lower = profile_id.lower()
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                pname = (proc.info.get('name') or '').lower()
                if 'chrome' in pname or 'python' in pname:
                    cmd_list = proc.cmdline()
                    cmd_str = ' '.join(cmd_list).lower()
                    if p_id_lower in cmd_str and proc.pid != os.getpid():
                        target_pids.add(proc.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            except Exception:
                continue

        for pid in target_pids:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, creationflags=0x08000000)
            except Exception:
                pass
    except Exception:
        pass

    # 4. Dọn sạch các file lock và socket để tránh bị kẹt cho lần mở sau
    for pdir in possible_dirs:
        for fname in ("runner.stop", "runner.lock", "DevToolsActivePort", "cdp_port.txt",
                      "SingletonLock", "SingletonCookie", "SingletonSocket"):
            fpath = pdir / fname
            try:
                if fpath.is_file() or fpath.is_symlink():
                    fpath.unlink(missing_ok=True)
            except Exception:
                pass


def close_profile(profile_id: str, stop_video_tasks: bool = True):
    # 1. Hủy bất kỳ video tasks nào đang điều khiển profile này
    if stop_video_tasks:
        try:
            from app.core.state import video_tasks, check_video_task_ids
            for tid, task in list(video_tasks.items()):
                if isinstance(task, dict):
                    params = task.get("params", {})
                    if params.get("profile_id") == profile_id and task.get("status") in ("running", "pending"):
                        task["force_stop"] = True
                        task["status"] = "cancelled"
                        task["message"] = "Đã dừng bởi lệnh đóng Chrome / Hẹn giờ"
                        check_video_task_ids.discard(tid)
        except Exception:
            pass

    with profile_lock(profile_id):
        with running_lock:
            proc = running_browsers.get(profile_id)
        if not proc or proc.poll() is not None:
            with running_lock:
                running_browsers.pop(profile_id, None)
            try:
                from app.services.vpn_ip import release_vpn_ip
                release_vpn_ip(profile_id)
            except Exception:
                pass
            kill_profile_processes(profile_id)
            return {"status": "closed"}
        try:
            if not stop_video_tasks:
                with _runner_exit_lock:
                    _suppressed_runner_exit_callbacks.add(proc)
            Path(proc.profile_dir, "runner.stop").touch()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                result = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                        capture_output=True, creationflags=0x08000000)
                if result.returncode and proc.poll() is None:
                    kill_profile_processes(profile_id)
            with running_lock:
                running_browsers.pop(profile_id, None)
            if getattr(getattr(proc, "launch_request", None), "engine", None) in STANDARD_ENGINES:
                for filename in ("cdp_port.txt", "DevToolsActivePort", "runner.stop"):
                    Path(proc.profile_dir, filename).unlink(missing_ok=True)
            else:
                kill_profile_processes(profile_id)
            try:
                from app.services.vpn_ip import release_vpn_ip
                release_vpn_ip(profile_id)
            except Exception:
                pass
            return {"status": "closed"}
        except Exception as e:
            kill_profile_processes(profile_id)
            return {"status": "closed", "note": str(e)}


def is_running(profile_id: str) -> bool:
    with running_lock:
        proc = running_browsers.get(profile_id)
        if proc and proc.poll() is None:
            return True
    data_dir = BASE_DIR / "data" / "browsers"
    for prefix in ("profile", "chrome136", "aliasmode", *STANDARD_ENGINES):
        pdir = data_dir / f"{prefix}_{profile_id}"
        pid_file = pdir / "runner.pid"
        if pid_file.exists():
            try:
                import psutil
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                if psutil.pid_exists(pid):
                    p = psutil.Process(pid)
                    if p.is_running() and profile_id in ' '.join(p.cmdline()):
                        return True
            except Exception:
                pass
    return False

def list_running():
    with running_lock:
        return {pid: proc.pid for pid, proc in running_browsers.items() if proc.poll() is None}
