"""Playwright UI contract tests for Inspector top-gap fix and standalone Action History module."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _expect(target: Any) -> Any:
    return pytest.importorskip("playwright.sync_api").expect(target)


def test_inspector_sticky_top_gap_zero_across_modes_and_viewports(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """#inspectorDrawer aligns flush with the bottom of the visible sticky bar across modes."""
    with run_mock_server(tmp_path) as handle:
        for width, height in ((1440, 900), (1280, 800)):
            with browser_page(width, height) as page:
                page.goto(handle.url, wait_until="networkidle")
                page.wait_for_selector("#inspectorDrawer", timeout=10_000)

                for mode in ("overview", "qa", "fleet"):
                    page.click(f'[data-mode="{mode}"]')
                    page.wait_for_timeout(150)
                    metrics = page.evaluate(
                        """() => {
                            const topBar = document.querySelector('.top-bar');
                            const visibleBars = Array.from(
                                document.querySelectorAll('.mode-bar')
                            ).filter(
                                (el) => !el.hidden && getComputedStyle(el).display !== 'none'
                            );
                            const barBottom = visibleBars.length
                                ? Math.max(
                                    ...visibleBars.map((el) => el.getBoundingClientRect().bottom)
                                )
                                : topBar.getBoundingClientRect().bottom;
                            const drawer = document.getElementById('inspectorDrawer');
                            const dr = drawer.getBoundingClientRect();
                            return {
                                barBottom,
                                drawerTop: dr.top,
                                drawerBottom: dr.bottom,
                                innerHeight: window.innerHeight,
                                gapTop: dr.top - barBottom,
                                overflowBottom: dr.bottom - window.innerHeight,
                                scrollOverflowX:
                                    document.documentElement.scrollWidth - window.innerWidth,
                            };
                        }"""
                    )
                    assert abs(metrics["gapTop"]) <= 2, (width, height, mode, metrics)
                    assert metrics["overflowBottom"] <= 2, (width, height, mode, metrics)
                    assert metrics["scrollOverflowX"] <= 1, (width, height, mode, metrics)


def test_inspector_action_history_lazy_refresh_pulse_and_modal_jump(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Standalone Action History accordion loads lazily, caps at 5, reacts to pulse, opens modal."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        for i in range(6):
            store.record(
                "mock-android-01",
                f"step_{i}",
                ok=(i != 4),
                elapsed_ms=20 + i,
                caller="mcp",
                summary=f"action summary {i}",
            )

        history_requests: list[str] = []
        ws_clients: list[Any] = []
        with browser_page(1440, 900) as page:
            page.route_web_socket("**/ws/events*", lambda ws: ws_clients.append(ws))
            page.on(
                "request",
                lambda req: history_requests.append(req.url)
                if "/api/action-history" in req.url
                else None,
            )
            page.goto(handle.url, wait_until="networkidle")
            page.wait_for_selector('[data-accordion-toggle="action-history"]', timeout=10_000)

            # Collapsed by default: zero idle fetches
            assert history_requests == []

            # action_pulse while collapsed does NOT fetch
            assert ws_clients
            ws_clients[-1].send(
                json.dumps(
                    {
                        "type": "action_pulse",
                        "serial": "mock-android-01",
                        "kind": "tap",
                        "source": "tap_element",
                        "x_pct": 50.0,
                        "y_pct": 50.0,
                        "x2_pct": None,
                        "y2_pct": None,
                        "duration_ms": 0,
                        "ok": True,
                        "seq": 1,
                        "ts": 1.0,
                        "label": "",
                    }
                )
            )
            page.wait_for_timeout(450)
            assert history_requests == []

            # Expand standalone Action History section: fetches latest 5 items
            page.click('[data-accordion-toggle="action-history"]')
            _expect(page.locator("#accordion-panel-action-history")).to_be_visible()
            _expect(
                page.locator("#inspectorActionHistoryList .inspector-history-row")
            ).to_have_count(5)
            _expect(page.locator("#inspectorActionHistoryList")).to_contain_text("step_5")
            _expect(page.locator("#inspectorActionHistoryList")).to_contain_text("ERR")
            _expect(page.locator("#inspectorActionHistoryList")).not_to_contain_text("step_0")
            assert len(history_requests) == 1

            # Explicit refresh button triggers a fresh fetch
            page.click("#btnInspectorActionHistoryRefresh")
            page.wait_for_timeout(200)
            assert len(history_requests) == 2

            # Receiving action_pulse while expanded triggers debounced refresh
            store.record(
                "mock-android-01",
                "pulse_live_action",
                ok=True,
                elapsed_ms=55,
                caller="mcp",
                summary="from pulse",
            )
            ws_clients[-1].send(
                json.dumps(
                    {
                        "type": "action_pulse",
                        "serial": "mock-android-01",
                        "kind": "tap",
                        "source": "tap_element",
                        "x_pct": 40.0,
                        "y_pct": 40.0,
                        "x2_pct": None,
                        "y2_pct": None,
                        "duration_ms": 0,
                        "ok": True,
                        "seq": 2,
                        "ts": 2.0,
                        "label": "",
                    }
                )
            )
            _expect(page.locator("#inspectorActionHistoryList")).to_contain_text(
                "pulse_live_action"
            )

            # Clicking "全履歴・詳細を開く" opens #watchersModal directly on Action History tab
            page.click("#btnInspectorOpenActionHistoryModal")
            _expect(page.locator("#watchersModal")).to_be_visible()
            _expect(page.locator("#watchersTabPanelHistory")).to_be_visible()
            assert page.get_attribute("#tabActionHistory", "aria-selected") == "true"


def test_inspector_action_history_mobile_no_overflow_and_touch_targets(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """At 390x844 mobile width, Action History module has zero overflow and >=44px buttons."""
    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            "mock-android-01",
            "run_native_workflow",
            ok=True,
            elapsed_ms=123,
            caller="api",
            summary="a very long summary string " * 6,
        )
        with browser_page(390, 844) as page:
            page.goto(handle.url, wait_until="networkidle")
            drawer_btn = page.locator("#btnToggleDrawer")
            if drawer_btn.get_attribute("aria-expanded") == "false":
                drawer_btn.click()
            page.click('[data-accordion-toggle="action-history"]')
            _expect(page.locator("#accordion-panel-action-history")).to_be_visible()
            _expect(
                page.locator("#inspectorActionHistoryList .inspector-history-row")
            ).to_have_count(1)

            metrics = page.evaluate(
                """() => {
                    const refreshEl = document.getElementById(
                        'btnInspectorActionHistoryRefresh'
                    );
                    const openModalEl = document.getElementById(
                        'btnInspectorOpenActionHistoryModal'
                    );
                    const refresh = refreshEl.getBoundingClientRect();
                    const openModal = openModalEl.getBoundingClientRect();
                    return {
                        scrollOverflowX: document.documentElement.scrollWidth - window.innerWidth,
                        refreshH: refresh.height,
                        refreshW: refresh.width,
                        openModalH: openModal.height,
                        openModalW: openModal.width,
                    };
                }"""
            )
            assert metrics["scrollOverflowX"] <= 1, metrics
            assert metrics["refreshH"] >= 44 and metrics["refreshW"] >= 44, metrics
            assert metrics["openModalH"] >= 44 and metrics["openModalW"] >= 44, metrics
