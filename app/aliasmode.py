"""Install the pinned, verified AliasMode Chromium release in the project."""
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import threading
import urllib.request
import zipfile

BINS = Path(__file__).resolve().parents[1] / "data" / "browser_bins"
BUILD = "155.0.8059.85"
TAG = f"v{BUILD}-aliasmode.5"
URL = f"https://github.com/aliasmode/aliasmode-chromium/releases/download/{TAG}/aliasmode-chromium-{BUILD}-windows-x64.zip"
SHA256 = "52ab2c6a616813bd95f5473fd73c492b7ee333ae4f0e57c4a366da956b2a7b8c"
INSTALL = BINS / f"aliasmode-{TAG}"
CACHED_ZIP = BINS / f"aliasmode-{BUILD}-5-windows-x64.zip"
_install_lock = threading.Lock()


def ensure_binary():
    if os.name != "nt":
        raise RuntimeError("Bản AliasMode Chromium đi kèm dành cho Windows x64.")
    binary = INSTALL / "chrome.exe"
    with _install_lock:
        if binary.is_file() and binary.with_name("chrome.dll").is_file():
            return binary
        BINS.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=BINS, prefix="aliasmode-install-") as tmp:
            stage = Path(tmp)
            archive = CACHED_ZIP
            if not archive.is_file():
                archive = stage / "download.zip"
                with urllib.request.urlopen(URL, timeout=90) as response, archive.open("wb") as output:
                    shutil.copyfileobj(response, output)
            digest = hashlib.sha256()
            with archive.open("rb") as source:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
            if digest.hexdigest() != SHA256:
                raise ValueError(f"Gói AliasMode Chromium sai mã SHA-256: {archive.name}")
            unpacked = stage / "unpacked"
            with zipfile.ZipFile(archive) as package:
                required = sum(item.file_size for item in package.infolist()) + 100 * 1024 * 1024
                free = shutil.disk_usage(BINS).free
                if free < required:
                    raise RuntimeError(f"Ổ đĩa chứa {BINS} cần thêm khoảng {(required - free + 1024**2 - 1) // 1024**2} MB.")
                package.extractall(unpacked)
            candidates = [p.parent for p in unpacked.rglob("chrome.exe") if p.with_name("chrome.dll").is_file()]
            if len(candidates) != 1:
                raise ValueError("Gói AliasMode Chromium thiếu chrome.exe hoặc chrome.dll.")
            candidates[0].rename(INSTALL)
    return binary
