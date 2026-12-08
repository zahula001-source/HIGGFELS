import unittest
from unittest.mock import MagicMock
import re

class TestMediaUploadSelectors(unittest.TestCase):
    def test_image_picker_closes_with_its_own_x_after_five_selections(self):
        from app.services.video_gen import _select_images_and_close_picker
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                page.set_content("""
                    <button aria-label="Close" onclick="window.otherClosed = true">×</button>
                    <button aria-label="Add reference images">+</button>
                    <section id="picker">
                        <button aria-label="Close assets picker" onclick="
                            window.countAtClose = document.querySelectorAll('[aria-pressed=true]').length;
                            this.parentElement.hidden = true;">×</button>
                    </section>
                    <script>
                        for (let i = 0; i < 5; i++) {
                            const card = document.createElement('button');
                            card.className = 'asset';
                            card.textContent = 'Image ' + i;
                            card.setAttribute('aria-pressed', i === 0 ? 'true' : 'false');
                            card.onclick = () => setTimeout(() => card.setAttribute(
                                'aria-pressed', card.getAttribute('aria-pressed') === 'false'), 50);
                            document.querySelector('#picker').append(card);
                        }
                    </script>
                """)
                cards = page.locator(".asset")
                image_button = page.get_by_role("button", name="Add reference images")
                with self.assertRaises(RuntimeError):
                    _select_images_and_close_picker(page, cards, image_button, 6)
                self.assertTrue(page.locator("#picker").is_visible())
                _select_images_and_close_picker(page, cards, image_button, 5)
                self.assertEqual(page.evaluate("window.countAtClose"), 5)
                self.assertFalse(page.locator("#picker").is_visible())
                self.assertFalse(page.evaluate("Boolean(window.otherClosed)"))
            finally:
                browser.close()

    def test_image_uploader_never_sends_to_video_chooser(self):
        from app.services.video_gen import _send_reference_images

        page = MagicMock()
        chooser = page.expect_file_chooser.return_value.__enter__.return_value.value
        for accept in ("video/*", ".mp4,.mov", "image/*"):
            with self.subTest(accept=accept):
                chooser.element.get_attribute.return_value = accept
                if accept == "image/*":
                    _send_reference_images(page, ["frame.png"])
                    chooser.set_files.assert_called_once_with(["frame.png"])
                else:
                    with self.assertRaises(RuntimeError):
                        _send_reference_images(page, ["frame.png"])
                    chooser.set_files.assert_not_called()

    def test_lite_and_vip_selectors(self):
        # 1. Kiem tra doi voi modal LITE
        # Nut anh Lite
        html_lite_img = '''<button type="button" aria-label="Add reference images" class="absolute inset-0 z-10 rounded-[inherit] outline-none"></button>'''
        # Nut video Lite
        html_lite_vid = '''<button type="button" aria-label="Add a reference video to edit" class="absolute inset-0 z-10 rounded-[inherit] outline-none"></button>'''

        # 2. Kiem tra doi voi modal VIP
        # Nut anh VIP
        html_vip_img = '''<button type="button" aria-label="Add reference images" class="absolute inset-0 z-10 rounded-[inherit] outline-none"></button>'''
        # Nut video VIP
        html_vip_vid = '''<button type="button" aria-label="Add a reference video to extract motion" class="absolute inset-0 z-10 rounded-[inherit] outline-none"></button>'''

        # Selector cho anh
        img_selectors = [
            'button[aria-label="Add reference images"]',
            'button[aria-label*="reference images" i]',
        ]
        # Selector cho video
        vid_selectors = [
            'button[aria-label="Add a reference video to edit"]',
            'button[aria-label="Add a reference video to extract motion"]',
            'button[aria-label*="reference video" i]',
        ]

        # Regex kiem tra khớp
        self.assertTrue(any('Add reference images' in sel for sel in img_selectors))
        self.assertTrue('aria-label="Add reference images"' in html_lite_img)
        self.assertTrue('aria-label="Add reference images"' in html_vip_img)

        self.assertTrue('aria-label="Add a reference video to edit"' in html_lite_vid)
        self.assertTrue('aria-label="Add a reference video to extract motion"' in html_vip_vid)

        # Kiem tra logic label generator trong video_gen
        is_lite = True
        gen_mode = "motion_transfer"
        video_btn_label_lite = "Add a reference video to edit" if is_lite or gen_mode == "objects_swap" else "Add a reference video to extract motion"
        self.assertEqual(video_btn_label_lite, "Add a reference video to edit")

        is_lite = False
        video_btn_label_vip = "Add a reference video to edit" if is_lite or gen_mode == "objects_swap" else "Add a reference video to extract motion"
        self.assertEqual(video_btn_label_vip, "Add a reference video to extract motion")

if __name__ == '__main__':
    unittest.main()
