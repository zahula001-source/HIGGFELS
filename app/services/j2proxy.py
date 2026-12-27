"""J2Proxy key management and explicit rotation for local browser profiles."""
import json
import os
import tempfile
import threading
from uuid import uuid4
from pathlib import Path

import httpx

from app.core.config import DATA_DIR
from app.models import BrowserProxyConfig

CONFIG_FILE = Path(DATA_DIR) / "j2proxy.json"
API_URL = "https://j2proxy.vn/api/v3/users/rotatev2"
_lock = threading.RLock()
_pool_launches = {}


class J2ProxyError(RuntimeError):
    pass


def _load():
    try:
        value = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except FileNotFoundError:
        return {"enabled": False, "mode": "shared", "shared_key": "", "profile_keys": {}}
    except (OSError, ValueError):
        raise J2ProxyError("Không đọc được cấu hình J2Proxy; kiểm tra file cấu hình.")


def _save(config):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIG_FILE.parent, delete=False) as output:
            path = output.name
            json.dump(config, output, ensure_ascii=False)
        os.replace(path, CONFIG_FILE)
    finally:
        if path and os.path.exists(path):
            os.unlink(path)


def public_config():
    with _lock:
        config = _load()
        return {"enabled": bool(config.get("enabled")), "mode": config.get("mode", "shared"),
                "has_shared_key": bool(config.get("shared_key")),
                "profile_ids_with_keys": list(config.get("profile_keys", {})),
                "pool_key_ids": [entry["id"] for entry in config.get("pool_keys", [])],
                "pool_batch_size": config.get("pool_batch_size", 2),
                "pool_parallel": config.get("pool_parallel", True)}


def update_config(enabled, mode, shared_key=None, pool_keys=None, pool_batch_size=None, pool_parallel=None):
    if mode not in ("shared", "profile", "pool"):
        raise J2ProxyError("Chế độ J2Proxy không hợp lệ.")
    with _lock:
        config = _load()
        config.update(enabled=enabled, mode=mode)
        if shared_key is not None:
            config["shared_key"] = shared_key.strip()
        if pool_batch_size is not None:
            if pool_batch_size not in (1, 2):
                raise J2ProxyError("Mỗi key chỉ hỗ trợ 1 hoặc 2 profile mỗi lượt.")
            config["pool_batch_size"] = pool_batch_size
        if pool_parallel is not None:
            config["pool_parallel"] = bool(pool_parallel)
        if pool_keys is not None:
            if len(pool_keys) > 50:
                raise J2ProxyError("Tối đa 50 key J2Proxy.")
            normalized = []
            existing = {entry["id"]: entry["key"] for entry in config.get("pool_keys", [])}
            ids, keys = set(), set()
            for entry in pool_keys:
                if not isinstance(entry, dict):
                    raise J2ProxyError("Danh sách key J2Proxy không hợp lệ.")
                key = str(entry.get("key") or "").strip()
                key_id = str(entry.get("id") or uuid4().hex).strip()
                if not key or not key_id or len(key_id) > 80:
                    raise J2ProxyError("Mỗi dòng phải có một key J2Proxy hợp lệ.")
                if key_id in existing and existing[key_id] != key:
                    key_id = uuid4().hex
                if key in keys or key_id in ids:
                    raise J2ProxyError("Các key J2Proxy không được trùng nhau.")
                ids.add(key_id)
                keys.add(key)
                normalized.append({"id": key_id, "key": key})
            before = {entry["id"]: entry["key"] for entry in config.get("pool_keys", [])}
            after = {entry["id"]: entry["key"] for entry in normalized}
            changed = {key_id for key_id, old in before.items() if after.get(key_id) != old}
            if any(_pool_key_in_use(config, key_id) for key_id in changed):
                raise J2ProxyError("Key đang được sử dụng. Hãy đóng các Chrome của key đó trước khi sửa hoặc xóa.")
            config["pool_keys"] = normalized
            config["pool_assignments"] = {
                profile_id: key_id for profile_id, key_id in config.get("pool_assignments", {}).items()
                if key_id in ids
            }
        if enabled and mode == "shared" and not config.get("shared_key"):
            raise J2ProxyError("Hãy nhập key xoay dùng chung trước khi bật.")
        if enabled and mode == "pool" and not config.get("pool_keys"):
            raise J2ProxyError("Hãy nhập ít nhất một key J2Proxy.")
        _save(config)
        return public_config()


def set_profile_key(profile_id, key):
    with _lock:
        config = _load()
        keys = config.setdefault("profile_keys", {})
        if key.strip():
            keys[profile_id] = key.strip()
        else:
            keys.pop(profile_id, None)
        _save(config)


def saved_key(mode, profile_id=None):
    """Return only the selected key for the local settings dialog."""
    if mode not in ("shared", "profile"):
        raise J2ProxyError("Chế độ J2Proxy không hợp lệ.")
    if mode == "profile" and not profile_id:
        raise J2ProxyError("Hãy chọn profile để xem key riêng.")
    with _lock:
        config = _load()
        if mode == "shared":
            return config.get("shared_key", "")
        return config.get("profile_keys", {}).get(profile_id, "")


def saved_pool_keys():
    with _lock:
        return [dict(entry) for entry in _load().get("pool_keys", [])]


def _key_for(config, profile_id, pool_key_id=None):
    mode = config.get("mode", "shared")
    if mode == "shared":
        key = config.get("shared_key", "")
    elif mode == "pool":
        selected = pool_key_id or config.get("pool_assignments", {}).get(profile_id)
        key = next((entry["key"] for entry in config.get("pool_keys", []) if entry["id"] == selected), "")
        if not key:
            raise J2ProxyError("Chưa chọn key J2Proxy cho profile này.")
    else:
        if not profile_id:
            raise J2ProxyError("Hãy chọn profile để dùng key riêng.")
        key = config.get("profile_keys", {}).get(profile_id, "")
    if not key:
        raise J2ProxyError("Chưa có key J2Proxy cho chế độ/profile này.")
    return key


def _request(key, *, rotate):
    params = {"token": key}
    if not rotate:
        params["checkOnly"] = "true"
    try:
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            response = client.get(API_URL, params=params)
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code != 200:
            remaining = data.get("timeRemaining") if isinstance(data, dict) else None
            suffix = f" Thời gian chờ: {remaining}." if isinstance(remaining, (int, float)) else ""
            raise J2ProxyError(f"J2Proxy trả HTTP {response.status_code}; kiểm tra key và thời gian chờ xoay." + suffix)
    except J2ProxyError:
        raise
    except (httpx.HTTPError, ValueError):
        # Do not expose exception text: the URL contains the secret key.
        raise J2ProxyError("Không kết nối được J2Proxy hoặc phản hồi không hợp lệ.") from None
    # J2Proxy's checkOnly endpoint can return status=error during the rotation
    # cooldown while still returning the current usable proxy.  This is not a
    # successful rotation; accept it only for a read-only lookup and only for
    # the provider's explicit cooldown response, then validate the proxy below.
    cooldown_lookup = (
        not rotate and isinstance(data, dict)
        and data.get("status") == "error"
        and isinstance(data.get("timeRemaining"), (int, float))
        and data["timeRemaining"] > 0
        and "chưa tới thời gian xoay" in str(data.get("message", "")).casefold()
    )
    if not isinstance(data, dict) or (data.get("status") != "success" and not cooldown_lookup):
        remaining = data.get("timeRemaining") if isinstance(data, dict) else None
        suffix = f" Còn {remaining} giây mới xoay tiếp được." if isinstance(remaining, (int, float)) and remaining > 0 else ""
        raise J2ProxyError("J2Proxy chưa thực hiện được yêu cầu; kiểm tra key hoặc thời gian chờ." + suffix)
    try:
        host, port, username, password = str(data["proxy"]).split(":", 3)
        proxy = BrowserProxyConfig(type="http", host=host, port=int(port), username=username, password=password)
    except (KeyError, TypeError, ValueError):
        raise J2ProxyError("J2Proxy trả proxy không đúng định dạng HTTP.") from None
    return proxy, {"host": proxy.host, "port": proxy.port,
                   "location": str(data.get("location") or "")[:100],
                   "provider": str(data.get("provider") or "")[:100],
                   "time_remaining": data.get("timeRemaining") if isinstance(data.get("timeRemaining"), (int, float)) else None}


def check_or_rotate(profile_id=None, *, rotate=False, pool_key_id=None):
    with _lock:
        config = _load()
        key = _key_for(config, profile_id, pool_key_id)
        return _request(key, rotate=rotate)[1]


def auto_rotate_shared():
    """Rotate the shared key only when enabled and eligible; never rotate private keys."""
    with _lock:
        config = _load()
        if not config.get("enabled"):
            return {"state": "disabled"}
        if config.get("mode", "shared") != "shared":
            return {"state": "private"}
        key = _key_for(config, None)
        _, current = _request(key, rotate=False)
        remaining = current.get("time_remaining")
        if remaining is None:
            raise J2ProxyError("J2Proxy không trả thời gian chờ; dừng hàng đợi để kiểm tra.")
        if remaining > 0:
            return {"state": "cooldown", "wait_seconds": remaining}
        _, result = _request(key, rotate=True)
        return {"state": "rotated", "time_remaining": result.get("time_remaining")}


def _pool_key_in_use(config, key_id):
    if any(key_id in keys for keys in _pool_launches.values()):
        return True
    from app.browser import is_running
    from app.core.state import video_tasks
    assigned_profiles = {
        profile_id for profile_id, selected in config.get("pool_assignments", {}).items()
        if selected == key_id
    }
    return any(is_running(profile_id) for profile_id in assigned_profiles) or any(
        task.get("params", {}).get("profile_id") in assigned_profiles
        and task.get("status") in ("running", "pending")
        for task in list(video_tasks.values()) if isinstance(task, dict)
    )


def auto_rotate_pool(key_id):
    with _lock:
        config = _load()
        if not config.get("enabled") or config.get("mode") != "pool":
            raise J2ProxyError("Chế độ nhiều key J2Proxy đã thay đổi; dừng hàng đợi.")
        key = _key_for(config, None, key_id)
        if _pool_key_in_use(config, key_id):
            raise J2ProxyError("Key đang có Chrome hoặc tác vụ chạy; đóng xong rồi thử xoay lại.")
        _, current = _request(key, rotate=False)
        remaining = current.get("time_remaining")
        if remaining is None:
            raise J2ProxyError("J2Proxy không trả thời gian chờ; dừng hàng đợi để kiểm tra.")
        if remaining > 0:
            return {"state": "cooldown", "wait_seconds": remaining}
        _, result = _request(key, rotate=True)
        return {"state": "rotated", "time_remaining": result.get("time_remaining")}


def reserve_pool_launch(profile_id, key_id=None):
    """Prevent rotation during the gap between proxy lookup and browser start."""
    with _lock:
        config = _load()
        if key_id and (not config.get("enabled") or config.get("mode") != "pool"):
            raise J2ProxyError("Chế độ nhiều key J2Proxy đã thay đổi; dừng mở Chrome.")
        if not config.get("enabled") or config.get("mode") != "pool":
            return None
        previous = config.get("pool_assignments", {}).get(profile_id)
        selected = key_id or previous
        _key_for(config, profile_id, selected)
        reservation = uuid4().hex
        _pool_launches[reservation] = {value for value in (selected, previous) if value}
        return reservation


def release_pool_launch(reservation):
    if reservation is not None:
        with _lock:
            _pool_launches.pop(reservation, None)


def profile_for_launch(profile, pool_key_id=None):
    """Use a detached profile so the user's saved proxy remains unchanged."""
    with _lock:
        config = _load()
        if pool_key_id and (not config.get("enabled") or config.get("mode") != "pool"):
            raise J2ProxyError("Chế độ nhiều key J2Proxy đã thay đổi; dừng mở Chrome.")
        if not config.get("enabled"):
            return profile, False
        key = _key_for(config, profile.id, pool_key_id)
        proxy, _ = _request(key, rotate=False)
        if config.get("mode") == "pool" and pool_key_id:
            assignments = config.setdefault("pool_assignments", {})
            if assignments.get(profile.id) != pool_key_id:
                assignments[profile.id] = pool_key_id
                _save(config)
        return profile.model_copy(update={"proxy": proxy}), True
