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


def _dismiss_live_touch(page: Any, dismiss_method: str) -> None:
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


@pytest.mark.parametrize(
    "dismiss_method",
    ["escape", "backdrop", "close_button", "shortcut"],
)
def test_live_touch_dismissal_without_visual_qa_fires_zero_api_requests(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    dismiss_method: str,
) -> None:
    """Closing Live Touch with 0 active qa_issues fires 0 clear/devices/jobs requests."""
    with browser_page(1440, 900) as page:
        _open_qa_cockpit(page, live_server_url)
        # Ensure clean starting state on backend and UI.
        initial_state = _read_card_qa_state(page, TARGET_SERIAL)
        if initial_state and (initial_state["qaText"] != "0" or initial_state["bboxCount"] > 0):
            with page.expect_response(
                lambda r: r.url.endswith("/api/qa/visual/clear") and r.request.method == "POST"
            ) as clear_resp_info:
                page.click("#btnClearVisualQa")
            assert clear_resp_info.value.status == 200
            page.wait_for_timeout(200)

        card_state = _read_card_qa_state(page, TARGET_SERIAL)
        assert card_state is not None
        assert card_state["qaText"] == "0"
        assert card_state["bboxCount"] == 0

        _open_live_touch_modal(page, TARGET_SERIAL)
        page.wait_for_timeout(150)

        recorded: list[tuple[str, str]] = []

        def _on_request(req: Any) -> None:
            url = req.url
            if url.endswith("/api/qa/visual/clear") and req.method == "POST":
                recorded.append(("POST", "/api/qa/visual/clear"))
            elif url.endswith("/api/devices") and req.method == "GET":
                recorded.append(("GET", "/api/devices"))
            elif url.endswith("/api/jobs") and req.method == "GET":
                recorded.append(("GET", "/api/jobs"))

        page.on("request", _on_request)
        try:
            _dismiss_live_touch(page, dismiss_method)
            page.wait_for_function(
                "() => !document.getElementById('liveTouchModal')?.open",
                timeout=5_000,
            )
            page.wait_for_timeout(400)
            _flush_animation_frames(page)
        finally:
            page.remove_listener("request", _on_request)

        assert recorded == [], (
            f"Expected 0 API requests closing Live Touch ({dismiss_method}) with 0 QA issues, "
            f"got {recorded}"
        )


def test_live_touch_dismissal_with_visual_qa_fires_zero_dashboard_refreshes(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Closing Live Touch with seeded qa_issues fires 1 clear POST and 0 devices/jobs GETs."""
    with browser_page(1440, 900) as page:
        _open_qa_cockpit(page, live_server_url)
        _seed_visual_qa(page, live_server_url, TARGET_SERIAL)
        _open_live_touch_modal(page, TARGET_SERIAL)
        page.wait_for_timeout(150)

        recorded: list[tuple[str, str]] = []

        def _on_request(req: Any) -> None:
            url = req.url
            if url.endswith("/api/qa/visual/clear") and req.method == "POST":
                recorded.append(("POST", "/api/qa/visual/clear"))
            elif url.endswith("/api/devices") and req.method == "GET":
                recorded.append(("GET", "/api/devices"))
            elif url.endswith("/api/jobs") and req.method == "GET":
                recorded.append(("GET", "/api/jobs"))

        page.on("request", _on_request)
        try:
            with page.expect_response(
                lambda r: r.url.endswith("/api/qa/visual/clear") and r.request.method == "POST"
            ) as clear_resp_info:
                page.keyboard.press("Escape")
            assert clear_resp_info.value.status == 200

            page.wait_for_function(
                "() => !document.getElementById('liveTouchModal')?.open",
                timeout=5_000,
            )
            page.wait_for_timeout(400)
            _flush_animation_frames(page)
        finally:
            page.remove_listener("request", _on_request)

        assert recorded == [("POST", "/api/qa/visual/clear")], (
            f"Expected only 1 POST /api/qa/visual/clear and 0 refreshes, got {recorded}"
        )


def test_clear_visual_qa_button_updates_second_client_in_place_without_refresh(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Clicking #btnClearVisualQa updates a second connected client in place with 0 refreshes."""
    with browser_page(1440, 900) as page1:
        assert page1.context.browser is not None
        ctx2 = page1.context.browser.new_context(viewport={"width": 1440, "height": 900})
        page2 = ctx2.new_page()
        try:
            _open_qa_cockpit(page1, live_server_url)
            _open_qa_cockpit(page2, live_server_url)

            _seed_visual_qa(page1, live_server_url, TARGET_SERIAL)

            # Wait for page2 to receive visual_qa_completed and display the seeded issues.
            page2.wait_for_function(
                """(targetSerial) => {
                    const sel = `.device-card[data-serial="${targetSerial}"]`;
                    const card = document.querySelector(sel);
                    if (!card) return false;
                    const pills = Array.from(card.querySelectorAll('.metric-pill'));
                    const qaPill = pills.find((pill) => {
                        const key = pill.querySelector('.metric-pill__k');
                        return key && key.textContent?.trim() === 'QA';
                    });
                    const valEl = qaPill?.querySelector('.metric-pill__v');
                    const qaCount = Number(valEl?.textContent?.trim() || '0');
                    return qaCount > 0 && card.querySelectorAll('.qa-bbox').length > 0;
                }""",
                arg=TARGET_SERIAL,
                timeout=10_000,
            )
            page1.wait_for_timeout(300)
            page2.wait_for_timeout(300)

            recorded_p1: list[tuple[str, str]] = []
            recorded_p2: list[tuple[str, str]] = []

            def _make_tracker(bucket: list[tuple[str, str]]) -> Any:
                def _on_request(req: Any) -> None:
                    url = req.url
                    if url.endswith("/api/qa/visual/clear") and req.method == "POST":
                        bucket.append(("POST", "/api/qa/visual/clear"))
                    elif url.endswith("/api/devices") and req.method == "GET":
                        bucket.append(("GET", "/api/devices"))
                    elif url.endswith("/api/jobs") and req.method == "GET":
                        bucket.append(("GET", "/api/jobs"))

                return _on_request

            tracker_p1 = _make_tracker(recorded_p1)
            tracker_p2 = _make_tracker(recorded_p2)
            page1.on("request", tracker_p1)
            page2.on("request", tracker_p2)
            try:
                with page1.expect_response(
                    lambda r: r.url.endswith("/api/qa/visual/clear") and r.request.method == "POST"
                ) as clear_resp_info:
                    page1.click("#btnClearVisualQa")
                assert clear_resp_info.value.status == 200

                for p in (page1, page2):
                    p.wait_for_function(
                        """(targetSerial) => {
                            const sel = `.device-card[data-serial="${targetSerial}"]`;
                            const card = document.querySelector(sel);
                            if (!card) return false;
                            const pills = Array.from(card.querySelectorAll('.metric-pill'));
                            const qaPill = pills.find((pill) => {
                                const key = pill.querySelector('.metric-pill__k');
                                return key && key.textContent?.trim() === 'QA';
                            });
                            const valEl = qaPill?.querySelector('.metric-pill__v');
                            const qaText = valEl?.textContent?.trim();
                            return qaText === '0' && card.querySelectorAll('.qa-bbox').length === 0;
                        }""",
                        arg=TARGET_SERIAL,
                        timeout=5_000,
                    )

                page1.wait_for_timeout(400)
                page2.wait_for_timeout(400)
                _flush_animation_frames(page1)
                _flush_animation_frames(page2)
            finally:
                page1.remove_listener("request", tracker_p1)
                page2.remove_listener("request", tracker_p2)

            assert recorded_p1 == [("POST", "/api/qa/visual/clear")], (
                f"Expected 1 POST /api/qa/visual/clear and 0 refreshes on page1, got {recorded_p1}"
            )
            assert recorded_p2 == [], (
                f"Expected 0 API requests on page2 (in-place WS update), got {recorded_p2}"
            )

            state_p2 = _read_card_qa_state(page2, TARGET_SERIAL)
            assert state_p2 is not None
            assert state_p2["qaText"] == "0"
            assert state_p2["bboxCount"] == 0
        finally:
            ctx2.close()

