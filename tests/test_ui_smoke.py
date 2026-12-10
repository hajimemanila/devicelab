"""Headless Playwright UI smoke tests against an in-process mock uvicorn server."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

pytestmark = pytest.mark.ui


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def live_server_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Start the FastAPI app with MockFleetDriver on an ephemeral 127.0.0.1 port."""
    prev_driver = os.environ.get("DEVICELAB_DRIVER")
    os.environ["DEVICELAB_DRIVER"] = "mock"
    audit_dir: Path = tmp_path_factory.mktemp("ui_smoke_audits")

    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=audit_dir)
    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            raise RuntimeError("Timed out waiting for DeviceLab UI smoke server to start")
        time.sleep(0.05)

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        if prev_driver is None:
            os.environ.pop("DEVICELAB_DRIVER", None)
        else:
            os.environ["DEVICELAB_DRIVER"] = prev_driver


def test_grid_and_compare_visibility_toggle(live_server_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Grid view is visible initially; Compare view is hidden
            assert page.locator("#gridView").is_visible()
            assert not page.locator("#compareView").is_visible()

            # Switch to Compare View: .device-grid must be truly hidden (display: none)
            page.click('[data-view="compare"]')
            page.wait_for_selector(".compare-slot", timeout=5_000)

            assert page.locator("#compareView").is_visible()
            assert not page.locator("#gridView").is_visible()
            grid_display = page.evaluate(
                "getComputedStyle(document.getElementById('gridView')).display"
            )
            assert grid_display == "none"

            # Switch back to Grid View
            page.click('[data-view="grid"]')
            assert page.locator("#gridView").is_visible()
            assert not page.locator("#compareView").is_visible()
        finally:
            browser.close()


def test_live_touch_tap_and_soft_keyboard_requests(live_server_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Open Live Touch inspector tab
            page.click('[data-tab="live-touch"]')
            page.wait_for_selector("#touchStageImg", timeout=5_000)
            page.wait_for_selector("#btnTestSoftKbd", timeout=5_000)

            # Clicking the touch stage sends POST /api/devices/{serial}/touch
            with page.expect_response(
                lambda r: r.request.method == "POST" and "/touch" in r.url,
                timeout=5_000,
            ) as touch_info:
                page.click("#touchStageImg", position={"x": 20, "y": 40})
            touch_resp = touch_info.value
            assert touch_resp.status == 200
            assert touch_resp.json()["status"] == "ok"

            # Clicking #btnTestSoftKbd sends POST /api/devices/{serial}/soft-keyboard
            with page.expect_response(
                lambda r: r.request.method == "POST" and "/soft-keyboard" in r.url,
                timeout=5_000,
            ) as kbd_on_info:
                page.click("#btnTestSoftKbd")
            kbd_on_resp = kbd_on_info.value
            assert kbd_on_resp.status == 200
            assert kbd_on_resp.json()["soft_keyboard_visible"] is True

            # Second click toggles soft keyboard back off
            with page.expect_response(
                lambda r: r.request.method == "POST" and "/soft-keyboard" in r.url,
                timeout=5_000,
            ) as kbd_off_info:
                page.click("#btnTestSoftKbd")
            kbd_off_resp = kbd_off_info.value
            assert kbd_off_resp.status == 200
            assert kbd_off_resp.json()["soft_keyboard_visible"] is False
        finally:
            browser.close()


def test_compare_sync_scroll_and_audit_bundle_modal(live_server_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Switch to Compare View
            page.click('[data-view="compare"]')
            page.wait_for_selector(".compare-slot", timeout=5_000)

            # Adjust sync scroll slider and verify backend scroll requests + UI update
            scroll_responses: list[int] = []

            def _capture_scroll(resp: object) -> None:
                req = getattr(resp, "request", None)
                if req and req.method == "POST" and "/scroll" in resp.url:  # type: ignore[attr-defined]
                    scroll_responses.append(resp.status)  # type: ignore[attr-defined]

            page.on("response", _capture_scroll)
            page.eval_on_selector(
                "#syncScrollSlider",
                """(el) => {
                    el.value = '60';
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
            )
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('.compare-slot'))"
                ".every((el) => el.innerText.includes('60%'))",
                timeout=5_000,
            )
            assert page.locator("#syncScrollValue").text_content() == "60%"
            assert len(scroll_responses) >= 3
            assert all(code == 200 for code in scroll_responses)

            # Open Compare-scoped Audit Bundle modal and verify sheet, markdown, and JSON previews
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
                timeout=10_000,
            ) as audit_info:
                page.click("#btnCompareAudit")
            assert audit_info.value.status == 200

            page.wait_for_selector("#auditModal[open]", timeout=5_000)
            assert page.locator("#auditFilterChip").is_visible()
            assert "比較フィルタ" in (page.locator("#auditFilterChipLabel").text_content() or "")
            assert page.locator(".audit-sheet-img").first.is_visible()

            # Switch preview tabs to fix-plan.md and audit-bundle.json
            page.click('[data-preview="md"]')
            md_text = page.locator("#auditModalBody pre").text_content() or ""
            assert "DeviceLab Audit Report" in md_text

            page.click('[data-preview="json"]')
            json_text = page.locator("#auditModalBody pre").text_content() or ""
            assert "devicelab.audit_bundle.v1" in json_text
        finally:
            browser.close()


def test_audit_history_reload_syncs_controls_and_mcp_payload(tmp_path: Path) -> None:
    prev_driver = os.environ.get("DEVICELAB_DRIVER")
    os.environ["DEVICELAB_DRIVER"] = "mock"

    # Seed a legacy bundle on disk without scope/serials and with no contact sheet images
    legacy_dir = tmp_path / "bundle-legacy-empty"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "audit-bundle.json").write_text(
        json.dumps(
            {
                "schema": "devicelab.audit_bundle.v1",
                "generatedAt": "2025-12-31T23:59:59+00:00",
                "targetUrl": "http://localhost:3000/legacy",
                "route": "/legacy",
                "sheetMode": "single",
                "contactSheetFiles": [],
                "devices": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (legacy_dir / "fix-plan.md").write_text("# Legacy Audit Report\n", encoding="utf-8")

    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=tmp_path)
    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            raise RuntimeError("Timed out waiting for DeviceLab server to start")
        time.sleep(0.05)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.add_init_script(
                    """
                    window.__copiedClipboard = [];
                    Object.defineProperty(navigator, 'clipboard', {
                      configurable: true,
                      value: {
                        writeText: async (text) => {
                          window.__copiedClipboard.push(text);
                        },
                      },
                    });
                    """
                )
                page.goto(f"http://127.0.0.1:{port}", wait_until="networkidle")
                page.wait_for_selector(".device-card", timeout=10_000)

                # Switch to Compare View and generate a Compare-filtered bundle
                page.click('[data-view="compare"]')
                page.wait_for_selector(".compare-slot", timeout=5_000)
                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
                    timeout=10_000,
                ) as first_resp:
                    page.click("#btnCompareAudit")
                assert first_resp.value.status == 200
                page.wait_for_selector("#auditModal[open]", timeout=5_000)

                # Toggle to scope=all and sheet_mode=per_device
                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
                    timeout=10_000,
                ) as scope_resp:
                    page.click('[data-scope="all"]')
                assert scope_resp.value.status == 200

                with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
                    timeout=10_000,
                ) as filtered_resp:
                    page.click('[data-sheet="per_device"]')
                filtered_bundle = filtered_resp.value.json()
                filtered_id = filtered_bundle["bundle_id"]
                filtered_serials = filtered_bundle["audit_json"]["serials"]
                assert isinstance(filtered_serials, list) and len(filtered_serials) >= 2

                # Wait for history dropdown to include both filtered_id and bundle-legacy-empty
                page.wait_for_function(
                    "(id) => Array.from(document.querySelectorAll('#auditHistorySelect option'))"
                    ".some((o) => o.value === id)",
                    arg=filtered_id,
                    timeout=5_000,
                )

                # Switch to legacy empty bundle from history
                page.select_option("#auditHistorySelect", "bundle-legacy-empty")
                page.wait_for_function(
                    "() => document.querySelector('[data-scope=\"issues\"]')"
                    ".getAttribute('aria-pressed') === 'true'"
                    " && document.getElementById('auditFilterChip').hidden === true",
                    timeout=5_000,
                )
                assert (
                    page.locator('[data-scope="all"]').get_attribute("aria-pressed") == "false"
                )
                assert (
                    page.locator('[data-sheet="single"]').get_attribute("aria-pressed") == "true"
                )
                assert (
                    page.locator('[data-sheet="per_device"]').get_attribute("aria-pressed")
                    == "false"
                )
                assert not page.locator("#auditFilterChip").is_visible()
                assert page.locator("#btnDownloadPng").get_attribute("href") is None
                assert page.locator("#btnDownloadPng").get_attribute("download") is None
                assert page.locator("#btnDownloadPng").get_attribute("aria-disabled") == "true"

                # Copy MCP payload for legacy bundle
                page.click("#btnSendMcp")
                page.wait_for_function("() => window.__copiedClipboard.length === 1", timeout=5_000)
                legacy_mcp = json.loads(page.evaluate("() => window.__copiedClipboard[0]"))
                assert legacy_mcp["bundle_id"] == "bundle-legacy-empty"
                assert legacy_mcp["bundle_dir"] == str(legacy_dir.resolve())
                assert legacy_mcp["url"] == "http://localhost:3000/legacy"
                assert legacy_mcp["scope"] == "issues"
                assert legacy_mcp["sheet_mode"] == "single"
                assert legacy_mcp["serials"] is None
                assert legacy_mcp["arguments"] == {
                    "url": "http://localhost:3000/legacy",
                    "scope": "issues",
                    "sheet_mode": "single",
                    "serials": None,
                }

                # Switch back to the filtered bundle from history and verify full restoration
                page.select_option("#auditHistorySelect", filtered_id)
                page.wait_for_function(
                    "() => document.querySelector('[data-scope=\"all\"]')"
                    ".getAttribute('aria-pressed') === 'true'"
                    " && document.getElementById('auditFilterChip').hidden === false",
                    timeout=5_000,
                )
                assert (
                    page.locator('[data-sheet="per_device"]').get_attribute("aria-pressed")
                    == "true"
                )
                assert page.locator("#auditFilterChip").is_visible()
                assert page.locator("#btnDownloadPng").get_attribute("href") is not None
                assert page.locator("#btnDownloadPng").get_attribute("download") is not None
                assert page.locator("#btnDownloadPng").get_attribute("aria-disabled") is None

                # Copy MCP payload for reloaded filtered bundle
                page.click("#btnSendMcp")
                page.wait_for_function("() => window.__copiedClipboard.length === 2", timeout=5_000)
                reloaded_mcp = json.loads(page.evaluate("() => window.__copiedClipboard[1]"))
                assert reloaded_mcp["bundle_id"] == filtered_id
                expected_dir = str(Path(filtered_bundle["bundle_dir"]).resolve())
                assert reloaded_mcp["bundle_dir"] == expected_dir
                assert reloaded_mcp["scope"] == "all"
                assert reloaded_mcp["sheet_mode"] == "per_device"
                assert reloaded_mcp["serials"] == filtered_serials
                assert reloaded_mcp["arguments"]["scope"] == "all"
                assert reloaded_mcp["arguments"]["sheet_mode"] == "per_device"
                assert reloaded_mcp["arguments"]["serials"] == filtered_serials
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        if prev_driver is None:
            os.environ.pop("DEVICELAB_DRIVER", None)
        else:
            os.environ["DEVICELAB_DRIVER"] = prev_driver

