"""Playwright UI tests for .console-net-grid drawer container query layout."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _ensure_qa_logs_loaded(page: Any) -> None:
    """Populate mock console and network logs via QA sync and select mock-android-02."""
    mobile_toggle = page.locator("#btnToggleMobileChrome")
    if mobile_toggle.is_visible() and mobile_toggle.get_attribute("aria-expanded") != "true":
        mobile_toggle.click()
        page.wait_for_function(
            """() => {
                const el = document.getElementById('btnToggleMobileChrome');
                return Boolean(el && el.getAttribute('aria-expanded') === 'true');
            }""",
            timeout=5_000,
        )

    page.fill("#targetUrlInput", "http://localhost:3000/checkout")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
        timeout=10_000,
    ):
        page.click("#btnReloadAll")

    page.click('.device-card[data-serial="mock-android-02"]')
    page.wait_for_function(
        "() => document.getElementById('inspectorDeviceMeta')"
        "?.textContent.includes('mock-android-02')",
        timeout=5_000,
    )


def _open_console_net_section(page: Any) -> None:
    """Expand the inspector drawer if collapsed and open the Console & Net accordion."""
    drawer = page.locator("#inspectorDrawer")
    if "is-collapsed" in (drawer.get_attribute("class") or ""):
        page.click("#btnToggleDrawer")
        page.wait_for_function(
            """() => {
                const el = document.getElementById('inspectorDrawer');
                return Boolean(el && !el.classList.contains('is-collapsed'));
            }""",
            timeout=5_000,
        )

    page.click('[data-tab="console-net"]')
    page.wait_for_selector(".console-net-grid", timeout=5_000)
    page.wait_for_selector('[data-col="console"] .log-row', timeout=5_000)
    page.wait_for_selector('[data-col="network"] .log-row', timeout=5_000)


def _measure_console_net_layout(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const body = document.getElementById('inspectorBody');
            const grid = document.querySelector('.console-net-grid');
            const cEl = document.querySelector('[data-col="console"]');
            const nEl = document.querySelector('[data-col="network"]');
            const bodyStyle = getComputedStyle(body);
            const gridStyle = getComputedStyle(grid);
            const tracks = gridStyle.gridTemplateColumns
                .trim()
                .split(/\\s+/)
                .filter(Boolean);
            const c = cEl.getBoundingClientRect();
            const n = nEl.getBoundingClientRect();
            const gridRect = grid.getBoundingClientRect();
            return {
                containerType: bodyStyle.containerType,
                containerName: bodyStyle.containerName,
                bodyClientWidth: body.clientWidth,
                bodyScrollWidth: body.scrollWidth,
                gridClientWidth: grid.clientWidth,
                gridScrollWidth: grid.scrollWidth,
                gridWidth: gridRect.width,
                docClientWidth: document.documentElement.clientWidth,
                docScrollWidth: document.documentElement.scrollWidth,
                trackCount: tracks.length,
                gridTemplateColumns: gridStyle.gridTemplateColumns,
                cLeft: c.left,
                nLeft: n.left,
                cTop: c.top,
                nTop: n.top,
                cBottom: c.bottom,
                cWidth: c.width,
                nWidth: n.width,
            };
        }"""
    )


@pytest.mark.parametrize("viewport", [(1280, 720), (1440, 900)])
def test_desktop_docked_drawer_stacks_console_and_network_logs_single_column(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
    viewport: tuple[int, int],
) -> None:
    """Docked desktop drawers (<= 420px) render .console-net-grid in one full-width column."""
    width, height = viewport
    with browser_page(width, height) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        _ensure_qa_logs_loaded(page)
        _open_console_net_section(page)

        metrics = _measure_console_net_layout(page)
        assert metrics["containerType"] == "inline-size", metrics
        assert metrics["containerName"] == "inspector", metrics
        assert metrics["bodyClientWidth"] <= 560, metrics
        assert metrics["trackCount"] == 1, metrics
        assert abs(metrics["cLeft"] - metrics["nLeft"]) <= 4, metrics
        assert metrics["cBottom"] <= metrics["nTop"] + 1, metrics
        assert abs(metrics["cWidth"] - metrics["gridWidth"]) <= 2, metrics
        assert abs(metrics["nWidth"] - metrics["gridWidth"]) <= 2, metrics
        assert metrics["bodyScrollWidth"] <= metrics["bodyClientWidth"] + 1, metrics
        assert metrics["gridScrollWidth"] <= metrics["gridClientWidth"] + 1, metrics
        assert metrics["docScrollWidth"] <= metrics["docClientWidth"] + 1, metrics


def test_tablet_wide_drawer_renders_console_and_network_logs_two_columns(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Full-width 1024x768 tablet drawer (> 560px) renders .console-net-grid in two columns."""
    with browser_page(1024, 768, has_touch=True) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        _ensure_qa_logs_loaded(page)
        _open_console_net_section(page)

        metrics = _measure_console_net_layout(page)
        assert metrics["containerType"] == "inline-size", metrics
        assert metrics["containerName"] == "inspector", metrics
        assert metrics["bodyClientWidth"] > 560, metrics
        assert metrics["trackCount"] == 2, metrics
        assert metrics["cLeft"] < metrics["nLeft"], metrics
        assert abs(metrics["cTop"] - metrics["nTop"]) <= 4, metrics
        assert metrics["bodyScrollWidth"] <= metrics["bodyClientWidth"] + 1, metrics
        assert metrics["gridScrollWidth"] <= metrics["gridClientWidth"] + 1, metrics
        assert metrics["docScrollWidth"] <= metrics["docClientWidth"] + 1, metrics


def test_mobile_portrait_drawer_stacks_console_and_network_logs_single_column(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """390x844 mobile portrait drawer remains a single column with zero horizontal overflow."""
    with browser_page(390, 844, has_touch=True) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        _ensure_qa_logs_loaded(page)
        _open_console_net_section(page)

        metrics = _measure_console_net_layout(page)
        assert metrics["containerType"] == "inline-size", metrics
        assert metrics["containerName"] == "inspector", metrics
        assert metrics["bodyClientWidth"] <= 560, metrics
        assert metrics["trackCount"] == 1, metrics
        assert abs(metrics["cLeft"] - metrics["nLeft"]) <= 4, metrics
        assert metrics["cBottom"] <= metrics["nTop"] + 1, metrics
        assert metrics["bodyScrollWidth"] <= metrics["bodyClientWidth"] + 1, metrics
        assert metrics["gridScrollWidth"] <= metrics["gridClientWidth"] + 1, metrics
        assert metrics["docScrollWidth"] <= metrics["docClientWidth"] + 1, metrics
