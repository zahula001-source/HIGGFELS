"""Arrange visible tool-controlled browser windows on the primary work area."""

import math
import os


def grid_bounds(count, work_area):
    """Return non-overlapping rectangles, distributing leftover pixels evenly."""
    if count < 1:
        return []
    left, top, right, bottom = work_area
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return []
    columns = math.ceil(math.sqrt(count))
    rows = math.ceil(count / columns)
    result = []
    for index in range(count):
        col, row = index % columns, index // columns
        x1, x2 = left + width * col // columns, left + width * (col + 1) // columns
        y1, y2 = top + height * row // rows, top + height * (row + 1) // rows
        result.append({'left': x1, 'top': y1, 'width': x2 - x1, 'height': y2 - y1})
    return result


def primary_work_area():
    if os.name != 'nt':
        return None
    import ctypes
    from ctypes import wintypes
    rect = wintypes.RECT()
    if not ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def arrange_visible_browsers(runners, still_current):
    """Move only visible runners owned by this tool; failures do not stop work."""
    area = primary_work_area()
    if not area or len(runners) < 2:
        return
    from playwright.sync_api import sync_playwright
    from app.browser import profile_debug_ports
    from app.downloads import connect_profile_browser

    with sync_playwright() as playwright:
        for (profile_id, runner), bounds in zip(runners, grid_bounds(len(runners), area)):
            if not still_current(profile_id, runner):
                continue
            try:
                browser = None
                for port in profile_debug_ports(runner.profile_dir):
                    try:
                        browser = connect_profile_browser(playwright.chromium, f'http://127.0.0.1:{port}', timeout=3000)
                        break
                    except Exception:
                        continue
                if browser is None or not browser.contexts:
                    continue
                context = browser.contexts[0]
                page = next((page for page in context.pages if not page.is_closed()), None)
                if page is None or not still_current(profile_id, runner):
                    continue
                session = context.new_cdp_session(page)
                try:
                    window_id = session.send('Browser.getWindowForTarget')['windowId']
                    session.send('Browser.setWindowBounds', {'windowId': window_id, 'bounds': {'windowState': 'normal'}})
                    session.send('Browser.setWindowBounds', {'windowId': window_id, 'bounds': bounds})
                finally:
                    session.detach()
            except Exception as error:
                print(f'Không sắp xếp được cửa sổ profile {profile_id}: {type(error).__name__}', flush=True)
