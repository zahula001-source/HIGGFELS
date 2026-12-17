import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]


class VideoCardTest(unittest.TestCase):
    def test_reorder_mixed_upload_and_copy_buttons(self):
        profiles = [
            {"id": "one", "name": "Thẻ đầu", "ms_email": "a@example.test", "ms_account": "a@example.test|sample-pass|token|guid|b@example.test", "notes": "free gen 1 720p"},
            {"id": "two", "name": "Second", "ms_email": "c@example.test", "ms_account": "c@example.test", "notes": "free gen 2 720p lite"},
        ]

        def fixture(route):
            path = urlsplit(route.request.url).path
            if path == "/":
                route.fulfill(path=ROOT / "static/index.html", content_type="text/html; charset=utf-8")
            else:
                result = profiles if path == "/api/profiles" else {"task_id": "fixture"}
                route.fulfill(json=result)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=ROOT / "data/browser_bins/chrome-136/chrome-win64/chrome.exe",
                headless=True,
            )
            try:
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.set_default_timeout(5000)
                page.route("**/*", fixture)
                page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
                    value: {writeText: async value => { window.copied = value; }} });""")
                page.goto("http://fixture.test/")
                page.locator("#tabBtnVideo").click()
                try:
                    page.locator("#vform_1 .profile-picker-trigger").click()
                    self.assertIn("LOẠI 1", page.locator('#profileMatches_1 option[value="one"]').evaluate("el => el.parentElement.label"))
                    self.assertIn("LOẠI 2", page.locator('#profileMatches_1 option[value="two"]').evaluate("el => el.parentElement.label"))
                    search = page.get_by_role("searchbox", name="Tìm tên hoặc email tài khoản")
                    self.assertTrue(search.evaluate("el => el === document.activeElement"))
                    search.fill("the dau")
                    search.press("Enter")
                    self.assertEqual(page.locator("#videoProfileId_1").input_value(), "one")
                except Exception as error:
                    self.fail(f"{error}; page errors: {errors}")
                files = [
                    {"name": "A.png", "mimeType": "image/png", "buffer": b"first"},
                    {"name": "clip.mov", "mimeType": "", "buffer": b"video"},
                    {"name": "B.jpg", "mimeType": "image/jpeg", "buffer": b"second"},
                ]
                page.locator("#imgInputMulti_1").set_input_files(files)
                thumbs = page.locator("#imgMultiGallery_1 .multi-img-thumb")
                self.assertEqual(thumbs.count(), 2)
                self.assertEqual(page.locator("#videoInputUpload_1").evaluate("el => el.files.length"), 0)
                profiles[0]["notes"] = "free gen 1 720p"
                page.evaluate("loadProfiles()")
                self.assertIn("free gen 1 720p", page.locator("#videoProfileTag_1").inner_text())
                self.assertEqual(page.locator('#profilesGrid [title="Click để chỉnh sửa Tag"]').first.inner_text(), "free gen 1 720p")
                zones = page.locator("#vform_1 .img-drop-zone")
                drops = [
                    [{"name": "C.png", "type": "image/png", "content": "third"},
                     {"name": "left.mov", "type": "video/quicktime", "content": "left"}],
                    [{"name": "D.jpg", "type": "", "content": "fourth"},
                     {"name": "right.mov", "type": "", "content": "right"}],
                ]
                for index, dropped_files in enumerate(drops):
                    result = zones.nth(index).evaluate("""(zone, files) => {
                        const transfer = new DataTransfer();
                        for (const {name, type, content} of files) {
                            transfer.items.add(new File([content], name, {type}));
                        }
                        const send = type => zone.dispatchEvent(new DragEvent(type, {
                            dataTransfer: transfer, bubbles: true, cancelable: true
                        }));
                        const acceptsFiles = !send('dragover');
                        const highlighted = zone.closest('.file-drag-over') !== null;
                        const preventsNavigation = !send('drop');
                        return [acceptsFiles, highlighted, preventsNavigation,
                                zone.closest('.file-drag-over') === null];
                    }""", dropped_files)
                    self.assertEqual(result, [True, True, True, True])
                self.assertEqual(thumbs.count(), 4)
                self.assertEqual(page.locator("#videoUploadName_1").inner_text(), "right.mov")
                thumbs.nth(1).drag_to(thumbs.nth(0))
                self.assertEqual(thumbs.first.locator("img").get_attribute("alt"), "B.jpg")
                page.locator("#videoPrompt_1").fill("fixture")
                prompt = page.locator("#videoPrompt_1")
                initial_height = prompt.bounding_box()["height"]
                card = page.locator("#vform_1")
                prompt.dblclick()
                card_rect = card.bounding_box()
                prompt_rect = prompt.bounding_box()
                self.assertGreater(prompt_rect["height"], initial_height)
                self.assertAlmostEqual(prompt_rect["height"], card_rect["height"] - 16, delta=2)
                self.assertAlmostEqual(prompt_rect["width"], card_rect["width"] - 16, delta=2)
                prompt.fill("fixture expanded")
                page.locator("#tabBtnVideo").click()
                self.assertAlmostEqual(prompt.bounding_box()["height"], initial_height, delta=2)
                self.assertEqual(prompt.input_value(), "fixture expanded")
                with page.expect_request("**/api/video/create") as sent:
                    page.locator("#createVideoBtn_1").click()
                req = sent.value
                content_type = req.headers["content-type"]
                parts = BytesParser(policy=policy.default).parsebytes(
                    f"Content-Type: {content_type}\r\n\r\n".encode() + req.post_data_buffer
                ).iter_parts()
                media = [(p.get_param("name", header="content-disposition"), p.get_filename(),
                          p.get_payload(decode=True)) for p in parts if p.get_filename()]
                self.assertEqual(media, [
                    ("images", "B.jpg", b"second"), ("images", "A.png", b"first"),
                    ("images", "C.png", b"third"), ("images", "D.jpg", b"fourth"),
                    ("upload_video", "right.mov", b"right"),
                ])
                page.get_by_role("button", name="Xem acc", exact=True).click()
                account_panel = page.locator("#videoAccount_1")
                self.assertTrue(account_panel.is_visible())
                self.assertFalse(page.locator("#pasteMailModal").is_visible())
                for label, value in [("Copy toàn bộ thông tin acc", profiles[0]["ms_account"]), ("Acc", "a@example.test"), ("MK", "sample-pass"), ("Khôi phục", "b@example.test")]:
                    account_panel.get_by_role("button", name=label, exact=True).click()
                    self.assertEqual(page.evaluate("window.copied"), value)
                page.locator("#videoPrompt_1").press("Control+f")
                search.fill("missing@example.test")
                self.assertTrue(page.get_by_text("Không tìm thấy tài khoản.", exact=True).is_visible())
                self.assertEqual(page.locator("#videoProfileId_1").input_value(), "one")
                search.fill("C@EXAMPLE")
                page.evaluate("populateVideoProfiles()")
                self.assertEqual(search.input_value(), "C@EXAMPLE")
                page.locator('#profileMatches_1 option[value="two"]').click()
                self.assertEqual(page.locator("#videoProfileId_1").input_value(), "two")
                self.assertFalse(account_panel.is_visible())
                page.get_by_role("button", name="Xem acc", exact=True).click()
                self.assertTrue(account_panel.locator('[data-field="recovery"]').is_disabled())
                self.assertTrue(account_panel.locator('[data-field="password"]').is_disabled())
                account_panel.get_by_role("button", name="Copy toàn bộ thông tin acc").click()
                self.assertEqual(page.evaluate("window.copied"), "c@example.test")
                account_panel.get_by_role("button", name="Đóng thông tin tài khoản").click()
                page.locator("#addVideoBtn").click()
                page.locator("#videoPrompt_2").press("Control+f")
                self.assertEqual(search.locator("xpath=ancestor::div[@id='vform_2']").count(), 1)
                search.fill("c@example")
                self.assertTrue(page.locator('#profileMatches_2 option[value="two"]').first.is_disabled())
                search.press("Escape")
                self.assertEqual(page.locator("#videoProfileId_2").input_value(), "")
            finally:
                browser.close()
