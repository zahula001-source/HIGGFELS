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

from app.core.state import pw_lock, video_tasks, video_tasks_chat, check_video_task_ids, MAX_RETRIES, save_video_tasks_cache
from app.core.config import BASE_DIR, STATIC_DIR, DATA_DIR, PROFILES_FILE
from app.models import ProfileCreate, LaunchRequest, CheckVideoReq, CancelGenReq
from app.manager import manager
from app.browser import (
    launch_profile_with_fallback, close_profile, is_running, list_running,
    profile_debug_ports, profile_runtime_dir,
)
from app.browser_sessions import BROWSER_LABELS, browser_session_info
from app.browser_settings import PROFILE_PROXY_REQUIRED, browser_launch_options

router = APIRouter()
_video_worker_lock = threading.Lock()
_video_workers = {}

class DeleteAccountDirectReq(BaseModel):
    profile_id: str

from app.services.video_gen import run_video_automation
from app.services.video_check import run_check_video_automation
from app.services.account import run_delete_account_automation

import uuid

def _check_video_profile_network(profile_id: str):
    profile = manager.get_profile(profile_id)
    if profile is None:
        raise HTTPException(404, "Profile not found")
    return profile


def _start_video_worker(task_id, task, target, args, **kwargs):
    profile_id = task["params"]["profile_id"]
    is_check = task["params"].get("check_task")

    def run_and_release(*worker_args, **worker_kwargs):
        try:
            target(*worker_args, **worker_kwargs)
        except Exception:
            import traceback
            traceback.print_exc()
            current = video_tasks.get(task_id)
            if current and current["status"] in ("pending", "running"):
                current.update(status="error", message="Tác vụ gặp lỗi trước khi hoàn tất.")
        finally:
            with _video_worker_lock:
                _video_workers.pop(profile_id)
                check_video_task_ids.discard(task_id)

    worker = threading.Thread(target=run_and_release, args=args, kwargs=kwargs, daemon=True)
    with _video_worker_lock:
        if profile_id in _video_workers:
            raise HTTPException(409, "Profile đang chạy Tạo Video hoặc Check. Vui lòng đợi tác vụ hiện tại kết thúc.")
        _video_workers[profile_id] = task_id
        previous_task = video_tasks.get(task_id)
        video_tasks[task_id] = task
        if is_check:
            check_video_task_ids.add(task_id)
        try:
            worker.start()
        except Exception:
            _video_workers.pop(profile_id)
            check_video_task_ids.discard(task_id)
            if previous_task is None:
                video_tasks.pop(task_id)
            else:
                video_tasks[task_id] = previous_task
            raise


def _preferred_check_engine(profile, requested_engine):
    engines = ("cloakbrowser", "aliasmode")
    if requested_engine not in engines or not profile.user_data_dir:
        return requested_engine

    previous_sessions = set()
    for task in tuple(video_tasks.values()):
        params = task.get("params") or {}
        if params.get("profile_id") == profile.id and (task.get("status") == "success" or task.get("video_recheck")):
            previous_sessions.add(params.get("browser_engine"))

    choices = []
    for engine in engines:
        opened_at, signed_in = browser_session_info(profile_runtime_dir(profile, engine, prepare=False))
        if opened_at and signed_in is None and engine in previous_sessions:
            signed_in = True
        if opened_at or signed_in is True:
            priority = {True: 2, None: 1, False: 0}[signed_in]
            choices.append((priority, opened_at, engine == requested_engine, engine))
    return max(choices)[-1] if choices else requested_engine

@router.post("/api/video/create")
async def create_video(request: Request):
    try:
        form = await request.form()
    except Exception as e:
        return JSONResponse(status_code=400, content={"message": f"Lß╗ùi xß╗¡ l├╜ file upload: {e}", "detail": str(e)})

    prompt = form.get("prompt")
    if not prompt:
        return JSONResponse(status_code=400, content={"message": "Thiß║┐u prompt!"})

    profile_id = form.get("profile_id", "")
    images = form.getlist("images") if "images" in form else []
    
    upload_video = form.get("upload_video")
    if isinstance(upload_video, str): upload_video = None
    
    video_duration = form.get("video_duration", "")
    video_ratio = form.get("video_ratio", "")
    save_path = form.get("save_path", "")
    is_headless = form.get("is_headless", "false")
    enable_ext = form.get("enable_ext", "false")
    enable_ext_btn2 = form.get("enable_ext_btn2", "false")
    telegram_enabled = form.get("telegram_enabled", "false")
    telegram_token = form.get("telegram_token", "")
    telegram_chat_id = form.get("telegram_chat_id", "")
    # Tự động nạp cấu hình Telegram lưu trên máy nếu form chưa truyền
    try:
        from app.services.telegram import get_telegram_config
        _saved_tg = get_telegram_config()
        if str(telegram_enabled).lower() != "true" and _saved_tg.get("enabled"):
            telegram_enabled = "true"
        if not telegram_token and _saved_tg.get("bot_token"):
            telegram_token = _saved_tg.get("bot_token")
        if not telegram_chat_id and _saved_tg.get("chat_id"):
            telegram_chat_id = _saved_tg.get("chat_id")
    except Exception as _tge:
        pass
    gen_mode = form.get("gen_mode", "motion_transfer")
    browser_engine = form.get("browser_engine", "chrome")
    generate_ip = str(form.get("generate_ip", "true")).strip().lower() == "true"
    generate_hma = str(form.get("generate_hma", "false")).strip().lower() == "true"
    hma_region = str(form.get("hma_region", "europe")).strip().lower()
    if hma_region not in ("europe", "asia", "all"):
        hma_region = "europe"
    processing_timeout = int(form.get("processing_timeout", 120))
    higgs_model = str(form.get("higgs_model", "vip")).strip().lower()

    with _video_worker_lock:
        used_profiles = set(_video_workers)
    used_profiles.update(list_running())

    if not profile_id:
        # Tự động gán profile rảnh
        all_profiles = manager.list_profiles()
        free_profiles = [p for p in all_profiles if p.id not in used_profiles]
        if not free_profiles:
            return JSONResponse(status_code=400, content={"message": "Không còn Profile nào trống. Vui lòng tạo thêm Profile hoặc chờ!"})
        profile_id = free_profiles[0].id
    else:
        # Kiểm tra xem profile được chọn có đang bận không
        if profile_id in used_profiles:
            return JSONResponse(status_code=400, content={"message": "Profile này đang bận (đang mở hoặc đang tạo video khác). Vui lòng chọn profile khác!"})

    _check_video_profile_network(profile_id)
    headless_bool = (is_headless.lower() == "true")
    task_id = uuid.uuid4().hex[:10]
    
    # Save uploaded images
    upload_dir = Path(BASE_DIR) / "data" / "uploads"
    upload_dir.mkdir(exist_ok=True)
    
    img1_path = ""
    img2_path = ""
    saved_paths = []
    
    if images:
        for idx, img in enumerate(images):
            if img and img.filename:
                ext = Path(img.filename).suffix
                if not ext: ext = ".png"
                path = str(upload_dir / f"{task_id}_img{idx}{ext}")
                with open(path, "wb") as f:
                    f.write(await img.read())
                saved_paths.append(path)
                
    if upload_video and upload_video.filename:
        ext = Path(upload_video.filename).suffix
        if not ext: ext = ".mp4"
        path = str(upload_dir / f"{task_id}_vid{ext}")
        with open(path, "wb") as f:
            f.write(await upload_video.read())
        saved_paths.append(path)
        
    img1_path = saved_paths[0] if len(saved_paths) > 0 else ""
    img2_path = saved_paths[1] if len(saved_paths) > 1 else ""

    from datetime import datetime
    now_task_time = datetime.now().strftime("%H:%M:%S %d/%m")
    task = {
        "status": "pending",
        "message": "Đang chuẩn bị...",
        "created_at": now_task_time,
        "created_at_ts": time.time(),
        "params": {
            "prompt": prompt,
            "img1_path": img1_path,
            "img2_path": img2_path,
            "profile_id": profile_id,
            "save_path": save_path,
            "is_headless": headless_bool,
            "enable_ext": (enable_ext.lower() == "true"),
            "enable_ext_btn2": (enable_ext_btn2.lower() == "true"),
            "tg_enabled": (telegram_enabled.lower() == "true"),
            "tg_token": telegram_token,
            "tg_chat_id": telegram_chat_id,
            "gen_mode": gen_mode,
            "browser_engine": browser_engine,
            "generate_ip": generate_ip,
            "generate_hma": generate_hma,
            "hma_region": hma_region,
            "media_paths": saved_paths,
            "processing_timeout": processing_timeout,
            "higgs_model": higgs_model,
        }
    }
    try:
        _start_video_worker(
            task_id, task, run_video_automation,
            (task_id, prompt, saved_paths, profile_id, save_path, headless_bool,
             enable_ext.lower() == "true", enable_ext_btn2.lower() == "true",
             telegram_enabled.lower() == "true", telegram_token, telegram_chat_id, gen_mode, browser_engine, generate_ip),
            generate_hma=generate_hma, hma_region=hma_region, higgs_model=higgs_model,
        )
    except HTTPException:
        for path in saved_paths:
            Path(path).unlink(missing_ok=True)
        raise
    save_video_tasks_cache()
    
    return {"ok": True, "task_id": task_id, "profile_id": profile_id}


@router.post("/api/video/check")
def api_check_video(req: CheckVideoReq):
    profile = _check_video_profile_network(req.profile_id)
    engine, is_headless = req.engine, req.is_headless
    if not req.recheck_task_id:
        engine = _preferred_check_engine(profile, engine)
    params = {
        "profile_id": req.profile_id, "check_task": True, "higgs_model": req.higgs_model,
        "browser_engine": engine, "is_headless": is_headless,
    }
    if req.recheck_task_id:
        source = video_tasks.get(req.recheck_task_id, {})
        source_params = source.get("params", {})
        if (source.get("status") != "awaiting_recheck"
                or source_params.get("profile_id") != req.profile_id
                or not source.get("video_recheck")):
            raise HTTPException(409, "Không tìm thấy lịch kiểm tra video của profile này.")
        engine = source_params.get("browser_engine", engine)
        is_headless = source_params.get("is_headless", is_headless)
        params.update(
            higgs_model=source_params.get("higgs_model", req.higgs_model),
            browser_engine=engine,
            is_headless=is_headless,
            recheck_task_id=req.recheck_task_id,
            recheck_again=source["recheck_after_minutes"] == 10,
        )
    task_id = str(uuid.uuid4())
    task = {
        "status": "pending",
        "message": f"Chuẩn bị kiểm tra video bằng {BROWSER_LABELS.get(engine, 'Chrome')}...",
        "created_at_ts": time.time(),
        "params": params,
    }
    if req.recheck_task_id:
        task["video_recheck"] = source["video_recheck"]
    _start_video_worker(
        task_id, task, run_check_video_automation, (task_id, req.profile_id, is_headless),
        cancel_first=req.cancel_first and not req.recheck_task_id, engine=engine,
        generate_ip=req.generate_ip and not req.recheck_task_id, higgs_model=params["higgs_model"],
    )
    return {"ok": True, "task_id": task_id}

@router.post("/api/video/cancel_gen/{task_id}")
def api_cancel_gen_task(task_id: str, payload: dict = Body(default=None)):
    task = video_tasks.get(task_id)
    # Nhận cả task tạo video và task Check video đang điều khiển đúng profile.
    # Task Check không có prompt nhưng vẫn giữ Chrome và vòng poll riêng.
    if task and (
        task.get("params", {}).get("prompt")
        or task_id in check_video_task_ids
        or task.get("params", {}).get("check_task")
    ):
        task["cancel_and_gen_requested"] = True
        task["restart_browser_before_cancel"] = True
        task["generate_ip_before_cancel"] = bool((payload or {}).get("generate_ip"))
        return {"ok": True, "message": "Đã gửi lệnh Cancel + Gen cho tiến trình video"}
    return JSONResponse(status_code=400, content={"ok": False, "message": "Task này không phải tiến trình tạo video hợp lệ."})

@router.post("/api/video/cancel_gen_by_profile/{profile_id}")
def api_cancel_gen_by_profile(profile_id: str, payload: dict = Body(default=None)):
    """Fallback khi UI mất task ID nhưng profile vẫn còn task tạo video đang chạy."""
    candidates = []
    for task_id, task in video_tasks.items():
        params = task.get("params", {}) if isinstance(task, dict) else {}
        if (params.get("profile_id") == profile_id
                and (params.get("prompt") or params.get("check_task"))
                and task.get("status") in {"running", "pending"}):
            candidates.append((task_id, task))
    if not candidates:
        return JSONResponse(status_code=404, content={"ok": False, "message": "Không tìm thấy task video đang chạy của profile này."})
    task_id, task = candidates[-1]
    task["cancel_and_gen_requested"] = True
    task["restart_browser_before_cancel"] = True
    task["generate_ip_before_cancel"] = True
    return {"ok": True, "task_id": task_id, "message": "Đã gửi lệnh Cancel + Gen theo profile"}

@router.post("/api/video/check/stop_all")
def api_stop_all_check_video():
    """Dừng tất cả tiến trình check video đang chạy"""
    stopped = []
    for tid in list(check_video_task_ids):
        if tid in video_tasks:
            video_tasks[tid]["force_stop"] = True
            stopped.append(tid)
    return {"ok": True, "stopped": stopped}

@router.post("/api/video/delete_account_direct")
def api_delete_account_direct(req: DeleteAccountDirectReq):
    import uuid
    import threading
    task_id = str(uuid.uuid4())
    video_tasks[task_id] = {"status": "pending", "message": "Chuẩn bị xóa account..."}
    t = threading.Thread(target=run_delete_account_automation, args=(task_id, req.profile_id), daemon=True)
    t.start()
    return {"ok": True, "task_id": task_id}

@router.post("/api/video/retry/{task_id}")
def retry_video(task_id: str):
    task = video_tasks.get(task_id)
    if not task or "params" not in task:
        from fastapi import HTTPException
        raise HTTPException(404, "Task not found")
    
    p = task["params"]
    _check_video_profile_network(p.get("profile_id"))
    retry_task = {**task, "status": "pending", "message": "Đang thử lại..."}
    retry_task.pop("force_stop", None)
    retry_task.pop("browser_opened_at_ts", None)
    retry_task.pop("browser_last_seen_ts", None)
    media_paths = list(p.get("media_paths", []))
    if not media_paths:
        if p.get("img1_path"): media_paths.append(p["img1_path"])
        if p.get("img2_path"): media_paths.append(p["img2_path"])

    _start_video_worker(
        task_id, retry_task, run_video_automation,
        (task_id, p["prompt"], media_paths, p.get("profile_id"), p.get("save_path"),
         p.get("is_headless", False), p.get("enable_ext", False), p.get("enable_ext_btn2", False),
         p.get("tg_enabled", False), p.get("tg_token", ""), p.get("tg_chat_id", ""),
         p.get("gen_mode", "motion_transfer"), p.get("browser_engine", "chrome"), p.get("generate_ip", False)),
        generate_hma=p.get("generate_hma", False), hma_region=p.get("hma_region", "europe"),
        higgs_model=p.get("higgs_model", "vip"),
    )
    return {"ok": True}

@router.post("/api/video/stop/{task_id}")
def stop_video(task_id: str):
    if task_id in video_tasks:
        video_tasks[task_id]["force_stop"] = True
    return {"ok": True}

@router.get("/api/video/status/{task_id}")
def video_status(task_id: str):
    task = video_tasks.get(task_id)
    if not isinstance(task, dict):
        return {"status": "not_found"}

    # The worker owns startup and login. Only check for a vanished browser
    # once the worker has confirmed it is attached to a ready browser.
    browser_opened_at = task.get("browser_opened_at_ts")
    if task.get("status") == "running" and browser_opened_at and not task.get("recheck_after_minutes"):
        from http.client import HTTPException as HTTPClientError
        from urllib.request import urlopen

        params = task.get("params") or {}
        profile_id = params.get("profile_id")
        profile = manager.get_profile(profile_id) if profile_id else None
        engine = params.get("browser_engine")
        engines = (engine,) if engine else ("cloakbrowser", "chrome", "aliasmode")
        cdp_alive = False
        if profile and profile.user_data_dir:
            for active_engine in engines:
                runtime_dir = profile_runtime_dir(profile, active_engine, prepare=False)
                for port in profile_debug_ports(runtime_dir):
                    try:
                        with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as response:
                            cdp_alive = response.status == 200
                    except (OSError, HTTPClientError):
                        continue
                    if cdp_alive:
                        break
                if cdp_alive:
                    break

        # The worker may have finished or started replacing Chrome during the probe.
        if (
            video_tasks.get(task_id) is task
            and task.get("status") == "running"
            and task.get("browser_opened_at_ts") == browser_opened_at
        ):
            now_ts = time.time()
            if cdp_alive:
                task["browser_last_seen_ts"] = now_ts
            elif now_ts - float(task.get("browser_last_seen_ts") or browser_opened_at) >= 15:
                retry_action = "Check" if params.get("check_task") else "Tạo Video"
                task.update(
                    status="error", force_stop=True, finished_at_ts=now_ts,
                    message=f"Chrome đã mất kết nối trong lúc chạy. Bấm {retry_action} để thử lại.",
                )
                if profile and str(profile.notes or "").lower().startswith("đang tạo video"):
                    manager.update_notes(profile_id, "")
                save_video_tasks_cache()
    return task

@router.get("/api/video/download/{task_id}")
def download_video(task_id: str, request: Request):
    path = request.query_params.get("path")
    if path:
        video_path = Path(path)
    else:
        video_path = Path(BASE_DIR) / "data" / "videos" / f"{task_id}.mp4"
        
    if not video_path.exists():
        raise HTTPException(404, "Video not found")
    from fastapi.responses import FileResponse as FR
    return FR(str(video_path), media_type="video/mp4", filename=video_path.name)

@router.get("/api/debug/screenshot/{task_id}")
def get_debug_screenshot(task_id: str):
    """Trả về ảnh debug screenshot nút Xóa ngay đã highlight"""
    from fastapi.responses import FileResponse as FR
    task = video_tasks.get(task_id, {})
    ss_path = task.get("debug_screenshot")
    if ss_path and Path(ss_path).exists():
        return FR(ss_path, media_type="image/png")
    # Tìm file debug tự động
    ss_file = Path(BASE_DIR) / "data" / "debug_screenshots" / f"xoa_ngay_{task_id}.png"
    if ss_file.exists():
        return FR(str(ss_file), media_type="image/png")
    raise HTTPException(404, "Screenshot chưa sẵn sàng hoặc chưa được chụp")


@router.get("/api/video/active-tasks")
def get_active_video_tasks():
    """Trả về danh sách các task video đang chạy hoặc vừa hoàn thành gần đây để frontend tự khôi phục sau reload"""
    res = []
    for tid, t in list(video_tasks.items()):
        params = t.get("params", {})
        prof_id = params.get("profile_id", "")
        prof = manager.get_profile(prof_id) if prof_id else None
        res.append({
            "task_id": tid,
            "status": t.get("status", "pending"),
            "message": t.get("message", ""),
            "prompt": params.get("prompt", ""),
            "profile_id": prof_id,
            "profile_name": prof.name if prof else prof_id,
            "higgs_model": params.get("higgs_model", "vip"),
            "gen_mode": params.get("gen_mode", "motion_transfer"),
            "result_urls": t.get("result_urls", []),
            "result_url": t.get("result_url", ""),
            "created_at": t.get("created_at", ""),
            "force_stop": t.get("force_stop", False),
        })
    return res


@router.post("/api/video/clear-stuck-tasks")
def clear_stuck_tasks(payload: dict = Body(default=None)):
    """Giải phóng tất cả các task bị treo hoặc các task không còn Chrome chạy"""
    cleared = []
    running_pids = set(list_running().keys())
    target_prof = (payload or {}).get("profile_id")
    with _video_worker_lock:
        active_task_ids = set(_video_workers.values())
        tasks = [(tid, task) for tid, task in list(video_tasks.items()) if tid not in active_task_ids]
    for tid, task in tasks:
        if isinstance(task, dict) and task.get("status") in ["running", "pending"]:
            pid = task.get("params", {}).get("profile_id")
            if target_prof and pid == target_prof:
                task["status"] = "error"
                task["message"] = "Đã giải phóng bởi người dùng"
                cleared.append(tid)
            elif not pid or pid not in running_pids or not is_running(pid):
                task["status"] = "error"
                task["message"] = "Đã giải phóng tác vụ treo"
                cleared.append(tid)
    save_video_tasks_cache()
    return {"ok": True, "cleared_count": len(cleared)}

class SendToTelegramReq(BaseModel):
    video_url: str = ""
    video_path: str = ""

@router.post("/api/video/send_to_telegram")
def api_send_video_to_telegram_endpoint(req: SendToTelegramReq):
    import urllib.parse
    target_path = req.video_path
    if not target_path and req.video_url:
        parsed = urllib.parse.urlparse(req.video_url)
        qs = urllib.parse.parse_qs(parsed.query)
        if "path" in qs:
            target_path = qs["path"][0]
    
    if not target_path or not Path(target_path).exists():
        return JSONResponse(status_code=400, content={"ok": False, "message": "Không tìm thấy file video trên máy!"})
    
    from app.services.telegram import send_video_to_telegram_async, get_telegram_config
    cfg = get_telegram_config()
    if not cfg.get("bot_token") or not cfg.get("chat_id"):
        return JSONResponse(status_code=400, content={"ok": False, "message": "Chưa cấu hình Telegram Bot Token hoặc Chat ID!"})
    
    send_video_to_telegram_async(target_path, cfg.get("bot_token"), cfg.get("chat_id"), caption="🎬 [Higgsfield AI] Gửi thủ công từ giao diện Tool")
    return {"ok": True, "message": "Đang gửi video vào Telegram trong nền!"}
