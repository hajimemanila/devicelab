"""Playwright UI tests for Batch B-1 polling interval persistence and PWA reload button."""

from __future__ import annotations

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def test_live_monitor_interval_persists_in_local_storage_and_validates(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#liveIntervalSelect persists valid intervals across reload and falls back to 1500."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector("#liveIntervalSelect", timeout=5_000)
        assert page.locator("#liveIntervalSelect").input_value() == "1500"

        page.select_option("#liveIntervalSelect", "5000")
        assert (
            page.evaluate("() => window.localStorage.getItem('devicelab.liveMonitorIntervalMs')")
            == "5000"
        )

        page.reload(wait_until="networkidle")
        page.wait_for_selector("#liveIntervalSelect", timeout=5_000)
        assert page.locator("#liveIntervalSelect").input_value() == "5000"

        # Invalid stored value falls back cleanly to default 1500
        page.evaluate(
            "() => window.localStorage.setItem('devicelab.liveMonitorIntervalMs', '9999')"
        )
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#liveIntervalSelect", timeout=5_000)
        assert page.locator("#liveIntervalSelect").input_value() == "1500"


def test_pwa_reload_button_in_grid_toolbar_reloads_without_inline_handler(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#btnPwaReload lives inside #gridToolbar (not #topBarSecondary), CSP-clean, reloads page."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        btn = page.locator("#gridToolbar #btnPwaReload")
        assert btn.count() == 1
        assert btn.is_visible()
        assert btn.get_attribute("aria-label") == "画面を再読込"
        assert btn.get_attribute("onclick") is None
        assert page.locator("#topBarSecondary #btnPwaReload").count() == 0

        page.evaluate("() => { window.__b1ReloadMarker = 'alive'; }")
        with page.expect_navigation(wait_until="networkidle"):
            btn.click()
        assert page.evaluate("() => window.__b1ReloadMarker") is None
