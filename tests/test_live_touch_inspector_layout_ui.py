"""Playwright regression tests for Inspector Live Touch responsive layout."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from backend.core.models import DeviceFormFactor
from tests.conftest import BrowserPageFactory
from tests.helpers import make_solid_png, run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]

_ACTION_BUTTON_IDS = (
    "#btnOpenFullscreenTouch",
    "#btnRefreshTouchShot",
    "#btnTestSoftKbd",
    "#btnOpenNotifications",
)
_MODE_BUTTON_SELECTORS = (
    '.touch-stage__controls [data-stream="webcodecs"]',
    '.touch-stage__controls [data-stream="webrtc"]',
)


def _expect(target: Any) -> Any:
    return pytest.importorskip("playwright.sync_api").expect(target)


def _configure_portrait_and_landscape_devices(
    handle: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, str]:
    """Configure deterministic 1200x2670 portrait phone and 3008x1880 landscape tablet."""
    driver = handle.app.state.runtime.fleet.driver
    portrait_serial = "mock-android-01"
    landscape_serial = "mock-ipad-01"

    portrait = driver._devices[portrait_serial]
    portrait.name = "Portrait Phone (Mock)"
    portrait.viewport = "1200x2670 · 3x"
    portrait.width = 1200
    portrait.height = 2670
    portrait.form_factor = DeviceFormFactor.PHONE

    landscape = driver._devices[landscape_serial]
    landscape.name = "Landscape Tablet (Mock)"
    landscape.viewport = "3008x1880 · 2x"
    landscape.width = 3008
    landscape.height = 1880
    landscape.form_factor = DeviceFormFactor.TABLET

    portrait_png = make_solid_png((24, 38, 64), width=240, height=534)
    landscape_png = make_solid_png((28, 46, 74), width=480, height=300)
    orig_take_screenshot = driver.take_screenshot

    async def _take_aspect_screenshot(serial: str) -> bytes:
        if serial == portrait_serial:
            return portrait_png
        if serial == landscape_serial:
            return landscape_png
        return await orig_take_screenshot(serial)

    monkeypatch.setattr(driver, "take_screenshot", _take_aspect_screenshot)
    return portrait_serial, landscape_serial


def _measure_live_touch_layout(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """({ actionSelectors, modeSelectors }) => {
            const drawer = document.getElementById('inspectorDrawer');
            const body = document.getElementById('inspectorBody');
            const stage = document.querySelector('.touch-stage');
            const img = document.getElementById('touchStageImg');
            const controls = document.querySelector('.touch-stage__controls');
            const hint = document.getElementById('touchHint');
            if (!drawer || !body || !stage || !img || !controls || !hint) {
                return null;
            }
            const drawerRect = drawer.getBoundingClientRect();
            const bodyRect = body.getBoundingClientRect();
            const stageRect = stage.getBoundingClientRect();
            const imgRect = img.getBoundingClientRect();
            const controlsRect = controls.getBoundingClientRect();
            const stageStyle = getComputedStyle(stage);

            const readBoxes = (selectors) => selectors.map((sel) => {
                const el = document.querySelector(sel);
                if (!el) return { selector: sel, missing: true };
                const r = el.getBoundingClientRect();
                return {
                    selector: sel,
                    missing: false,
                    left: r.left,
                    right: r.right,
                    top: r.top,
                    bottom: r.bottom,
                    width: r.width,
                    height: r.height,
                };
            });

            return {
                orientation: stage.dataset.orientation || '',
                flexDirection: stageStyle.flexDirection,
                drawerOverflow: drawer.scrollWidth - drawer.clientWidth,
                bodyOverflow: body.scrollWidth - body.clientWidth,
                stageOverflow: stage.scrollWidth - stage.clientWidth,
                drawerRect: {
                    left: drawerRect.left,
                    right: drawerRect.right,
                    width: drawerRect.width,
                },
                bodyRect: {
                    left: bodyRect.left,
                    right: bodyRect.right,
                    width: bodyRect.width,
                },
                stageRect: {
                    left: stageRect.left,
                    right: stageRect.right,
                    width: stageRect.width,
                },
                imgRect: {
                    left: imgRect.left,
                    right: imgRect.right,
                    top: imgRect.top,
                    bottom: imgRect.bottom,
                    width: imgRect.width,
                    height: imgRect.height,
                },
                controlsRect: {
                    left: controlsRect.left,
                    right: controlsRect.right,
                    top: controlsRect.top,
                    bottom: controlsRect.bottom,
                    width: controlsRect.width,
                    height: controlsRect.height,
                },
                hintText: hint.textContent || '',
                actions: readBoxes(actionSelectors),
                modes: readBoxes(modeSelectors),
            };
        }""",
        {
            "actionSelectors": list(_ACTION_BUTTON_IDS),
            "modeSelectors": list(_MODE_BUTTON_SELECTORS),
        },
    )


def _assert_zero_overflow_and_bounds(metrics: dict[str, Any], *, label: str) -> None:
    assert metrics is not None, f"{label}: Live Touch layout elements missing"
    assert metrics["drawerOverflow"] <= 0, f"{label}: inspectorDrawer overflow {metrics}"
    assert metrics["bodyOverflow"] <= 0, f"{label}: inspectorBody overflow {metrics}"
    assert metrics["stageOverflow"] <= 0, f"{label}: touch-stage overflow {metrics}"

    body_left = metrics["bodyRect"]["left"]
    body_right = metrics["bodyRect"]["right"]

    assert metrics["imgRect"]["left"] >= body_left - 1, f"{label}: img clips left {metrics}"
    assert metrics["imgRect"]["right"] <= body_right + 1, f"{label}: img clips right {metrics}"
    assert metrics["controlsRect"]["left"] >= body_left - 1, (
        f"{label}: controls clip left {metrics}"
    )
    assert metrics["controlsRect"]["right"] <= body_right + 1, (
        f"{label}: controls clip right {metrics}"
    )

    for btn in (*metrics["actions"], *metrics["modes"]):
        assert not btn["missing"], f"{label}: missing button {btn['selector']}"
        assert btn["width"] > 0 and btn["height"] > 0, f"{label}: hidden button {btn}"
        assert btn["left"] >= body_left - 1, f"{label}: {btn['selector']} clips left {btn}"
        assert btn["right"] <= body_right + 1, f"{label}: {btn['selector']} clips right {btn}"

    action_heights = {btn["selector"]: btn["height"] for btn in metrics["actions"]}
    notify_height = action_heights["#btnOpenNotifications"]
    for sel, height in action_heights.items():
        assert abs(height - notify_height) <= 4.0, (
            f"{label}: .notify-trigger-btn height ({notify_height}) "
            f"misaligned with {sel} ({height})"
        )

    assert "左の" not in metrics["hintText"], f"{label}: directional hint text remained"
    assert "端末画面をクリックすると" in metrics["hintText"], f"{label}: missing neutral hint text"


def test_inspector_live_touch_portrait_and_landscape_zero_overflow(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Portrait stays side-by-side; landscape stacks vertically with zero overflow or clipping."""
    with run_mock_server(tmp_path) as handle:
        portrait_serial, landscape_serial = _configure_portrait_and_landscape_devices(
            handle, monkeypatch
        )

        for vp_w, vp_h in ((1280, 800), (1440, 900)):
            with browser_page(vp_w, vp_h) as page:
                page.goto(handle.url, wait_until="networkidle")
                _expect(
                    page.locator(f'.device-card[data-serial="{portrait_serial}"]')
                ).to_be_visible()

                # Ensure Live Touch panel is open and portrait image has loaded
                page.click('[data-tab="live-touch"]')
                _expect(page.locator("#touchStageImg")).to_be_visible()
                page.wait_for_function(
                    """(serial) => {
                        const img = document.getElementById('touchStageImg');
                        return Boolean(
                            img &&
                            img.dataset.previewSerial === serial &&
                            img.complete &&
                            img.naturalWidth > 0
                        );
                    }""",
                    arg=portrait_serial,
                )

                portrait_metrics = _measure_live_touch_layout(page)
                _assert_zero_overflow_and_bounds(
                    portrait_metrics, label=f"portrait@{vp_w}x{vp_h}"
                )
                assert portrait_metrics["orientation"] == "portrait"
                assert portrait_metrics["flexDirection"] == "row"
                assert (
                    portrait_metrics["controlsRect"]["left"]
                    >= portrait_metrics["imgRect"]["right"] - 1
                ), f"portrait@{vp_w}x{vp_h}: expected side-by-side controls {portrait_metrics}"

                # Select the 3008x1880 landscape tablet
                page.click(f'.device-card[data-serial="{landscape_serial}"]')
                page.wait_for_function(
                    """(serial) => {
                        const img = document.getElementById('touchStageImg');
                        return Boolean(
                            img &&
                            img.dataset.previewSerial === serial &&
                            img.complete &&
                            img.naturalWidth > img.naturalHeight
                        );
                    }""",
                    arg=landscape_serial,
                )

                landscape_metrics = _measure_live_touch_layout(page)
                _assert_zero_overflow_and_bounds(
                    landscape_metrics, label=f"landscape@{vp_w}x{vp_h}"
                )
                assert landscape_metrics["orientation"] == "landscape"
                assert landscape_metrics["flexDirection"] == "column"
                assert (
                    landscape_metrics["controlsRect"]["top"]
                    >= landscape_metrics["imgRect"]["bottom"] - 1
                ), (
                    f"landscape@{vp_w}x{vp_h}: expected controls stacked below preview "
                    f"{landscape_metrics}"
                )


def test_inspector_live_touch_narrow_container_zero_overflow(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narrow mobile viewports keep both portrait and landscape Live Touch panels overflow-free."""
    with run_mock_server(tmp_path) as handle:
        portrait_serial, landscape_serial = _configure_portrait_and_landscape_devices(
            handle, monkeypatch
        )

        with browser_page(360, 800, has_touch=True) as page:
            page.goto(handle.url, wait_until="networkidle")
            _expect(
                page.locator(f'.device-card[data-serial="{landscape_serial}"]')
            ).to_be_visible()

            if page.locator("#inspectorDrawer.is-collapsed").count() > 0:
                page.click("#btnToggleDrawer")

            page.click('[data-tab="live-touch"]')
            page.wait_for_function(
                """(serial) => {
                    const img = document.getElementById('touchStageImg');
                    return Boolean(
                        img &&
                        img.dataset.previewSerial === serial &&
                        img.complete &&
                        img.naturalWidth > 0
                    );
                }""",
                arg=portrait_serial,
            )
            portrait_metrics = _measure_live_touch_layout(page)
            _assert_zero_overflow_and_bounds(portrait_metrics, label="portrait@360x800")

            page.click(f'.device-card[data-serial="{landscape_serial}"]')
            page.wait_for_function(
                """(serial) => {
                    const img = document.getElementById('touchStageImg');
                    return Boolean(
                        img &&
                        img.dataset.previewSerial === serial &&
                        img.complete &&
                        img.naturalWidth > img.naturalHeight
                    );
                }""",
                arg=landscape_serial,
            )
            landscape_metrics = _measure_live_touch_layout(page)
            _assert_zero_overflow_and_bounds(landscape_metrics, label="landscape@360x800")
            assert landscape_metrics["orientation"] == "landscape"
            assert landscape_metrics["flexDirection"] == "column"
