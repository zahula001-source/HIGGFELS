"""Stock browser contexts shared by manual windows and signed-in video jobs."""
import json
import os
import sys
from pathlib import Path

from .browser_sessions import STANDARD_ENGINES, record_browser_open
from .downloads import configure_browser_downloads
from .fingerprint import get_proxy_dict
from .models import BrowserProxyConfig

BINS = Path(__file__).resolve().parents[1] / "data" / "browser_bins"
BRAVE_FOLDER = "brave-1.101.68"
HOME = "https://higgsfield.ai/ai/video?model=genjutsu"
MANUAL_LOGIN = "Hãy mở profile bằng trình duyệt đã chọn, đăng nhập thủ công rồi đóng cửa sổ trước khi chạy video."


def brave_executable():
    override = os.environ.get("BRAVE_EXECUTABLE_PATH")
    if override:
        binary = Path(override)
        if binary.is_absolute() and binary.is_file():
            return binary
        raise RuntimeError("BRAVE_EXECUTABLE_PATH không trỏ tới tệp Brave hợp lệ.")
    for root in ("PROGRAMFILES", "LOCALAPPDATA", "PROGRAMFILES(X86)"):
        if os.environ.get(root):
            binary = Path(os.environ[root]) / "BraveSoftware/Brave-Browser/Application/brave.exe"
            if binary.is_file():
                return binary
    binary = BINS / BRAVE_FOLDER / "brave.exe"
    if binary.is_file():
        return binary
    raise RuntimeError("Không tìm thấy Brave. Cài Brave từ https://brave.com/download/ rồi mở lại profile.")


def executable(chromium, engine):
    if engine == "brave":
        return brave_executable()
    if engine != "playwright":
        raise ValueError("Trình duyệt không hợp lệ.")
    bundled = Path(chromium.executable_path)
    portable = BINS / "playwright-chromium" / bundled.name
    if portable.is_file():
        return portable
    if bundled.is_file():
        return bundled
    raise RuntimeError(f'Chưa có Chromium của Playwright. Chạy "{sys.executable}" -m playwright install chromium')


def profile_proxy(profile):
    saved = getattr(profile, "proxy", None)
    if not saved:
        return None
    try:
        proxy = BrowserProxyConfig.model_validate(saved.model_dump())
    except ValueError:
        raise ValueError("Proxy trên thẻ không hợp lệ.") from None
    if proxy.password and not proxy.username:
        raise ValueError("Proxy có mật khẩu nhưng thiếu tên đăng nhập.")
    if proxy.type.startswith("socks") and (proxy.username or proxy.password):
        raise ValueError("Chromium và Brave không hỗ trợ proxy SOCKS có tài khoản.")
    return get_proxy_dict(proxy)


def open_context(chromium, engine, runtime_dir, *, proxy=None, headless=False):
    root = Path(runtime_dir)
    binary = executable(chromium, engine)
    context = chromium.launch_persistent_context(
        user_data_dir=str(root), executable_path=str(binary), headless=headless,
        no_viewport=True, chromium_sandbox=True, proxy=proxy,
        args=["--remote-debugging-port=0"], timeout=45000,
    )
    try:
        active_file = root / "DevToolsActivePort"
        port = int(active_file.read_text().splitlines()[0])
        port_file = root / "cdp_port.txt"
        port_file.write_text(str(port), encoding="ascii")

        def clear_port(_):
            for path in (port_file, active_file):
                try:
                    if path.read_text().splitlines()[0] == str(port):
                        path.unlink(missing_ok=True)
                except (OSError, IndexError):
                    pass

        context.on("close", clear_port)
        configure_browser_downloads(context)
        record_browser_open(root)
        return context
    except Exception:
        context.close()
        raise


def open_startup_tabs(context, root, startup):
    from playwright.sync_api import Error

    flag = root / "startup_once.flag"
    urls = list(dict.fromkeys(
        url.strip() for url in (startup.get("urls") or "").splitlines()
        if url.strip().startswith(("https://", "http://", "about:blank"))
    ))
    once = startup.get("mode") != "always"
    if once and flag.exists():
        urls = []
    first = context.pages[0] if context.pages else context.new_page()
    success = True
    for i, url in enumerate(urls or [HOME]):
        if (root / "runner.stop").exists() or not context.pages:
            return
        page = context.new_page() if i else first
        try:
            page.goto(url, wait_until="commit", timeout=10000)
        except Error:
            success = False
    if urls and once and success:
        flag.touch()


def run_window(engine, root):
    from playwright.sync_api import Error, sync_playwright

    if engine not in STANDARD_ENGINES:
        raise ValueError("Trình duyệt không hợp lệ.")
    stop, pid = root / "runner.stop", root / "runner.pid"
    startup = json.loads(os.environ.pop("HIGGSFIELD_STARTUP", "{}"))
    proxy = json.loads(os.environ.pop("HIGGSFIELD_PROFILE_PROXY", "null"))
    with sync_playwright() as pw:
        context = open_context(pw.chromium, engine, root, proxy=proxy)
        try:
            stop.unlink(missing_ok=True)
            pid.write_text(str(os.getpid()), encoding="ascii")
            print("BROWSER_READY", flush=True)
            open_startup_tabs(context, root, startup)
            while context.pages and not stop.exists():
                try:
                    context.pages[0].wait_for_timeout(200)
                except Error:
                    if not context.pages:
                        break
        finally:
            pid.unlink(missing_ok=True)
            stop.unlink(missing_ok=True)
            context.close()


if __name__ == "__main__":
    run_window(sys.argv[1], Path(sys.argv[2]))
