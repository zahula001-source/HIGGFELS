"""Exercise both download paths in a disposable Chromium profile."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from app import downloads
from app.services.video_history import get_recheck_video


class VideoDownloadsTest(unittest.TestCase):
    def test_http_recheck_publishes_only_successful_downloads(self):
        page = Mock()
        response = page.context.request.get.return_value
        response.ok = True
        response.headers = {"content-type": "video/mp4"}
        response.body.return_value = b"original"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "Downloads" / "checked.mp4"
            downloads.save_video_file(page, "https://example.invalid/clip.mp4", target)
            self.assertEqual(target.read_bytes(), b"original")
            response.ok = False
            page.evaluate.side_effect = ["fixture", RuntimeError("HTTP 404")]
            with self.assertRaisesRegex(RuntimeError, "404"):
                downloads.save_video_file(page, "https://example.invalid/expired", target)
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_manual_and_scheduled_downloads_survive_browser_close(self):
        binary = Path(__file__).resolve().parents[1] / "data/browser_bins/chrome-136/chrome-win64/chrome.exe"
        with tempfile.TemporaryDirectory() as root, sync_playwright() as pw:
            output = Path(root) / "Downloads"
            profile = Path(root) / "profile"
            context = pw.chromium.launch_persistent_context(
                profile, executable_path=binary, headless=True,
                args=["--remote-debugging-port=0", "--disable-background-networking"],
            )
            try:
                with patch.object(downloads, "downloads_folder", return_value=output):
                    downloads.configure_browser_downloads(context)
                    port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
                    downloads.connect_profile_browser(pw.chromium, f"http://127.0.0.1:{port}")
                    page = context.new_page()
                    page.set_content("""<div id="assets-grid"><div data-asset-id="job"
                        data-job-status="completed"><video></video></div></div>
                        <a download="manual.mp4">Download</a>""")
                    page.evaluate("""() => {
                        const url = URL.createObjectURL(new Blob(['fixture'], {type: 'video/mp4'}));
                        document.querySelector('video').src = url;
                        document.querySelector('a').href = url;
                    }""")
                    url = get_recheck_video(page, {"asset_id": "job", "previous_asset_ids": []})
                    downloads.save_video_file(page, url, output / "checked.mp4")
                    page.get_by_text("Download").click()
                    deadline = time.monotonic() + 8
                    while not (output / "manual.mp4").exists() and time.monotonic() < deadline:
                        page.wait_for_timeout(100)
            finally:
                context.close()
            self.assertEqual({f.name: f.read_bytes() for f in output.iterdir()}, {
                "checked.mp4": b"fixture", "manual.mp4": b"fixture",
            })
