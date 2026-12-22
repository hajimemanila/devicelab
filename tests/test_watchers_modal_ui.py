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


def test_watchers_modal_stale_responses_never_overwrite_newer_results(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Rapid serial filter changes abort prior fetches and ignore out-of-order stale responses."""
    with run_mock_server(tmp_path) as handle:
        runner = handle.app.state.automation_runner
        asyncio.run(
            runner.event_store.append_async(
                serial="mock-android-01",
                source_id="w_android",
                source_kind="watcher",
                event_type="triggered",
                summary="android-stale-event",
            )
        )
        asyncio.run(
            runner.event_store.append_async(
                serial="mock-ios-01",
                source_id="w_ios",
                source_kind="watcher",
                event_type="triggered",
                summary="ios-fresh-event",
            )
        )
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=25,
            caller="mcp",
            summary="android-stale-action",
        )
        store.record(
            "mock-ios-01",
            "swipe",
            ok=True,
            elapsed_ms=33,
            caller="api",
            summary="ios-fresh-action",
        )

        with browser_page(1440, 900) as page:
            page.add_init_script(
                """
                (() => {
                  const origFetch = window.fetch.bind(window);
                  window.__heldRequests = [];
                  window.__holdPrefixes = [];
                  window.fetch = (input, init = {}) => {
                    const url = typeof input === 'string' ? input : String(input?.url || '');
                    const shouldHold = window.__holdPrefixes.some((p) => url.includes(p));
                    if (!shouldHold) {
                      return origFetch(input, init);
                    }
                    const entry = {
                      url,
                      aborted: Boolean(init?.signal?.aborted),
                      release: null,
                    };
                    if (init?.signal) {
                      init.signal.addEventListener('abort', () => {
                        entry.aborted = true;
                      });
                    }
                    const responsePromise = origFetch(input, { ...init, signal: undefined });
                    return new Promise((resolve, reject) => {
                      entry.release = () => responsePromise.then(resolve, reject);
                      window.__heldRequests.push(entry);
                    });
                  };
                })();
                """
            )
            page.goto(handle.url, wait_until="networkidle")
            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()
            _expect(page.locator("#watchersEventsList .automation-event-row")).to_have_count(2)

            # Hold the first /api/automations/events request (mock-android-01), then switch quickly
            # to mock-ios-01 so the newer response arrives first and the stale one resolves later.
            page.evaluate(
                "() => { window.__holdPrefixes = ["
                "'/api/automations/events?order=desc&limit=50&serial=mock-android-01']; }"
            )
            page.select_option("#watchersSerialFilter", "mock-android-01")
            page.wait_for_function("() => window.__heldRequests.length === 1")

            page.select_option("#watchersSerialFilter", "mock-ios-01")
            _expect(page.locator("#watchersEventsList .automation-event-row")).to_have_count(1)
            _expect(page.locator("#watchersEventsList")).to_contain_text("ios-fresh-event")

            first_ev_aborted = page.evaluate("() => window.__heldRequests[0].aborted")
            assert first_ev_aborted is True

            # Even if the stale response resolves late without AbortError, seq guard drops it.
            page.evaluate("() => window.__heldRequests[0].release()")
            page.wait_for_timeout(120)
            _expect(page.locator("#watchersEventsList .automation-event-row")).to_have_count(1)
            _expect(page.locator("#watchersEventsList")).to_contain_text("ios-fresh-event")
            _expect(page.locator("#watchersEventsList")).not_to_contain_text("android-stale-event")

            # Repeat stale-response rejection test on Action History tab.
            page.evaluate("() => { window.__heldRequests = []; window.__holdPrefixes = []; }")
            page.select_option("#watchersSerialFilter", "")
            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(2)

            page.evaluate(
                "() => { window.__holdPrefixes = ["
                "'/api/action-history?order=desc&limit=50&serial=mock-android-01']; }"
            )
            page.select_option("#watchersSerialFilter", "mock-android-01")
            page.wait_for_function("() => window.__heldRequests.length === 1")

            page.select_option("#watchersSerialFilter", "mock-ios-01")
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(1)
            _expect(page.locator("#actionHistoryList")).to_contain_text("ios-fresh-action")

            first_hist_aborted = page.evaluate("() => window.__heldRequests[0].aborted")
            assert first_hist_aborted is True

            page.evaluate("() => window.__heldRequests[0].release()")
            page.wait_for_timeout(120)
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(1)
            _expect(page.locator("#actionHistoryList")).to_contain_text("ios-fresh-action")
            _expect(page.locator("#actionHistoryList")).not_to_contain_text("android-stale-action")


def test_watchers_modal_reopen_on_action_history_fetches_active_tab_only(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Reopening #watchersModal while Action History is active fetches history and not events."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=20,
            caller="mcp",
            summary="initial-action-row",
        )

        event_requests: list[str] = []
        history_requests: list[str] = []
        with browser_page(1440, 900) as page:
            page.on(
                "request",
                lambda req: event_requests.append(req.url)
                if "/api/automations/events" in req.url
                else (
                    history_requests.append(req.url)
                    if "/api/action-history" in req.url
                    else None
                ),
            )
            page.goto(handle.url, wait_until="networkidle")
            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()

            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(page.locator("#actionHistoryList")).to_contain_text("initial-action-row")

            page.click("#btnCloseWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_hidden()

            store.record(
                "mock-ios-01",
                "swipe",
                ok=True,
                elapsed_ms=41,
                caller="api",
                summary="reopen-fresh-action-row",
            )
            event_requests.clear()
            history_requests.clear()

            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(2)
            _expect(page.locator("#actionHistoryList")).to_contain_text("reopen-fresh-action-row")
            assert len(history_requests) == 1
            assert event_requests == []


def test_watchers_modal_refresh_busy_state_and_close_cleanup(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Refresh shows busy state on both tabs, and closing aborts in-flight fetches & timers."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=30,
            caller="mcp",
            summary="busy-check-row",
        )

        history_requests: list[str] = []
        with browser_page(1440, 900) as page:
            page.add_init_script(
                """
                (() => {
                  const origFetch = window.fetch.bind(window);
                  window.__heldRequests = [];
                  window.__holdPrefixes = [];
                  window.fetch = (input, init = {}) => {
                    const url = typeof input === 'string' ? input : String(input?.url || '');
                    const shouldHold = window.__holdPrefixes.some((p) => url.includes(p));
                    if (!shouldHold) {
                      return origFetch(input, init);
                    }
                    const entry = {
                      url,
                      aborted: Boolean(init?.signal?.aborted),
                      release: null,
                    };
                    return new Promise((resolve, reject) => {
                      const onAbort = () => {
                        entry.aborted = true;
                        const err = new DOMException('Aborted', 'AbortError');
                        reject(err);
                      };
                      if (init?.signal) {
                        if (init.signal.aborted) {
                          onAbort();
                          return;
                        }
                        init.signal.addEventListener('abort', onAbort, { once: true });
                      }
                      entry.release = () => {
                        origFetch(input, init).then(resolve, reject);
                      };
                      window.__heldRequests.push(entry);
                    });
                  };

                  const OrigWS = window.WebSocket;
                  window.__testWs = null;
                  window.WebSocket = function (...args) {
                    const ws = new OrigWS(...args);
                    window.__testWs = ws;
                    return ws;
                  };
                  window.WebSocket.prototype = OrigWS.prototype;
                  window.WebSocket.CONNECTING = OrigWS.CONNECTING;
                  window.WebSocket.OPEN = OrigWS.OPEN;
                  window.WebSocket.CLOSING = OrigWS.CLOSING;
                  window.WebSocket.CLOSED = OrigWS.CLOSED;
                })();
                """
            )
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

            refresh_btn = page.locator("#btnWatchersRefresh")

            # 1. Busy state on Watcher Events tab
            page.evaluate(
                "() => { window.__heldRequests = []; "
                "window.__holdPrefixes = ['/api/automations/events']; }"
            )
            refresh_btn.click()
            page.wait_for_function("() => window.__heldRequests.length === 1")
            _expect(refresh_btn).to_be_disabled()
            _expect(refresh_btn).to_have_attribute("aria-busy", "true")
            assert "is-loading" in (refresh_btn.get_attribute("class") or "")

            page.evaluate("() => window.__heldRequests[0].release()")
            _expect(refresh_btn).to_be_enabled()
            _expect(refresh_btn).not_to_have_attribute("aria-busy", "true")
            assert "is-loading" not in (refresh_btn.get_attribute("class") or "")

            # 2. Busy state on Action History tab
            page.evaluate("() => { window.__heldRequests = []; window.__holdPrefixes = []; }")
            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(page.locator("#actionHistoryList .action-history-row")).to_have_count(1)

            page.evaluate(
                "() => { window.__heldRequests = []; "
                "window.__holdPrefixes = ['/api/action-history']; }"
            )
            refresh_btn.click()
            page.wait_for_function("() => window.__heldRequests.length === 1")
            _expect(refresh_btn).to_be_disabled()
            _expect(refresh_btn).to_have_attribute("aria-busy", "true")
            assert "is-loading" in (refresh_btn.get_attribute("class") or "")

            page.evaluate("() => window.__heldRequests[0].release()")
            _expect(refresh_btn).to_be_enabled()
            _expect(refresh_btn).not_to_have_attribute("aria-busy", "true")
            assert "is-loading" not in (refresh_btn.get_attribute("class") or "")

            # 3. Closing while Action History refresh is in flight aborts fetch & resets busy state
            page.evaluate(
                "() => { window.__heldRequests = []; "
                "window.__holdPrefixes = ['/api/action-history']; }"
            )
            refresh_btn.click()
            page.wait_for_function("() => window.__heldRequests.length === 1")
            _expect(refresh_btn).to_be_disabled()

            page.click("#btnCloseWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_hidden()
            page.wait_for_function("() => window.__heldRequests[0]?.aborted === true")
            _expect(refresh_btn).to_be_enabled()
            _expect(refresh_btn).not_to_have_attribute("aria-busy", "true")

            # 4. Closing cancels pending actionHistoryRefreshTimer so zero fetches fire while closed
            page.evaluate("() => { window.__heldRequests = []; window.__holdPrefixes = []; }")
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(refresh_btn).to_be_enabled()

            history_requests.clear()
            page.evaluate(
                """
                () => {
                  window.__testWs?.dispatchEvent(
                    new MessageEvent('message', {
                      data: JSON.stringify({
                        type: 'action_pulse',
                        serial: 'mock-android-01',
                        action: 'tap',
                        ok: true,
                      }),
                    })
                  );
                  document.getElementById('btnCloseWatchersModal')?.click();
                }
                """
            )
            _expect(page.locator("#watchersModal")).to_be_hidden()
            page.wait_for_timeout(400)
            assert history_requests == []


def test_watchers_modal_ws_automation_updated_skips_events_on_action_history_tab(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """WebSocket automation_updated refreshes automations but skips events on Action History tab."""
    with run_mock_server(tmp_path) as handle:
        automations_requests: list[str] = []
        event_requests: list[str] = []
        with browser_page(1440, 900) as page:
            page.add_init_script(
                """
                (() => {
                  const OrigWS = window.WebSocket;
                  window.__testWs = null;
                  window.WebSocket = function (...args) {
                    const ws = new OrigWS(...args);
                    window.__testWs = ws;
                    return ws;
                  };
                  window.WebSocket.prototype = OrigWS.prototype;
                  window.WebSocket.CONNECTING = OrigWS.CONNECTING;
                  window.WebSocket.OPEN = OrigWS.OPEN;
                  window.WebSocket.CLOSING = OrigWS.CLOSING;
                  window.WebSocket.CLOSED = OrigWS.CLOSED;
                })();
                """
            )
            page.on(
                "request",
                lambda req: event_requests.append(req.url)
                if "/api/automations/events" in req.url
                else (
                    automations_requests.append(req.url)
                    if req.url.rstrip("/").endswith("/api/automations")
                    else None
                ),
            )
            page.goto(handle.url, wait_until="networkidle")
            _ensure_automation_accordion_open(page)
            page.click("#btnOpenWatchersModal")
            _expect(page.locator("#watchersModal")).to_be_visible()

            page.click("#tabActionHistory")
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()

            automations_requests.clear()
            event_requests.clear()

            with page.expect_response(
                lambda resp: resp.url.rstrip("/").endswith("/api/automations")
                and resp.status == 200
            ):
                page.evaluate(
                    """
                    () => {
                      window.__testWs?.dispatchEvent(
                        new MessageEvent('message', {
                          data: JSON.stringify({
                            type: 'automation_updated',
                            payload: { active_watcher_count: 0 },
                          }),
                        })
                      );
                    }
                    """
                )
            page.wait_for_timeout(150)
            assert len(automations_requests) >= 1
            assert event_requests == []


@pytest.mark.parametrize(("width", "height"), [(390, 844), (844, 390)])
def test_watchers_modal_mobile_targets_roving_tabs_toolbar_and_landscape(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
) -> None:
    """Mobile portrait/landscape keeps 44px tab targets, roving tabindex, and scoped toolbar."""
    with run_mock_server(tmp_path) as handle:
        runner = handle.app.state.automation_runner
        runner.arm_watcher(
            watcher_id="w_mobile_tab",
            name="Mobile Tab Watcher",
            serials=["mock-android-01"],
            trigger={"type": "ui_element", "contains_any": ["Continue"]},
            action={"type": "emit_only"},
        )
        asyncio.run(
            runner.event_store.append_async(
                serial="mock-android-01",
                source_id="w_mobile_tab",
                source_kind="watcher",
                event_type="triggered",
                summary="mobile watcher event row",
            )
        )
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "tap_element",
            ok=True,
            elapsed_ms=29,
            caller="mcp",
            summary="tap_element text=Continue",
        )

        with browser_page(width, height) as page:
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

            tab_events = page.locator("#tabWatcherEvents")
            tab_history = page.locator("#tabActionHistory")
            disarm_btn = page.locator("#btnWatchersDisarmDevice")

            # Both tabs and toolbar touch targets meet >= 44x44px on mobile portrait & landscape.
            for selector in (
                "#tabWatcherEvents",
                "#tabActionHistory",
                "#btnCloseWatchersModal",
                "#btnWatchersRefresh",
                "#btnWatchersDisarmDevice",
            ):
                box = page.locator(selector).bounding_box()
                assert box is not None, f"Missing bounding box for {selector}"
                assert box["width"] >= 44, f"{selector} width {box['width']} < 44"
                assert box["height"] >= 44, f"{selector} height {box['height']} < 44"

            # Initial Watcher Events tab: roving tabindex & visible disabled Disarm Device button.
            _expect(tab_events).to_have_attribute("aria-selected", "true")
            _expect(tab_events).to_have_attribute("tabindex", "0")
            _expect(tab_history).to_have_attribute("aria-selected", "false")
            _expect(tab_history).to_have_attribute("tabindex", "-1")
            _expect(disarm_btn).to_be_visible()
            _expect(disarm_btn).to_be_disabled()

            # Selecting a serial enables Disarm Device on Watcher Events.
            page.select_option("#watchersSerialFilter", "mock-android-01")
            _expect(disarm_btn).to_be_enabled()

            # Switching to Action History syncs roving tabindex and hides Disarm Device.
            tab_history.click()
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            _expect(tab_history).to_have_attribute("aria-selected", "true")
            _expect(tab_history).to_have_attribute("tabindex", "0")
            _expect(tab_events).to_have_attribute("aria-selected", "false")
            _expect(tab_events).to_have_attribute("tabindex", "-1")
            _expect(disarm_btn).to_be_hidden()

            # Switching back via ArrowLeft restores roving tabindex & Disarm Device enabled state.
            tab_history.focus()
            page.keyboard.press("ArrowLeft")
            _expect(page.locator("#watchersTabPanelEvents")).to_be_visible()
            _expect(tab_events).to_have_attribute("aria-selected", "true")
            _expect(tab_events).to_have_attribute("tabindex", "0")
            _expect(tab_history).to_have_attribute("aria-selected", "false")
            _expect(tab_history).to_have_attribute("tabindex", "-1")
            _expect(disarm_btn).to_be_visible()
            _expect(disarm_btn).to_be_enabled()

            # Clearing serial filter re-disables Disarm Device.
            page.select_option("#watchersSerialFilter", "")
            _expect(disarm_btn).to_be_disabled()

            if height <= 500:
                modal_box = page.locator("#watchersModal").bounding_box()
                body_box = page.locator("#watchersModal .watchers-modal__body").bounding_box()
                assert modal_box is not None and body_box is not None
                assert modal_box["y"] >= 0
                assert modal_box["y"] + modal_box["height"] <= height + 1
                assert body_box["y"] < 170, (
                    f"Landscape chrome too tall: body starts at y={body_box['y']}"
                )
                assert body_box["height"] >= 160, (
                    f"Landscape body clipped: height={body_box['height']}"
                )
                watcher_card = page.locator(
                    '#watchersActiveList .watcher-card[data-watcher-id="w_mobile_tab"]'
                )
                _expect(watcher_card).to_be_visible()
                overflow = page.evaluate(
                    """
                    () => {
                      const body = document.querySelector('#watchersModal .watchers-modal__body');
                      return body ? body.scrollWidth - body.clientWidth : 0;
                    }
                    """
                )
                assert overflow <= 1


def test_watchers_modal_escape_does_not_exit_overview_tap_aim_mode(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Pressing Escape while #watchersModal is open closes modal without exiting tap-aim mode."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        serial = "mock-android-01"
        aim_btn = page.locator(f'[data-card-tap-aim="{serial}"]')
        _expect(aim_btn).to_be_visible()
        aim_btn.click()
        _expect(aim_btn).to_have_attribute("aria-pressed", "true")

        _ensure_automation_accordion_open(page)
        page.click("#btnOpenWatchersModal")
        _expect(page.locator("#watchersModal")).to_be_visible()

        page.keyboard.press("Escape")
        _expect(page.locator("#watchersModal")).to_be_hidden()
        _expect(aim_btn).to_have_attribute("aria-pressed", "true")


def _trigger_live_monitor_tick(page: Any, *, jump_ms: int = 10_500) -> None:
    """Advance virtual clock past the 10s throttle and let a live-monitor sweep complete."""
    if jump_ms > 0:
        page.clock.fast_forward(jump_ms)
        page.wait_for_timeout(250)
    page.clock.run_for(1_600)
    page.wait_for_timeout(250)


def test_automations_fetch_deduplicates_concurrent_and_retries_after_error(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Concurrent non-forced fetches share one request; transient errors do not lock out retries."""
    with browser_page(1440, 900) as page:
        page.clock.install()
        page.add_init_script(
            """
            (() => {
              const origFetch = window.fetch.bind(window);
              window.__autoCtrl = {
                calls: 0,
                holdNext: false,
                failNext: false,
                resolvers: [],
              };
              window.fetch = (input, init) => {
                const url = typeof input === 'string' ? input : input?.url || '';
                if (url.endsWith('/api/automations')) {
                  const ctrl = window.__autoCtrl;
                  ctrl.calls += 1;
                  if (ctrl.failNext) {
                    ctrl.failNext = false;
                    return Promise.resolve(
                      new Response(JSON.stringify({ detail: 'transient error' }), {
                        status: 500,
                        headers: { 'Content-Type': 'application/json' },
                      })
                    );
                  }
                  if (ctrl.holdNext) {
                    ctrl.holdNext = false;
                    return new Promise((resolve) => {
                      ctrl.resolvers.push(() =>
                        resolve(
                          new Response(
                            JSON.stringify({
                              scripts: [],
                              devices: {},
                              metric_by_serial: {},
                              latest_event_seq: 1,
                              skip_by_serial: {},
                              watchers: [],
                              active_watcher_count: 0,
                            }),
                            {
                              status: 200,
                              headers: { 'Content-Type': 'application/json' },
                            }
                          )
                        )
                      );
                    });
                  }
                }
                return origFetch(input, init);
              };
            })();
            """
        )
        page.goto(live_server_url, wait_until="networkidle")
        _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()

        # Open Automation accordion so live monitor is eligible to poll /api/automations.
        _ensure_automation_accordion_open(page)
        page.wait_for_timeout(150)

        # Hold the next poll in flight and advance clock past 10s.
        page.evaluate(
            """
            () => {
              window.__autoCtrl.calls = 0;
              window.__autoCtrl.holdNext = true;
            }
            """
        )
        _trigger_live_monitor_tick(page, jump_ms=10_500)
        assert page.evaluate("() => window.__autoCtrl.calls") == 1
        assert page.evaluate("() => window.__autoCtrl.resolvers.length") == 1

        # Subsequent live-monitor ticks while still in flight must deduplicate (0 new requests).
        _trigger_live_monitor_tick(page, jump_ms=10_500)
        assert page.evaluate("() => window.__autoCtrl.calls") == 1

        # Release the in-flight request.
        page.evaluate("() => { window.__autoCtrl.resolvers.shift()(); }")
        page.wait_for_timeout(150)

        # Transient error must NOT set a 10-second lockout: next tick (~1.5s) retries immediately.
        page.evaluate(
            """
            () => {
              window.__autoCtrl.calls = 0;
              window.__autoCtrl.failNext = true;
            }
            """
        )
        page.clock.fast_forward(10_500)
        page.wait_for_timeout(250)
        assert page.evaluate("() => window.__autoCtrl.calls") == 1

        # Only ~1.6s later (well under 10s), the retry fires and succeeds.
        page.clock.run_for(1_600)
        page.wait_for_timeout(250)
        assert page.evaluate("() => window.__autoCtrl.calls") == 2


def test_automations_fetch_sequence_guard_and_skip_unchanged_render(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Out-of-order older responses are ignored and unchanged snapshots skip DOM re-renders."""
    with run_mock_server(tmp_path) as handle, browser_page(1440, 900) as page:
        page.clock.install()
        page.add_init_script(
            """
            (() => {
              const OrigWS = window.WebSocket;
              window.__testWs = null;
              window.WebSocket = function (...args) {
                const ws = new OrigWS(...args);
                window.__testWs = ws;
                return ws;
              };
              window.WebSocket.prototype = OrigWS.prototype;
              window.WebSocket.CONNECTING = OrigWS.CONNECTING;
              window.WebSocket.OPEN = OrigWS.OPEN;
              window.WebSocket.CLOSING = OrigWS.CLOSING;
              window.WebSocket.CLOSED = OrigWS.CLOSED;

              const origFetch = window.fetch.bind(window);
              window.__seqCtrl = {
                mode: 'passthrough',
                deferred: [],
                staticPayload: null,
                calls: 0,
              };
              window.fetch = (input, init) => {
                const url = typeof input === 'string' ? input : input?.url || '';
                if (url.endsWith('/api/automations')) {
                  const ctrl = window.__seqCtrl;
                  ctrl.calls += 1;
                  if (ctrl.mode === 'deferred') {
                    return new Promise((resolve) => {
                      ctrl.deferred.push((payload) =>
                        resolve(
                          new Response(JSON.stringify(payload), {
                            status: 200,
                            headers: { 'Content-Type': 'application/json' },
                          })
                        )
                      );
                    });
                  }
                  if (ctrl.mode === 'static') {
                    return Promise.resolve(
                      new Response(JSON.stringify(ctrl.staticPayload), {
                        status: 200,
                        headers: { 'Content-Type': 'application/json' },
                      })
                    );
                  }
                }
                return origFetch(input, init);
              };
            })();
            """
        )
        page.goto(handle.url, wait_until="networkidle")
        _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()
        _ensure_automation_accordion_open(page)
        page.wait_for_timeout(150)

        # Switch to deferred mode: start a slow non-forced poll, then a faster forced refresh.
        page.evaluate(
            """
            () => {
              window.__seqCtrl.mode = 'deferred';
              window.__seqCtrl.deferred = [];
            }
            """
        )
        _trigger_live_monitor_tick(page, jump_ms=10_500)
        assert page.evaluate("() => window.__seqCtrl.deferred.length") == 1

        # Trigger a forced refresh via WS automation_updated while the first poll is in flight.
        page.evaluate(
            """
            () => {
              window.__testWs?.dispatchEvent(
                new MessageEvent('message', {
                  data: JSON.stringify({
                    type: 'automation_updated',
                    payload: { active_watcher_count: 2 },
                  }),
                })
              );
            }
            """
        )
        page.clock.run_for(400)
        page.wait_for_timeout(150)
        assert page.evaluate("() => window.__seqCtrl.deferred.length") == 2

        # Resolve the newer forced response first, then the stale non-forced response.
        page.evaluate(
            """
            () => {
              const makeSnap = (seq, ids) => ({
                scripts: [],
                devices: {},
                metric_by_serial: {},
                latest_event_seq: seq,
                skip_by_serial: {},
                watchers: ids.map((id) => ({
                  watcher_id: id,
                  name: id,
                  serials: ['mock-android-01'],
                })),
                active_watcher_count: ids.length,
              });
              window.__newerSnap = makeSnap(20, ['w_new_1', 'w_new_2']);
              window.__staleSnap = makeSnap(10, ['w_stale']);
              window.__seqCtrl.deferred[1](window.__newerSnap);
            }
            """
        )
        badge = page.locator(
            '.device-card[data-serial="mock-android-01"] .watcher-tile-badge'
        )
        _expect(badge).to_have_text("W:2")

        # Now settle the older request; sequence guard must discard it so W:2 remains.
        page.evaluate("() => { window.__seqCtrl.deferred[0](window.__staleSnap); }")
        page.wait_for_timeout(150)
        _expect(badge).to_have_text("W:2")

        # Observe DOM mutations on #gridView to verify unchanged snapshots skip re-renders.
        page.evaluate(
            """
            () => {
              window.__seqCtrl.mode = 'static';
              window.__seqCtrl.staticPayload = window.__newerSnap;
              window.__gridMutations = 0;
              const grid = document.getElementById('gridView');
              window.__gridObserver = new MutationObserver(() => {
                window.__gridMutations += 1;
              });
              window.__gridObserver.observe(grid, { childList: true, subtree: true });
            }
            """
        )
        page.evaluate(
            """
            () => {
              window.__testWs?.dispatchEvent(
                new MessageEvent('message', {
                  data: JSON.stringify({
                    type: 'automation_updated',
                    payload: { active_watcher_count: 2 },
                  }),
                })
              );
            }
            """
        )
        page.clock.run_for(450)
        page.wait_for_timeout(150)
        assert page.evaluate("() => window.__gridMutations") == 0

        # Sending a changed snapshot must re-render #deviceGrid and update the badge.
        page.evaluate(
            """
            () => {
              window.__seqCtrl.staticPayload = {
                ...window.__newerSnap,
                latest_event_seq: 21,
                watchers: [window.__newerSnap.watchers[0]],
                active_watcher_count: 1,
              };
              window.__testWs?.dispatchEvent(
                new MessageEvent('message', {
                  data: JSON.stringify({
                    type: 'automation_updated',
                    payload: { active_watcher_count: 1 },
                  }),
                })
              );
            }
            """
        )
        page.clock.run_for(450)
        _expect(badge).to_have_text("W:1")
        assert page.evaluate("() => window.__gridMutations") > 0


def test_automations_live_monitor_gates_idle_and_resumes_when_active(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Idle connected dashboard skips follow-up polls and resumes when active or disconnected."""
    with run_mock_server(tmp_path) as handle:
        automations_requests: list[str] = []
        with browser_page(1440, 900) as page:
            page.clock.install()
            page.add_init_script(
                """
                (() => {
                  const OrigWS = window.WebSocket;
                  window.__testWsInstances = [];
                  window.WebSocket = function (...args) {
                    const ws = new OrigWS(...args);
                    window.__testWsInstances.push(ws);
                    return ws;
                  };
                  window.WebSocket.prototype = OrigWS.prototype;
                  window.WebSocket.CONNECTING = OrigWS.CONNECTING;
                  window.WebSocket.OPEN = OrigWS.OPEN;
                  window.WebSocket.CLOSING = OrigWS.CLOSING;
                  window.WebSocket.CLOSED = OrigWS.CLOSED;
                })();
                """
            )
            page.on(
                "request",
                lambda req: automations_requests.append(req.url)
                if req.url.rstrip("/").endswith("/api/automations")
                else None,
            )
            page.goto(handle.url, wait_until="networkidle")
            _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()
            page.wait_for_function(
                "() => window.__testWsInstances.some((ws) => ws.readyState === WebSocket.OPEN)"
            )

            # Idle connected dashboard with Automation accordion closed emits 0 follow-up polls.
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=11_000)
            assert automations_requests == []

            # 1) Opening Automation accordion (drawer expanded) resumes polling.
            _ensure_automation_accordion_open(page)
            page.wait_for_timeout(150)
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=10_500)
            assert len(automations_requests) >= 1

            # Collapsing the drawer suppresses polling even when Automation accordion is open.
            page.click("#btnToggleDrawer")
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=10_500)
            assert automations_requests == []

            # Re-expand drawer and close Automation accordion to return to idle state.
            page.click("#btnToggleDrawer")
            page.click('[data-accordion-toggle="automation"]')
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=10_500)
            assert automations_requests == []

            # 2) Active watcher resumes polling even with Automation accordion closed.
            runner = handle.app.state.automation_runner
            runner.arm_watcher(
                watcher_id="w_poll_resume",
                name="Poll Resume Watcher",
                serials=["mock-android-01"],
                trigger={"type": "ui_element", "contains_any": ["Continue"]},
                action={"type": "emit_only"},
            )
            page.wait_for_timeout(150)
            page.clock.run_for(450)
            _expect(
                page.locator('.device-card[data-serial="mock-android-01"] .watcher-tile-badge')
            ).to_have_text("W:1")
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=10_500)
            assert len(automations_requests) >= 1

            # Disarm watcher and sync back to 0 -> idle gating resumes.
            runner.disarm_watcher(watcher_id="w_poll_resume")
            page.wait_for_timeout(150)
            page.clock.run_for(450)
            _expect(
                page.locator('.device-card[data-serial="mock-android-01"] .watcher-tile-badge')
            ).to_have_count(0)
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=10_500)
            assert automations_requests == []

            # 3) Enabled device script resumes polling even with Automation accordion closed.
            script_id = next(iter(runner._scripts_by_id))
            runner.set_enabled("mock-android-01", script_id, True)
            page.wait_for_timeout(150)
            page.clock.run_for(450)
            page.wait_for_timeout(150)
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=10_500)
            assert len(automations_requests) >= 1

            # Disable script and sync back to idle.
            runner.set_enabled("mock-android-01", script_id, False)
            page.wait_for_timeout(150)
            page.clock.run_for(450)
            page.wait_for_timeout(150)
            automations_requests.clear()
            _trigger_live_monitor_tick(page, jump_ms=10_500)
            assert automations_requests == []

            # 4) WebSocket disconnect falls back to polling; reconnect triggers forced refresh.
            automations_requests.clear()
            page.evaluate("() => { window.__testWsInstances.at(-1)?.close(); }")
            page.clock.run_for(2_500)
            page.wait_for_function(
                "() => window.__testWsInstances.length >= 2 && "
                "window.__testWsInstances.at(-1).readyState === WebSocket.OPEN",
                timeout=10_000,
            )
            page.wait_for_timeout(200)
            assert len(automations_requests) >= 1






