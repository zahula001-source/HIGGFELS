import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from app.services.stealth import (
    get_real_chrome_binary,
    install_stealth_guard,
    human_mouse_move,
    solve_cloudflare_turnstile,
    _visible_turnstile_box,
    turnstile_checkbox_offset,
    _find_sso_checkbox_in_image,
    click_full_page_sso_checkbox,
)


class TurnstileStealthTests(unittest.TestCase):
    def test_get_real_chrome_binary(self):
        chrome = get_real_chrome_binary()
        if chrome is not None:
            self.assertTrue(chrome.name.endswith(".exe"))

    def test_install_stealth_guard(self):
        context = SimpleNamespace(add_init_script=Mock())
        install_stealth_guard(context)
        context.add_init_script.assert_called_once()
        script = context.add_init_script.call_args[0][0]
        self.assertIn("webdriver", script)
        self.assertIn("window.chrome", script)

    def test_human_mouse_move(self):
        page = SimpleNamespace(
            mouse=SimpleNamespace(move=Mock()),
            wait_for_timeout=Mock(),
        )
        human_mouse_move(page, 50, 50, 200, 200, steps=20)
        self.assertGreater(page.mouse.move.call_count, 10)

    def test_rejects_tiny_or_invisible_challenge_frames(self):
        tiny = SimpleNamespace(is_visible=lambda **kwargs: True,
                               bounding_box=lambda: {"x": 0, "y": 0, "width": 1, "height": 4})
        hidden = SimpleNamespace(is_visible=lambda **kwargs: False)
        self.assertIsNone(_visible_turnstile_box(tiny))
        self.assertIsNone(_visible_turnstile_box(hidden))

    def test_compact_turnstile_uses_scaled_checkbox_offset(self):
        self.assertEqual(turnstile_checkbox_offset(300), 45.0)
        self.assertAlmostEqual(turnstile_checkbox_offset(46), 20.7)
        self.assertAlmostEqual(turnstile_checkbox_offset(60), 27.0)

    def test_finds_only_checkbox_in_bordered_challenge_widget(self):
        from PIL import Image, ImageDraw
        image = Image.new('RGB', (800, 600), (15, 17, 19))
        draw = ImageDraw.Draw(image)
        draw.rectangle((220, 320, 588, 384), fill=(49, 49, 49), outline=(227, 227, 227))
        draw.rectangle((230, 341, 252, 363), fill=(10, 10, 10), outline=(153, 153, 153))
        self.assertEqual(_find_sso_checkbox_in_image(image), (240, 352))
        self.assertIsNone(_find_sso_checkbox_in_image(Image.new('RGB', (800, 600), 'black')))

    def test_visual_click_scales_screenshot_to_viewport(self):
        from io import BytesIO
        from PIL import Image, ImageDraw
        image = Image.new('RGB', (800, 600), (15, 17, 19))
        draw = ImageDraw.Draw(image)
        draw.rectangle((220, 320, 588, 384), fill=(49, 49, 49), outline=(227, 227, 227))
        draw.rectangle((230, 341, 252, 363), fill=(10, 10, 10), outline=(153, 153, 153))
        data = BytesIO()
        image.save(data, format='PNG')
        click = Mock()
        page = SimpleNamespace(screenshot=lambda **kw: data.getvalue(),
                               viewport_size={'width': 400, 'height': 300},
                               mouse=SimpleNamespace(click=click),
                               bring_to_front=Mock(), wait_for_timeout=Mock())
        self.assertTrue(click_full_page_sso_checkbox(page))
        click.assert_called_once_with(120, 176, delay=100)
        page.bring_to_front.assert_called_once()

    def test_visual_click_uses_window_dimensions_when_viewport_is_unset(self):
        from io import BytesIO
        from PIL import Image
        data = BytesIO()
        Image.new('RGB', (800, 600), 'black').save(data, format='PNG')
        click = Mock()
        page = SimpleNamespace(screenshot=lambda **kw: data.getvalue(), viewport_size=None,
                               evaluate=lambda script: {'width': 400, 'height': 300},
                               mouse=SimpleNamespace(click=click))
        with patch('app.services.stealth._find_sso_checkbox_in_image', return_value=(240, 352)):
            self.assertTrue(click_full_page_sso_checkbox(page))
        click.assert_called_once_with(120, 176, delay=100)

    def test_solve_turnstile_returns_false_when_absent(self):
        page = SimpleNamespace(
            is_closed=lambda: False,
            frames=[],
            locator=lambda sel: SimpleNamespace(count=lambda: 0, inner_text=lambda timeout=0: ""),
            evaluate=lambda script: "",
        )
        result = solve_cloudflare_turnstile(page, timeout_sec=1)
        self.assertFalse(result)

    def test_solve_turnstile_returns_true_when_token_already_present(self):
        page = SimpleNamespace(
            is_closed=lambda: False,
            frames=[],
            locator=lambda sel: SimpleNamespace(count=lambda: 0, inner_text=lambda timeout=0: ""),
            evaluate=lambda script: "0.VALID_TEST_TOKEN_1234567890",
        )
        result = solve_cloudflare_turnstile(page, timeout_sec=2)
        self.assertTrue(result)

    def test_solve_turnstile_clicks_and_obtains_token(self):
        mouse_moves = []
        mouse_down = Mock()
        mouse_up = Mock()
        token_state = {"val": ""}

        def mock_eval(script):
            if "cf-turnstile-response" in script:
                return token_state["val"]
            return ""

        frame_el = SimpleNamespace(
            is_visible=lambda timeout=0: True,
            scroll_into_view_if_needed=Mock(),
            bounding_box=lambda: {"x": 100, "y": 200, "width": 300, "height": 65},
        )
        cf_frame = SimpleNamespace(
            url="https://challenges.cloudflare.com/turnstile/v0/api.js",
            frame_element=lambda: frame_el,
        )

        def on_mouse_up():
            mouse_up()
            token_state["val"] = "0.SUCCESS_CF_TURNSTILE_TOKEN_9999"

        page = SimpleNamespace(
            is_closed=lambda: False,
            frames=[cf_frame],
            locator=lambda sel: SimpleNamespace(count=lambda: 1, first=frame_el, inner_text=lambda timeout=0: "Verify you are human"),
            evaluate=mock_eval,
            mouse=SimpleNamespace(
                move=lambda x, y: mouse_moves.append((x, y)),
                down=mouse_down,
                up=on_mouse_up,
            ),
            wait_for_timeout=Mock(),
        )

        result = solve_cloudflare_turnstile(page, timeout_sec=4)
        self.assertTrue(result)
        self.assertGreater(len(mouse_moves), 10)
        mouse_down.assert_called_once()
        mouse_up.assert_called_once()


if __name__ == "__main__":
    unittest.main()

