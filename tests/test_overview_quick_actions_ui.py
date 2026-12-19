"""Playwright UI contract tests for Overview card quick actions (F5/PgUp/PgDn/Shot)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _card_selector(serial: str) -> str:
    return f'.device-card[data-serial="{serial}"]'


def _quick_btn_selector(serial: str, action: str) -> str:
    return f'{_card_selector(serial)} [data-card-quick-action="{action}"]'


def test_overview_replaces_qa_metrics_with_quick_actions_and_preserves_other_modes(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Overview hides QA metric pills and shows F5/PgUp/PgDn/Shot; qa/fleet stay unchanged."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card_selector("mock-android-01"), timeout=10_000)

        overview_state = page.evaluate(
            """() => {
                const card = document.querySelector('.device-card[data-serial="mock-android-01"]');
                const iosCard = document.querySelector('.device-card[data-serial="mock-ios-01"]');
                const metrics = card.querySelector('.card-metrics');
                const keys = Array.from(card.querySelectorAll('.metric-pill__k')).map(
                    (el) => el.textContent.trim()
                );
                const actions = Array.from(card.querySelectorAll('[data-card-quick-action]')).map(
                    (el) => ({ action: el.dataset.cardQuickAction, label: el.textContent.trim() })
                );
                const iosF5 = iosCard.querySelector('[data-card-quick-action="f5"]');
                const iosShot = iosCard.querySelector('[data-card-quick-action="shot"]');
                return {
                    hasActionsClass: metrics.classList.contains('card-metrics--overview-actions'),
                    metricKeys: keys,
                    actions,
                    iosF5AriaDisabled: iosF5?.getAttribute('aria-disabled'),
                    iosShotAriaDisabled: iosShot?.getAttribute('aria-disabled'),
                };
            }"""
        )
        assert overview_state["hasActionsClass"] is True
        assert overview_state["metricKeys"] == []
        assert overview_state["actions"] == [
            {"action": "f5", "label": "F5"},
            {"action": "page_up", "label": "PgUp"},
            {"action": "page_down", "label": "PgDn"},
            {"action": "shot", "label": "Shot"},
        ]
        assert overview_state["iosF5AriaDisabled"] == "true"
        assert overview_state["iosShotAriaDisabled"] is None

        # Switching to Web QA mode restores QA metric pills and removes quick actions.
        page.click('[data-mode="qa"]')
        qa_state = page.evaluate(
            """() => {
                const card = document.querySelector('.device-card[data-serial="mock-android-01"]');
                return {
                    keys: Array.from(card.querySelectorAll('.metric-pill__k')).map(
                        (el) => el.textContent.trim()
                    ),
                    quickCount: card.querySelectorAll('[data-card-quick-action]').length,
                };
            }"""
        )
        assert qa_state["quickCount"] == 0
        assert set(["ERR", "QA", "LCP"]).issubset(set(qa_state["keys"]))

        # Switching to Fleet mode shows Job/Layer/Prog/Lock and no quick actions.
        page.click('[data-mode="fleet"]')
        fleet_state = page.evaluate(
            """() => {
                const card = document.querySelector('.device-card[data-serial="mock-android-01"]');
                return {
                    keys: Array.from(card.querySelectorAll('.metric-pill__k')).map(
                        (el) => el.textContent.trim()
                    ),
                    quickCount: card.querySelectorAll('[data-card-quick-action]').length,
                };
            }"""
        )
        assert fleet_state["quickCount"] == 0
        assert fleet_state["keys"] == ["Job", "Layer", "Prog", "Lock"]


def test_overview_quick_actions_send_keyevents_refresh_single_device_and_cooldown(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """F5/PgUp/PgDn send keyevents, refresh only target card, and suppress rapid double-click."""
    android = "mock-android-01"
    ios = "mock-ios-01"
    keyevents: list[tuple[str, str]] = []
    shots: list[tuple[str, dict[str, list[str]]]] = []

    def _on_request(req: Any) -> None:
        url = req.url
        parts = urlsplit(url)
        if req.method == "POST" and parts.path.endswith("/keyevent"):
            serial = parts.path.split("/api/devices/")[1].split("/keyevent")[0]
            body = json.loads(req.post_data or "{}")
            keyevents.append((serial, body.get("keycode", "")))
        elif req.method == "GET" and "/screenshot" in parts.path:
            serial = parts.path.split("/api/devices/")[1].split("/screenshot")[0]
            shots.append((serial, parse_qs(parts.query)))

    with browser_page(1440, 900) as page:
        page.on("request", _on_request)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card_selector(android), timeout=10_000)

        # Ensure initial card previews finish loading before tracking fresh requests.
        page.wait_for_function(
            """(serial) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${serial}"] img[data-preview-serial]`
                );
                return img?.src?.startsWith('blob:');
            }""",
            arg=android,
            timeout=10_000,
        )

        # Select a different device so we verify quick actions stopPropagation.
        page.click(_card_selector("mock-android-02"))
        selected_before = page.get_attribute(_card_selector("mock-android-02"), "aria-current")
        assert selected_before == "true"

        expected_keys = [
            ("f5", "KEYCODE_F5"),
            ("page_up", "KEYCODE_PAGE_UP"),
            ("page_down", "KEYCODE_PAGE_DOWN"),
        ]
        for action, keycode in expected_keys:
            keyevents.clear()
            shots.clear()
            with (
                page.expect_response(
                    lambda r: r.request.method == "POST"
                    and r.url.endswith(f"/api/devices/{android}/keyevent")
                ) as key_resp,
                page.expect_response(
                    lambda r: r.request.method == "GET"
                    and f"/api/devices/{android}/screenshot" in r.url
                    and "fresh=1" in r.url
                ) as shot_resp,
            ):
                page.click(_quick_btn_selector(android, action))

            assert key_resp.value.status == 200
            assert shot_resp.value.status == 200
            assert keyevents == [(android, keycode)]
            assert len(shots) == 1
            assert shots[0][0] == android
            assert shots[0][1].get("fresh") == ["1"]
            assert page.get_attribute(_card_selector("mock-android-02"), "aria-current") == "true"

        # Rapid second click on F5 within cooldown is suppressed.
        keyevents.clear()
        page.click(_quick_btn_selector(android, "f5"))
        assert keyevents == []

        # Shot works on iOS too and isolates the refresh to mock-ios-01.
        shots.clear()
        with page.expect_response(
            lambda r: r.request.method == "GET"
            and f"/api/devices/{ios}/screenshot" in r.url
            and "fresh=1" in r.url
        ) as ios_shot_resp:
            page.click(_quick_btn_selector(ios, "shot"))
        assert ios_shot_resp.value.status == 200
        assert [s for s, _ in shots] == [ios]


def test_overview_quick_actions_surface_unsupported_ios_and_http_501(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Unsupported iOS F5 and backend HTTP 501 both show explicit error/warn toasts."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card_selector("mock-ios-01"), timeout=10_000)

        # Clicking F5 on iOS (missing keyevent capability) warns explicitly without sending POST.
        ios_posts: list[str] = []
        page.on(
            "request",
            lambda r: ios_posts.append(r.url)
            if r.method == "POST" and "/mock-ios-01/keyevent" in r.url
            else None,
        )
        # Playwright treats aria-disabled="true" as disabled; force=True verifies click feedback.
        page.click(_quick_btn_selector("mock-ios-01", "f5"), force=True)
        warn_toast = page.locator(".toast.is-warn").last
        warn_toast.wait_for(state="visible", timeout=5_000)
        toast_text = warn_toast.inner_text()
        assert "非対応" in toast_text, toast_text
        assert ios_posts == []

        # Force backend HTTP 501 on Android F5 and verify explicit failure toast (no pass toast).
        page.route(
            "**/api/devices/mock-android-01/keyevent",
            lambda route: route.fulfill(
                status=501,
                content_type="application/json",
                body=json.dumps(
                    {"detail": "keyevent KEYCODE_F5 is not supported (unsupported_tier2_keyevent)"}
                ),
            ),
        )
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/keyevent")
        ) as resp_info:
            page.click(_quick_btn_selector("mock-android-01", "f5"))
        assert resp_info.value.status == 501

        fail_toast = page.locator(".toast.is-fail").last
        fail_toast.wait_for(state="visible", timeout=5_000)
        fail_text = fail_toast.inner_text()
        assert "送信失敗" in fail_text, fail_text
        assert page.locator(".toast.is-pass").count() == 0
