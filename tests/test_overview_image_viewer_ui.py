"""Playwright UI contract tests for Overview fullscreen image viewer (lightbox)."""

from __future__ import annotations

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import pause_live_monitor

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _card(serial: str) -> str:
    return f'.device-card[data-serial="{serial}"]'


def _expand(serial: str) -> str:
    return f'{_card(serial)} [data-card-expand="{serial}"]'


def test_overview_image_viewer_open_zoom_pan_reset_and_close_paths(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Expand button opens lightbox; wheel zooms, drag pans, dblclick resets, 3 close paths."""
    serial = "mock-android-01"
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_function(
            """(s) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${s}"] img[data-preview-serial]`
                );
                return img?.complete && img.naturalWidth > 0 && img.src.startsWith('blob:');
            }""",
            arg=serial,
            timeout=10_000,
        )

        # Expand button visible in Overview, hidden in QA/Fleet, hidden during Tap aim mode.
        assert page.locator(_expand(serial)).is_visible()
        page.click('[data-mode="qa"]')
        assert not page.locator(_expand(serial)).is_visible()
        page.click('[data-mode="overview"]')
        assert page.locator(_expand(serial)).is_visible()

        page.click(f'[data-card-tap-aim="{serial}"]')
        assert not page.locator(_expand(serial)).is_visible()
        page.keyboard.press("Escape")
        assert page.locator(_expand(serial)).is_visible()

        # Open viewer (does not change selected device).
        page.click(_card("mock-android-02"))
        card_src = page.evaluate(
            """(s) => document.querySelector(
                `.device-card[data-serial="${s}"] img[data-preview-serial]`
            ).src""",
            serial,
        )
        page.click(_expand(serial))
        viewer = page.locator("#imageViewer")
        viewer.wait_for(state="visible", timeout=5_000)
        assert page.get_attribute(_card("mock-android-02"), "aria-current") == "true"
        assert page.evaluate("() => document.getElementById('imageViewerImg').src") == card_src
        assert viewer.get_attribute("data-scale") == "1.00"

        # Wheel zoom increases scale; upper clamp <= 6.00.
        img_box = page.locator("#imageViewerImg").bounding_box()
        assert img_box is not None
        cx = img_box["x"] + img_box["width"] / 2
        cy = img_box["y"] + img_box["height"] / 2
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, -300)
        zoomed_scale = float(viewer.get_attribute("data-scale") or "1")
        assert zoomed_scale > 1.05, zoomed_scale
        for _ in range(20):
            page.mouse.wheel(0, -300)
        assert float(viewer.get_attribute("data-scale") or "0") <= 6.00

        # Drag pans (translate changes).
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 80, cy + 50, steps=4)
        page.mouse.up()
        tx = int(viewer.get_attribute("data-tx") or "0")
        ty = int(viewer.get_attribute("data-ty") or "0")
        assert abs(tx) >= 40 and abs(ty) >= 25, (tx, ty)

        # Double-click resets transform to 1.00x and (0, 0).
        page.dblclick("#imageViewerImg")
        assert viewer.get_attribute("data-scale") == "1.00"
        assert viewer.get_attribute("data-tx") == "0"
        assert viewer.get_attribute("data-ty") == "0"

        # Close path 1: x button.
        page.click("#btnCloseImageViewer")
        assert not viewer.is_visible()

        # Close path 2: backdrop click.
        page.click(_expand(serial))
        viewer.wait_for(state="visible", timeout=5_000)
        page.mouse.click(12, 12)
        assert not viewer.is_visible()

        # Close path 3: Escape key.
        page.click(_expand(serial))
        viewer.wait_for(state="visible", timeout=5_000)
        page.keyboard.press("Escape")
        assert not viewer.is_visible()


def _make_png_bytes(page: object, color: str) -> bytes:
    raw = page.evaluate(  # type: ignore[attr-defined]
        """async (c) => {
            const canvas = document.createElement('canvas');
            canvas.width = 24;
            canvas.height = 24;
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = c;
            ctx.fillRect(0, 0, 24, 24);
            const blob = await new Promise((r) => canvas.toBlob(r, 'image/png'));
            return Array.from(new Uint8Array(await blob.arrayBuffer()));
        }""",
        color,
    )
    return bytes(raw)


def test_overview_image_viewer_pins_snapshot_and_warns_without_image(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Viewer keeps opening snapshot across polls and defers blob revoke until close."""
    serial = "mock-android-01"
    with browser_page(1440, 900) as page:
        page.goto("about:blank")
        frame_1 = _make_png_bytes(page, "#112233")
        frame_2 = _make_png_bytes(page, "#44aa88")
        frame_state = {"bytes": frame_1, "etag": '"v1"'}
        page.route(
            f"**/api/devices/{serial}/screenshot*",
            lambda route: route.fulfill(
                status=200,
                content_type="image/png",
                headers={"ETag": frame_state["etag"]},
                body=frame_state["bytes"],
            ),
        )
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_function(
            """(s) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${s}"] img[data-preview-serial]`
                );
                return img?.complete && img.naturalWidth > 0 && img.src.startsWith('blob:');
            }""",
            arg=serial,
            timeout=10_000,
        )

        # Track revocations.
        page.evaluate(
            """() => {
                window.__revokedUrls = [];
                const origRevoke = URL.revokeObjectURL.bind(URL);
                URL.revokeObjectURL = (url) => {
                    window.__revokedUrls.push(String(url));
                    return origRevoke(url);
                };
            }"""
        )

        pinned_url = page.evaluate(
            """(s) => document.querySelector(
                `.device-card[data-serial="${s}"] img[data-preview-serial]`
            ).src""",
            serial,
        )
        page.click(_expand(serial))
        page.locator("#imageViewer").wait_for(state="visible", timeout=5_000)

        # Trigger a fresh preview poll returning a new frame + ETag.
        frame_state["bytes"] = frame_2
        frame_state["etag"] = '"v2"'
        with page.expect_response(
            lambda r: r.request.method == "GET" and f"/api/devices/{serial}/screenshot" in r.url
        ):
            page.evaluate(
                """() => {
                    const sel = document.getElementById('liveIntervalSelect');
                    if (sel) {
                        sel.value = '1000';
                        sel.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }"""
            )
        page.wait_for_function(
            """([s, oldUrl]) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${s}"] img[data-preview-serial]`
                );
                return img?.src?.startsWith('blob:') && img.src !== oldUrl;
            }""",
            arg=[serial, pinned_url],
            timeout=10_000,
        )

        # Viewer still displays the pinned snapshot and has NOT revoked it while open.
        viewer_src = page.evaluate("() => document.getElementById('imageViewerImg').src")
        revoked_during = page.evaluate("() => window.__revokedUrls")
        assert viewer_src == pinned_url
        assert pinned_url not in revoked_during

        # Closing viewer triggers deferred revocation cleanly.
        page.click("#btnCloseImageViewer")
        page.wait_for_function(
            "(url) => window.__revokedUrls.includes(url)",
            arg=pinned_url,
            timeout=5_000,
        )

        # Warning when no preview image exists.
        pause_live_monitor(page)
        page.evaluate(
            """(s) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${s}"] img[data-preview-serial]`
                );
                if (img) img.removeAttribute('src');
            }""",
            serial,
        )
        page.route(
            f"**/api/devices/{serial}/screenshot*",
            lambda route: route.fulfill(status=503, body="unavailable"),
        )
        page.goto(live_server_url, wait_until="domcontentloaded")
        page.wait_for_selector(_expand(serial), timeout=10_000)
        pause_live_monitor(page)
        page.evaluate(
            """(s) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${s}"] img[data-preview-serial]`
                );
                if (img) img.removeAttribute('src');
            }""",
            serial,
        )
        page.click(_expand(serial))
        assert not page.locator("#imageViewer").is_visible()
        warn = page.locator(".toast.is-warn").last
        warn.wait_for(state="visible", timeout=5_000)
        assert "表示中のプレビュー画像がありません" in warn.inner_text()
