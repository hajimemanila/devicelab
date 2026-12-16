"""Multi-viewport Playwright smoke tests for collapsible mobile chrome and landscape rules."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import assert_first_card_above_fold, assert_same_vertical_band

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _measure_layout(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const topBar = document.querySelector('.top-bar');
            const left = document.querySelector('.top-bar__left');
            const center = document.querySelector('.top-bar__center');
            const right = document.querySelector('.top-bar__right');
            const toggle = document.getElementById('btnToggleMobileChrome');
            const badge = document.getElementById('mobileChromeBadge');
            const qaBar = document.getElementById('qaBar');
            const fleetBar = document.getElementById('fleetBar');
            const fleetPreset = document.getElementById('fleetPreset');
            const gridToolbar = document.getElementById('gridToolbar');
            const routePreset = document.getElementById('routePreset');
            const pinBtn = document.getElementById('btnPinUrl');
            const firstCard = document.querySelector('#gridView .device-card');
            const firstFullscreenBtn = firstCard?.querySelector('.btn-open-fullscreen');
            const firstCompareSlot = document.querySelector('#compareSlots .compare-slot');
            const comparePresets = document.querySelector('.compare-scroll-presets');
            const compareActions = document.querySelector('.compare-toolbar__actions');
            const compareDiffStrip = document.getElementById('compareDiffStrip');

            const isVisible = (el) => {
                if (!el) return false;
                const style = getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden') return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };

            const rectOf = (el) => {
                if (!el) return null;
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
                viewportHeight: window.innerHeight,
                docScrollWidth: document.documentElement.scrollWidth,
                topBarScrollWidth: topBar ? topBar.scrollWidth : 0,
                topBarClientWidth: topBar ? topBar.clientWidth : 0,
                toggleVisible: isVisible(toggle),
                toggleExpanded: toggle?.getAttribute('aria-expanded'),
                toggleControls: toggle?.getAttribute('aria-controls') || '',
                badgeText: badge?.textContent?.trim() || '',
                topBarRect: rectOf(topBar),
                leftRect: rectOf(left),
                centerRect: rectOf(center),
                toggleRect: rectOf(toggle),
                rightVisible: isVisible(right),
                routePresetVisible: isVisible(routePreset),
                pinBtnVisible: isVisible(pinBtn),
                qaBarVisible: isVisible(qaBar),
                fleetBarVisible: isVisible(fleetBar),
                fleetPresetVisible: isVisible(fleetPreset),
                gridToolbarVisible: isVisible(gridToolbar),
                firstCardRect: rectOf(firstCard),
                firstFullscreenRect: rectOf(firstFullscreenBtn),
                firstCompareSlotRect: rectOf(firstCompareSlot),
                comparePresetsVisible: isVisible(comparePresets),
                compareActionsVisible: isVisible(compareActions),
                compareDiffStripVisible: isVisible(compareDiffStrip),
            };
        }"""
    )


@pytest.mark.parametrize("viewport", [(390, 844), (375, 667)])
def test_mobile_portrait_default_collapsed_and_toggle(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    viewport: tuple[int, int],
) -> None:
    width, height = viewport
    with browser_page(width, height) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        collapsed = _measure_layout(page)
        assert collapsed["docScrollWidth"] <= collapsed["viewportWidth"], collapsed
        assert collapsed["toggleVisible"] is True, collapsed
        assert collapsed["toggleExpanded"] == "false", collapsed
        assert "topBarSecondary" in collapsed["toggleControls"], collapsed
        assert collapsed["badgeText"], collapsed

        # Secondary controls are collapsed by default
        assert collapsed["rightVisible"] is False, collapsed
        assert collapsed["routePresetVisible"] is False, collapsed
        assert collapsed["pinBtnVisible"] is False, collapsed
        assert collapsed["qaBarVisible"] is False, collapsed
        assert collapsed["gridToolbarVisible"] is False, collapsed

        # First device card starts clearly above the fold with ample visible height
        assert_first_card_above_fold(collapsed, max_top_ratio=0.35)

        # Fleet Dispatch mode stays compact and keeps first card clearly above the fold
        page.click('[data-mode="fleet"]')
        page.wait_for_selector("#fleetBar:not([hidden])", timeout=5_000)
        fleet_collapsed = _measure_layout(page)
        assert fleet_collapsed["docScrollWidth"] <= fleet_collapsed["viewportWidth"], (
            fleet_collapsed
        )
        assert fleet_collapsed["toggleExpanded"] == "false", fleet_collapsed
        assert fleet_collapsed["fleetBarVisible"] is True, fleet_collapsed
        assert fleet_collapsed["fleetPresetVisible"] is False, fleet_collapsed
        assert_first_card_above_fold(fleet_collapsed, max_top_ratio=0.35)

        # Switch back to Web QA and expand the mobile chrome drawer
        page.click('[data-mode="qa"]')
        page.click("#btnToggleMobileChrome")
        expanded = _measure_layout(page)
        assert expanded["toggleExpanded"] == "true", expanded
        assert expanded["docScrollWidth"] <= expanded["viewportWidth"], expanded
        assert expanded["rightVisible"] is True, expanded
        assert expanded["routePresetVisible"] is True, expanded
        assert expanded["pinBtnVisible"] is True, expanded
        assert expanded["qaBarVisible"] is True, expanded
        assert expanded["gridToolbarVisible"] is True, expanded

        # Expanded state is preserved across mode switch
        page.click('[data-mode="fleet"]')
        fleet_expanded = _measure_layout(page)
        assert fleet_expanded["toggleExpanded"] == "true", fleet_expanded
        assert fleet_expanded["fleetPresetVisible"] is True, fleet_expanded
        assert fleet_expanded["docScrollWidth"] <= fleet_expanded["viewportWidth"], fleet_expanded

        # Second tap collapses cleanly
        page.click("#btnToggleMobileChrome")
        recollapsed = _measure_layout(page)
        assert recollapsed["toggleExpanded"] == "false", recollapsed
        assert recollapsed["rightVisible"] is False, recollapsed
        assert recollapsed["fleetPresetVisible"] is False, recollapsed
        assert recollapsed["docScrollWidth"] <= recollapsed["viewportWidth"], recollapsed


@pytest.mark.parametrize(
    ("width", "height", "max_top_ratio"),
    [
        (360, 740, 0.45),
        (390, 844, 0.45),
        (667, 375, 0.55),
        (844, 390, 0.55),
        (768, 1024, 0.45),
        (1024, 768, 0.45),
    ],
)
def test_expanded_chrome_compact_bounds_and_auto_collapse(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    max_top_ratio: float,
) -> None:
    """Expanded mobile chrome keeps first card visible and auto-collapses on one-shot actions."""
    with browser_page(width, height, has_touch=True) as page:
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg, errs=console_errors: (
                errs.append(msg.text) if msg.type == "error" else None
            ),
        )
        page.on("pageerror", lambda exc, errs=page_errors: errs.append(str(exc)))

        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        page.click("#btnToggleMobileChrome")
        expanded = _measure_layout(page)
        assert expanded["toggleExpanded"] == "true", (width, height, expanded)
        assert expanded["docScrollWidth"] <= width, (width, height, expanded)
        assert expanded["firstCardRect"] is not None, (width, height, expanded)
        assert expanded["firstCardRect"]["top"] <= height * max_top_ratio, (
            width,
            height,
            expanded["firstCardRect"],
        )

        # Landscape & tablet keep primary top-bar row on a single horizontal band
        if height <= 500 or width >= 721:
            assert_same_vertical_band(
                expanded["leftRect"],
                expanded["centerRect"],
                "expanded left-center",
                (width, height, expanded),
            )
            assert_same_vertical_band(
                expanded["leftRect"],
                expanded["toggleRect"],
                "expanded left-toggle",
                (width, height, expanded),
            )

        # One-shot grid layout click auto-collapses drawer
        page.click('[data-grid-layout="grid-2x2"]')
        assert page.get_attribute("#btnToggleMobileChrome", "aria-expanded") == "false"

        # One-shot Visual QA click auto-collapses drawer
        page.click("#btnToggleMobileChrome")
        with page.expect_response("**/api/qa/visual", timeout=10_000):
            page.click("#btnVisualQa")
        assert page.get_attribute("#btnToggleMobileChrome", "aria-expanded") == "false"

        # One-shot Fleet Dispatch submit auto-collapses drawer
        page.click('[data-mode="fleet"]')
        page.click("#btnToggleMobileChrome")
        page.fill("#fleetInstruction", "check mobile layout")
        with page.expect_response("**/api/fleet/dispatch", timeout=10_000):
            page.click("#btnDispatchFleet")
        assert page.get_attribute("#btnToggleMobileChrome", "aria-expanded") == "false"

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors


def test_mobile_landscape_single_row_and_full_first_card_above_fold(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(844, 390) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        m = _measure_layout(page)
        assert m["docScrollWidth"] <= m["viewportWidth"], m
        assert m["toggleVisible"] is True, m
        assert m["toggleExpanded"] == "false", m

        # Primary bar fits on a single compact row without horizontal overflow
        assert m["topBarScrollWidth"] <= m["topBarClientWidth"], m
        assert_same_vertical_band(m["leftRect"], m["centerRect"], "landscape left-center", m)
        assert_same_vertical_band(m["leftRect"], m["toggleRect"], "landscape left-toggle", m)

        # First row of device cards displays 100% height above the fold including 全画面で操作
        assert m["firstCardRect"] is not None, m
        assert m["firstCardRect"]["bottom"] <= 390.5, m
        assert m["firstFullscreenRect"] is not None, m
        assert m["firstFullscreenRect"]["bottom"] <= 390.5, m


@pytest.mark.parametrize("viewport", [(390, 844), (667, 375), (844, 390)])
def test_mobile_compare_view_slot_position_and_drawer_reveal(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    viewport: tuple[int, int],
) -> None:
    width, height = viewport
    with browser_page(width, height) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Switching to Compare View auto-collapses global chrome and keeps diff strip visible
        page.click("#btnToggleMobileChrome")
        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareSlots .compare-slot", timeout=5_000)

        collapsed = _measure_layout(page)
        assert collapsed["toggleExpanded"] == "false", collapsed
        assert collapsed["comparePresetsVisible"] is False, collapsed
        assert collapsed["compareActionsVisible"] is False, collapsed
        assert collapsed["compareDiffStripVisible"] is True, collapsed
        assert collapsed["docScrollWidth"] <= collapsed["viewportWidth"], collapsed
        assert collapsed["firstCompareSlotRect"] is not None, collapsed
        assert collapsed["firstCompareSlotRect"]["top"] <= height * 0.45, collapsed
        if height <= 500:
            assert collapsed["firstCompareSlotRect"]["bottom"] <= height + 0.5, collapsed

        # Re-expanding drawer reveals Compare secondary controls with zero overflow
        page.click("#btnToggleMobileChrome")
        expanded = _measure_layout(page)
        assert expanded["toggleExpanded"] == "true", expanded
        assert expanded["comparePresetsVisible"] is True, expanded
        assert expanded["compareActionsVisible"] is True, expanded
        assert expanded["compareDiffStripVisible"] is True, expanded
        assert expanded["docScrollWidth"] <= expanded["viewportWidth"], expanded


def test_tablet_and_desktop_breakpoints_behavior(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    # Tablet 768x1024 & 1024x768: single-row collapsed top bar, expandable drawer, zero overflow
    for width, height in ((768, 1024), (1024, 768)):
        with browser_page(width, height, has_touch=True) as tablet_page:
            console_errors: list[str] = []
            page_errors: list[str] = []
            tablet_page.on(
                "console",
                lambda msg, errors=console_errors: (
                    errors.append(msg.text) if msg.type == "error" else None
                ),
            )
            tablet_page.on(
                "pageerror",
                lambda exc, errors=page_errors: errors.append(str(exc)),
            )

            tablet_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
            tablet_page.wait_for_selector(".device-card", timeout=10_000)
            tm = _measure_layout(tablet_page)
            assert tm["toggleVisible"] is True, (width, height, tm)
            assert tm["toggleExpanded"] == "false", (width, height, tm)
            assert tm["qaBarVisible"] is False, (width, height, tm)
            assert tm["topBarScrollWidth"] <= tm["topBarClientWidth"], (width, height, tm)
            assert tm["docScrollWidth"] <= width, (width, height, tm)
            assert_same_vertical_band(
                tm["leftRect"], tm["centerRect"], "tablet left-center", (width, height, tm)
            )
            assert_same_vertical_band(
                tm["leftRect"], tm["toggleRect"], "tablet left-toggle", (width, height, tm)
            )

            tablet_page.click("#btnToggleMobileChrome")
            tm_open = _measure_layout(tablet_page)
            assert tm_open["toggleExpanded"] == "true", (width, height, tm_open)
            assert tm_open["qaBarVisible"] is True, (width, height, tm_open)
            assert tm_open["gridToolbarVisible"] is True, (width, height, tm_open)
            assert tm_open["rightVisible"] is True, (width, height, tm_open)
            assert tm_open["docScrollWidth"] <= width, (width, height, tm_open)
            assert console_errors == [], console_errors
            assert page_errors == [], page_errors

    # Desktop 1280x800: disclosure toggle hidden, full desktop chrome visible
    with browser_page(1280, 800) as desktop_page:
        desktop_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        desktop_page.wait_for_selector(".device-card", timeout=10_000)
        dm = _measure_layout(desktop_page)
        assert dm["toggleVisible"] is False, dm
        assert dm["rightVisible"] is True, dm
        assert dm["qaBarVisible"] is True, dm
        assert dm["gridToolbarVisible"] is True, dm
        assert dm["docScrollWidth"] <= 1280, dm


def test_mobile_chrome_touch_tap_keyboard_and_versioned_assets(
    live_server_url: str,
) -> None:
    """Verify touch taps (including child spans), keyboard activation, and versioned assets."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 390, "height": 844},
            has_touch=True,
            is_mobile=True,
        )
        page = context.new_page()
        page_errors: list[str] = []
        asset_responses: dict[str, int] = {}
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "response",
            lambda resp: asset_responses.__setitem__(resp.url, resp.status)
            if "/static/styles.css" in resp.url or "/static/app.js" in resp.url
            else None,
        )
        try:
            page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            assert page_errors == [], page_errors
            assert any(
                "/static/styles.css?v=" in url and st == 200
                for url, st in asset_responses.items()
            ), asset_responses
            assert any(
                "/static/app.js?v=" in url and st == 200
                for url, st in asset_responses.items()
            ), asset_responses

            body_expanded_expr = (
                "document.body.classList.contains('is-mobile-chrome-expanded')"
            )

            # Collapsed by default on mobile touch viewport
            initial = _measure_layout(page)
            assert initial["toggleVisible"] is True, initial
            assert initial["toggleExpanded"] == "false", initial
            assert initial["rightVisible"] is False, initial
            assert initial["qaBarVisible"] is False, initial
            assert initial["gridToolbarVisible"] is False, initial
            assert page.evaluate(body_expanded_expr) is False

            # Touch tap on the toggle button expands mobile chrome
            page.tap("#btnToggleMobileChrome")
            expanded = _measure_layout(page)
            assert expanded["toggleExpanded"] == "true", expanded
            assert expanded["rightVisible"] is True, expanded
            assert expanded["qaBarVisible"] is True, expanded
            assert expanded["gridToolbarVisible"] is True, expanded
            assert page.evaluate(body_expanded_expr) is True

            # Touch tap on an inner child span (#mobileChromeBadge) collapses mobile chrome
            page.tap("#mobileChromeBadge")
            collapsed = _measure_layout(page)
            assert collapsed["toggleExpanded"] == "false", collapsed
            assert collapsed["rightVisible"] is False, collapsed
            assert collapsed["qaBarVisible"] is False, collapsed
            assert collapsed["gridToolbarVisible"] is False, collapsed
            assert page.evaluate(body_expanded_expr) is False

            # Keyboard activation (Enter / Space) toggles mobile chrome cleanly
            page.focus("#btnToggleMobileChrome")
            page.keyboard.press("Enter")
            assert _measure_layout(page)["toggleExpanded"] == "true"
            page.keyboard.press("Space")
            assert _measure_layout(page)["toggleExpanded"] == "false"
        finally:
            page.close()
            context.close()
            browser.close()

