"""Playwright layout regression tests for the desktop top command bar."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import (
    assert_same_vertical_band,
    assert_within_horizontal_viewport,
    set_mobile_chrome_expanded,
)

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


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
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        metrics = _measure_top_bar(page)

        # Zero horizontal overflow on top-bar, qa-bar, and document
        assert metrics["topBarScrollWidth"] <= metrics["topBarClientWidth"], metrics
        assert metrics["qaBarScrollWidth"] <= metrics["qaBarClientWidth"], metrics
        assert metrics["docScrollWidth"] <= metrics["viewportWidth"], metrics

        # Single-line sticky top bar: left, center, right share the same horizontal row
        assert metrics["topBarFlexWrap"] == "nowrap", metrics
        assert_within_horizontal_viewport(metrics["topBarRect"], width, "topBar", metrics)
        assert_same_vertical_band(
            metrics["leftRect"], metrics["rightRect"], "topBar left-right", metrics
        )
        assert_same_vertical_band(
            metrics["centerRect"], metrics["rightRect"], "topBar center-right", metrics
        )

        # Port status pill hidden at <= 1560px; routePreset and pin button visible in-band
        assert metrics["portStatusDisplay"] == "none", metrics
        assert_within_horizontal_viewport(
            metrics["routePresetRect"], width, "routePreset", metrics
        )
        assert_within_horizontal_viewport(metrics["pinBtnRect"], width, "pinBtn", metrics)
        assert_same_vertical_band(
            metrics["routePresetRect"], metrics["pinBtnRect"], "routePreset-pinBtn", metrics
        )

        # Tier 2 in QA mode: #qaBar visible below top bar, #fleetBar hidden
        assert metrics["qaBarHidden"] is False, metrics
        assert metrics["fleetBarHidden"] is True, metrics
        assert_within_horizontal_viewport(metrics["qaBarRect"], width, "qaBar", metrics)
        assert metrics["qaBarRect"]["top"] >= metrics["topBarRect"]["bottom"] - 1, metrics

        # Grid, Compare, and summaryStrip stay fully inside the viewport
        for key in ("gridRect", "compareRect", "summaryRect"):
            assert_within_horizontal_viewport(metrics[key], width, key, metrics)

        # Switching to Fleet Dispatch swaps #qaBar -> #fleetBar cleanly without overflow
        page.click('[data-mode="fleet"]')
        page.wait_for_selector("#fleetBar:not([hidden])", timeout=5_000)
        fleet_metrics = _measure_top_bar(page)
        assert fleet_metrics["qaBarHidden"] is True, fleet_metrics
        assert fleet_metrics["fleetBarHidden"] is False, fleet_metrics
        assert fleet_metrics["topBarScrollWidth"] <= fleet_metrics["topBarClientWidth"]
        assert fleet_metrics["fleetBarScrollWidth"] <= fleet_metrics["fleetBarClientWidth"]
        assert fleet_metrics["docScrollWidth"] <= fleet_metrics["viewportWidth"]
        assert_within_horizontal_viewport(
            fleet_metrics["fleetBarRect"], width, "fleetBar", fleet_metrics
        )
        assert (
            fleet_metrics["fleetBarRect"]["top"]
            >= fleet_metrics["topBarRect"]["bottom"] - 1
        ), fleet_metrics
        assert_within_horizontal_viewport(
            fleet_metrics["summaryRect"], width, "summaryStrip", fleet_metrics
        )
        assert "RUN" in fleet_metrics["summaryText"]
        assert "VLM" in fleet_metrics["summaryText"]
        assert "ERR" in fleet_metrics["summaryText"]


def test_top_bar_wide_and_narrow_breakpoints(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    # Wide desktop (> 1560px): #portStatus is visible, single-line, zero overflow
    with browser_page(1680, 900) as wide_page:
        wide_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        wide_page.wait_for_selector(".device-card", timeout=10_000)
        wide_metrics = _measure_top_bar(wide_page)
        assert wide_metrics["portStatusDisplay"] != "none", wide_metrics
        assert wide_metrics["topBarFlexWrap"] == "nowrap", wide_metrics
        assert wide_metrics["topBarScrollWidth"] <= wide_metrics["topBarClientWidth"]
        assert wide_metrics["docScrollWidth"] <= 1680
        assert_same_vertical_band(
            wide_metrics["leftRect"], wide_metrics["rightRect"], "wide left-right", wide_metrics
        )
        assert_same_vertical_band(
            wide_metrics["centerRect"],
            wide_metrics["rightRect"],
            "wide center-right",
            wide_metrics,
        )
        assert_within_horizontal_viewport(
            wide_metrics["summaryRect"], 1680, "wide summaryStrip", wide_metrics
        )

    # Narrow viewport (<= 1180px): flex-wrap: wrap remains active with zero overflow
    with browser_page(1100, 800) as narrow_page:
        narrow_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        narrow_page.wait_for_selector(".device-card", timeout=10_000)
        narrow_metrics = _measure_top_bar(narrow_page)
        assert narrow_metrics["topBarFlexWrap"] == "wrap", narrow_metrics
        assert narrow_metrics["topBarScrollWidth"] <= narrow_metrics["topBarClientWidth"]
        assert narrow_metrics["docScrollWidth"] <= 1100

    # Default overview mode (1280x800): single-line top bar, zero overflow, #qaBar/#urlForm hidden
    with browser_page(1280, 800) as overview_page:
        overview_page.goto(live_server_url, wait_until="networkidle")
        overview_page.wait_for_selector(".device-card", timeout=10_000)
        ov_metrics = _measure_top_bar(overview_page)
        assert ov_metrics["topBarFlexWrap"] == "nowrap", ov_metrics
        assert_same_vertical_band(
            ov_metrics["leftRect"], ov_metrics["rightRect"], "overview left-right", ov_metrics
        )
        assert ov_metrics["topBarScrollWidth"] <= ov_metrics["topBarClientWidth"], ov_metrics
        assert ov_metrics["docScrollWidth"] <= 1280, ov_metrics
        assert ov_metrics["qaBarHidden"] is True, ov_metrics
        assert ov_metrics["fleetBarHidden"] is True, ov_metrics


def test_tablet_qa_bar_single_row_and_desktop_hint_visibility(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """At 768x1024 #qaBar hides .qa-bar__hint and stays on a single row; desktop keeps hint."""
    with browser_page(768, 1024) as tablet_page:
        tablet_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        tablet_page.wait_for_selector(".device-card", timeout=10_000)

        # Expand compact chrome so #qaBar is revealed on tablet
        set_mobile_chrome_expanded(tablet_page)
        qa_metrics = tablet_page.evaluate(
            """() => {
                const qaBar = document.getElementById('qaBar');
                const hint = document.querySelector('.qa-bar__hint');
                const label = document.querySelector('.qa-bar__label');
                const visualBtn = document.getElementById('btnVisualQa');
                const auditBtn = document.getElementById('btnAuditBundle');
                const clearCacheToggle = document.querySelector('.qa-bar__toggle');
                const rectOf = (el) => {
                    const r = el.getBoundingClientRect();
                    return { top: r.top, bottom: r.bottom, width: r.width, height: r.height };
                };
                return {
                    viewportWidth: window.innerWidth,
                    docScrollWidth: document.documentElement.scrollWidth,
                    qaBarScrollWidth: qaBar.scrollWidth,
                    qaBarClientWidth: qaBar.clientWidth,
                    qaBarRect: rectOf(qaBar),
                    hintDisplay: getComputedStyle(hint).display,
                    labelRect: rectOf(label),
                    visualBtnRect: rectOf(visualBtn),
                    auditBtnRect: rectOf(auditBtn),
                    clearCacheRect: rectOf(clearCacheToggle),
                };
            }"""
        )

        assert qa_metrics["hintDisplay"] == "none", qa_metrics
        assert qa_metrics["qaBarScrollWidth"] <= qa_metrics["qaBarClientWidth"], qa_metrics
        assert qa_metrics["docScrollWidth"] <= qa_metrics["viewportWidth"], qa_metrics
        assert qa_metrics["qaBarRect"]["height"] > 0, qa_metrics
        assert_same_vertical_band(
            qa_metrics["labelRect"], qa_metrics["visualBtnRect"], "qaBar label-visual", qa_metrics
        )
        assert_same_vertical_band(
            qa_metrics["auditBtnRect"],
            qa_metrics["visualBtnRect"],
            "qaBar audit-visual",
            qa_metrics,
        )
        assert_same_vertical_band(
            qa_metrics["clearCacheRect"],
            qa_metrics["visualBtnRect"],
            "qaBar clearCache-visual",
            qa_metrics,
        )

    # Desktop (>= 1025px) keeps .qa-bar__hint visible
    for width, height in ((1280, 800), (1440, 900)):
        with browser_page(width, height) as desktop_page:
            desktop_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
            desktop_page.wait_for_selector(".device-card", timeout=10_000)
            hint_display = desktop_page.evaluate(
                "() => getComputedStyle(document.querySelector('.qa-bar__hint')).display"
            )
            assert hint_display != "none", (width, height, hint_display)
