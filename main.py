"""
Antidetect Unlimited V4 - Hỗ trợ Cookie BitBrowser + Random Fingerprint + Tabs persistence
"""
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
import time
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app.core.config import STATIC_DIR
from app.api.profiles import router as profiles_router
from app.api.video import router as video_router
from app.api.system import router as system_router

app = FastAPI(title="Antidetect Unlimited - Camoufox Edition V4", version="4.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Bao gồm các router
app.include_router(profiles_router)
app.include_router(video_router)
app.include_router(system_router)

# Mount static files
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.get("/")
def read_root():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

if __name__ == "__main__":
    from app.services.console_mode import disable_quick_edit
    disable_quick_edit()
    print("""
=================================================
║   Antidetect Unlimited V4 - Full Featured      ║
║   ✅ Cookie Import (BitBrowser format)         ║
║   ✅ Random Fingerprint (giữ cookie)           ║
║   ✅ Tabs persistence (đóng mở vẫn còn)        ║
║   ♾️ Unlimited Profiles                        ║
=================================================

-> Truy cập giao diện tại: http://localhost:5333
    """)
    if "--open-browser" in sys.argv:
        from threading import Thread
        from scripts.open_dashboard import existing_tool_is_ready, open_dashboard, open_when_started

        if existing_tool_is_ready():
            print("Tool da chay; dang mo giao dien hien tai.", flush=True)
            if not open_dashboard():
                print("Khong mo duoc trinh duyet. Hay mo http://localhost:5333 thu cong.", flush=True)
        else:
            config = uvicorn.Config("main:app", host="0.0.0.0", port=5333, reload=False)
            server = uvicorn.Server(config)
            Thread(target=open_when_started, args=(server,), daemon=True).start()
            server.run()
    else:
        uvicorn.run("main:app", host="0.0.0.0", port=5333, reload=False)
