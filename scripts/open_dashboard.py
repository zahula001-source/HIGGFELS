"""Open the local dashboard when the profile server is ready."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from urllib.request import urlopen
import webbrowser


DASHBOARD_URL = "http://localhost:5333"
SERVER_TITLE = "Antidetect Unlimited - Camoufox Edition V4"


def existing_tool_is_ready():
    """Do not open an unrelated application that happens to use the port."""
    try:
        with urlopen("http://127.0.0.1:5333/openapi.json", timeout=2) as response:
            return json.load(response).get("info", {}).get("title") == SERVER_TITLE
    except Exception:
        return False


def find_chrome():
    for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        directory = os.environ.get(name)
        if directory:
            candidate = Path(directory) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if candidate.is_file():
                return str(candidate)
    executable = shutil.which("chrome.exe")
    if executable:
        return executable
    if os.name == "nt":
        try:
            import winreg
            key_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
            for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(root, key_path) as key:
                        candidate = winreg.QueryValue(key, None).strip('"')
                    if Path(candidate).is_file():
                        return candidate
                except OSError:
                    continue
        except ImportError:
            pass
    return None


def open_dashboard():
    chrome = find_chrome()
    if chrome:
        try:
            subprocess.Popen([chrome, DASHBOARD_URL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(DASHBOARD_URL))
    except Exception:
        return False


def open_when_started(server):
    # Uvicorn sets started only after application startup and binding the port.
    while not server.started:
        if server.should_exit:
            return
        time.sleep(0.1)
    if not server.should_exit and not open_dashboard():
        print(f"Khong mo duoc trinh duyet. Hay mo {DASHBOARD_URL} thu cong.", flush=True)
