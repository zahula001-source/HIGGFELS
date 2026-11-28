"""Download destinations for videos and persistent Chromium profiles."""
import base64
import os
import tempfile
from pathlib import Path


def downloads_folder():
    if os.name == "nt":
        import winreg

        # Windows stores relocated user folders under their Known Folder IDs.
        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as folders:
                value, _ = winreg.QueryValueEx(folders, "{374DE290-123F-4565-9164-39C4925E467B}")
            path = Path(os.path.expandvars(value))
            if path.is_absolute():
                return path
        except FileNotFoundError:
            pass
    return Path.home() / "Downloads"


def configure_browser_downloads(context):
    directory = downloads_folder()
    directory.mkdir(parents=True, exist_ok=True)
    # Chromium chooses the suggested filename and handles duplicate names.
    # Playwright's default allowAndName stores a temporary, GUID-named file.
    if context.browser:
        session = context.browser.new_browser_cdp_session()
    else:
        session = context.new_cdp_session(context.pages[0])
    session.send("Browser.setDownloadBehavior", {
        "behavior": "allow", "downloadPath": str(directory),
    })


def connect_profile_browser(chromium, endpoint, *, timeout=None):
    # Recent Playwright otherwise changes download settings just by attaching.
    options = {"timeout": timeout} if timeout is not None else {}
    try:
        return chromium.connect_over_cdp(endpoint, no_defaults=True, **options)
    except TypeError as exc:
        if "no_defaults" not in str(exc):
            raise
    browser = chromium.connect_over_cdp(endpoint, **options)
    configure_browser_downloads(browser.contexts[0])
    return browser


def save_video_file(page, url, destination):
    """Publish the completed file only after a successful media response."""
    data = None
    if not url.startswith("blob:"):
        response = None
        try:
            response = page.context.request.get(url, headers={
                "User-Agent": page.evaluate("navigator.userAgent"),
                "Referer": "https://higgsfield.ai/",
            }, timeout=60000)
            if response.ok and not response.headers.get("content-type", "").startswith(("text/", "application/json")):
                data = response.body()
        except Exception:
            # Some URLs only work from inside the page's current browser session.
            pass
        finally:
            if response is not None:
                response.dispose()
    if not data:
        encoded = page.evaluate("""async url => {
            const response = await fetch(url);
            if (!response.ok) throw new Error('HTTP ' + response.status);
            const blob = await response.blob();
            if (!blob.size || /^(text\\/|application\\/json)/i.test(blob.type))
                throw new Error('Phản hồi không chứa video');
            return await new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve(reader.result.split(',')[1]);
                reader.onerror = () => reject(reader.error);
                reader.readAsDataURL(blob);
            });
        }""", url)
        data = base64.b64decode(encoded, validate=True)
    if not data:
        raise ValueError("Video tải về trống")

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False)
    try:
        with temporary:
            temporary.write(data)
        os.replace(temporary.name, destination)
    finally:
        Path(temporary.name).unlink(missing_ok=True)
