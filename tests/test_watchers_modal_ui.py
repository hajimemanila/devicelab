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


def test_action_history_details_drawer_copy_and_refresh_persistence(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Expanding a failed row shows error + details, copies JSON, and persists across refresh."""
    import json

    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        ok_entry = store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=31,
            caller="mcp",
            summary="tap_element text=Continue",
            details={},
        )
        err_entry = store.record(
            "mock-ios-01",
            "tap_element",
            ok=False,
            elapsed_ms=145,
            caller="api",
            summary="tap_element failed while locating checkout CTA",
            details={
                "error": "Element not found within timeout",
                "selector": "accessibility_id=checkout_submit",
                "stage": "locate_element",
                "active_app": "com.example.shop",
                "coords": {"x": 195, "y": 712},
            },
        )
        assert ok_entry is not None
        assert err_entry is not None
        ok_seq = int(ok_entry["seq"])
        err_seq = int(err_entry["seq"])

        with browser_page(1440, 900) as page:
            page.add_init_script(
                """
                window.__copiedTexts = [];
                Object.defineProperty(navigator, 'clipboard', {
                  configurable: true,
                  value: {
                    writeText: async (text) => {
                      window.__copiedTexts.push(String(text));
                    },
                  },
                });
                """
            )
            page.goto(handle.url, wait_until="networkidle")
            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()

            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()

            err_row = page.locator(
                f'#actionHistoryList .action-history-row[data-action-seq="{err_seq}"]'
            )
            ok_row = page.locator(
                f'#actionHistoryList .action-history-row[data-action-seq="{ok_seq}"]'
            )
            _expect(err_row).to_be_visible()
            _expect(ok_row).to_be_visible()
            _expect(err_row).to_have_class(
                "automation-event-row action-history-row is-error"
            )

            err_toggle = err_row.locator(".action-history-row__toggle")
            _expect(err_toggle).to_have_attribute("aria-expanded", "false")
            _expect(err_toggle).to_have_attribute(
                "aria-controls", f"action-history-details-{err_seq}"
            )

            err_toggle.click()
            _expect(err_toggle).to_have_attribute("aria-expanded", "true")

            err_drawer = err_row.locator(f"#action-history-details-{err_seq}")
            _expect(err_drawer).to_be_visible()

            error_box = err_drawer.locator(".action-history-details__error")
            _expect(error_box).to_be_visible()
            _expect(error_box).to_contain_text("Element not found within timeout")
            _expect(error_box).to_contain_text("tap_element failed while locating checkout CTA")

            details_dl = err_drawer.locator("dl.action-history-details__list")
            _expect(details_dl).to_be_visible()
            _expect(details_dl).to_contain_text("selector")
            _expect(details_dl).to_contain_text("accessibility_id=checkout_submit")
            _expect(details_dl).to_contain_text("stage")
            _expect(details_dl).to_contain_text("locate_element")
            _expect(details_dl).to_contain_text("active_app")
            _expect(details_dl).to_contain_text("com.example.shop")

            coords_pre = details_dl.locator("pre.mono")
            _expect(coords_pre).to_be_visible()
            _expect(coords_pre).to_contain_text('"x": 195')
            _expect(coords_pre).to_contain_text('"y": 712')

            # Expand OK row with empty details: no error block, full summary + Copy button visible
            ok_toggle = ok_row.locator(".action-history-row__toggle")
            ok_toggle.click()
            ok_drawer = ok_row.locator(f"#action-history-details-{ok_seq}")
            _expect(ok_drawer).to_be_visible()
            _expect(ok_drawer.locator(".action-history-details__error")).to_have_count(0)
            _expect(ok_drawer).to_contain_text("tap_element text=Continue")
            _expect(ok_drawer.locator(".action-history-details__copy")).to_be_visible()

            # Refresh preserves both expanded rows
            with page.expect_response(
                lambda resp: "/api/action-history" in resp.url and resp.status == 200
            ):
                page.click("#btnWatchersRefresh")
            _expect(err_row.locator(f"#action-history-details-{err_seq}")).to_be_visible()
            _expect(ok_row.locator(f"#action-history-details-{ok_seq}")).to_be_visible()

            # Copy button writes structured JSON payload and shows toast in #watchersToastStack
            copy_btn = err_row.locator(".action-history-details__copy")
            copy_box = copy_btn.bounding_box()
            assert copy_box is not None
            assert copy_box["width"] >= 44
            assert copy_box["height"] >= 44

            copy_btn.click()
            _expect(page.locator("#watchersToastStack")).to_contain_text(
                f"Copied action #{err_seq}"
            )
            copied_texts = page.evaluate("() => window.__copiedTexts")
            assert len(copied_texts) == 1
            payload = json.loads(copied_texts[0])
            assert payload["seq"] == err_seq
            assert payload["caller"] == "api"
            assert payload["ok"] is False
            assert payload["serial"] == "mock-ios-01"
            assert payload["action"] == "tap_element"
            assert payload["elapsed_ms"] == 145
            assert payload["summary"] == "tap_element failed while locating checkout CTA"
            assert payload["details"]["selector"] == "accessibility_id=checkout_submit"
            assert payload["details"]["coords"] == {"x": 195, "y": 712}
            assert "ts" in payload

            # Closing and reopening the modal clears expanded state
            page.click("#btnCloseWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_hidden()

            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()
            _expect(
                page.locator("#actionHistoryList .action-history-row__details")
            ).to_have_count(0)


def test_action_history_details_drawer_mobile_touch_targets(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Mobile viewport keeps expand/copy touch targets >= 44x44px with no horizontal overflow."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        err_entry = store.record(
            "mock-android-01",
            "swipe",
            ok=False,
            elapsed_ms=92,
            caller="automation",
            summary="swipe blocked by modal dialog on compact screen",
            details={
                "error": "Gesture interrupted by system overlay",
                "direction": "up",
                "coords": {"x1": 195, "y1": 700, "x2": 195, "y2": 200},
            },
        )
        assert err_entry is not None
        err_seq = int(err_entry["seq"])

        with browser_page(390, 844) as page:
            page.goto(handle.url, wait_until="networkidle")
            drawer_toggle = page.locator("#btnToggleDrawer")
            if (
                drawer_toggle.count() > 0
                and drawer_toggle.first.is_visible()
                and drawer_toggle.first.get_attribute("aria-expanded") == "false"
            ):
                drawer_toggle.first.click()
            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()

            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()

            err_row = page.locator(
                f'#actionHistoryList .action-history-row[data-action-seq="{err_seq}"]'
            )
            _expect(err_row).to_be_visible()

            toggle_btn = err_row.locator(".action-history-row__toggle")
            toggle_box = toggle_btn.bounding_box()
            assert toggle_box is not None
            assert toggle_box["width"] >= 44
            assert toggle_box["height"] >= 44

            toggle_btn.click()
            drawer = err_row.locator(f"#action-history-details-{err_seq}")
            _expect(drawer).to_be_visible()

            copy_btn = drawer.locator(".action-history-details__copy")
            copy_box = copy_btn.bounding_box()
            assert copy_box is not None
            assert copy_box["width"] >= 44
            assert copy_box["height"] >= 44

            overflow = page.evaluate(
                """
                () => {
                  const list = document.getElementById('actionHistoryList');
                  return list ? list.scrollWidth - list.clientWidth : 0;
                }
                """
            )
            assert overflow <= 1


def test_action_history_filter_bar_status_caller_search_and_reset(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Filter bar supports status chips, server caller query, debounced search, and reset."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=28,
            caller="mcp",
            summary="tap_element text=Checkout",
        )
        store.record(
            "mock-android-01",
            "tap_element",
            ok=False,
            elapsed_ms=91,
            caller="mcp",
            summary="tap_element timeout waiting for Pay button",
        )
        store.record(
            "mock-ios-01",
            "swipe",
            ok=True,
            elapsed_ms=54,
            caller="api",
            summary="swipe direction=up",
        )
        store.record(
            "mock-ios-01",
            "input_text",
            ok=False,
            elapsed_ms=63,
            caller="automation",
            summary="input_text blocked by keyboard",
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
            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()
            assert history_requests == []

            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(page.locator("#actionHistoryFilterBar")).to_be_visible()
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(4)
            _expect(page.locator("#actionHistoryStatusAll")).to_have_attribute(
                "aria-pressed", "true"
            )
            _expect(page.locator("#actionHistoryStatusOk")).to_have_attribute(
                "aria-pressed", "false"
            )
            _expect(page.locator("#actionHistoryStatusErr")).to_have_attribute(
                "aria-pressed", "false"
            )
            _expect(page.locator("#btnActionHistoryReset")).to_be_disabled()
            _expect(page.locator("#actionHistoryMeta")).to_contain_text("4件")
            _expect(page.locator("#actionHistoryMeta")).to_contain_text("seq:")
            assert len(history_requests) == 1

            # Client-side ERR status chip filters without issuing a network request
            page.click("#actionHistoryStatusErr")
            _expect(page.locator("#actionHistoryStatusErr")).to_have_attribute(
                "aria-pressed", "true"
            )
            _expect(page.locator("#actionHistoryStatusAll")).to_have_attribute(
                "aria-pressed", "false"
            )
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(2)
            _expect(page.locator("#actionHistoryMeta")).to_contain_text("2 / 4件")
            _expect(page.locator("#actionHistoryMeta")).to_contain_text("seq:")
            _expect(page.locator("#btnActionHistoryReset")).to_be_enabled()
            assert len(history_requests) == 1

            # Client-side OK status chip also issues no extra network request
            page.click("#actionHistoryStatusOk")
            _expect(page.locator("#actionHistoryStatusOk")).to_have_attribute(
                "aria-pressed", "true"
            )
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(2)
            assert len(history_requests) == 1

            # Server-backed caller filter queries GET /api/action-history with caller=mcp
            with page.expect_response(
                lambda resp: "/api/action-history" in resp.url
                and "caller=mcp" in resp.url
                and resp.status == 200
            ):
                page.select_option("#actionHistoryCallerFilter", "mcp")
            # Combined with OK chip -> 1 of 2 fetched mcp entries
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(1)
            _expect(page.locator("#actionHistoryList")).to_contain_text("tap_element text=Checkout")
            _expect(page.locator("#actionHistoryMeta")).to_contain_text("1 / 2件")

            # Switch to ERR chip while caller=mcp is active
            page.click("#actionHistoryStatusErr")
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(1)
            _expect(page.locator("#actionHistoryList")).to_contain_text("waiting for Pay button")

            # Toolbar Reset clears status + caller and re-fetches unfiltered history
            with page.expect_response(
                lambda resp: "/api/action-history" in resp.url
                and "caller=" not in resp.url
                and resp.status == 200
            ):
                page.click("#btnActionHistoryReset")
            _expect(page.locator("#actionHistoryStatusAll")).to_have_attribute(
                "aria-pressed", "true"
            )
            _expect(page.locator("#actionHistoryCallerFilter")).to_have_value("")
            _expect(page.locator("#btnActionHistoryReset")).to_be_disabled()
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(4)
            _expect(page.locator("#actionHistoryMeta")).to_contain_text("4件")

            # Debounced keyword search filters client-side by summary, action, serial, device label
            req_count_before_search = len(history_requests)
            page.fill("#actionHistorySearchInput", "keyboard")
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(1)
            _expect(page.locator("#actionHistoryList")).to_contain_text("input_text")
            _expect(page.locator("#actionHistoryMeta")).to_contain_text("1 / 4件")
            assert len(history_requests) == req_count_before_search

            # Search by serial matches iOS rows
            page.fill("#actionHistorySearchInput", "mock-ios-01")
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(2)
            assert len(history_requests) == req_count_before_search

            # Non-matching keyword shows empty-filter message and inline reset button
            page.fill("#actionHistorySearchInput", "nonexistent-keyword-xyz")
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(0)
            _expect(page.locator("#actionHistoryList .action-history-empty-filter")).to_be_visible()
            _expect(page.locator("#actionHistoryList .action-history-empty-reset")).to_be_visible()

            page.click("#actionHistoryList .action-history-empty-reset")
            _expect(page.locator("#actionHistorySearchInput")).to_have_value("")
            _expect(page.locator("#btnActionHistoryReset")).to_be_disabled()
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(4)
            assert len(history_requests) == req_count_before_search


def test_action_history_filter_bar_mobile_touch_targets_and_no_overflow(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Mobile viewport keeps all filter bar controls >= 44x44px with no horizontal overflow."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=35,
            caller="mcp",
            summary="tap_element text=Submit",
        )
        store.record(
            "mock-ios-01",
            "swipe",
            ok=False,
            elapsed_ms=77,
            caller="api",
            summary="swipe failed on compact viewport",
        )

        with browser_page(390, 844) as page:
            page.goto(handle.url, wait_until="networkidle")
            drawer_toggle = page.locator("#btnToggleDrawer")
            if (
                drawer_toggle.count() > 0
                and drawer_toggle.first.is_visible()
                and drawer_toggle.first.get_attribute("aria-expanded") == "false"
            ):
                drawer_toggle.first.click()
            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()

            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(page.locator("#actionHistoryFilterBar")).to_be_visible()

            for selector in (
                "#actionHistoryStatusAll",
                "#actionHistoryStatusOk",
                "#actionHistoryStatusErr",
                "#actionHistoryCallerFilter",
                "#actionHistorySearchInput",
                "#btnActionHistoryReset",
            ):
                box = page.locator(selector).bounding_box()
                assert box is not None, f"Missing bounding box for {selector}"
                assert box["width"] >= 44, f"{selector} width {box['width']} < 44"
                assert box["height"] >= 44, f"{selector} height {box['height']} < 44"

            overflows = page.evaluate(
                """
                () => {
                  const bar = document.getElementById('actionHistoryFilterBar');
                  const panel = document.getElementById('watchersTabPanelHistory');
                  const list = document.getElementById('actionHistoryList');
                  return {
                    bar: bar ? bar.scrollWidth - bar.clientWidth : 0,
                    panel: panel ? panel.scrollWidth - panel.clientWidth : 0,
                    list: list ? list.scrollWidth - list.clientWidth : 0,
                  };
                }
                """
            )
            assert overflows["bar"] <= 1
            assert overflows["panel"] <= 1
            assert overflows["list"] <= 1



