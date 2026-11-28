"""Access the local Surfshark controller and its location catalog."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import DATA_DIR

SURFSHARK_SCRIPT = Path("D:/CODE/TỰ ĐỘNG/SURFSHARK_TOOL_v2/surfshark_switcher.py")
SURFSHARK_HISTORY = DATA_DIR / "surfshark_country_history.json"
_connection_lock = threading.Lock()

# The controller supplies location names but does not group them by region.
REGIONS = {
    "europe": {
        "Albania", "Andorra", "Austria", "Belgium", "Bosnia & Herzegovina",
        "Bulgaria", "Croatia", "Czechia", "Denmark", "Estonia", "Finland",
        "France", "Germany", "Greece", "Hungary", "Iceland", "Ireland",
        "Isle of Man", "Italy", "Latvia", "Liechtenstein", "Lithuania",
        "Luxembourg", "Malta", "Moldova", "Monaco", "Montenegro", "Netherlands",
        "North Macedonia", "Norway", "Poland", "Portugal", "Romania", "Serbia",
        "Slovakia", "Slovenia", "Spain", "Sweden", "Switzerland", "Ukraine",
        "United Kingdom",
    },
    "asia": {
        "Armenia", "Azerbaijan", "Bangladesh", "Bhutan", "Brunei", "Cambodia",
        "Cyprus", "Georgia", "Hong Kong", "India", "Indonesia", "Israel", "Japan",
        "Kazakhstan", "Laos", "Macau SAR China", "Malaysia", "Mongolia",
        "Myanmar (Burma)", "Nepal", "Pakistan", "Philippines", "Saudi Arabia",
        "Singapore", "South Korea", "Sri Lanka", "Taiwan", "Thailand", "Türkiye",
        "United Arab Emirates", "Uzbekistan", "Vietnam",
    },
}


def _run_controller(*args: str):
    if not SURFSHARK_SCRIPT.is_file():
        raise FileNotFoundError(SURFSHARK_SCRIPT)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SURFSHARK_SCRIPT), *args],
        cwd=SURFSHARK_SCRIPT.parent, stdin=subprocess.DEVNULL,
        capture_output=True, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=210,
    )
    if result.returncode:
        if "No module named" in result.stderr:
            raise RuntimeError("Python chạy ứng dụng đang thiếu thư viện của bộ điều khiển Surfshark.")
        if "Khong tim thay nut Surfshark" in result.stdout:
            raise RuntimeError("Hãy mở cửa sổ chính của ứng dụng Surfshark rồi thử lại.")
        raise RuntimeError("Surfshark chưa xác nhận được trạng thái kết nối. Hãy kiểm tra ứng dụng Surfshark.")
    return result.stdout


def surfshark_status():
    lines = _run_controller("status").splitlines()
    if "Surfshark: DANG KET NOI" in lines:
        country = next((line.partition(":")[2].strip() for line in lines if line.startswith("Quoc gia:")), "")
        region = next((key for key, names in REGIONS.items() if country in names), "all")
        return {"connected": True, "country": country, "region": region}
    if "Surfshark: CHUA KET NOI" in lines:
        return {"connected": False, "country": None}
    raise RuntimeError("Chưa đọc được trạng thái Surfshark.")


def _load_history():
    try:
        return json.loads(SURFSHARK_HISTORY.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save_history(history):
    SURFSHARK_HISTORY.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=SURFSHARK_HISTORY.parent, delete=False) as output:
            temp = Path(output.name)
            json.dump(history, output, ensure_ascii=False)
        os.replace(temp, SURFSHARK_HISTORY)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def surfshark_country_history(region, history=None):
    state = (_load_history() if history is None else history).get(region, {})
    used = state.get("used", {})
    countries = surfshark_countries(region)
    for row in countries:
        row["used_at"] = used.get(row["name"])
        row["used"] = bool(row["used_at"])
    return {
        "round": state.get("round", 1), "last_country": state.get("last_country"),
        "last_used_at": state.get("last_used_at"), "countries": countries,
        "used_count": sum(row["used"] for row in countries), "total": len(countries),
    }


def set_surfshark_connection(region: str, country: str | None, expected_round: int | None = None):
    if not _connection_lock.acquire(blocking=False):
        raise BlockingIOError("Surfshark đang xử lý yêu cầu trước.")
    try:
        if country is None:
            _run_controller("disconnect")
        else:
            history = _load_history()
            snapshot = surfshark_country_history(region, history)
            names = {row["name"] for row in snapshot["countries"]}
            if country not in names:
                raise ValueError("Quốc gia đã chọn không thuộc khu vực Surfshark này.")
            state = history.setdefault(region, {})
            used = state.setdefault("used", {})
            current_round = snapshot["round"]
            if snapshot["used_count"] == len(names):
                current_round += 1
                used.clear()
            if expected_round is not None and (current_round != expected_round or country in used):
                raise BlockingIOError("Vòng chọn nước đã thay đổi. Hãy bấm đổi nước lại.")
            _run_controller("country", country)
            used[country] = datetime.now(timezone.utc).isoformat()
            state.update(round=current_round, last_country=country, last_used_at=used[country])
            _save_history(history)
        return {"connected": country is not None, "country": country}
    finally:
        _connection_lock.release()


def surfshark_countries(region: str):
    # Read the same literal as the 'countries' command without starting the VPN.
    tree = ast.parse(SURFSHARK_SCRIPT.read_text(encoding="utf-8-sig"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SURFSHARK_COUNTRIES"
            for target in node.targets
        ):
            names = ast.literal_eval(node.value)
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                break
            return [{"name": name} for name in names if region == "all" or name in REGIONS[region]]
    raise ValueError("Danh sách quốc gia Surfshark không hợp lệ.")
