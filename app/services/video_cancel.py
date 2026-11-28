import threading
import uuid
from pydantic import BaseModel
from fastapi import APIRouter
from pathlib import Path

from app.core.state import video_tasks
from app.manager import manager
from app.downloads import configure_browser_downloads, connect_profile_browser
from app.browser_settings import browser_launch_options
from app.services.higgsfield_login import read_free_gens

def run_cancel_gen_automation(profile_id: str, is_headless: bool, task_id: str):
    import time
    from playwright.sync_api import sync_playwright
    import os

    try:
        profile = manager.get_profile(profile_id)
        if not profile:
            raise Exception("Không tìm thấy profile")

        video_tasks[task_id] = {"status": "running", "message": "Đang mở Chrome để Cancel..."}

        engine = os.environ.get("HIGGSFIELD_BROWSER_ENGINE", "chrome").lower()
        if engine == "cloakbrowser":
            # Nếu dùng cloakbrowser, kết nối qua CDP hoặc launch
            port_file = Path(profile.user_data_dir) / "cdp_port.txt"
            connected = False
            if port_file.exists():
                latest_port = int(port_file.read_text().strip())
                try:
                    with sync_playwright() as p:
                        browser = connect_profile_browser(p.chromium, f"http://localhost:{latest_port}")
                        context = browser.contexts[0]
                        _do_cancel(context, task_id)
                        connected = True
                except Exception as cdp_err:
                    print(f"Lỗi connect CDP (Cancel gen): {cdp_err}")
            
            if not connected:
                from app.browser import launch_profile_with_fallback, close_profile
                from app.models import LaunchRequest
                import time
                
                print(f"[{profile_id}] Đóng trình duyệt cũ và mở lại qua CDP...")
                close_profile(profile_id)
                
                launch_req = LaunchRequest(headless=is_headless)
                launch_profile_with_fallback(profile, launch_req)
                
                time.sleep(2) # Chờ Chrome khởi động xong và ghi file port
                
                if port_file.exists():
                    latest_port = int(port_file.read_text().strip())
                    with sync_playwright() as p:
                        browser = connect_profile_browser(p.chromium, f"http://localhost:{latest_port}")
                        context = browser.contexts[0]
                        _do_cancel(context, task_id)
                else:
                    raise Exception("Không thể khởi động lại trình duyệt (Không thấy file port CDP).")
        else:
            with sync_playwright() as p:
                from app.browser_settings import get_algo_proxy
                raw_proxy = get_algo_proxy(profile.name)
                if raw_proxy:
                    from app.proxy_forwarder import start_forwarder
                    local_server = start_forwarder(raw_proxy)
                    algo_proxy = {"server": local_server}
                else:
                    algo_proxy = None
                
                try:
                    from app.browser_settings import browser_launch_options, get_global_args
                    args = get_global_args(raw_proxy)
                    b_opts = browser_launch_options()
                except:
                    args = []
                    b_opts = {}

                context = p.chromium.launch_persistent_context(
                    profile.user_data_dir,
                    headless=is_headless,
                    proxy=algo_proxy,
                    args=args,
                    **b_opts
                )
                configure_browser_downloads(context)
                try:
                    from app.extensions import install_account_badge
                    install_account_badge(context, profile.name)
                except Exception:
                    pass
                _do_cancel(context, task_id)
                
    except Exception as e:
        video_tasks[task_id] = {"status": "error", "message": str(e)}

def _do_cancel(context, task_id):
    page = None
    # Tìm page có higgsfield
    for p in context.pages:
        if "higgsfield.ai" in p.url:
            page = p
            break
            
    if not page:
        page = context.new_page()
        page.goto("https://higgsfield.ai/ai/video?model=genjutsu")
        page.wait_for_load_state("domcontentloaded")
        page.wait_for_timeout(3000)
    else:
        page.bring_to_front()

    video_tasks[task_id] = {"status": "running", "message": "Đang thao tác Cancel & Gen lại..."}
    
    # 1. Ấn vào text chứa — MAN, the replacement MAN để reload
    page.evaluate("""() => {
        const textElements = Array.from(document.querySelectorAll('span, p, div'));
        const target = textElements.find(el => el.innerText && el.innerText.includes('— MAN, the replacement MAN'));
        if (target) {
            target.click();
        }
    }""")
    page.wait_for_timeout(2000)
    
    # 2. Tìm thẻ Processing và hover, click Cancel
    page.evaluate("""() => {
        // Tìm thẻ đang processing
        const processingSpans = Array.from(document.querySelectorAll('span'));
        const proc = processingSpans.find(el => el.innerText && el.innerText.trim() === 'Processing');
        if (proc) {
            const card = proc.closest('section');
            if (card) {
                // Hover vào card
                card.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
                
                // Đợi 1 tí để hiện Cancel
                setTimeout(() => {
                    const btns = Array.from(card.querySelectorAll('button'));
                    const cancelBtn = btns.find(b => b.innerText && b.innerText.includes('Cancel') || b.getAttribute('aria-label') === 'Cancel');
                    if(cancelBtn) cancelBtn.click();
                }, 500);
            }
        }
    }""")
    page.wait_for_timeout(2000)
    
    # 3. Click Confirm
    page.evaluate("""() => {
        const btns = Array.from(document.querySelectorAll('button'));
        const confirm = btns.find(b => b.innerText && b.innerText.includes('Confirm'));
        if (confirm) confirm.click();
    }""")
    page.wait_for_timeout(4000)
    
    # 4. Enable free generations when available before submitting.
    free_info = read_free_gens(page, timeout_ms=8000)
    if free_info and free_info.get("count") != 0 and not free_info.get("enabled"):
        video_tasks[task_id] = {
            "status": "error",
            "message": "Còn free generations nhưng không bật được; đã dừng để tránh trừ credit.",
        }
        return
    
    # 5. Click Generate
    page.evaluate("""() => {
        const btns = Array.from(document.querySelectorAll('button'));
        const genBtn = btns.find(b => b.innerText && (b.innerText.trim() === 'Generate' || b.innerText.trim() === 'Tạo video'));
        if (genBtn && !genBtn.disabled) {
            genBtn.click();
        }
    }""")
    
    video_tasks[task_id] = {"status": "success", "message": "✅ Đã Cancel và Generate lại!"}
