"""Playwright tests for SPEC §6.1 bottom inspector controls and lazy hydration."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn

pytestmark = pytest.mark.ui

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def live_server_url() -> Iterator[str]:
    """Start a fresh FastAPI app with MockFleetDriver on an ephemeral local port."""
    prev_driver = os.environ.get("DEVICELAB_DRIVER")
    os.environ["DEVICELAB_DRIVER"] = "mock"

    from backend.api_server import create_app

    app = create_app()
    port = _find_free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        loop="asyncio",
        http="h11",
    )
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            thread.join(timeout=2.0)
            raise RuntimeError("Timed out waiting for DeviceLab test server to start")
        time.sleep(0.05)

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=2.0)
        if prev_driver is None:
            os.environ.pop("DEVICELAB_DRIVER", None)
        else:
            os.environ["DEVICELAB_DRIVER"] = prev_driver


def test_lazy_hydration_and_console_net_error_filtering(live_server_url: str) -> None:
    """Selecting Xiaomi 15 hydrates logs lazily without full-fleet reload and filters errors."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})

            devices_payloads: list[list[dict[str, Any]]] = []
            inspect_urls: list[str] = []

            def on_response(res: Any) -> None:
                if res.url.endswith("/api/devices") and res.status == 200:
                    devices_payloads.append(res.json())
                if "/inspect" in res.url and res.status == 200:
                    inspect_urls.append(res.url)

            page.on("response", on_response)
            with page.expect_response(
                lambda r: (
                    "/api/devices/mock-android-01/inspect" in r.url
                    and r.status == 200
                ),
                timeout=10_000,
            ) as initial_inspect_resp:
                page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # /api/devices must stay lightweight (no console_logs or network_logs arrays)
            assert devices_payloads, "Expected /api/devices response"
            for dev in devices_payloads[-1]:
                assert "console_logs" not in dev
                assert "network_logs" not in dev

            # Initial selected device (mock-android-01) uses cache_only=1 without forced navigation
            assert "cache_only=1" in initial_inspect_resp.value.url
            assert any(
                "/api/devices/mock-android-01/inspect" in u and "cache_only=1" in u
                for u in inspect_urls
            )

            # Passive click on Xiaomi 15 uses cache_only=1 (does not force device navigation)
            with page.expect_response(
                lambda r: (
                    "/api/devices/mock-android-02/inspect" in r.url
                    and r.status == 200
                ),
                timeout=5_000,
            ) as xiaomi_inspect_resp:
                page.click('.device-card[data-serial="mock-android-02"]')
            page.wait_for_function(
                "() => document.getElementById('inspectorDeviceMeta')"
                "?.textContent.includes('mock-android-02')",
                timeout=5_000,
            )
            assert "cache_only=1" in xiaomi_inspect_resp.value.url
            assert any(
                "/api/devices/mock-android-02/inspect" in u and "cache_only=1" in u
                for u in inspect_urls
            )

            # Explicit sync populates inspection cache for all devices
            page.fill("#targetUrlInput", "http://localhost:3000/checkout")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
                timeout=10_000,
            ):
                page.click("#btnReloadAll")
            page.wait_for_selector(
                '.issue-item[data-issue-id="android-horizontal-overflow"]',
                timeout=10_000,
            )

            # Switch to Console & Net tab
            page.click('[data-tab="console-net"]')
            page.wait_for_selector(".console-net-grid", timeout=5_000)

            # Verify two-column desktop split (Console Logs left, Network Requests right)
            col_rects = page.evaluate(
                """() => {
                    const cEl = document.querySelector('[data-col="console"]');
                    const nEl = document.querySelector('[data-col="network"]');
                    const c = cEl.getBoundingClientRect();
                    const n = nEl.getBoundingClientRect();
                    return { cLeft: c.left, nLeft: n.left, cTop: c.top, nTop: n.top };
                }"""
            )
            assert col_rects["cLeft"] < col_rects["nLeft"]
            assert abs(col_rects["cTop"] - col_rects["nTop"]) <= 4

            # All filter shows both log/error console entries and 200/422 network entries
            assert page.locator('[data-col="console"] .log-row').count() == 2
            assert page.locator('[data-col="network"] .log-row').count() == 3
            assert page.locator('[data-col="network"] .log-row.is-ok').count() == 2
            assert page.locator('[data-col="network"] .log-row.is-error').count() == 1

            # Switch to Errors only
            page.click('[data-console-filter="errors"]')
            assert page.get_attribute('[data-console-filter="errors"]', "aria-pressed") == "true"
            assert page.locator('[data-col="console"] .log-row').count() == 1
            assert page.locator('[data-col="network"] .log-row').count() == 1

            err_console = page.locator('[data-col="console"] .log-row.is-error')
            assert "TypeError" in err_console.inner_text()
            err_net = page.locator('[data-col="network"] .log-row.is-error')
            assert "HTTP 422" in err_net.inner_text()
        finally:
            if page is not None:
                page.close()
            browser.close()


def test_visual_qa_highlight_audit_export_and_single_device_reverify(
    live_server_url: str,
) -> None:
    """Visual QA tab supports bbox highlight across Grid/Compare, per-device audit, and reverify."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Run explicit Visual QA so QA-01 (iPhone) and QA-02 (Xiaomi) issues are populated
            page.fill("#targetUrlInput", "http://localhost:3000/checkout")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
                timeout=10_000,
            ):
                page.click("#btnVisualQa")

            # Select iPhone 15 Pro first so QA-01 box is confirmed in inspector
            page.click('.device-card[data-serial="mock-ios-01"]')
            page.wait_for_selector('.issue-item[data-issue-id="ios-safe-area"]', timeout=10_000)

            # Select Xiaomi 15 HyperOS (Mock)
            page.click('.device-card[data-serial="mock-android-02"]')
            issue_row = page.locator('.issue-item[data-issue-id="android-horizontal-overflow"]')
            issue_row.wait_for(timeout=10_000)
            assert issue_row.get_attribute("aria-pressed") == "false"

            # Click QA-02 issue row -> highlighted on Grid, sibling QA-01 dimmed
            issue_row.click()
            assert issue_row.get_attribute("aria-pressed") == "true"
            assert "is-selected" in (issue_row.get_attribute("class") or "")
            assert issue_row.locator(".issue-focus-pill").inner_text() == "Focused"

            grid_qa02 = page.locator(
                '#gridView .qa-bbox[data-issue-id="android-horizontal-overflow"]'
            )
            grid_qa01 = page.locator('#gridView .qa-bbox[data-issue-id="ios-safe-area"]')
            assert "is-highlighted" in (grid_qa02.get_attribute("class") or "")
            assert "is-dimmed" in (grid_qa01.get_attribute("class") or "")

            # Switch to Compare view -> matching bbox is highlighted, sibling dimmed
            page.click('[data-view="compare"]')
            page.wait_for_selector("#compareView:not([hidden])", timeout=5_000)
            cmp_qa02 = page.locator(
                '#compareView .qa-bbox[data-issue-id="android-horizontal-overflow"]'
            )
            cmp_qa01 = page.locator('#compareView .qa-bbox[data-issue-id="ios-safe-area"]')
            assert "is-highlighted" in (cmp_qa02.get_attribute("class") or "")
            assert "is-dimmed" in (cmp_qa01.get_attribute("class") or "")

            # Keyboard toggle (Enter) clears highlight and preserves focus
            issue_row.focus()
            page.keyboard.press("Enter")
            assert issue_row.get_attribute("aria-pressed") == "false"
            assert "is-highlighted" not in (cmp_qa02.get_attribute("class") or "")

            # Per-device audit export opens modal scoped to [mock-android-02]
            audit_payloads: list[dict[str, Any]] = []
            sync_payloads: list[dict[str, Any]] = []
            visual_payloads: list[dict[str, Any]] = []

            def on_request(req: Any) -> None:
                if req.method != "POST":
                    return
                if req.url.endswith("/api/audit-bundle"):
                    audit_payloads.append(json.loads(req.post_data or "{}"))
                elif req.url.endswith("/api/qa/sync"):
                    sync_payloads.append(json.loads(req.post_data or "{}"))
                elif req.url.endswith("/api/qa/visual"):
                    visual_payloads.append(json.loads(req.post_data or "{}"))

            page.on("request", on_request)
            page.click("#btnVisualQaAudit")
            page.wait_for_selector("#auditModal[open]", timeout=10_000)
            assert audit_payloads[-1]["serials"] == ["mock-android-02"]
            assert (
                page.locator("#auditFilterChipLabel").inner_text()
                == "比較フィルタ (1台): Xiaomi 15 HyperOS"
            )
            page.click("#btnCloseAuditModal")
            page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

            # Re-verify reloads only mock-android-02 with clear_cache=True + visual QA + toast
            page.click("#btnReverifyDevice")
            page.wait_for_selector(".toast", timeout=10_000)
            # Wait for completion toast
            page.wait_for_function(
                """() => Array.from(document.querySelectorAll('.toast'))
                    .some((el) => el.textContent.includes('再検証完了'))""",
                timeout=10_000,
            )
            assert sync_payloads[-1]["serials"] == ["mock-android-02"]
            assert sync_payloads[-1]["clear_cache"] is True
            assert visual_payloads[-1]["serials"] == ["mock-android-02"]
        finally:
            if page is not None:
                page.close()
            browser.close()
