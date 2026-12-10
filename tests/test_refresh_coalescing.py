"""Playwright tests verifying refresh coalescing, health caching, and scoped screenshots."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
import uvicorn

from backend.core.models import DeviceFormFactor, DeviceInfo, DeviceStatus

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

pytestmark = pytest.mark.ui


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _run_mock_server(
    tmp_path: Path,
    *,
    device_count: int = 4,
    scrcpy_embed_base_url: str | None = None,
) -> Iterator[tuple[str, Any, list[int]]]:
    """Start an isolated mock FastAPI server and instrument fleet.list_devices() calls."""
    prev_driver = os.environ.get("DEVICELAB_DRIVER")
    prev_embed = os.environ.get("DEVICELAB_SCRCPY_EMBED_BASE_URL")
    os.environ["DEVICELAB_DRIVER"] = "mock"
    if scrcpy_embed_base_url is not None:
        os.environ["DEVICELAB_SCRCPY_EMBED_BASE_URL"] = scrcpy_embed_base_url

    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=tmp_path)
    runtime = app.state.runtime

    if device_count > 4:
        driver = runtime.fleet.driver
        for idx in range(5, device_count + 1):
            serial = f"mock-android-{idx:02d}"
            driver._devices[serial] = DeviceInfo(  # noqa: SLF001
                serial=serial,
                name=f"Pixel Mock {idx:02d} (Mock)",
                os="Android 15",
                browser="Chrome 134",
                viewport="412x915 · 2.6x",
                width=412,
                height=915,
                dpr=2.6,
                form_factor=DeviceFormFactor.PHONE,
                protocol="Playwright CDP",
                usb_port=f"1-1.{idx}",
                battery_pct=75,
                charging_cutoff_80=True,
                thermal_headroom=0.92,
                shizuku_status="ShizukuPlus v2 active",
                adb_reverse="tcp:3000 -> tcp:3000",
                status=DeviceStatus.IDLE,
                latency_ms=48,
                lcp_sec=1.0,
                current_url="http://localhost:3000/checkout",
            )

    list_devices_calls: list[int] = [0]
    original_list_devices = runtime.fleet.list_devices

    async def _counted_list_devices() -> list[DeviceInfo]:
        list_devices_calls[0] += 1
        return await original_list_devices()

    runtime.fleet.list_devices = _counted_list_devices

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
        yield f"http://127.0.0.1:{port}", app, list_devices_calls
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        if prev_driver is None:
            os.environ.pop("DEVICELAB_DRIVER", None)
        else:
            os.environ["DEVICELAB_DRIVER"] = prev_driver
        if prev_embed is None:
            os.environ.pop("DEVICELAB_SCRCPY_EMBED_BASE_URL", None)
        else:
            os.environ["DEVICELAB_SCRCPY_EMBED_BASE_URL"] = prev_embed


def _disable_live_monitor(page: Any) -> None:
    btn = page.locator("#btnLiveMonitor")
    if btn.get_attribute("aria-pressed") == "true":
        btn.click()
        page.wait_for_function(
            "() => document.getElementById('btnLiveMonitor')"
            "?.getAttribute('aria-pressed') === 'false'",
            timeout=5_000,
        )


def test_health_cached_at_startup_and_zero_health_calls_after_load(tmp_path: Path) -> None:
    """Startup fetches /api/health once for scrcpyEmbedBaseUrl; later refreshes make 0 calls."""
    embed_url = "https://scrcpy.local.test:8450"
    with (
        _run_mock_server(tmp_path, device_count=4, scrcpy_embed_base_url=embed_url) as (
            base_url,
            _app,
            _list_calls,
        ),
        sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            api_paths: list[str] = []

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.startswith("/api/"):
                    api_paths.append(path)

            page.on("request", on_request)
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)
            _disable_live_monitor(page)

            assert api_paths.count("/api/health") == 1

            # Verify cached scrcpy_embed_base_url is used when opening Live Touch modal
            page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
            ext_href = page.locator("#liveTouchExternalLink").get_attribute("href") or ""
            assert ext_href.startswith(f"{embed_url}/embed.html?")
            page.click("#btnCloseLiveTouch")
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

            # Reset counters and trigger sync action
            api_paths.clear()
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
                timeout=5_000,
            ):
                page.click('#urlForm button[type="submit"]')
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('.toast'))"
                ".some((el) => el.textContent.includes('同期検証しました'))",
                timeout=5_000,
            )
            page.wait_for_timeout(300)

            assert api_paths.count("/api/health") == 0
        finally:
            browser.close()


def test_sync_all_devices_coalesces_to_single_refresh(tmp_path: Path) -> None:
    """syncAllDevices triggers 1 /api/devices, 1 /api/jobs, 0 /api/health, 1 shot/device."""
    with (
        _run_mock_server(tmp_path, device_count=4) as (base_url, _app, list_calls),
        sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)
            _disable_live_monitor(page)
            page.wait_for_timeout(200)

            follow_up_paths: list[str] = []
            list_calls[0] = 0

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.startswith("/api/") and not (
                    req.method == "POST" and path == "/api/qa/sync"
                ):
                    follow_up_paths.append(path)

            page.on("request", on_request)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
                timeout=5_000,
            ):
                page.click('#urlForm button[type="submit"]')

            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('.toast'))"
                ".some((el) => el.textContent.includes('同期検証しました'))",
                timeout=5_000,
            )
            page.wait_for_timeout(350)

            counts = Counter(follow_up_paths)
            shot_paths = [path for path in follow_up_paths if path.endswith("/screenshot")]
            assert len(follow_up_paths) <= 6, f"Expected <= 6 follow-up requests, got {counts}"
            assert counts["/api/devices"] == 1
            assert counts["/api/jobs"] == 1
            assert counts["/api/health"] == 0
            assert len(shot_paths) == 4
            assert len(set(shot_paths)) == 4
            assert list_calls[0] <= 2
        finally:
            browser.close()


def test_fleet_dispatch_4_devices_coalesces_and_matches_server_state(tmp_path: Path) -> None:
    """4-device Fleet Dispatch: <=12 follow-up requests, <=5 list_devices, accurate final state."""
    with (
        _run_mock_server(tmp_path, device_count=4) as (base_url, _app, list_calls),
        sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)
            _disable_live_monitor(page)

            # Switch to Fleet mode and Fleet Job inspector tab
            page.click('[data-mode="fleet"]')
            page.click('[data-tab="fleet-job"]')
            page.fill("#fleetInstruction", "チェックアウト画面の回帰テスト")
            page.wait_for_timeout(200)

            follow_up_paths: list[str] = []
            list_calls[0] = 0

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.startswith("/api/") and not (
                    req.method == "POST" and path == "/api/fleet/dispatch"
                ):
                    follow_up_paths.append(path)

            page.on("request", on_request)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/fleet/dispatch"),
                timeout=5_000,
            ):
                page.click('#fleetForm button[type="submit"]')

            # Wait until all 4 device cards reflect completed state in UI
            page.wait_for_function(
                """() => {
                    const cards = Array.from(document.querySelectorAll('.device-card'));
                    return cards.length === 4 &&
                        cards.every((c) => c.innerText.includes('100% (completed)'));
                }""",
                timeout=10_000,
            )
            page.wait_for_timeout(350)

            counts = Counter(follow_up_paths)
            shot_paths = [path for path in follow_up_paths if path.endswith("/screenshot")]
            assert len(follow_up_paths) <= 12, f"Expected <= 12 follow-up requests, got {counts}"
            assert counts["/api/health"] == 0
            assert list_calls[0] <= 5
            shot_counts = Counter(shot_paths)
            assert len(shot_counts) == 4
            assert all(c <= 1 for c in shot_counts.values())

            # Verify UI cards, badges, and inspector logs match server /api/jobs state
            server_jobs = page.evaluate("fetch('/api/jobs').then((r) => r.json())")
            assert len(server_jobs) == 4
            for job in server_jobs:
                assert job["status"] == "completed"
                card = page.locator(f'.device-card[data-serial="{job["serial"]}"]')
                assert "100% (completed)" in card.inner_text()

            # Verify inspector shows selected device's job status and logs
            selected_serial = (
                page.locator(".device-card.is-selected").get_attribute("data-serial")
                or "mock-android-01"
            )
            selected_job = next(j for j in server_jobs if j["serial"] == selected_serial)
            inspector_text = page.locator("#inspectorBody").inner_text()
            assert "Status: completed" in inspector_text
            assert selected_job["logs"][-1] in inspector_text

            # Now dispatch against /secure-pay to verify hitl_required status, badge, and logs
            page.fill("#targetUrlInput", "http://localhost:3000/secure-pay")
            page.fill("#fleetInstruction", "決済画面のセキュリティ検証")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/fleet/dispatch"),
                timeout=5_000,
            ):
                page.click('#fleetForm button[type="submit"]')

            page.wait_for_function(
                """() => {
                    const cards = Array.from(document.querySelectorAll('.device-card'));
                    return cards.length === 4 &&
                        cards.every((c) => c.innerText.includes('75% (hitl_required)'));
                }""",
                timeout=10_000,
            )
            page.wait_for_timeout(300)

            for job in server_jobs:
                card = page.locator(f'.device-card[data-serial="{job["serial"]}"]')
                assert "HITL" in card.locator(".status-dot").inner_text()
                assert "75% (hitl_required)" in card.inner_text()

            hitl_inspector = page.locator("#inspectorBody").inner_text()
            assert "Status: hitl_required" in hitl_inspector
            assert "FLAG_SECURE black screen detected -> hitl_required" in hitl_inspector
        finally:
            browser.close()


def test_fleet_dispatch_10_devices_coalesces_with_scoped_screenshots(tmp_path: Path) -> None:
    """10-device Fleet Dispatch: <=20 follow-up requests, <=6 list_devices, <=1 shot/serial."""
    with (
        _run_mock_server(tmp_path, device_count=10) as (base_url, _app, list_calls),
        sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_function(
                "() => document.querySelectorAll('.device-card').length === 10",
                timeout=10_000,
            )
            _disable_live_monitor(page)

            page.click('[data-mode="fleet"]')
            page.fill("#fleetInstruction", "全10台ヘルス巡回テスト")
            page.wait_for_timeout(200)

            follow_up_paths: list[str] = []
            list_calls[0] = 0

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.startswith("/api/") and not (
                    req.method == "POST" and path == "/api/fleet/dispatch"
                ):
                    follow_up_paths.append(path)

            page.on("request", on_request)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/fleet/dispatch"),
                timeout=5_000,
            ):
                page.click('#fleetForm button[type="submit"]')

            page.wait_for_function(
                """() => {
                    const cards = Array.from(document.querySelectorAll('.device-card'));
                    return cards.length === 10 &&
                        cards.every((c) => c.innerText.includes('100% (completed)'));
                }""",
                timeout=10_000,
            )
            page.wait_for_timeout(400)

            counts = Counter(follow_up_paths)
            shot_paths = [path for path in follow_up_paths if path.endswith("/screenshot")]
            shot_counts = Counter(shot_paths)

            assert len(follow_up_paths) <= 20, f"Expected <= 20 follow-up requests, got {counts}"
            assert counts["/api/health"] == 0
            assert list_calls[0] <= 6
            assert len(shot_counts) == 10
            assert all(c <= 1 for c in shot_counts.values()), (
                f"Expected <= 1 screenshot per serial, got {shot_counts}"
            )
        finally:
            browser.close()
