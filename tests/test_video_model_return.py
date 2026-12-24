"""Exercise the post-upload return flow against a local Higgsfield-like UI."""

import unittest
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright

from app.services.video_gen import (
    _return_to_genjutsu_composer, _select_uploaded_reference_video,
    _select_images_and_close_picker, _send_reference_images,
)


PAGE = """<!doctype html>
<button id="unrelated" onclick="window.unrelatedClicked = true"><span>Higgsfield Genjutsu</span></button>
<button role="tab" id="create" aria-selected="false">Create video</button>
<button role="tab" id="edit" aria-selected="true">Edit video</button>
<section id="composer" hidden>
  <button type="button" aria-label="Model" aria-haspopup="dialog" aria-expanded="true" data-state="closed"
          data-model-select-trigger="true" id="model"><span>Model</span><span id="selected">Seedance 2.6</span></button>
  <div role="dialog" id="model-menu" hidden>
    <button id="lite"><span>Higgsfield Genjutsu Lite</span><span>2 free gens</span></button>
    <button id="vip"><span>Higgsfield Genjutsu</span><span>1 free gen</span></button>
  </div>
  <div id="modes" hidden>
    <button role="tab" id="motion" aria-selected="true">Motion transfer</button>
    <button role="tab" id="objects" aria-selected="false">Objects swap</button>
  </div>
  <button id="reference" hidden aria-label="Add a reference video to extract motion"
          onclick="window.referenceOpened = true; document.querySelector('#assets').hidden = false">Reference video</button>
  <button aria-label="Remove video" id="attached" hidden>Remove video</button>
  <button aria-label="Add reference images" id="add-image" hidden
          onclick="document.querySelector('#image-assets').hidden = false">Add images</button>
</section>
<div role="dialog" id="assets" hidden>
  <button aria-label="Close assets picker" onclick="document.querySelector('#assets').hidden = true">Close</button>
  <button role="tab" id="all" onclick="window.allClicked = true; document.querySelector('#cards').hidden = false">All</button>
  <button id="upload" onclick="window.uploadClicked = true">Upload media</button>
  <div id="cards" hidden>
    <div data-assets-picker-selectable-card="true" role="button" aria-label="image"
         onclick="window.selectedAsset = 'image'"><img alt="An image"></div>
    <div data-assets-picker-selectable-card="true" role="button" aria-label="new-video"
         onclick="window.selectedAsset = 'new-video'; document.querySelector('#attached').hidden = false"><video></video></div>
  </div>
</div>
<div role="dialog" id="image-assets" hidden>
  <input type="file" id="image-upload" accept="image/*" multiple hidden
         onchange="window.imageNames = Array.from(this.files, file => file.name)">
  <button onclick="document.querySelector('#image-upload').click()">Upload media</button>
  <button aria-label="Close assets picker" onclick="document.querySelector('#image-assets').hidden = true">Close</button>
  <div role="button" class="image-card" aria-pressed="false" onclick="this.setAttribute('aria-pressed', 'true')">Image 1</div>
  <div role="button" class="image-card" aria-pressed="false" onclick="this.setAttribute('aria-pressed', 'true')">Image 2</div>
</div>
<script>
const create = document.querySelector('#create');
const edit = document.querySelector('#edit');
const model = document.querySelector('#model');
const menu = document.querySelector('#model-menu');
const reference = document.querySelector('#reference');
const motion = document.querySelector('#motion');
const objects = document.querySelector('#objects');
create.onclick = () => {
  create.setAttribute('aria-selected', 'true');
  edit.setAttribute('aria-selected', 'false');
  document.querySelector('#composer').hidden = false;
};
model.onclick = () => { window.modelClicks = (window.modelClicks || 0) + 1;
  setTimeout(() => { menu.hidden = false; }, 120); };
function select(name, lite) {
  window.selectedOption = name;
  if (window.noModelChange) return;
  setTimeout(() => {
    document.querySelector('#selected').textContent = name;
    menu.hidden = true;
    document.querySelector('#modes').hidden = lite;
    reference.hidden = false;
    document.querySelector('#add-image').hidden = false;
    reference.setAttribute('aria-label', lite ? 'Add a reference video to edit' : 'Add a reference video to extract motion');
    history.replaceState({}, '', '?model=' + (lite ? 'genjutsu-lite' : 'genjutsu'));
    if (window.removeModelTrigger) model.remove();
  }, 120);
}
document.querySelector('#vip').onclick = () => select('Higgsfield Genjutsu', false);
document.querySelector('#lite').onclick = () => select('Higgsfield Genjutsu Lite', true);
motion.onclick = () => {
  motion.setAttribute('aria-selected', 'true'); objects.setAttribute('aria-selected', 'false');
  reference.setAttribute('aria-label', 'Add a reference video to extract motion');
};
objects.onclick = () => {
  objects.setAttribute('aria-selected', 'true'); motion.setAttribute('aria-selected', 'false');
  reference.setAttribute('aria-label', 'Add a reference video to edit');
};
</script>
"""


class ReturnToGenjutsuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.route("https://higgsfield.ai/**", lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=PAGE,
        ))
        self.page.goto("https://higgsfield.ai/ai/video/edit")

    def tearDown(self):
        self.page.close()

    def test_selects_genjutsu_before_opening_reference_video(self):
        reference = _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        self.assertEqual(self.page.evaluate("window.selectedOption"), "Higgsfield Genjutsu")
        self.assertEqual(self.page.evaluate("window.modelClicks"), 1)
        self.assertIsNone(self.page.evaluate("window.unrelatedClicked"))
        self.assertEqual(self.page.locator("#motion").get_attribute("aria-selected"), "true")
        reference.click()
        self.assertTrue(self.page.evaluate("window.referenceOpened"))

    def test_returns_to_model_and_attaches_video_from_library_without_reupload(self):
        reference = _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        _select_uploaded_reference_video(self.page, reference, "sample.mp4")
        self.assertEqual(self.page.evaluate("window.selectedOption"), "Higgsfield Genjutsu")
        self.assertTrue(self.page.evaluate("window.allClicked"))
        self.assertEqual(self.page.evaluate("window.selectedAsset"), "new-video")
        self.assertTrue(self.page.locator('[aria-label="Remove video"]').is_visible())
        self.assertFalse(self.page.locator("#assets").is_visible())
        self.assertIsNone(self.page.evaluate("window.uploadClicked"))

    def test_attaching_images_after_video_keeps_video_and_selected_images(self):
        reference = _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        _select_uploaded_reference_video(self.page, reference, "sample.mp4")
        image_button = self.page.get_by_role("button", name="Add reference images", exact=True)
        image_button.click()
        with TemporaryDirectory() as directory:
            paths = [Path(directory) / "one.png", Path(directory) / "two.png"]
            for path in paths:
                path.write_bytes(b"image fixture")
            _send_reference_images(self.page, [str(path) for path in paths])
        _select_images_and_close_picker(self.page, self.page.locator(".image-card"), image_button, 2)
        self.assertEqual(self.page.evaluate("window.imageNames"), ["one.png", "two.png"])
        self.assertEqual(self.page.locator('.image-card[aria-pressed="true"]').count(), 2)
        self.assertTrue(self.page.locator('[aria-label="Remove video"]').is_visible())

    def test_restores_objects_swap_mode(self):
        reference = _return_to_genjutsu_composer(self.page, gen_mode="objects_swap", timeout_ms=3000)
        self.assertEqual(self.page.locator("#objects").get_attribute("aria-selected"), "true")
        self.assertEqual(reference.get_attribute("aria-label"), "Add a reference video to edit")

    def test_lite_does_not_switch_to_vip(self):
        reference = _return_to_genjutsu_composer(self.page, is_lite=True, timeout_ms=3000)
        self.assertEqual(self.page.evaluate("window.selectedOption"), "Higgsfield Genjutsu Lite")
        self.assertEqual(reference.get_attribute("aria-label"), "Add a reference video to edit")

    def test_lite_uses_existing_lite_url_if_menu_has_no_lite_option(self):
        self.page.locator("#lite").evaluate("el => el.remove()")
        self.page.route(re.compile(r"/ai/video\?model=genjutsu-lite$"), lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body='<button role="tab" aria-selected="true">Create video</button>'
                 '<button aria-label="Add a reference video to edit">Reference</button>',
        ))
        reference = _return_to_genjutsu_composer(self.page, is_lite=True, timeout_ms=700)
        self.assertTrue(reference.is_visible())
        self.assertTrue(self.page.url.endswith("?model=genjutsu-lite"))

    def test_menu_without_dialog_ignores_preexisting_similar_button(self):
        self.page.locator("#model-menu").evaluate("el => el.removeAttribute('role')")
        _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        self.assertEqual(self.page.evaluate("window.selectedOption"), "Higgsfield Genjutsu")
        self.assertIsNone(self.page.evaluate("window.unrelatedClicked"))

    def test_missing_model_does_not_click_unrelated_button_or_open_reference(self):
        self.page.locator("#vip").evaluate("el => el.remove()")
        with self.assertRaisesRegex(RuntimeError, "Không thấy Higgsfield Genjutsu"):
            _return_to_genjutsu_composer(self.page, timeout_ms=700)
        self.assertIsNone(self.page.evaluate("window.unrelatedClicked"))
        self.assertIsNone(self.page.evaluate("window.referenceOpened"))

    def test_disabled_genjutsu_does_not_open_reference_video(self):
        self.page.locator("#vip").evaluate("el => el.disabled = true")
        with self.assertRaisesRegex(RuntimeError, "đang bị vô hiệu hóa"):
            _return_to_genjutsu_composer(self.page, timeout_ms=1500)
        self.assertIsNone(self.page.evaluate("window.referenceOpened"))

    def test_ignored_create_tab_click_does_not_open_the_model_menu(self):
        self.page.locator("#create").evaluate("el => el.onclick = () => {}")
        with self.assertRaisesRegex(RuntimeError, "Không chuyển được sang tab Create video"):
            _return_to_genjutsu_composer(self.page, timeout_ms=700)
        self.assertIsNone(self.page.evaluate("window.modelClicks"))

    def test_uses_model_menu_if_it_is_already_open(self):
        self.page.locator("#model-menu").evaluate("el => el.hidden = false")
        _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        self.assertEqual(self.page.evaluate("window.selectedOption"), "Higgsfield Genjutsu")
        self.assertIsNone(self.page.evaluate("window.modelClicks"))

    def test_does_not_report_success_until_model_changes(self):
        self.page.evaluate("window.noModelChange = true")
        with self.assertRaisesRegex(RuntimeError, "chưa xác nhận được model"):
            _return_to_genjutsu_composer(self.page, timeout_ms=700)
        self.assertIsNone(self.page.evaluate("window.referenceOpened"))

    def test_accepts_genjutsu_composer_when_model_trigger_is_replaced(self):
        self.page.evaluate("window.removeModelTrigger = true")
        reference = _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        self.assertTrue(reference.is_visible())
        self.assertEqual(self.page.evaluate("window.selectedOption"), "Higgsfield Genjutsu")

    def test_does_not_reopen_menu_if_model_already_selected(self):
        self.page.evaluate("""() => {
            document.querySelector('#selected').textContent = 'Higgsfield Genjutsu';
            document.querySelector('#modes').hidden = false;
            document.querySelector('#reference').hidden = false;
        }""")
        _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        self.assertIsNone(self.page.evaluate("window.modelClicks"))

    def test_already_selected_older_composer_does_not_require_new_model_trigger(self):
        self.page.evaluate("""() => {
            document.querySelector('#model').remove();
            document.querySelector('#modes').hidden = false;
            document.querySelector('#reference').hidden = false;
            history.replaceState({}, '', '?model=genjutsu');
        }""")
        reference = _return_to_genjutsu_composer(self.page, timeout_ms=3000)
        self.assertTrue(reference.is_visible())
        self.assertIsNone(self.page.evaluate("window.selectedOption"))

    def test_confirms_older_model_button_in_same_composer_even_with_old_url(self):
        self.page.evaluate("""() => {
            document.querySelector('#model').remove();
            const button = document.createElement('button');
            button.innerHTML = '<span>Higgsfield Genjutsu</span>';
            document.querySelector('#composer').prepend(button);
            document.querySelector('#modes').hidden = false;
            document.querySelector('#reference').hidden = false;
        }""")
        self.assertTrue(_return_to_genjutsu_composer(self.page, timeout_ms=3000).is_visible())

    def test_unrelated_genjutsu_button_does_not_prove_model_selection(self):
        self.page.evaluate("""() => {
            document.querySelector('#model').remove();
            document.querySelector('#modes').hidden = false;
            document.querySelector('#reference').hidden = false;
        }""")
        with self.assertRaisesRegex(RuntimeError, "Không thấy nút Model"):
            _return_to_genjutsu_composer(self.page, timeout_ms=700)
        self.assertIsNone(self.page.evaluate("window.unrelatedClicked"))


if __name__ == "__main__":
    unittest.main()
