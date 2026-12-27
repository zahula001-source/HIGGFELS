"""Remove disposable browser data while preserving profile account records."""
import os
import shutil
import stat
from pathlib import Path

from app import manager as store
from app.browser_sessions import STANDARD_ENGINES

CACHE_NAMES = frozenset({
    "cache", "code cache", "gpucache", "shadercache", "grshadercache",
    "dawncache", "dawngraphitecache", "dawnwebgpucache", "media cache",
})
PREFIXES = ("profile", "chrome136", "aliasmode", *STANDARD_ENGINES)


def _is_link(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def runtime_dirs(profile):
    root = store.BROWSERS_DIR.resolve()
    if not profile.id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in profile.id):
        raise ValueError("ID profile không hợp lệ")
    expected = root / f"profile_{profile.id}"
    if Path(profile.user_data_dir).absolute() != expected:
        raise ValueError("Thư mục profile nằm ngoài vị trí chuẩn")
    result = []
    for prefix in PREFIXES:
        path = root / f"{prefix}_{profile.id}"
        if path.exists():
            if _is_link(path) or not path.is_dir() or path.resolve().parent != root:
                raise ValueError("Thư mục trình duyệt không an toàn")
            result.append(path)
    return result


def _walk_error(error):
    raise error


def cache_dirs(root):
    found = []
    for parent, dirs, _ in os.walk(root, topdown=True, followlinks=False, onerror=_walk_error):
        for name in list(dirs):
            path = Path(parent) / name
            if _is_link(path):
                dirs.remove(name)
            elif name.lower() in CACHE_NAMES:
                found.append(path)
                dirs.remove(name)
    return found


def tree_size(root):
    total = 0
    for parent, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=_walk_error):
        dirs[:] = [name for name in dirs if not _is_link(Path(parent) / name)]
        for name in files:
            path = Path(parent) / name
            if not _is_link(path):
                total += path.stat().st_size
    return total


def runtime_locked(profile):
    """Treat an inaccessible or externally held runner lock as active."""
    for root in runtime_dirs(profile):
        lock = root / "runner.lock"
        if not lock.exists():
            continue
        try:
            with lock.open("r+b") as handle:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.lockf(handle, fcntl.LOCK_UN)
        except OSError:
            return True
    return False


def cleanup_targets(profile, mode):
    roots = runtime_dirs(profile)
    if mode == "reset":
        return roots
    if mode == "cache":
        return [cache for root in roots for cache in cache_dirs(root)]
    raise ValueError("Chế độ dọn không hợp lệ")


def preserve_account(profile):
    source = store.account_file(profile)
    if not source.is_file():
        return False
    raw = source.read_text(encoding="utf-8")
    target = store.DATA_DIR / "accounts" / f"{profile.id}.txt"
    if source != target:
        store.save_account(profile, raw)
    if not target.is_file() or target.read_text(encoding="utf-8") != raw:
        raise OSError("Không xác minh được thông tin tài khoản")
    return True


def remove_targets(targets):
    freed = 0
    for target in targets:
        # Do not traverse or remove a tree containing links or junctions.
        for parent, dirs, files in os.walk(target, topdown=True, followlinks=False, onerror=_walk_error):
            if any(_is_link(Path(parent) / name) for name in dirs + files):
                raise ValueError("Dữ liệu trình duyệt có liên kết không an toàn")
        size = tree_size(target)
        shutil.rmtree(target)
        freed += size
    return freed
