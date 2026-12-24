"""Keep local browser-use and sign-in observations with each runtime."""
from pathlib import Path
from tempfile import NamedTemporaryFile

STANDARD_ENGINES = {"playwright": "Playwright Chromium", "brave": "Brave"}
BROWSER_LABELS = {
    "cloakbrowser": "CloakBrowser", "aliasmode": "AliasMode", "chrome": "Chrome + Extension",
    **STANDARD_ENGINES,
}
_OPENED = "tool_last_browser_open"
_LOGIN = "tool_higgsfield_login"


def record_browser_open(runtime_dir):
    try:
        (Path(runtime_dir) / _OPENED).touch()
    except OSError:
        pass


def record_higgsfield_login(runtime_dir, signed_in):
    if signed_in is None:
        return
    target = Path(runtime_dir) / _LOGIN
    pending = None
    try:
        with NamedTemporaryFile(dir=target.parent, delete=False, mode="w", encoding="utf-8") as file:
            pending = Path(file.name)
            file.write("signed-in" if signed_in else "signed-out")
        pending.replace(target)
    except OSError:
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass


def browser_last_opened(runtime_dir):
    root = Path(runtime_dir)
    for name in (_OPENED, "DevToolsActivePort", "Local State"):
        try:
            return (root / name).stat().st_mtime
        except OSError:
            continue
    return 0


def browser_session_info(runtime_dir):
    root = Path(runtime_dir)
    try:
        login = (root / _LOGIN).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        login = ""
    signed_in = {"signed-in": True, "signed-out": False}.get(login)

    # Older installations did not save launch times. Use Chromium's own
    # startup files for those profiles. A prepared but unused directory has none.
    return browser_last_opened(root), signed_in
