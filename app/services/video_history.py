"""Refresh generation history without reloading the upload form."""

import re
import time

STATUS_SELECTOR = ':is(span, div):visible:text-matches("^(Processing|Generating)$", "i")'
GENERATION_TABS = ("My generations", "History")


def _find_video_tab(page, label):
    """Find a visible tab across the current and legacy Higgsfield layouts."""
    selectors = []
    if label == "My generations":
        selectors.append(
            lambda: page.locator(
                'button.q-tabs-tab[role="tab"]:visible:has(span.q-tabs-tab-text[data-text="My generations"])'
            )
        )
    selectors.extend((
        lambda: page.locator('button[role="tab"]:visible').filter(
            has_text=re.compile(r"^\s*" + re.escape(label) + r"\s*$", re.I)
        ),
    ))
    if label != "My generations":
        selectors.append(
            lambda: page.locator("span.q-tabs-tab-label:visible").filter(
                has_text=re.compile(r"^\s*" + re.escape(label) + r"\s*$", re.I)
            )
        )
    for make_locator in selectors:
        tab = make_locator().first
        if tab.count():
            return tab
    return None


def click_video_tab(page, label, retries=3, should_stop=None):
    """Click a Higgsfield tab and give the client UI time to select it."""
    last_error = None
    for attempt in range(retries):
        if should_stop and should_stop():
            raise InterruptedError("Đã dừng kiểm tra video theo yêu cầu")
        tab = _find_video_tab(page, label)
        if tab is not None:
            try:
                if tab.get_attribute("aria-disabled") == "true":
                    raise RuntimeError(f"Tab {label} đang bị aria-disabled")
                tab.scroll_into_view_if_needed(timeout=5000)
                if tab.get_attribute("aria-selected") != "true":
                    tab.click(timeout=3000)
                for _ in range(15):
                    selected = tab.get_attribute("aria-selected")
                    if selected == "true" or (selected is None and label != "My generations"):
                        if label == "My generations":
                            print(
                                "Check Video: selected button My generations "
                                f"(aria-selected={selected})",
                                flush=True,
                            )
                        return
                    page.wait_for_timeout(200)
                tab.evaluate("(element) => element.click()")
                for _ in range(15):
                    selected = tab.get_attribute("aria-selected")
                    if selected == "true" or (selected is None and label != "My generations"):
                        if label == "My generations":
                            print(
                                "Check Video: selected button My generations "
                                f"after fallback click (aria-selected={selected})",
                                flush=True,
                            )
                        return
                    page.wait_for_timeout(200)
                last_error = RuntimeError(f"Tab {label} chưa được chọn")
            except Exception as error:
                last_error = error
                detail = str(error).encode("ascii", errors="backslashreplace").decode("ascii")
                print(f"Check Video: click error on {label}: {detail}", flush=True)
        else:
            last_error = RuntimeError(f"Không tìm thấy tab {label}")
        if attempt + 1 < retries:
            print(f"Check Video: retry tab {label} ({attempt + 2}/{retries})", flush=True)
            page.wait_for_timeout(1000)
    raise RuntimeError(f"Không mở được tab {label} sau {retries} lần thử") from last_error


def open_video_generations(page, timeout=120, should_stop=None, stable_seconds=2, selected_seconds=2):
    """Wait for a usable, stable results tab before opening it."""
    started = time.monotonic()
    deadline = None if timeout is None else started + timeout
    last_error = None
    last_state = None
    stable_since = None
    last_log = 0
    while deadline is None or time.monotonic() < deadline:
        if should_stop and should_stop():
            raise InterruptedError("Đã dừng kiểm tra video theo yêu cầu")
        if page.is_closed():
            raise RuntimeError("Chrome đã đóng khi đang mở My generations")
        try:
            label, tab = next(
                ((name, found) for name in GENERATION_TABS
                 if (found := _find_video_tab(page, name)) is not None),
                (None, None),
            )
            ready_state = page.evaluate("() => document.readyState")
            # Some sites keep background resources open indefinitely. A usable
            # interactive document may proceed after an additional grace period.
            ready = ready_state == "complete" or (
                ready_state == "interactive" and time.monotonic() - started >= 15
            )
            box = tab.bounding_box(timeout=2000) if tab and ready else None
            enabled = bool(tab and tab.get_attribute("aria-disabled") != "true"
                           and tab.is_enabled(timeout=2000))
            state = (page.url, label, tuple(round(box[k]) for k in ("x", "y", "width", "height"))) if box and enabled else None
            if state != last_state:
                last_state = state
                stable_since = time.monotonic() if state else None
            if state and stable_since is not None and time.monotonic() - stable_since >= stable_seconds:
                click_video_tab(page, label, retries=1, should_stop=should_stop)
                # The page can re-render immediately after a click. Keep
                # watching the selected tab before reading its video grid.
                selected_until = time.monotonic() + selected_seconds
                while time.monotonic() < selected_until:
                    if should_stop and should_stop():
                        raise InterruptedError("Đã dừng kiểm tra video theo yêu cầu")
                    selected_tab = _find_video_tab(page, label)
                    if not selected_tab:
                        raise RuntimeError(f"Tab {label} đang tải lại")
                    selected = selected_tab.get_attribute("aria-selected", timeout=2000)
                    if selected != "true" and (label == "My generations" or selected is not None):
                        raise RuntimeError(f"Tab {label} chưa giữ trạng thái đã chọn")
                    page.wait_for_timeout(250)
                return label
            last_error = RuntimeError("Trang hoặc nút My generations đang tải")
        except InterruptedError:
            raise
        except Exception as error:
            last_error = error
            last_state = None
            stable_since = None
        if time.monotonic() - last_log >= 10:
            detail = str(last_error).encode("ascii", errors="backslashreplace").decode("ascii")
            print(f"Check Video: {detail}; waiting for page and retrying...", flush=True)
            last_log = time.monotonic()
        page.wait_for_timeout(1000)
    raise RuntimeError(f"Không mở được My generations sau {timeout} giây: {last_error}") from last_error


def wait_for_generation(page, timeout=15000):
    page.locator(STATUS_SELECTOR).first.wait_for(state="visible", timeout=timeout)


def refresh_video_history(page):
    click_video_tab(page, "Motion Library")
    open_video_generations(page)


def set_status_zoom(page, percent=90):
    """Reduce the Higgsfield page layout so clipped status badges become visible."""
    page.evaluate("""(percent) => {
        const zoom = `${percent}%`;
        document.documentElement.style.zoom = zoom;
        if (document.body) document.body.style.zoom = '';
    }""", percent)


def set_status_zoom_80(page):
    set_status_zoom(page, 80)


def confirm_generation(page):
    try:
        wait_for_generation(page)
    except Exception:
        refresh_video_history(page)
        try:
            wait_for_generation(page)
        except Exception:
            last_error = None
            for zoom in (90, 80):
                set_status_zoom(page, zoom)
                page.wait_for_timeout(700)
                try:
                    wait_for_generation(page, timeout=5000)
                    return
                except Exception as error:
                    last_error = error
            if last_error:
                raise last_error


def schedule_video_recheck(context, profile_id, task, minutes):
    from app.browser import close_profile

    task["recheck_after_minutes"] = minutes
    task["message"] = "Đang đóng Chrome để hẹn giờ kiểm tra video..."
    try:
        context.close()
    except Exception:
        pass
    close_profile(profile_id, stop_video_tasks=False)
    if task.get("force_stop"):
        task.update(status="cancelled", message="Đã dừng kiểm tra video.")
    else:
        task.update(
            status="awaiting_recheck",
            message=f"Đã đóng Chrome. Sẽ mở lại kiểm tra video sau {minutes} phút.",
        )


def get_recheck_video(page, recheck):
    return page.evaluate("""({ asset_id, previous_asset_ids }) => {
        const cards = Array.from(document.querySelectorAll('#assets-grid [data-asset-id]'));
        const card = asset_id
            ? cards.find(item => item.getAttribute('data-asset-id') === asset_id)
            : cards[0];
        if (!card || previous_asset_ids.includes(card.getAttribute('data-asset-id'))) return null;

        const status = card.getAttribute('data-job-status');
        if (status !== 'completed') return null;
        const video = card.querySelector('video');
        const url = [video?.currentSrc, video?.src, video?.querySelector('source')?.src]
            .find(src => src && /^(https?:|blob:)/.test(src));
        if (url) return url;

        card.scrollIntoView({ block: 'nearest' });
        card.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }));
        const play = card.querySelector('.play-icon-gWzeeV, .xg-icon-play, [aria-label="play"]');
        if (play && !play.dataset.recheckClicked) {
            play.dataset.recheckClicked = 'true';
            play.click();
        }
        return null;
    }""", recheck)
