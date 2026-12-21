"""Playwright UI contract tests for Phase 7.5 Watchers & Events cockpit modal."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _expect(target: Any) -> Any:
    return pytest.importorskip("playwright.sync_api").expect(target)


def _ensure_automation_accordion_open(page: Any) -> None:
    btn = page.locator("#btnOpenWatchersModal")
    if btn.count() == 0 or not btn.first.is_visible():
        toggle = page.locator('[data-accordion-toggle="automation"]')
        toggle.click()
    _expect(btn).to_be_visible()


def test_watchers_modal_not_polled_on_initial_load(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Initial overview keeps #watchersModal closed and never polls /api/automations/events."""
    event_requests: list[str] = []

    with browser_page(1440, 900) as page:
        page.on(
            "request",
            lambda req: event_requests.append(req.url)
            if "/api/automations/events" in req.url
            else None,
        )
        page.goto(live_server_url, wait_until="networkidle")
        _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()
        _expect(page.locator("#watchersModal")).to_be_hidden()
        assert event_requests == []

        _ensure_automation_accordion_open(page)
        assert event_requests == []


def test_watchers_tile_badge_modal_events_and_disarm(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Overview badge appears for armed watcher; modal displays events and disarms cleanly."""
    with run_mock_server(tmp_path) as handle:
        runner = handle.app.state.automation_runner
        runner.arm_watcher(
            watcher_id="w_ui_smoke",
            name="Pay Watcher UI",
            serials=["mock-android-01"],
            trigger={"type": "ui_element", "contains_any": ["Pay Now"]},
            action={"type": "emit_only"},
        )
        asyncio.run(
            runner.event_store.append_async(
                serial="mock-android-01",
                source_id="w_ui_smoke",
                source_kind="watcher",
                event_type="triggered",
                summary="ui_element matched: [REDACTED_CODE]",
            )
        )

        delete_calls: list[tuple[str, str]] = []
        with browser_page(1440, 900) as page:
            page.on(
                "request",
                lambda req: delete_calls.append((req.method, req.url))
                if "/api/automations/watchers/" in req.url and req.method == "DELETE"
                else None,
            )
            page.goto(handle.url, wait_until="networkidle")

            badge = page.locator(
                '.device-card[data-serial="mock-android-01"] .watcher-tile-badge'
            )
            _expect(badge).to_be_visible()
            _expect(badge).to_have_text("W:1")

            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")

            _expect(page.locator("#watchersModal")).to_be_visible()
            _expect(
                page.locator('#watchersActiveList .watcher-card[data-watcher-id="w_ui_smoke"]')
            ).to_be_visible()
            _expect(page.locator("#watchersEventsList .automation-event-row")).to_have_count(1)
            _expect(page.locator("#watchersEventsList")).to_contain_text("[REDACTED_CODE]")

            page.click('[data-disarm-watcher="w_ui_smoke"]')
            _expect(
                page.locator('#watchersActiveList .watcher-card[data-watcher-id="w_ui_smoke"]')
            ).to_have_count(0)
            _expect(page.locator("#watchersSummaryBadge")).to_have_text("0 active")
            assert len(delete_calls) == 1
            assert "/api/automations/watchers/w_ui_smoke" in delete_calls[0][1]


def test_watchers_modal_action_history_tab_lazy_and_filter(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Action History stays unpolled when closed and filters cleanly by serial when active."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=42,
            caller="mcp",
            summary="tap_element text=OK",
        )
        store.record(
            "mock-ios-01",
            "swipe",
            ok=False,
            elapsed_ms=88,
            caller="api",
            summary="swipe err=blocked",
        )

        history_requests: list[str] = []
        with browser_page(1440, 900) as page:
            page.on(
                "request",
                lambda req: history_requests.append(req.url)
                if "/api/action-history" in req.url
                else None,
            )
            page.goto(handle.url, wait_until="networkidle")
            _expect(page.locator("#watchersModal")).to_be_hidden()
            assert history_requests == []

            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()
            # Default tab is Watcher Events, so Action History is still untouched.
            assert history_requests == []

            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(2)
            _expect(page.locator("#actionHistoryList")).to_contain_text("tap_element")
            _expect(page.locator("#actionHistoryList")).to_contain_text("42ms")
            _expect(page.locator("#actionHistoryList")).to_contain_text("mcp")
            _expect(page.locator("#actionHistoryList")).to_contain_text("api")
            assert len(history_requests) == 1

            page.select_option("#watchersSerialFilter", "mock-android-01")
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(1)
            _expect(page.locator("#actionHistoryList")).to_contain_text("tap_element text=OK")
            assert any("serial=mock-android-01" in u for u in history_requests)

