"""Playwright regression tests for iOS WDA viewport coordinate, pointer, and wheel guards."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
from PIL import Image

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _make_png_bytes(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(30, 41, 59)).save(buf, format="PNG")
    return buf.getvalue()


_WIDE_PNG_BYTES = _make_png_bytes(200, 100)


def _open_ios_live_touch(page: Any, url: str) -> None:
    page.goto(url, wait_until="networkidle")
    page.wait_for_selector('.device-card[data-serial="mock-ios-01"]', timeout=10_000)
    page.click("#btnLiveMonitor")
    page.click('.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen')
    page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)


def _route_wda_common(
    page: Any,
    *,
    mjpeg_status: int = 200,
    mjpeg_body: bytes = _WIDE_PNG_BYTES,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    taps: list[dict[str, Any]] = []
    swipes: list[dict[str, Any]] = []

    page.route(
        "**/api/devices/mock-ios-01/wda/status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "serial": "mock-ios-01",
                    "ready": True,
                    "windowSize": {"width": 393, "height": 852},
                }
            ),
        ),
    )

    if mjpeg_status == 200:
        page.route(
            "**/api/devices/mock-ios-01/wda/mjpeg*",
            lambda route: route.fulfill(
                status=200,
                content_type="image/png",
                body=mjpeg_body,
            ),
        )
    else:
        page.route(
            "**/api/devices/mock-ios-01/wda/mjpeg*",
            lambda route: route.fulfill(
                status=mjpeg_status,
                content_type="application/json",
                body=json.dumps({"detail": "WDA MJPEG unavailable"}),
            ),
        )

    def _record_tap(route: Any) -> None:
        taps.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

    def _record_swipe(route: Any) -> None:
        swipes.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

    page.route("**/api/devices/mock-ios-01/wda/tap", _record_tap)
    page.route("**/api/devices/mock-ios-01/wda/swipe", _record_swipe)
    return taps, swipes


def _get_wda_draw_metrics(page: Any) -> dict[str, float]:
    return page.evaluate(
        """() => {
          const img = document.getElementById('liveTouchWdaImg');
          const r = img.getBoundingClientRect();
          const natW = img.naturalWidth;
          const natH = img.naturalHeight;
          const imgAspect = natW / natH;
          const boxAspect = r.width / r.height;
          let drawLeft = r.left;
          let drawTop = r.top;
          let drawWidth = r.width;
          let drawHeight = r.height;
          if (boxAspect > imgAspect) {
            drawHeight = r.height;
            drawWidth = drawHeight * imgAspect;
            drawLeft = r.left + (r.width - drawWidth) / 2;
          } else {
            drawWidth = r.width;
            drawHeight = drawWidth / imgAspect;
            drawTop = r.top + (r.height - drawHeight) / 2;
          }
          return {
            rectLeft: r.left,
            rectTop: r.top,
            rectWidth: r.width,
            rectHeight: r.height,
            drawLeft,
            drawTop,
            drawWidth,
            drawHeight,
            natW,
            natH,
          };
        }"""
    )


def _wait_for_wda_img_loaded(page: Any) -> dict[str, float]:
    page.wait_for_selector("#liveTouchWdaImg", state="visible", timeout=5_000)
    page.wait_for_function(
        "() => {"
        " const img = document.getElementById('liveTouchWdaImg');"
        " return Boolean(img && img.naturalWidth > 0 && img.naturalHeight > 0);"
        "}",
        timeout=5_000,
    )
    return _get_wda_draw_metrics(page)


def test_wda_preload_clicks_and_wheel_ignored(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Clicks and wheel events before the first MJPEG frame loads dispatch zero WDA requests."""
    with browser_page(1440, 900) as page:
        taps, swipes = _route_wda_common(page, mjpeg_status=503)
        _open_ios_live_touch(page, live_server_url)
        page.wait_for_selector("#liveTouchWdaImg", state="visible", timeout=5_000)
        page.wait_for_selector("#liveTouchWdaReconnectBanner", state="visible", timeout=5_000)

        rect = page.evaluate(
            """() => {
              const img = document.getElementById('liveTouchWdaImg');
              const r = img.getBoundingClientRect();
              return {
                cx: r.left + r.width / 2,
                cy: r.top + r.height / 2,
                natW: img.naturalWidth,
                natH: img.naturalHeight,
              };
            }"""
        )
        assert rect["natW"] == 0
        assert rect["natH"] == 0

        page.mouse.click(rect["cx"], rect["cy"])
        wheel_prevented = page.evaluate(
            """({ cx, cy }) => {
              const img = document.getElementById('liveTouchWdaImg');
              const ev = new WheelEvent('wheel', {
                clientX: cx,
                clientY: cy,
                deltaY: 240,
                bubbles: true,
                cancelable: true,
              });
              img.dispatchEvent(ev);
              return ev.defaultPrevented;
            }""",
            {"cx": rect["cx"], "cy": rect["cy"]},
        )
        assert wheel_prevented is False

        page.wait_for_timeout(250)
        assert taps == []
        assert swipes == []


def test_wda_letterbox_clicks_and_wheel_ignored_but_drag_to_letterbox_clamps(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Letterbox clicks/wheels are ignored, while frame taps and drag-to-letterbox swipes work."""
    with browser_page(1440, 900) as page:
        taps, swipes = _route_wda_common(page)
        _open_ios_live_touch(page, live_server_url)
        m = _wait_for_wda_img_loaded(page)

        # Wide 200x100 frame in a portrait WDA container leaves top/bottom letterbox margins.
        assert m["drawTop"] - m["rectTop"] >= 15
        letterbox_x = m["rectLeft"] + m["rectWidth"] / 2
        letterbox_y = m["rectTop"] + 4
        center_x = m["drawLeft"] + m["drawWidth"] / 2
        center_y = m["drawTop"] + m["drawHeight"] / 2

        # 1. Letterbox click sends zero /wda/tap requests.
        page.mouse.click(letterbox_x, letterbox_y)
        page.wait_for_timeout(150)
        assert taps == []

        # 2. Letterbox wheel does not call preventDefault() and sends zero /wda/swipe requests.
        wheel_prevented = page.evaluate(
            """({ x, y }) => {
              const img = document.getElementById('liveTouchWdaImg');
              const ev = new WheelEvent('wheel', {
                clientX: x,
                clientY: y,
                deltaY: 240,
                bubbles: true,
                cancelable: true,
              });
              img.dispatchEvent(ev);
              return ev.defaultPrevented;
            }""",
            {"x": letterbox_x, "y": letterbox_y},
        )
        assert wheel_prevented is False
        page.wait_for_timeout(220)
        assert swipes == []

        # 3. Center-frame click dispatches /wda/tap near (0.5, 0.5).
        with page.expect_response("**/api/devices/mock-ios-01/wda/tap"):
            page.mouse.click(center_x, center_y)
        assert len(taps) == 1
        assert 0.45 <= taps[0]["x"] <= 0.55
        assert 0.45 <= taps[0]["y"] <= 0.55

        # 4. Drag starting inside the frame and releasing over top letterbox clamps to y=0.
        with page.expect_response("**/api/devices/mock-ios-01/wda/swipe"):
            page.mouse.move(center_x, center_y)
            page.mouse.down()
            page.mouse.move(letterbox_x, letterbox_y, steps=5)
            page.mouse.up()
        assert len(swipes) == 1
        assert 0.45 <= swipes[0]["from_y"] <= 0.55
        assert swipes[0]["to_y"] == 0.0
        assert 0.0 <= swipes[0]["to_x"] <= 1.0


def test_wda_popover_dismiss_click_and_wheel_do_not_dispatch_wda_input(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Clicking #liveTouchWdaImg closes an open popover without firing /wda/tap or wheel swipes."""
    with browser_page(1440, 900) as page:
        taps, swipes = _route_wda_common(page)
        _open_ios_live_touch(page, live_server_url)
        m = _wait_for_wda_img_loaded(page)

        center_x = m["drawLeft"] + m["drawWidth"] / 2
        center_y = m["drawTop"] + m["drawHeight"] / 2

        # Open shortcuts popover.
        page.click('#liveTouchModal [data-lt-popover="shortcuts"]')
        panel = page.locator('#liveTouchModal [data-lt-popover-panel="shortcuts"]')
        panel.wait_for(state="visible", timeout=5_000)

        # Wheel while popover is open does not preventDefault or queue swipe.
        wheel_prevented = page.evaluate(
            """({ x, y }) => {
              const img = document.getElementById('liveTouchWdaImg');
              const ev = new WheelEvent('wheel', {
                clientX: x,
                clientY: y,
                deltaY: 240,
                bubbles: true,
                cancelable: true,
              });
              img.dispatchEvent(ev);
              return ev.defaultPrevented;
            }""",
            {"x": center_x, "y": center_y},
        )
        assert wheel_prevented is False

        # Clicking the WDA viewport closes the popover without sending /wda/tap.
        page.mouse.click(center_x, center_y)
        panel.wait_for(state="hidden", timeout=5_000)
        page.wait_for_timeout(220)
        assert taps == []
        assert swipes == []

        # Subsequent click (popover closed) dispatches /wda/tap normally.
        with page.expect_response("**/api/devices/mock-ios-01/wda/tap"):
            page.mouse.click(center_x, center_y)
        assert len(taps) == 1


def test_wda_multitouch_and_lostpointercapture_safety(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Secondary pointers do not overwrite activePointer, and lostpointercapture resets cleanly."""
    with browser_page(1440, 900) as page:
        taps, swipes = _route_wda_common(page)
        _open_ios_live_touch(page, live_server_url)
        m = _wait_for_wda_img_loaded(page)

        center_x = m["drawLeft"] + m["drawWidth"] / 2
        center_y = m["drawTop"] + m["drawHeight"] / 2

        page.evaluate(
            """({ cx, cy }) => {
              const img = document.getElementById('liveTouchWdaImg');
              const fire = (type, init) => img.dispatchEvent(new PointerEvent(type, {
                bubbles: true,
                cancelable: true,
                pointerType: 'touch',
                ...init,
              }));
              // Primary touch starts activePointer (id=1).
              fire('pointerdown', { pointerId: 1, isPrimary: true, clientX: cx, clientY: cy });
              // Secondary touch (isPrimary: false) and concurrent primary (id=3) are ignored.
              fire('pointerdown', {
                pointerId: 2, isPrimary: false, clientX: cx + 20, clientY: cy,
              });
              fire('pointerdown', {
                pointerId: 3, isPrimary: true, clientX: cx - 20, clientY: cy,
              });
              fire('pointerup', {
                pointerId: 2, isPrimary: false, clientX: cx + 20, clientY: cy,
              });
              fire('pointerup', {
                pointerId: 3, isPrimary: true, clientX: cx - 20, clientY: cy,
              });
              // Capture lost on primary pointer clears activePointer; stale pointerup is ignored.
              fire('lostpointercapture', { pointerId: 1, isPrimary: true });
              fire('pointerup', { pointerId: 1, isPrimary: true, clientX: cx, clientY: cy });
            }""",
            {"cx": center_x, "cy": center_y},
        )
        page.wait_for_timeout(150)
        assert taps == []
        assert swipes == []

        # Normal tap after lostpointercapture works because activePointer was reset.
        with page.expect_response("**/api/devices/mock-ios-01/wda/tap"):
            page.mouse.click(center_x, center_y)
        assert len(taps) == 1


def test_wda_edge_wheel_swipes_preserve_full_distance_within_safe_bounds(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Wheel swipes near all four frame edges shift origin inward and preserve full travel dist."""
    with browser_page(1440, 900) as page:
        _taps, swipes = _route_wda_common(page)
        _open_ios_live_touch(page, live_server_url)
        m = _wait_for_wda_img_loaded(page)

        # magnitude=240 => dist = 0.18 + (240 / 600) * (0.55 - 0.18) = 0.328
        expected_dist = 0.18 + (240 / 600) * (0.55 - 0.18)
        cases = [
            ("top", 0.5, 0.04, 0, 240, "y", -1),
            ("bottom", 0.5, 0.96, 0, -240, "y", 1),
            ("left", 0.04, 0.5, 240, 0, "x", -1),
            ("right", 0.96, 0.5, -240, 0, "x", 1),
        ]

        for idx, (label, rel_x, rel_y, dx, dy, axis, direction) in enumerate(cases):
            client_x = m["drawLeft"] + m["drawWidth"] * rel_x
            client_y = m["drawTop"] + m["drawHeight"] * rel_y
            with page.expect_response("**/api/devices/mock-ios-01/wda/swipe"):
                wheel_prevented = page.evaluate(
                    """({ x, y, dx, dy }) => {
                      const img = document.getElementById('liveTouchWdaImg');
                      const ev = new WheelEvent('wheel', {
                        clientX: x,
                        clientY: y,
                        deltaX: dx,
                        deltaY: dy,
                        bubbles: true,
                        cancelable: true,
                      });
                      img.dispatchEvent(ev);
                      return ev.defaultPrevented;
                    }""",
                    {"x": client_x, "y": client_y, "dx": dx, "dy": dy},
                )
            assert wheel_prevented is True, f"{label} wheel should call preventDefault"
            assert len(swipes) == idx + 1
            payload = swipes[idx]
            for key in ("from_x", "from_y", "to_x", "to_y"):
                assert 0.08 <= payload[key] <= 0.92, f"{label} {key}={payload[key]} out of bounds"
            delta = payload[f"to_{axis}"] - payload[f"from_{axis}"]
            assert (delta > 0) == (direction > 0), f"{label} wrong swipe direction: {payload}"
            assert abs(abs(delta) - expected_dist) <= 0.01, (
                f"{label} swipe distance truncated: got {abs(delta):.4f}, "
                f"expected {expected_dist:.4f} ({payload})"
            )
