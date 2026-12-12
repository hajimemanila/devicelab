"""Playwright layout regression tests for the desktop top command bar."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = pytest.mark.ui


def _measure_top_bar(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const topBar = document.querySelector('.top-bar');
            const left = document.querySelector('.top-bar__left');
            const center = document.querySelector('.top-bar__center');
            const right = document.querySelector('.top-bar__right');
            const portStatus = document.getElementById('portStatus');
            const routePreset = document.getElementById('routePreset');
            const pinBtn = document.getElementById('btnPinUrl');
            const qaBar = document.getElementById('qaBar');
            const fleetBar = document.getElementById('fleetBar');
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
                pinBtnRect: rectOf(pinBtn),
                qaBarHidden: qaBar.hidden,
                qaBarRect: rectOf(qaBar),
                qaBarScrollWidth: qaBar.scrollWidth,
                qaBarClientWidth: qaBar.clientWidth,
                fleetBarHidden: fleetBar.hidden,
                fleetBarRect: rectOf(fleetBar),
                fleetBarScrollWidth: fleetBar.scrollWidth,
                fleetBarClientWidth: fleetBar.clientWidth,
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
    browser_page: BrowserPageFactory,
    viewport: tuple[int, int],
) -> None:
    width, height = viewport
    with browser_page(width, height) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        metrics = _measure_top_bar(page)

        # Zero horizontal overflow on top-bar, qa-bar, and document
        assert metrics["topBarScrollWidth"] <= metrics["topBarClientWidth"], metrics
        assert metrics["qaBarScrollWidth"] <= metrics["qaBarClientWidth"], metrics
        assert metrics["docScrollWidth"] <= metrics["viewportWidth"], metrics

        # Single-line sticky top bar: left, center, right share the same horizontal row
        assert metrics["topBarFlexWrap"] == "nowrap", metrics
        assert metrics["topBarRect"]["height"] <= 60, metrics
        assert abs(metrics["leftRect"]["top"] - metrics["rightRect"]["top"]) <= 8, metrics
        assert abs(metrics["centerRect"]["top"] - metrics["rightRect"]["top"]) <= 8, metrics

        # Port status pill hidden at <= 1560px, routePreset <= 120px, pin button visible
        assert metrics["portStatusDisplay"] == "none", metrics
        assert metrics["routePresetRect"]["width"] <= 120, metrics
        assert metrics["pinBtnRect"]["width"] > 0 and metrics["pinBtnRect"]["height"] > 0

        # Tier 2 in QA mode: #qaBar visible, #fleetBar hidden
        assert metrics["qaBarHidden"] is False, metrics
        assert metrics["fleetBarHidden"] is True, metrics
        assert 36 <= metrics["qaBarRect"]["height"] <= 54, metrics

        # Grid, Compare, and summaryStrip stay fully inside the viewport
        for key in ("gridRect", "compareRect", "summaryRect"):
            rect = metrics[key]
            assert rect["width"] > 0 and rect["height"] > 0, (key, metrics)
            assert rect["left"] >= 0, (key, metrics)
            assert rect["right"] <= width + 0.5, (key, metrics)

        # Switching to Fleet Dispatch swaps #qaBar -> #fleetBar with zero layout jump
        page.click('[data-mode="fleet"]')
        page.wait_for_selector("#fleetBar:not([hidden])", timeout=5_000)
        fleet_metrics = _measure_top_bar(page)
        assert fleet_metrics["qaBarHidden"] is True, fleet_metrics
        assert fleet_metrics["fleetBarHidden"] is False, fleet_metrics
        assert fleet_metrics["topBarScrollWidth"] <= fleet_metrics["topBarClientWidth"]
        assert fleet_metrics["fleetBarScrollWidth"] <= fleet_metrics["fleetBarClientWidth"]
        assert (
            abs(fleet_metrics["fleetBarRect"]["height"] - metrics["qaBarRect"]["height"]) <= 2
        )
        assert fleet_metrics["summaryRect"]["right"] <= width + 0.5
        assert "RUN" in fleet_metrics["summaryText"]
        assert "VLM" in fleet_metrics["summaryText"]
        assert "ERR" in fleet_metrics["summaryText"]


def test_top_bar_wide_and_narrow_breakpoints(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    # Wide desktop (> 1560px): #portStatus is visible, single-line, zero overflow
    with browser_page(1680, 900) as wide_page:
        wide_page.goto(live_server_url, wait_until="networkidle")
        wide_page.wait_for_selector(".device-card", timeout=10_000)
        wide_metrics = _measure_top_bar(wide_page)
        assert wide_metrics["portStatusDisplay"] != "none", wide_metrics
        assert wide_metrics["topBarScrollWidth"] <= wide_metrics["topBarClientWidth"]
        assert wide_metrics["topBarRect"]["height"] <= 60
        assert wide_metrics["summaryRect"]["right"] <= 1680.5

    # Narrow viewport (<= 1180px): flex-wrap: wrap remains active with zero overflow
    with browser_page(1100, 800) as narrow_page:
        narrow_page.goto(live_server_url, wait_until="networkidle")
        narrow_page.wait_for_selector(".device-card", timeout=10_000)
        narrow_metrics = _measure_top_bar(narrow_page)
        assert narrow_metrics["topBarFlexWrap"] == "wrap", narrow_metrics
        assert narrow_metrics["topBarScrollWidth"] <= narrow_metrics["topBarClientWidth"]
        assert narrow_metrics["docScrollWidth"] <= 1100
