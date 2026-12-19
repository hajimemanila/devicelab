"""Playwright contract tests for Core 1 Overview default mode and Web QA module isolation."""

from __future__ import annotations

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import dispatch_shortcut

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def test_default_overview_mode_hides_web_qa_and_focuses_live_touch(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Default '/' loads in overview mode with Web QA controls hidden and Live Touch focused."""
    for width, height in ((1440, 900), (390, 844), (320, 640)):
        with browser_page(width, height) as page:
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            assert page.get_attribute('[data-mode="overview"]', "aria-pressed") == "true"
            assert page.get_attribute('[data-mode="qa"]', "aria-pressed") == "false"
            assert page.get_attribute('[data-mode="fleet"]', "aria-pressed") == "false"

            assert page.locator("#gridView").is_visible()
            assert not page.locator("#urlForm").is_visible()
            assert not page.locator("#qaBar").is_visible()
            assert not page.locator("#fleetBar").is_visible()
            assert not page.locator("#viewModeSwitcher").is_visible()
            assert not page.locator('[data-view="grid"]').is_visible()
            assert not page.locator('[data-view="compare"]').is_visible()
            assert not page.locator("#compareView").is_visible()

            if width >= 1025:
                assert page.locator("#gridToolbar").is_visible()
                assert page.get_attribute('[data-tab="live-touch"]', "aria-pressed") == "true"
                assert page.get_attribute('[data-tab="visual-qa"]', "aria-pressed") == "false"
                assert page.locator("#accordion-panel-live-touch").is_visible()
                assert not page.locator("#accordion-panel-visual-qa").is_visible()
                assert (
                    page.get_attribute('[data-accordion-toggle="visual-qa"]', "aria-expanded")
                    == "false"
                )

            metrics = page.evaluate(
                """() => {
                    const topBar = document.querySelector('.top-bar');
                    const r = topBar.getBoundingClientRect();
                    return {
                        innerWidth: window.innerWidth,
                        docScrollWidth: document.documentElement.scrollWidth,
                        topBarScrollWidth: topBar.scrollWidth,
                        topBarClientWidth: topBar.clientWidth,
                        topBarHeight: r.height,
                        cockpitMode: document.body.dataset.cockpitMode,
                    };
                }"""
            )
            assert metrics["cockpitMode"] == "overview", metrics
            assert metrics["docScrollWidth"] <= metrics["innerWidth"], (width, metrics)
            assert metrics["topBarScrollWidth"] <= metrics["topBarClientWidth"] + 1, (
                width,
                metrics,
            )
            if width >= 1025:
                assert metrics["topBarHeight"] <= 60, metrics
            else:
                # Mobile chrome drawer toggles cleanly in overview mode
                page.click("#btnToggleMobileChrome")
                assert (
                    page.locator("#btnToggleMobileChrome").get_attribute("aria-expanded") == "true"
                )
                assert page.locator("#gridToolbar").is_visible()
                assert not page.locator("#urlForm").is_visible()
                assert not page.locator("#qaBar").is_visible()
                overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert overflow is True


def test_explicit_web_qa_module_launch_and_clean_return_to_overview(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Web QA module launches explicitly via click or ?mode=qa and resets cleanly on exit."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Enter Web QA module explicitly
        page.click('[data-mode="qa"]')
        assert page.get_attribute('[data-mode="qa"]', "aria-pressed") == "true"
        assert page.locator("#urlForm").is_visible()
        assert page.locator("#qaBar").is_visible()
        assert page.locator("#viewModeSwitcher").is_visible()
        assert page.locator('[data-view="grid"]').is_visible()
        assert page.locator('[data-view="compare"]').is_visible()
        assert page.get_attribute('[data-tab="visual-qa"]', "aria-pressed") == "true"

        # Run Visual QA and switch to Compare view
        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        page.click("#btnVisualQa")
        page.wait_for_selector("#gridView .qa-bbox", timeout=10_000)

        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareView:not([hidden])", timeout=5_000)
        assert page.locator("#compareView").is_visible()

        # Return to Core 1 Overview -> QA controls hidden, Grid restored, 0 QA overlays
        page.click('[data-mode="overview"]')
        assert page.get_attribute('[data-mode="overview"]', "aria-pressed") == "true"
        assert not page.locator("#urlForm").is_visible()
        assert not page.locator("#qaBar").is_visible()
        assert not page.locator("#viewModeSwitcher").is_visible()
        assert not page.locator('[data-view="grid"]').is_visible()
        assert not page.locator('[data-view="compare"]').is_visible()
        assert not page.locator("#compareView").is_visible()
        assert page.locator("#gridView").is_visible()
        assert page.locator("#gridView .qa-bbox").count() == 0
        assert page.get_attribute('[data-tab="live-touch"]', "aria-pressed") == "true"

        # Direct query parameter launches
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        assert page.get_attribute('[data-mode="qa"]', "aria-pressed") == "true"
        assert page.locator("#urlForm").is_visible()
        assert page.locator("#qaBar").is_visible()
        assert page.locator("#viewModeSwitcher").is_visible()
        assert page.locator('[data-view="grid"]').is_visible()
        assert page.locator('[data-view="compare"]').is_visible()

        page.goto(f"{live_server_url}/?mode=fleet", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        assert page.get_attribute('[data-mode="fleet"]', "aria-pressed") == "true"
        assert page.locator("#fleetBar").is_visible()
        assert not page.locator("#urlForm").is_visible()
        assert not page.locator("#qaBar").is_visible()
        assert not page.locator("#viewModeSwitcher").is_visible()
        assert not page.locator('[data-view="grid"]').is_visible()
        assert not page.locator('[data-view="compare"]').is_visible()

        # Invalid mode falls back to overview
        page.goto(f"{live_server_url}/?mode=invalid", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        assert page.get_attribute('[data-mode="overview"]', "aria-pressed") == "true"
        assert not page.locator("#urlForm").is_visible()
        assert not page.locator("#qaBar").is_visible()


def test_stream_deck_mode_hotkeys_and_keym_auto_qa(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Ctrl+Alt+Shift+KeyQ/D/O switch modes; KeyM auto-enters Web QA before Compare."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        assert page.evaluate("() => document.body.dataset.cockpitMode") == "overview"

        dispatch_shortcut(page, "KeyQ")
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "qa"
        assert page.locator("#qaBar").is_visible()

        dispatch_shortcut(page, "KeyD")
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "fleet"
        assert page.locator("#fleetBar").is_visible()
        assert not page.locator("#qaBar").is_visible()

        dispatch_shortcut(page, "KeyO")
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "overview"
        assert not page.locator("#qaBar").is_visible()
        assert not page.locator("#fleetBar").is_visible()

        # KeyM from overview switches to qa and opens Compare view
        dispatch_shortcut(page, "KeyM")
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "qa"
        assert page.locator("#compareView").is_visible()
        assert not page.locator("#gridView").is_visible()

        # KeyM again returns to Grid view
        dispatch_shortcut(page, "KeyM")
        assert page.locator("#gridView").is_visible()
        assert not page.locator("#compareView").is_visible()
