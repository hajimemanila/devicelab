"""Playwright layout regression tests for the desktop top command bar."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

pytestmark = pytest.mark.ui


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def live_server_url() -> Iterator[str]:
    """Start the FastAPI app with MockFleetDriver on an ephemeral local port."""
    prev_driver = os.environ.get("DEVICELAB_DRIVER")
    os.environ["DEVICELAB_DRIVER"] = "mock"

    from backend.api_server import create_app

    app = create_app()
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


def _measure_top_bar(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const topBar = document.querySelector('.top-bar');
            const left = document.querySelector('.top-bar__left');
            const center = document.querySelector('.top-bar__center');
            const right = document.querySelector('.top-bar__right');
            const portStatus = document.getElementById('portStatus');
            const routePreset = document.getElementById('routePreset');
            const gridBtn = document.querySelector('[data-view="grid"]');
            const compareBtn = document.querySelector('[data-view="compare"]');
            const summaryStrip = document.getElementById('summaryStrip');

            const rectOf = (el) => {
                const r = el.getBoundingClientRect();
                return {
                    left: r.left,
                    right: r.right,
                    top: r.top,
                    bottom: r.bottom,
                    width: r.width,
                    height: r.height,
                };
            };

            return {
                viewportWidth: window.innerWidth,
                docScrollWidth: document.documentElement.scrollWidth,
                topBarScrollWidth: topBar.scrollWidth,
                topBarClientWidth: topBar.clientWidth,
                topBarFlexWrap: getComputedStyle(topBar).flexWrap,
                topBarRect: rectOf(topBar),
                leftRect: rectOf(left),
                centerRect: rectOf(center),
                rightRect: rectOf(right),
                portStatusDisplay: getComputedStyle(portStatus).display,
                routePresetRect: rectOf(routePreset),
                gridRect: rectOf(gridBtn),
                compareRect: rectOf(compareBtn),
                summaryRect: rectOf(summaryStrip),
                summaryText: summaryStrip.textContent.trim(),
            };
        }"""
    )


@pytest.mark.parametrize("viewport", [(1280, 800), (1440, 900)])
def test_top_bar_single_line_no_overflow_on_desktop(
    live_server_url: str,
    viewport: tuple[int, int],
) -> None:
    width, height = viewport
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            metrics = _measure_top_bar(page)

            # Zero horizontal overflow on both top-bar and document
            assert metrics["topBarScrollWidth"] <= metrics["topBarClientWidth"], metrics
            assert metrics["docScrollWidth"] <= metrics["viewportWidth"], metrics

            # Single-line sticky top bar: left, center, right share the same horizontal row
            assert metrics["topBarFlexWrap"] == "nowrap", metrics
            assert metrics["topBarRect"]["height"] <= 60, metrics
            assert abs(metrics["leftRect"]["top"] - metrics["rightRect"]["top"]) <= 8, metrics
            assert abs(metrics["centerRect"]["top"] - metrics["rightRect"]["top"]) <= 8, metrics

            # Port status pill hidden at <= 1560px and routePreset width constrained
            assert metrics["portStatusDisplay"] == "none", metrics
            assert metrics["routePresetRect"]["width"] <= 120, metrics

            # Grid, Compare, and summaryStrip stay fully inside the viewport
            for key in ("gridRect", "compareRect", "summaryRect"):
                rect = metrics[key]
                assert rect["width"] > 0 and rect["height"] > 0, (key, metrics)
                assert rect["left"] >= 0, (key, metrics)
                assert rect["right"] <= width + 0.5, (key, metrics)

            # Switching to Fleet Dispatch keeps RUN / VLM / ERR visible with zero overflow
            page.click('[data-mode="fleet"]')
            page.wait_for_selector("#fleetBar:not([hidden])", timeout=5_000)
            fleet_metrics = _measure_top_bar(page)
            assert fleet_metrics["topBarScrollWidth"] <= fleet_metrics["topBarClientWidth"]
            assert fleet_metrics["summaryRect"]["right"] <= width + 0.5
            assert "RUN" in fleet_metrics["summaryText"]
            assert "VLM" in fleet_metrics["summaryText"]
            assert "ERR" in fleet_metrics["summaryText"]
        finally:
            if page is not None:
                page.close()
            browser.close()


def test_top_bar_wide_and_narrow_breakpoints(live_server_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # Wide desktop (> 1560px): #portStatus is visible, single-line, zero overflow
            wide_page = browser.new_page(viewport={"width": 1680, "height": 900})
            try:
                wide_page.goto(live_server_url, wait_until="networkidle")
                wide_page.wait_for_selector(".device-card", timeout=10_000)
                wide_metrics = _measure_top_bar(wide_page)
                assert wide_metrics["portStatusDisplay"] != "none", wide_metrics
                assert wide_metrics["topBarScrollWidth"] <= wide_metrics["topBarClientWidth"]
                assert wide_metrics["topBarRect"]["height"] <= 60
                assert wide_metrics["summaryRect"]["right"] <= 1680.5
            finally:
                wide_page.close()

            # Narrow viewport (<= 1180px): flex-wrap: wrap remains active with zero overflow
            narrow_page = browser.new_page(viewport={"width": 1100, "height": 800})
            try:
                narrow_page.goto(live_server_url, wait_until="networkidle")
                narrow_page.wait_for_selector(".device-card", timeout=10_000)
                narrow_metrics = _measure_top_bar(narrow_page)
                assert narrow_metrics["topBarFlexWrap"] == "wrap", narrow_metrics
                assert narrow_metrics["topBarScrollWidth"] <= narrow_metrics["topBarClientWidth"]
                assert narrow_metrics["docScrollWidth"] <= 1100
            finally:
                narrow_page.close()
        finally:
            browser.close()
