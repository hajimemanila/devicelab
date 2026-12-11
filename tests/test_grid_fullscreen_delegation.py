"""Playwright regression tests for delegated grid fullscreen and card click handling."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

pytestmark = pytest.mark.ui


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def live_server_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Start the FastAPI app with MockFleetDriver on an ephemeral 127.0.0.1 port."""
    prev_driver = os.environ.get("DEVICELAB_DRIVER")
    os.environ["DEVICELAB_DRIVER"] = "mock"
    audit_dir: Path = tmp_path_factory.mktemp("grid_delegation_audits")

    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=audit_dir)
    port = _find_free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        loop="asyncio",
        http="h11",
    )
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            thread.join(timeout=2.0)
            raise RuntimeError("Timed out waiting for DeviceLab test server to start")
        time.sleep(0.05)

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=2.0)
        if prev_driver is None:
            os.environ.pop("DEVICELAB_DRIVER", None)
        else:
            os.environ["DEVICELAB_DRIVER"] = prev_driver


_INSTRUMENT_SCRIPT = """
window.__fullscreenListenerAdds = 0;
window.__gridCardClickListenerAdds = 0;
window.__iframeSrcSets = [];

const origAddEventListener = EventTarget.prototype.addEventListener;
EventTarget.prototype.addEventListener = function(type, listener, options) {
    if (type === 'click' && this instanceof Element) {
        if (this.classList && this.classList.contains('btn-open-fullscreen')) {
            window.__fullscreenListenerAdds += 1;
        }
        if (this.classList && this.classList.contains('device-card')) {
            window.__gridCardClickListenerAdds += 1;
        }
    }
    return origAddEventListener.call(this, type, listener, options);
};

const iframeSrcDesc = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, 'src');
Object.defineProperty(HTMLIFrameElement.prototype, 'src', {
    get() {
        return iframeSrcDesc.get.call(this);
    },
    set(value) {
        if (this.id === 'liveTouchIframe') {
            window.__iframeSrcSets.push(String(value));
        }
        return iframeSrcDesc.set.call(this, value);
    },
    configurable: true,
    enumerable: true,
});
"""


def test_grid_fullscreen_click_delegation_no_listener_leak(live_server_url: str) -> None:
    """Verify 5 Grid renders + 20 Compare refreshes attach 0 fullscreen listeners."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.add_init_script(_INSTRUMENT_SCRIPT)
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Pause live monitor so periodic screenshot ticks do not add noise
            page.click("#btnLiveMonitor")

            # Confirm initial selected device is card 0
            first_serial = page.locator(".device-card").nth(0).get_attribute("data-serial")
            second_serial = page.locator(".device-card").nth(1).get_attribute("data-serial")
            assert first_serial and second_serial and first_serial != second_serial
            assert first_serial in (page.locator("#inspectorDeviceMeta").text_content() or "")

            # Zero per-button fullscreen or per-card click listeners attached at init
            assert page.evaluate("window.__fullscreenListenerAdds") == 0
            assert page.evaluate("window.__gridCardClickListenerAdds") == 0

            # Run 5 Grid renders (clicking the selected card triggers renderAll + renderGrid)
            for _ in range(5):
                page.click(f'.device-card[data-serial="{first_serial}"]')

            assert page.evaluate("window.__fullscreenListenerAdds") == 0
            assert page.evaluate("window.__gridCardClickListenerAdds") == 0

            # Switch to Compare view and trigger 20 Compare refreshes
            page.click('[data-view="compare"]')
            page.wait_for_selector(".compare-slot", timeout=5_000)
            for _ in range(20):
                page.click('[data-view="compare"]')

            assert page.evaluate("window.__fullscreenListenerAdds") == 0
            assert page.evaluate("window.__gridCardClickListenerAdds") == 0

            # Click a non-selected device's .btn-open-fullscreen after 20 Compare refreshes
            # (simulating the hidden grid button that previously accumulated 22 listeners)
            page.evaluate("window.__iframeSrcSets = []")
            page.evaluate(
                """(serial) => {
                    const btn = document.querySelector(
                        `#gridView .btn-open-fullscreen[data-fullscreen-serial="${serial}"]`
                    );
                    btn.click();
                }""",
                second_serial,
            )

            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
            src_sets = page.evaluate("window.__iframeSrcSets")
            assert len(src_sets) == 1
            assert f"device={second_serial}" in src_sets[0]

            # Selected device must remain unchanged (clicking fullscreen must not select card)
            assert first_serial in (page.locator("#inspectorDeviceMeta").text_content() or "")
            assert (
                page.locator(".device-card.is-selected").get_attribute("data-serial")
                == first_serial
            )

            # Close modal and verify clicking visible .btn-open-fullscreen in Grid view also works
            page.click("#btnCloseLiveTouch")
            page.click('[data-view="grid"]')
            page.wait_for_selector("#gridView:not([hidden])", timeout=5_000)
            assert page.evaluate("window.__fullscreenListenerAdds") == 0

            page.evaluate("window.__iframeSrcSets = []")
            page.click(f'#gridView .btn-open-fullscreen[data-fullscreen-serial="{second_serial}"]')
            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
            src_sets_grid = page.evaluate("window.__iframeSrcSets")
            assert len(src_sets_grid) == 1
            assert f"device={second_serial}" in src_sets_grid[0]
            assert first_serial in (page.locator("#inspectorDeviceMeta").text_content() or "")
        finally:
            if page is not None:
                page.close()
            browser.close()


def test_grid_card_selection_keyboard_and_inspector_live_touch(live_server_url: str) -> None:
    """Verify card click selection, Enter/Space keyboard selection, and inspector Live Touch."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.add_init_script(_INSTRUMENT_SCRIPT)
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Pause live monitor so periodic screenshot ticks do not add noise
            page.click("#btnLiveMonitor")

            # Track #gridView innerHTML replacements so async ensureInspection()
            # re-renders finish before the next card focus() + press() sequence.
            page.evaluate(
                """() => {
                    window.__gridRenderCount = 0;
                    const grid = document.getElementById('gridView');
                    new MutationObserver((records) => {
                        window.__gridRenderCount += records.length;
                    }).observe(grid, { childList: true });
                }"""
            )

            cards = page.locator(".device-card")
            serial_0 = cards.nth(0).get_attribute("data-serial")
            serial_1 = cards.nth(1).get_attribute("data-serial")
            serial_2 = cards.nth(2).get_attribute("data-serial")
            assert serial_0 and serial_1 and serial_2

            # Click card 1 selects device 1 via delegated click handler
            before_renders = page.evaluate("window.__gridRenderCount")
            with page.expect_response(
                lambda r: f"/api/devices/{serial_1}/inspect" in r.url and r.ok,
                timeout=10_000,
            ):
                page.click(f'.device-card[data-serial="{serial_1}"] .device-name')
            page.wait_for_function(
                "(expected) => window.__gridRenderCount >= expected",
                arg=before_renders + 2,
                timeout=5_000,
            )
            assert serial_1 in (page.locator("#inspectorDeviceMeta").text_content() or "")
            assert (
                page.locator(".device-card.is-selected").get_attribute("data-serial") == serial_1
            )

            # Keyboard Enter on card 2 selects device 2
            before_renders = page.evaluate("window.__gridRenderCount")
            card_2 = page.locator(f'.device-card[data-serial="{serial_2}"]')
            with page.expect_response(
                lambda r: f"/api/devices/{serial_2}/inspect" in r.url and r.ok,
                timeout=10_000,
            ):
                card_2.focus()
                card_2.press("Enter")
            page.wait_for_function(
                "(expected) => window.__gridRenderCount >= expected",
                arg=before_renders + 2,
                timeout=5_000,
            )
            assert serial_2 in (page.locator("#inspectorDeviceMeta").text_content() or "")
            assert (
                page.locator(".device-card.is-selected").get_attribute("data-serial") == serial_2
            )

            # Keyboard Space on card 0 selects device 0
            card_0 = page.locator(f'.device-card[data-serial="{serial_0}"]')
            card_0.focus()
            card_0.press("Space")
            assert serial_0 in (page.locator("#inspectorDeviceMeta").text_content() or "")
            assert (
                page.locator(".device-card.is-selected").get_attribute("data-serial") == serial_0
            )

            # Inspector Live Touch fullscreen button still opens modal once for selected device
            page.click('[data-tab="live-touch"]')
            page.wait_for_selector("#btnOpenFullscreenTouch", timeout=5_000)
            page.evaluate("window.__iframeSrcSets = []")
            page.click("#btnOpenFullscreenTouch")
            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
            src_sets = page.evaluate("window.__iframeSrcSets")
            assert len(src_sets) == 1
            assert f"device={serial_0}" in src_sets[0]
        finally:
            if page is not None:
                page.close()
            browser.close()
