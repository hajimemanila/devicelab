"""Playwright UI contract tests for Overview Tap 5th button and inline crosshair aim mode."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _card(serial: str) -> str:
    return f'.device-card[data-serial="{serial}"]'


def test_overview_five_buttons_aim_save_persist_and_send_tap(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Unset Tap enters aim mode; picking saves to localStorage, shows marker, and sends tap."""
    android = "mock-android-01"
    ios = "mock-ios-01"
    touch_posts: list[tuple[str, dict[str, Any]]] = []

    def _on_request(req: Any) -> None:
        if req.method == "POST" and ("/touch" in req.url or "/wda/tap" in req.url):
            touch_posts.append((req.url, json.loads(req.post_data or "{}")))

    with browser_page(1440, 900) as page:
        page.on("request", _on_request)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card(android), timeout=10_000)

        # Wait for preview images to decode so contained image rect is ready.
        page.wait_for_function(
            """(serials) => serials.every((s) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${s}"] img[data-preview-serial]`
                );
                return img?.complete && img.naturalWidth > 0;
            })""",
            arg=[android, ios],
            timeout=10_000,
        )

        # 1. Exactly 5 quick-action buttons including Tap.
        buttons = page.evaluate(
            """(s) => Array.from(
                document.querySelectorAll(
                    `.device-card[data-serial="${s}"] [data-card-quick-action]`
                )
            ).map((el) => el.textContent.trim())""",
            android,
        )
        assert buttons == ["F5", "PgUp", "PgDn", "Shot", "Tap"]

        # 2. Clicking unset Tap enters aiming mode without calling API.
        page.click(f'{_card(android)} [data-card-quick-action="tap"]')
        assert touch_posts == []
        overlay_cls = page.get_attribute(f'[data-card-tap-overlay="{android}"]', "class") or ""
        assert "is-aiming" in overlay_cls
        assert "クリックして座標を保存" in page.locator(".toast.is-info").last.inner_text()

        # 3. Clicking preview overlay saves normalized coords, shows marker, and exits aim mode.
        box = page.locator(f'[data-card-tap-overlay="{android}"]').bounding_box()
        assert box is not None and box["width"] > 0 and box["height"] > 0
        page.mouse.click(box["x"] + box["width"] * 0.4, box["y"] + box["height"] * 0.6)

        marker = page.locator(f'[data-card-tap-overlay="{android}"] .card-tap-marker')
        marker.wait_for(state="visible", timeout=5_000)
        assert "is-aiming" not in (
            page.get_attribute(f'[data-card-tap-overlay="{android}"]', "class") or ""
        )
        stored = page.evaluate(
            "() => JSON.parse(localStorage.getItem('devicelab.overview.tapTargetBySerial') || '{}')"
        )
        assert android in stored
        assert 0.35 <= stored[android]["xNorm"] <= 0.45, stored
        assert 0.55 <= stored[android]["yNorm"] <= 0.65, stored
        assert "Tap 座標を保存しました" in page.locator(".toast.is-pass").last.inner_text()

        # 4. Reload keeps saved marker and target in localStorage.
        page.reload(wait_until="networkidle")
        page.wait_for_selector(
            f'[data-card-tap-overlay="{android}"] .card-tap-marker', timeout=10_000
        )

        # 5. Clicking configured Tap sends x_pct/y_pct to /api/devices/{serial}/touch.
        with (
            page.expect_response(
                lambda r: r.request.method == "POST"
                and r.url.endswith(f"/api/devices/{android}/touch")
            ) as touch_resp,
            page.expect_response(
                lambda r: r.request.method == "GET"
                and f"/api/devices/{android}/screenshot" in r.url
                and "fresh=1" in r.url
            ) as shot_resp,
        ):
            page.click(f'{_card(android)} [data-card-quick-action="tap"]')
        assert touch_resp.value.status == 200
        assert shot_resp.value.status == 200
        assert len(touch_posts) == 1
        assert 35.0 <= touch_posts[0][1]["x_pct"] <= 45.0
        assert 55.0 <= touch_posts[0][1]["y_pct"] <= 65.0

        # 6. iOS configured Tap sends normalized {x, y} to /wda/tap.
        touch_posts.clear()
        page.route(
            f"**/api/devices/{ios}/wda/tap",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "ok", "x": 100, "y": 200}),
            ),
        )
        page.evaluate(
            """(s) => {
                localStorage.setItem(
                    'devicelab.overview.tapTargetBySerial',
                    JSON.stringify({ [s]: { xNorm: 0.25, yNorm: 0.75 } })
                );
            }""",
            ios,
        )
        page.reload(wait_until="networkidle")
        page.wait_for_selector(f'{_card(ios)} [data-card-quick-action="tap"]', timeout=10_000)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith(f"/api/devices/{ios}/wda/tap")
        ) as wda_resp:
            page.click(f'{_card(ios)} [data-card-quick-action="tap"]')
        assert wda_resp.value.status == 200
        assert touch_posts[0][1] == {"x": 0.25, "y": 0.75}


def test_overview_tap_reaim_triggers_and_escape_cancel(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Right-click, Shift+click, and crosshair icon all toggle aim mode; Escape cancels."""
    android = "mock-android-01"
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card(android), timeout=10_000)

        # Pre-seed a saved target so normal click would tap instead of entering aim mode.
        page.evaluate(
            """(s) => {
                localStorage.setItem(
                    'devicelab.overview.tapTargetBySerial',
                    JSON.stringify({ [s]: { xNorm: 0.5, yNorm: 0.5 } })
                );
            }""",
            android,
        )
        page.reload(wait_until="networkidle")
        page.wait_for_selector(f'{_card(android)} [data-card-quick-action="tap"]', timeout=10_000)

        tap_btn = f'{_card(android)} [data-card-quick-action="tap"]'
        overlay = f'[data-card-tap-overlay="{android}"]'
        aim_btn = f'[data-card-tap-aim="{android}"]'

        # 1. Right-click enters aim mode; Escape cancels.
        page.click(tap_btn, button="right")
        assert "is-aiming" in (page.get_attribute(overlay, "class") or "")
        page.keyboard.press("Escape")
        assert "is-aiming" not in (page.get_attribute(overlay, "class") or "")

        # 2. Shift+click enters aim mode; Escape cancels.
        page.click(tap_btn, modifiers=["Shift"])
        assert "is-aiming" in (page.get_attribute(overlay, "class") or "")
        page.keyboard.press("Escape")
        assert "is-aiming" not in (page.get_attribute(overlay, "class") or "")

        # 3. Crosshair icon toggles aim mode ON and OFF.
        page.click(aim_btn)
        assert "is-aiming" in (page.get_attribute(overlay, "class") or "")
        assert page.get_attribute(aim_btn, "aria-pressed") == "true"
        page.click(aim_btn)
        assert "is-aiming" not in (page.get_attribute(overlay, "class") or "")
        assert page.get_attribute(aim_btn, "aria-pressed") == "false"

        # 4. Out-of-range stored coordinates are safely ignored on load.
        page.evaluate(
            """(s) => {
                localStorage.setItem(
                    'devicelab.overview.tapTargetBySerial',
                    JSON.stringify({ [s]: { xNorm: 1.5, yNorm: -0.2 } })
                );
            }""",
            android,
        )
        page.reload(wait_until="networkidle")
        page.wait_for_selector(tap_btn, timeout=10_000)
        assert page.locator(f"{overlay} .card-tap-marker").count() == 0
        assert page.get_attribute(tap_btn, "data-has-target") == "0"
