"""Playwright regression tests for unified empty and error recovery states across cockpit views."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _intercept_devices_empty(page: Any) -> dict[str, int]:
    """Intercept GET /api/devices to return an empty list until released."""
    state = {"count": 0, "empty": True}

    def _handle(route: Any) -> None:
        state["count"] += 1
        if state["empty"]:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps([]),
            )
        else:
            route.continue_()

    page.route("**/api/devices", _handle)
    return state


def _intercept_devices_500(page: Any, detail: str = "backend unavailable") -> dict[str, Any]:
    """Intercept GET /api/devices to return HTTP 500 until released."""
    state: dict[str, Any] = {"count": 0, "fail": True}

    def _handle(route: Any) -> None:
        state["count"] += 1
        if state["fail"]:
            route.fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"detail": detail}),
            )
        else:
            route.continue_()

    page.route("**/api/devices", _handle)
    return state


@pytest.mark.parametrize("viewport", [(1280, 720), (390, 844)])
def test_empty_fleet_renders_recovery_cards_in_grid_and_inspector(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    viewport: tuple[int, int],
) -> None:
    """Zero devices shows recovery cards with Retry in #gridView and #inspectorBody."""
    width, height = viewport
    with browser_page(width, height) as page:
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        _intercept_devices_empty(page)

        page.goto(live_server_url, wait_until="networkidle")
        grid_card = page.locator('#gridView .cockpit-empty-state[data-fleet-status="ready"]')
        grid_card.wait_for(state="visible", timeout=10_000)

        grid_box = grid_card.bounding_box()
        assert grid_box is not None and grid_box["height"] > 0 and grid_box["width"] > 0
        assert page.locator("#gridView .device-card").count() == 0
        assert page.locator("#gridLayoutMeta").text_content() == "0台"

        grid_retry = grid_card.locator('button[data-action="retry-devices"]')
        assert grid_retry.is_visible()
        assert grid_retry.is_enabled()

        if width <= 1024:
            retry_box = grid_retry.bounding_box()
            assert retry_box is not None
            assert retry_box["height"] >= 44
            assert retry_box["width"] >= 44

            drawer_toggle = page.locator("#btnToggleDrawer")
            if drawer_toggle.get_attribute("aria-expanded") != "true":
                drawer_toggle.click()

        inspector_card = page.locator(
            '#inspectorBody .cockpit-empty-state[data-fleet-status="ready"]'
        )
        inspector_card.wait_for(state="visible", timeout=10_000)
        inspector_box = inspector_card.bounding_box()
        assert inspector_box is not None and inspector_box["height"] > 0
        assert inspector_card.locator('button[data-action="retry-devices"]').is_visible()

        overflow = page.evaluate(
            "() => document.documentElement.scrollWidth <= window.innerWidth"
        )
        assert overflow is True
        assert page_errors == []


def test_empty_fleet_compare_view_shows_single_recovery_card_and_recovers_on_retry(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Empty QA compare view replaces three empty dropdowns with a recovery card and recovers."""
    with browser_page(1280, 720) as page:
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        req_state = _intercept_devices_empty(page)

        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.locator('#gridView .cockpit-empty-state[data-fleet-status="ready"]').wait_for(
            state="visible", timeout=10_000
        )

        page.click('[data-view="compare"]')
        compare_card = page.locator(
            '#compareSlots .cockpit-empty-state[data-empty-surface="compare"]'
        )
        compare_card.wait_for(state="visible", timeout=10_000)

        assert page.locator("#compareSlots .compare-slot").count() == 0
        assert page.locator("#compareSlots select").count() == 0
        diff_text = page.locator("#compareDiffStrip").text_content() or ""
        assert "0台" in diff_text

        # Allow /api/devices to return mock devices and click Retry
        before_clicks = req_state["count"]
        req_state["empty"] = False
        compare_card.locator('button[data-action="retry-devices"]').click()

        page.locator("#compareSlots .compare-slot").first.wait_for(state="visible", timeout=10_000)
        assert req_state["count"] > before_clicks
        assert page.locator("#compareSlots .compare-slot").count() == 3
        assert page.locator("#compareSlots .cockpit-empty-state").count() == 0
        assert page.locator("#inspectorBody .cockpit-empty-state").count() == 0
        assert page.locator("#inspectorBody .accordion-section").count() > 0
        assert page_errors == []


def test_startup_http_500_has_no_pageerror_and_recovers_via_retry(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """HTTP 500 on startup records zero pageerror, renders error recovery, and recovers on Retry."""
    with browser_page(1280, 720) as page:
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        req_state = _intercept_devices_500(page, detail="backend unavailable")

        page.goto(live_server_url, wait_until="networkidle")
        grid_error = page.locator(
            '#gridView .cockpit-empty-state.is-error[data-fleet-status="error"]'
        )
        grid_error.wait_for(state="visible", timeout=10_000)

        assert "backend unavailable" in (grid_error.text_content() or "")
        assert page.locator("#gridLayoutMeta").text_content() == "0台"

        inspector_error = page.locator(
            '#inspectorBody .cockpit-empty-state.is-error[data-fleet-status="error"]'
        )
        inspector_error.wait_for(state="visible", timeout=10_000)
        assert "backend unavailable" in (inspector_error.text_content() or "")

        # Live monitor remains active and zero unhandled rejections occurred
        assert page.locator("#btnLiveMonitor").get_attribute("aria-pressed") == "true"
        assert page_errors == []

        # Recover backend and click Retry in grid error card
        before_retry = req_state["count"]
        req_state["fail"] = False
        grid_error.locator('button[data-action="retry-devices"]').click()

        page.locator("#gridView .device-card").first.wait_for(state="visible", timeout=10_000)
        assert req_state["count"] > before_retry
        assert page.locator("#gridView .cockpit-empty-state").count() == 0
        assert page.locator("#inspectorBody .cockpit-empty-state").count() == 0
        assert page.locator("#inspectorBody .accordion-section").count() > 0
        assert page.locator("#gridLayoutMeta").text_content() != "0台"
        assert page_errors == []
