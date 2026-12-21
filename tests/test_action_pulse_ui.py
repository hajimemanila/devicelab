"""Playwright UI tests for Phase 8.2 Batch 2 action_pulse neon-glow overlays."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import open_ios_live_touch, route_ios_wda

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _setup_ws_capture(page: Any) -> list[Any]:
    """Intercept /ws/events so tests can push synthetic action_pulse frames."""
    sockets: list[Any] = []

    def _handle_ws(ws: Any) -> None:
        sockets.append(ws)

    page.route_web_socket("**/ws/events*", _handle_ws)
    return sockets


def _wait_images_decoded(page: Any, serials: list[str]) -> None:
    page.wait_for_function(
        """(list) => list.every((s) => {
            const img = document.querySelector(
                `.device-card[data-serial="${s}"] img[data-preview-serial]`
            );
            return img && img.complete && img.naturalWidth > 0;
        })""",
        arg=serials,
        timeout=10_000,
    )


def _send_pulse(ws: Any, **overrides: Any) -> None:
    payload: dict[str, Any] = {
        "type": "action_pulse",
        "seq": 1,
        "serial": "mock-android-01",
        "kind": "tap",
        "source": "tap_coordinates",
        "x_pct": 50.0,
        "y_pct": 50.0,
        "x2_pct": None,
        "y2_pct": None,
        "duration_ms": 0,
        "ok": True,
        "ts": time.time(),
    }
    payload.update(overrides)
    ws.send(json.dumps({"type": "action_pulse", "payload": payload}))


def test_action_pulse_overview_isolation_variants_cap_and_cleanup(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    android = "mock-android-01"
    ios = "mock-ios-01"
    console_errors: list[str] = []
    page_errors: list[str] = []

    with browser_page(1440, 900) as page:
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        sockets = _setup_ws_capture(page)

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(f'.device-card[data-serial="{android}"]', timeout=10_000)
        _wait_images_decoded(page, [android, ios])
        page.wait_for_function("() => true", timeout=2_000)
        assert len(sockets) >= 1, "expected /ws/events connection"
        ws = sockets[-1]

        # 1. Sibling overlay exists with pointer-events: none and does not touch .card-tap-overlay
        info = page.evaluate(
            """(s) => {
                const sel = `.action-pulse-layer[data-action-pulse-serial="${s}"]`;
                const layer = document.querySelector(sel);
                const tapOverlay = document.querySelector(`[data-card-tap-overlay="${s}"]`);
                const sameParent = Boolean(
                    layer && tapOverlay && layer.parentElement === tapOverlay.parentElement
                );
                const markers = tapOverlay
                    ? tapOverlay.querySelectorAll('.card-tap-marker').length
                    : -1;
                return {
                    hasLayer: Boolean(layer),
                    pointerEvents: layer ? getComputedStyle(layer).pointerEvents : null,
                    sameParent,
                    nestedInTapOverlay: Boolean(tapOverlay && layer && tapOverlay.contains(layer)),
                    tapOverlayMarkers: markers,
                };
            }""",
            android,
        )
        assert info == {
            "hasLayer": True,
            "pointerEvents": "none",
            "sameParent": True,
            "nestedInTapOverlay": False,
            "tapOverlayMarkers": 0,
        }

        # 2. Emit tap, picker, swipe, and error tap -> only target serial renders pulses
        _send_pulse(ws, serial=android, kind="tap", x_pct=40.0, y_pct=60.0, ok=True)
        page.wait_for_selector(
            f'.action-pulse-layer[data-action-pulse-serial="{android}"] .action-pulse-tap',
            state="attached",
            timeout=3_000,
        )
        assert (
            page.locator(
                f'.action-pulse-layer[data-action-pulse-serial="{android}"] .action-pulse-tap__core'
            ).count()
            == 1
        )
        assert (
            page.locator(
                f'.action-pulse-layer[data-action-pulse-serial="{ios}"] .action-pulse-tap'
            ).count()
            == 0
        )

        _send_pulse(ws, serial=android, kind="picker", x_pct=50.0, y_pct=35.0, ok=True)
        page.wait_for_selector(
            f'.action-pulse-layer[data-action-pulse-serial="{android}"] .action-pulse-picker',
            state="attached",
            timeout=3_000,
        )

        _send_pulse(
            ws,
            serial=android,
            kind="swipe",
            x_pct=50.0,
            y_pct=80.0,
            x2_pct=50.0,
            y2_pct=20.0,
            duration_ms=450,
            ok=True,
        )
        page.wait_for_selector(
            f'.action-pulse-layer[data-action-pulse-serial="{android}"] .action-pulse-swipe',
            state="attached",
            timeout=3_000,
        )

        _send_pulse(ws, serial=android, kind="tap", x_pct=25.0, y_pct=25.0, ok=False)
        page.wait_for_selector(
            f'.action-pulse-layer[data-action-pulse-serial="{android}"] .action-pulse-tap.is-error',
            state="attached",
            timeout=3_000,
        )

        # 3. Auto-cleanup after animation / safety timer (~1.5s)
        page.wait_for_function(
            """(s) => {
                const sel = `.action-pulse-layer[data-action-pulse-serial="${s}"]`;
                const layer = document.querySelector(sel);
                return layer && layer.childElementCount === 0;
            }""",
            arg=android,
            timeout=3_000,
        )

        # 4. Rapid burst of 10 pulses caps DOM children at <= 6
        for i in range(10):
            _send_pulse(
                ws, serial=android, kind="tap", x_pct=10.0 + i * 5.0, y_pct=50.0, seq=i + 10
            )
        page.wait_for_selector(
            f'.action-pulse-layer[data-action-pulse-serial="{android}"] .action-pulse-tap',
            state="attached",
            timeout=3_000,
        )
        count = page.evaluate(
            """(s) => {
                const sel = `.action-pulse-layer[data-action-pulse-serial="${s}"]`;
                return document.querySelector(sel).childElementCount;
            }""",
            android,
        )
        assert 1 <= count <= 6, f"expected capped count <= 6, got {count}"

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors


def test_action_pulse_renders_inside_ios_live_touch_with_letterbox_correction(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    ios = "mock-ios-01"
    console_errors: list[str] = []
    page_errors: list[str] = []

    with browser_page(1440, 900) as page:
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        sockets = _setup_ws_capture(page)
        route_ios_wda(page)

        open_ios_live_touch(page, live_server_url)
        page.wait_for_selector("#liveTouchWdaImg", state="visible", timeout=5_000)
        page.wait_for_selector("#liveTouchWdaPulseLayer", state="attached", timeout=5_000)
        assert len(sockets) >= 1
        ws = sockets[-1]

        # Force decoded portrait dimensions inside a wider viewport to test letterbox offset
        page.evaluate(
            """() => {
                const img = document.getElementById('liveTouchWdaImg');
                if (img) {
                    img.dataset.deviceWidth = '390';
                    img.dataset.deviceHeight = '844';
                    img.style.width = '100%';
                    img.style.height = '100%';
                }
            }"""
        )
        _send_pulse(ws, serial=ios, kind="picker", x_pct=25.0, y_pct=50.0, ok=True)
        page.wait_for_selector(
            "#liveTouchWdaPulseLayer .action-pulse-picker", state="attached", timeout=3_000
        )

        pos = page.evaluate(
            """() => {
                const layer = document.getElementById('liveTouchWdaPulseLayer');
                const img = document.getElementById('liveTouchWdaImg');
                const node = layer.querySelector('.action-pulse-picker');
                const imgRect = img.getBoundingClientRect();
                const boxRect = layer.getBoundingClientRect();
                const natW = Number(img.naturalWidth) || Number(img.dataset.deviceWidth) || 0;
                const natH = Number(img.naturalHeight) || Number(img.dataset.deviceHeight) || 0;
                const imgAspect = natW / natH;
                const boxAspect = imgRect.width / imgRect.height;
                let drawLeft = imgRect.left;
                let drawTop = imgRect.top;
                let drawW = imgRect.width;
                let drawH = imgRect.height;
                if (boxAspect > imgAspect) {
                    drawW = drawH * imgAspect;
                    drawLeft = imgRect.left + (imgRect.width - drawW) / 2;
                } else {
                    drawH = drawW / imgAspect;
                    drawTop = imgRect.top + (imgRect.height - drawH) / 2;
                }
                return {
                    pointerEvents: getComputedStyle(layer).pointerEvents,
                    left: parseFloat(node.style.left),
                    top: parseFloat(node.style.top),
                    expectedLeft: (drawLeft - boxRect.left) + 0.25 * drawW,
                    expectedTop: (drawTop - boxRect.top) + 0.50 * drawH,
                };
            }"""
        )
        assert pos["pointerEvents"] == "none"
        assert abs(pos["left"] - pos["expectedLeft"]) <= 2.0, pos
        assert abs(pos["top"] - pos["expectedTop"]) <= 2.0, pos

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
