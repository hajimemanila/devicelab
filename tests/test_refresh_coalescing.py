"""Playwright tests verifying refresh coalescing, health caching, and scoped screenshots."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import flush_animation_frames, wait_for_page_event_until
from tests.helpers import run_mock_server as _run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _disable_live_monitor(page: Any) -> None:
    btn = page.locator("#btnLiveMonitor")
    if btn.get_attribute("aria-pressed") == "true":
        btn.click()
        page.wait_for_function(
            "() => document.getElementById('btnLiveMonitor')"
            "?.getAttribute('aria-pressed') === 'false'",
            timeout=5_000,
        )


def test_health_cached_at_startup_and_zero_health_calls_after_load(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Startup fetches /api/health once for scrcpyEmbedBaseUrl; later refreshes make 0 calls."""
    embed_url = "https://scrcpy.local.test:8450"
    with (
        _run_mock_server(tmp_path, device_count=4, scrcpy_embed_base_url=embed_url) as (
            base_url,
            _app,
            _list_calls,
        ),
        browser_page(1280, 800) as page,
    ):
        api_paths: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/"):
                api_paths.append(path)

        page.clock.install()
        page.on("request", on_request)
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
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
        page.clock.run_for(350)

        assert api_paths.count("/api/health") == 0


def test_sync_all_devices_coalesces_to_single_refresh(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """syncAllDevices triggers 1 /api/devices, 1 /api/jobs, 0 /api/health, 1 shot/device."""
    with (
        _run_mock_server(tmp_path, device_count=4) as (base_url, _app, list_calls),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        _disable_live_monitor(page)
        page.clock.run_for(250)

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
        wait_for_page_event_until(
            page,
            "request",
            lambda: sum(1 for p in follow_up_paths if p.endswith("/screenshot")) >= 4,
            timeout_ms=5_000,
        )
        page.clock.run_for(400)

        counts = Counter(follow_up_paths)
        shot_paths = [path for path in follow_up_paths if path.endswith("/screenshot")]
        assert len(follow_up_paths) <= 6, f"Expected <= 6 follow-up requests, got {counts}"
        assert counts["/api/devices"] == 1
        assert counts["/api/jobs"] == 1
        assert counts["/api/health"] == 0
        assert len(shot_paths) == 4
        assert len(set(shot_paths)) == 4
        assert list_calls[0] <= 2


def test_fleet_dispatch_4_devices_coalesces_and_matches_server_state(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """4-device Fleet Dispatch: <=12 follow-up requests, <=5 list_devices, accurate final state."""
    with (
        _run_mock_server(tmp_path, device_count=4) as (base_url, _app, list_calls),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(base_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        _disable_live_monitor(page)

        # Switch to Fleet mode and Fleet Job inspector tab
        page.click('[data-mode="fleet"]')
        page.click('[data-tab="fleet-job"]')
        page.fill("#fleetInstruction", "チェックアウト画面の回帰テスト")
        page.clock.run_for(250)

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
        wait_for_page_event_until(
            page,
            "request",
            lambda: sum(1 for p in follow_up_paths if p.endswith("/screenshot")) >= 4,
            timeout_ms=5_000,
        )
        page.clock.run_for(400)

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
        page.click('[data-mode="qa"]')
        page.fill("#targetUrlInput", "http://localhost:3000/secure-pay")
        page.click('[data-mode="fleet"]')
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
        page.wait_for_function(
            "() => (document.getElementById('inspectorBody')?.innerText || '')"
            ".includes('Status: hitl_required')",
            timeout=5_000,
        )

        for job in server_jobs:
            card = page.locator(f'.device-card[data-serial="{job["serial"]}"]')
            assert "HITL" in card.locator(".status-dot").inner_text()
            assert "75% (hitl_required)" in card.inner_text()

        hitl_inspector = page.locator("#inspectorBody").inner_text()
        assert "Status: hitl_required" in hitl_inspector
        assert "FLAG_SECURE black screen detected -> hitl_required" in hitl_inspector


def test_fleet_dispatch_10_devices_coalesces_with_scoped_screenshots(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """10-device Fleet Dispatch: <=20 follow-up requests, <=6 list_devices, <=1 shot/serial."""
    with (
        _run_mock_server(tmp_path, device_count=10) as (base_url, _app, list_calls),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(base_url, wait_until="networkidle")
        page.wait_for_function(
            "() => document.querySelectorAll('.device-card').length === 10",
            timeout=10_000,
        )
        _disable_live_monitor(page)

        page.click('[data-mode="fleet"]')
        page.fill("#fleetInstruction", "全10台ヘルス巡回テスト")
        page.clock.run_for(250)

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
        wait_for_page_event_until(
            page,
            "request",
            lambda: sum(1 for p in follow_up_paths if p.endswith("/screenshot")) >= 10,
            timeout_ms=5_000,
        )
        page.clock.run_for(450)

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


def test_reverify_device_deduplicates_screenshot_and_flushes_immediately(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """reverifyDevice issues 1 non-fresh screenshot request, 1 take_screenshot, and updates blob."""
    with _run_mock_server(tmp_path, device_count=4) as (base_url, app, _list_calls):
        runtime = app.state.runtime
        take_screenshot_calls = [0]
        original_take_screenshot = runtime.fleet.take_screenshot

        async def _counted_take_screenshot(serial: str) -> bytes:
            take_screenshot_calls[0] += 1
            return await original_take_screenshot(serial)

        runtime.fleet.take_screenshot = _counted_take_screenshot

        with browser_page(1280, 800) as page:
            page.clock.install()
            page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)
            _disable_live_monitor(page)

            # Select mock-android-02 and ensure its initial preview blob is loaded
            page.click('.device-card[data-serial="mock-android-02"]')
            page.wait_for_selector("#btnReverifyDevice", timeout=5_000)
            img_locator = page.locator(
                '.device-card[data-serial="mock-android-02"] '
                'img[data-preview-serial="mock-android-02"]'
            )
            page.wait_for_function(
                """() => {
                    const img = document.querySelector(
                        '.device-card[data-serial="mock-android-02"] '
                        + 'img[data-preview-serial="mock-android-02"]'
                    );
                    return Boolean(img && img.src && img.src.startsWith('blob:'));
                }""",
                timeout=5_000,
            )
            before_src = img_locator.get_attribute("src") or ""
            assert before_src.startswith("blob:")
            page.clock.run_for(250)

            shot_requests: list[str] = []
            shot_statuses: list[int] = []
            follow_up_paths: list[str] = []
            take_screenshot_calls[0] = 0

            def on_request(req: Any) -> None:
                parsed = urlparse(req.url)
                if parsed.path.startswith("/api/"):
                    if parsed.path.endswith("/screenshot"):
                        shot_requests.append(req.url)
                    if not (
                        req.method == "POST"
                        and parsed.path in {"/api/qa/sync", "/api/qa/visual"}
                    ):
                        follow_up_paths.append(parsed.path)

            def on_response(res: Any) -> None:
                parsed = urlparse(res.url)
                if parsed.path.endswith("/screenshot"):
                    shot_statuses.append(res.status)

            page.on("request", on_request)
            page.on("response", on_response)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
                timeout=5_000,
            ):
                page.click("#btnReverifyDevice")

            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('.toast'))"
                ".some((el) => el.textContent.includes('再検証完了'))",
                timeout=5_000,
            )
            wait_for_page_event_until(
                page,
                "response",
                lambda: len(shot_statuses) >= 1,
                timeout_ms=5_000,
            )
            page.clock.run_for(400)

            assert len(shot_requests) == 1, f"Expected 1 screenshot request, got {shot_requests}"
            shot_query = parse_qs(urlparse(shot_requests[0]).query)
            assert "fresh" not in shot_query, f"Unexpected fresh query param: {shot_requests[0]}"
            assert shot_statuses == [200], f"Expected [200] screenshot status, got {shot_statuses}"
            assert take_screenshot_calls[0] == 1, (
                f"Expected 1 backend take_screenshot call, got {take_screenshot_calls[0]}"
            )

            after_src = img_locator.get_attribute("src") or ""
            assert after_src.startswith("blob:")
            assert after_src != before_src, "Expected preview blob URL to update after reverify"

            counts = Counter(follow_up_paths)
            assert counts["/api/devices"] == 1, f"Expected 1 /api/devices call, got {counts}"
            assert counts["/api/jobs"] == 1, f"Expected 1 /api/jobs call, got {counts}"
            assert page.locator(".toast", has_text="再検証完了").first.is_visible()


def test_interactive_qa_actions_flush_immediately_without_duplicate_cycles(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """syncAllDevices, btnVisualQa, and btnCompareVisualQa flush immediately without debounce."""
    with (
        _run_mock_server(tmp_path, device_count=4) as (base_url, _app, _list_calls),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        _disable_live_monitor(page)
        page.clock.run_for(250)

        def run_and_assert_immediate(
            *,
            action_name: str,
            click_selector: str,
            post_path: str,
            toast_substring: str,
        ) -> None:
            page.evaluate("document.querySelectorAll('.toast').forEach((el) => el.remove())")
            devices_request_count = [0]
            jobs_request_count = [0]
            post_response_count = [0]

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if req.method == "GET" and path == "/api/devices":
                    devices_request_count[0] += 1
                elif req.method == "GET" and path == "/api/jobs":
                    jobs_request_count[0] += 1

            def on_response(res: Any) -> None:
                path = urlparse(res.url).path
                if res.request.method == "POST" and path == post_path:
                    post_response_count[0] += 1

            page.on("request", on_request)
            page.on("response", on_response)
            # Pause browser timers so a debounced setTimeout(120ms) cannot fire;
            # immediate flush must dispatch GET /api/devices and GET /api/jobs at 0ms virtual time.
            paused_now_sec = (page.evaluate("() => Date.now()") / 1000.0) + 1.0
            page.clock.pause_at(paused_now_sec)
            try:
                with (
                    page.expect_response(
                        lambda r: r.request.method == "POST" and r.url.endswith(post_path),
                        timeout=5_000,
                    ),
                    page.expect_response(
                        lambda r: (
                            r.request.method == "GET" and urlparse(r.url).path == "/api/devices"
                        ),
                        timeout=5_000,
                    ),
                    page.expect_response(
                        lambda r: r.request.method == "GET" and urlparse(r.url).path == "/api/jobs",
                        timeout=5_000,
                    ),
                ):
                    page.click(click_selector)

                page.wait_for_function(
                    f"() => Array.from(document.querySelectorAll('.toast'))"
                    f".some((el) => el.textContent.includes({toast_substring!r}))",
                    timeout=5_000,
                )
                assert devices_request_count[0] == 1, (
                    f"{action_name}: expected immediate GET /api/devices while clock paused, "
                    f"got {devices_request_count[0]}"
                )
                assert jobs_request_count[0] == 1, (
                    f"{action_name}: expected immediate GET /api/jobs while clock paused, "
                    f"got {jobs_request_count[0]}"
                )

                # Advance virtual time past REFRESH_DEBOUNCE_MS (120ms) to verify zero duplicates
                page.clock.run_for(500)
            finally:
                page.clock.resume()
                page.remove_listener("request", on_request)
                page.remove_listener("response", on_response)

            assert post_response_count[0] == 1, f"{action_name}: expected 1 POST response"
            assert devices_request_count[0] == 1, (
                f"{action_name}: expected 1 GET /api/devices, got {devices_request_count[0]}"
            )
            assert jobs_request_count[0] == 1, (
                f"{action_name}: expected 1 GET /api/jobs, got {jobs_request_count[0]}"
            )

        # 1. syncAllDevices
        run_and_assert_immediate(
            action_name="syncAllDevices",
            click_selector='#urlForm button[type="submit"]',
            post_path="/api/qa/sync",
            toast_substring="同期検証しました",
        )

        # 2. btnVisualQa
        run_and_assert_immediate(
            action_name="btnVisualQa",
            click_selector="#btnVisualQa",
            post_path="/api/qa/visual",
            toast_substring="Visual QA スキャン完了",
        )

        # 3. btnCompareVisualQa (switch to Compare view first)
        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareView:not([hidden])", timeout=5_000)
        page.wait_for_selector("#btnCompareVisualQa", timeout=5_000)
        flush_animation_frames(page)

        run_and_assert_immediate(
            action_name="btnCompareVisualQa",
            click_selector="#btnCompareVisualQa",
            post_path="/api/qa/visual",
            toast_substring="Visual QA スキャン完了",
        )
