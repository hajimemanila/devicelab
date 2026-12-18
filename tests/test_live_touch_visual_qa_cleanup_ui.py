"""Playwright UI tests ensuring every Live Touch dismissal path clears Visual QA once."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]

TARGET_SERIAL = "mock-android-02"


def _route_mock_embed(page: Any) -> None:
    page.route(
        "**/embed.html*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/html",
            body="<!doctype html><html><body>mock scrcpy embed</body></html>",
        ),
    )


def _open_qa_cockpit(page: Any, live_server_url: str) -> None:
    _route_mock_embed(page)
    page.goto(f"{live_server_url}/?mode=qa", wait_until="domcontentloaded")
    page.locator(f'.device-card[data-serial="{TARGET_SERIAL}"]').wait_for(
        state="visible", timeout=10_000
    )
    btn = page.locator("#btnLiveMonitor")
    if btn.is_visible() and btn.get_attribute("aria-pressed") == "true":
        btn.click()
        page.wait_for_function(
            """() => {
                const el = document.getElementById('btnLiveMonitor');
                return Boolean(el && el.getAttribute('aria-pressed') === 'false');
            }""",
            timeout=5_000,
        )


def _read_card_qa_state(page: Any, serial: str = TARGET_SERIAL) -> dict[str, Any]:
    return page.evaluate(
        """(targetSerial) => {
            const card = document.querySelector(`.device-card[data-serial="${targetSerial}"]`);
            if (!card) return null;
            const statusDot = card.querySelector('.status-dot');
            const qaPill = Array.from(card.querySelectorAll('.metric-pill')).find((pill) => {
                const key = pill.querySelector('.metric-pill__k');
                return key && key.textContent?.trim() === 'QA';
            });
            const qaVal = qaPill?.querySelector('.metric-pill__v') || null;
            return {
                ariaLabel: card.getAttribute('aria-label') || '',
                statusText: statusDot?.textContent?.trim() || '',
                statusClass: statusDot?.className || '',
                qaText: qaVal?.textContent?.trim() || '',
                qaClass: qaVal?.className || '',
                bboxCount: card.querySelectorAll('.qa-bbox').length,
            };
        }""",
        serial,
    )


def _fetch_backend_qa_issues(
    page: Any,
    live_server_url: str,
    serial: str = TARGET_SERIAL,
) -> list[Any]:
    resp = page.request.get(f"{live_server_url}/api/devices")
    assert resp.ok
    devices = resp.json()
    for dev in devices:
        if dev["serial"] == serial:
            return dev.get("qa_issues", [])
    raise AssertionError(f"Device {serial!r} not found in /api/devices")


def _seed_visual_qa(page: Any, live_server_url: str, serial: str = TARGET_SERIAL) -> None:
    page.fill("#targetUrlInput", "http://localhost:3000/checkout")
    with page.expect_response(
        lambda r: r.url.endswith("/api/qa/visual") and r.request.method == "POST"
    ) as resp_info:
        page.click("#btnVisualQa")
    assert resp_info.value.status == 200

    page.wait_for_function(
        """(targetSerial) => {
            const card = document.querySelector(`.device-card[data-serial="${targetSerial}"]`);
            if (!card) return false;
            const qaPill = Array.from(card.querySelectorAll('.metric-pill')).find((pill) => {
                const key = pill.querySelector('.metric-pill__k');
                return key && key.textContent?.trim() === 'QA';
            });
            const qaVal = qaPill?.querySelector('.metric-pill__v');
            const qaCount = Number(qaVal?.textContent?.trim() || '0');
            return qaCount > 0 && card.querySelectorAll('.qa-bbox').length > 0;
        }""",
        arg=serial,
        timeout=5_000,
    )

    state = _read_card_qa_state(page, serial)
    assert state is not None
    assert "(QA)" in state["ariaLabel"], state
    assert int(state["qaText"]) >= 1, state
    assert state["bboxCount"] >= 1, state
    assert len(_fetch_backend_qa_issues(page, live_server_url, serial)) >= 1


def _open_live_touch_modal(page: Any, serial: str = TARGET_SERIAL) -> None:
    page.click(f'.device-card[data-serial="{serial}"] .btn-open-fullscreen')
    page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)


def _flush_animation_frames(page: Any) -> None:
    page.evaluate(
        "() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )


@pytest.mark.parametrize(
    "dismiss_method",
    ["escape", "backdrop", "close_button", "shortcut"],
)
def test_live_touch_dismissal_paths_clear_visual_qa_once(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    dismiss_method: str,
) -> None:
    """Escape, backdrop click, close button, and Ctrl+Alt+Shift+0 each clear Visual QA once."""
    with browser_page(1440, 900) as page:
        clear_payloads: list[Any] = []

        def _track_clear(route: Any) -> None:
            clear_payloads.append(route.request.post_data_json)
            route.continue_()

        page.route("**/api/qa/visual/clear", _track_clear)

        _open_qa_cockpit(page, live_server_url)
        _seed_visual_qa(page, live_server_url, TARGET_SERIAL)
        _open_live_touch_modal(page, TARGET_SERIAL)

        with page.expect_response(
            lambda r: r.url.endswith("/api/qa/visual/clear") and r.request.method == "POST"
        ) as clear_resp_info:
            if dismiss_method == "escape":
                page.keyboard.press("Escape")
            elif dismiss_method == "backdrop":
                box = page.locator("#liveTouchModal").bounding_box()
                assert box is not None
                click_x = max(2.0, box["x"] / 2.0)
                click_y = max(2.0, box["y"] + 20.0)
                page.mouse.click(click_x, click_y)
            elif dismiss_method == "close_button":
                page.click("#btnCloseLiveTouch")
            elif dismiss_method == "shortcut":
                page.keyboard.press("Control+Alt+Shift+Digit0")
            else:
                raise AssertionError(f"Unsupported dismiss_method: {dismiss_method}")

        assert clear_resp_info.value.status == 200

        page.wait_for_function(
            """(targetSerial) => {
                const modal = document.getElementById('liveTouchModal');
                if (modal && modal.open) return false;
                const card = document.querySelector(`.device-card[data-serial="${targetSerial}"]`);
                if (!card) return false;
                const qaPill = Array.from(card.querySelectorAll('.metric-pill')).find((pill) => {
                    const key = pill.querySelector('.metric-pill__k');
                    return key && key.textContent?.trim() === 'QA';
                });
                const qaText = qaPill?.querySelector('.metric-pill__v')?.textContent?.trim();
                return qaText === '0' && card.querySelectorAll('.qa-bbox').length === 0;
            }""",
            arg=TARGET_SERIAL,
            timeout=5_000,
        )
        _flush_animation_frames(page)

        assert clear_payloads == [{"serial": TARGET_SERIAL}], (
            f"Expected exactly 1 clear request for {dismiss_method}, got {clear_payloads}"
        )

        card_state = _read_card_qa_state(page, TARGET_SERIAL)
        assert card_state is not None
        assert "(QA)" not in card_state["ariaLabel"], card_state
        assert "status-warn" not in card_state["statusClass"], card_state
        assert card_state["qaText"] == "0", card_state
        assert "is-warn" not in card_state["qaClass"] and "is-fail" not in card_state["qaClass"], (
            card_state
        )
        assert card_state["bboxCount"] == 0, card_state
        assert _fetch_backend_qa_issues(page, live_server_url, TARGET_SERIAL) == []


def test_live_touch_popover_escape_preserves_visual_qa_state(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Pressing Escape with a Live Touch popover open closes only the popover, not Visual QA."""
    with browser_page(1440, 900) as page:
        clear_payloads: list[Any] = []

        def _track_clear(route: Any) -> None:
            clear_payloads.append(route.request.post_data_json)
            route.continue_()

        page.route("**/api/qa/visual/clear", _track_clear)

        _open_qa_cockpit(page, live_server_url)
        _seed_visual_qa(page, live_server_url, TARGET_SERIAL)
        _open_live_touch_modal(page, TARGET_SERIAL)

        # Open a Live Touch popover and press Escape once.
        page.click('#liveTouchModal [data-lt-popover="text"]')
        popover = page.locator('#liveTouchModal [data-lt-popover-panel="text"]')
        popover.wait_for(state="visible", timeout=5_000)

        page.keyboard.press("Escape")
        popover.wait_for(state="hidden", timeout=5_000)
        _flush_animation_frames(page)

        # Modal remains open and no Visual QA cleanup request was dispatched.
        assert page.locator("#liveTouchModal[open]").count() == 1
        assert clear_payloads == []
        assert len(_fetch_backend_qa_issues(page, live_server_url, TARGET_SERIAL)) >= 1

        # Pressing Escape again closes the modal and clears Visual QA exactly once.
        with page.expect_response(
            lambda r: r.url.endswith("/api/qa/visual/clear") and r.request.method == "POST"
        ) as clear_resp_info:
            page.keyboard.press("Escape")
        assert clear_resp_info.value.status == 200

        page.wait_for_function(
            "() => !document.getElementById('liveTouchModal')?.open",
            timeout=5_000,
        )
        _flush_animation_frames(page)

        assert clear_payloads == [{"serial": TARGET_SERIAL}]
        assert _fetch_backend_qa_issues(page, live_server_url, TARGET_SERIAL) == []
