"""Regression tests for ETag/304 screenshots, async offloading, and Live polling efficiency."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.api_server as api_server
import backend.core.drivers.ios_webkit as ios_webkit
import backend.core.fleet as fleet_mod
from backend.api_server import create_app
from backend.core.models import DeviceFormFactor, DeviceInfo, DeviceStatus
from tests.conftest import BrowserPageFactory, run_uvicorn_server
from tests.helpers import (
    AsyncGate,
    flush_animation_frames,
    run_mock_server,
    wait_for_page_event_until,
)

TOKEN = "perf-polling-test-token"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def test_screenshot_etag_and_if_none_match_returns_304(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # First fetch returns 200 with quoted ETag and no-store
    first = client.get("/api/devices/mock-android-01/screenshot?max_edge=480&format=webp")
    assert first.status_code == 200
    assert first.content
    etag = first.headers.get("etag")
    assert etag and etag.startswith('"') and etag.endswith('"')
    assert first.headers.get("cache-control") == "no-store"

    # Matching If-None-Match within TTL returns 304 Not Modified with empty body
    cached_304 = client.get(
        "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp",
        headers={"If-None-Match": etag},
    )
    assert cached_304.status_code == 304
    assert cached_304.content == b""
    assert cached_304.headers.get("etag") == etag

    # Weak prefix and comma-separated ETag lists also match
    weak_304 = client.get(
        "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp",
        headers={"If-None-Match": f'"other-tag", W/{etag}'},
    )
    assert weak_304.status_code == 304

    # After TTL expiry, unchanged screen pixels still return 304 Not Modified
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 0.0)
    expired_304 = client.get(
        "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp",
        headers={"If-None-Match": etag},
    )
    assert expired_304.status_code == 304
    assert expired_304.content == b""
    assert expired_304.headers.get("etag") == etag

    # Explicit fresh=1 always bypasses 304 and returns 200 OK with full payload
    forced = client.get(
        "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp&fresh=1",
        headers={"If-None-Match": etag},
    )
    assert forced.status_code == 200
    assert forced.content == first.content
    assert forced.headers.get("etag") == etag


def test_screenshot_etag_invalidates_on_mutations_and_visual_qa(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Seed preview_cache via /api/qa/sync and verify ETag works immediately
    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": "http://localhost:3000/checkout", "serials": ["mock-android-01"]},
        headers=AUTH_HEADERS,
    )
    assert sync_resp.status_code == 200

    shot0 = client.get("/api/devices/mock-android-01/screenshot?max_edge=480&format=webp")
    assert shot0.status_code == 200
    etag0 = shot0.headers["etag"]

    hit0 = client.get(
        "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp",
        headers={"If-None-Match": etag0},
    )
    assert hit0.status_code == 304

    # Scroll invalidates cache and changes rendered image -> 200 OK with new ETag
    scroll_resp = client.post(
        "/api/devices/mock-android-01/scroll",
        json={"percent": 50},
        headers=AUTH_HEADERS,
    )
    assert scroll_resp.status_code == 200

    shot50 = client.get(
        "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp",
        headers={"If-None-Match": etag0},
    )
    assert shot50.status_code == 200
    etag50 = shot50.headers["etag"]
    assert etag50 != etag0
    assert shot50.content != shot0.content

    # Soft keyboard toggle invalidates cache and changes rendered image -> 200 OK with new ETag
    kbd_resp = client.post(
        "/api/devices/mock-android-01/soft-keyboard",
        json={"visible": True},
        headers=AUTH_HEADERS,
    )
    assert kbd_resp.status_code == 200

    shot_kbd = client.get(
        "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp",
        headers={"If-None-Match": etag50},
    )
    assert shot_kbd.status_code == 200
    etag_kbd = shot_kbd.headers["etag"]
    assert etag_kbd != etag50

    # Visual QA on a new URL invalidates cache -> 200 OK with new ETag when screen changes
    ios_checkout = client.get("/api/devices/mock-ios-01/screenshot?max_edge=480&format=webp")
    assert ios_checkout.status_code == 200
    ios_etag_checkout = ios_checkout.headers["etag"]

    vqa_resp = client.post(
        "/api/qa/visual",
        json={"url": "http://localhost:3000/pricing", "serials": ["mock-ios-01"]},
        headers=AUTH_HEADERS,
    )
    assert vqa_resp.status_code == 200

    shot_pricing = client.get(
        "/api/devices/mock-ios-01/screenshot?max_edge=480&format=webp",
        headers={"If-None-Match": ios_etag_checkout},
    )
    assert shot_pricing.status_code == 200
    assert shot_pricing.headers["etag"] != ios_etag_checkout


async def test_blocking_helpers_offloaded_via_asyncio_to_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    fleet = app.state.runtime.fleet

    offloaded_names: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        offloaded_names.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(fleet_mod.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(api_server.asyncio, "to_thread", spy_to_thread)

    await fleet.take_screenshot("mock-android-01")
    assert "is_black_screen" in offloaded_names

    client = TestClient(app)
    resp = client.get("/api/audit-bundles")
    assert resp.status_code == 200
    assert "list_bundles" in offloaded_names


@pytest.mark.ui
@pytest.mark.ui_qa
def test_live_polling_preserves_dom_nodes_and_uses_304_not_modified(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(1280, 800) as page,
    ):
        shot_statuses: list[tuple[str, int]] = []

        def on_response(resp: Any) -> None:
            path = urlparse(resp.url).path
            if path.endswith("/screenshot"):
                shot_statuses.append((path, resp.status))

        page.clock.install()
        page.on("response", on_response)
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const sel = '#gridView img[data-preview-serial]';
                const imgs = [...document.querySelectorAll(sel)];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )

        # Capture exact DOM node references before Live ticks
        page.evaluate(
            """() => {
                const imgSel = '#gridView img[data-preview-serial]';
                const imgs = [...document.querySelectorAll(imgSel)];
                window.__perfRefs = {
                    cards: [...document.querySelectorAll('#gridView .device-card')],
                    imgs,
                    imgSrcs: imgs.map((i) => i.src),
                    inspectorSections: [
                        ...document.querySelectorAll('#inspectorBody > section')
                    ],
                };
            }"""
        )
        shot_statuses.clear()

        # Advance virtual clock past Live Monitor interval (~1.5s) and await sweep
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "response",
            lambda: len(shot_statuses) >= 4,
            timeout_ms=5_000,
        )

        assert len(shot_statuses) >= 4, f"Expected Live tick screenshots, got {shot_statuses}"
        assert all(status == 304 for _, status in shot_statuses), (
            f"Expected 304 Not Modified on unchanged Live ticks, got {shot_statuses}"
        )

        # Confirm zero DOM replacement occurred across Live ticks
        preserved = page.evaluate(
            """() => {
                const imgSel = '#gridView img[data-preview-serial]';
                const cards = [...document.querySelectorAll('#gridView .device-card')];
                const imgs = [...document.querySelectorAll(imgSel)];
                const sections = [...document.querySelectorAll('#inspectorBody > section')];
                const prevSections = window.__perfRefs.inspectorSections;
                return {
                    sameCards: cards.length === window.__perfRefs.cards.length &&
                        cards.every((c, i) => c === window.__perfRefs.cards[i]),
                    sameImgs: imgs.length === window.__perfRefs.imgs.length &&
                        imgs.every((img, i) => img === window.__perfRefs.imgs[i]),
                    sameSrcs: imgs.every((img, i) => img.src === window.__perfRefs.imgSrcs[i]),
                    sameInspector: sections.length === prevSections.length &&
                        sections.every((s, i) => s === prevSections[i]),
                };
            }"""
        )
        assert preserved["sameCards"] is True
        assert preserved["sameImgs"] is True
        assert preserved["sameSrcs"] is True
        assert preserved["sameInspector"] is True

        # Explicit URL sync must still bust conditional caching and return 200 OK
        shot_statuses.clear()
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
            "response",
            lambda: sum(1 for _, st in shot_statuses if st == 200) >= 4,
            timeout_ms=5_000,
        )
        sync_200s = [p for p, st in shot_statuses if st == 200]
        assert len(sync_200s) >= 4, (
            f"Expected 200 OK shots after explicit sync, got {shot_statuses}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_compare_view_live_polling_only_fetches_visible_slots(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=6) as (base_url, _, _),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            "() => document.querySelectorAll('#gridView .device-card').length === 6",
            timeout=10_000,
        )

        # Switch to Compare View (shows only 3 active slots out of 6 devices)
        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareSlots .compare-slot", timeout=10_000)

        visible_serials = page.evaluate(
            """() => [...document.querySelectorAll('#compareSlots .compare-slot')]
                .map((el) => el.getAttribute('data-serial'))
                .filter(Boolean)"""
        )
        assert len(visible_serials) == 3

        page.evaluate(
            """() => {
                const imgSel = '#compareSlots img[data-preview-serial]';
                window.__compareRefs = {
                    slots: [...document.querySelectorAll('#compareSlots .compare-slot')],
                    imgs: [...document.querySelectorAll(imgSel)],
                };
            }"""
        )

        polled_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                serial = path.split("/")[3]
                polled_serials.append(serial)

        page.on("request", on_request)

        # Advance virtual clock past Live Monitor interval in Compare View
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: len(polled_serials) >= 3,
            timeout_ms=5_000,
        )

        assert len(polled_serials) >= 3, (
            f"Expected Live ticks in Compare View, got {polled_serials}"
        )
        assert set(polled_serials).issubset(set(visible_serials)), (
            f"Fetched hidden device screenshots in Compare View: "
            f"polled={set(polled_serials)}, visible={set(visible_serials)}"
        )

        same_compare_nodes = page.evaluate(
            """() => {
                const imgSel = '#compareSlots img[data-preview-serial]';
                const slots = [...document.querySelectorAll('#compareSlots .compare-slot')];
                const imgs = [...document.querySelectorAll(imgSel)];
                return (
                    slots.length === window.__compareRefs.slots.length &&
                    slots.every((s, i) => s === window.__compareRefs.slots[i]) &&
                    imgs.length === window.__compareRefs.imgs.length &&
                    imgs.every((img, i) => img === window.__compareRefs.imgs[i])
                );
            }"""
        )
        assert same_compare_nodes is True


@pytest.mark.ui
@pytest.mark.ui_qa
def test_audit_modal_pauses_live_monitor_and_resumes_on_close(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const sel = '#gridView img[data-preview-serial]';
                const imgs = [...document.querySelectorAll(sel)];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )

        # Open auditModal while Live Monitor is active
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        flush_animation_frames(page)

        polled_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                polled_serials.append(path.split("/")[3])

        page.on("request", on_request)

        # Live Monitor must emit zero screenshot requests while auditModal is open
        page.clock.run_for(3_500)
        assert polled_serials == [], (
            f"Expected zero screenshot requests while auditModal is open, got {polled_serials}"
        )

        # Closing auditModal must automatically resume Live Monitor polling
        page.click("#btnCloseAuditModal")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: len(polled_serials) >= 4,
            timeout_ms=5_000,
        )

        assert len(polled_serials) >= 4, (
            f"Expected Live Monitor to resume polling after auditModal close, "
            f"got {polled_serials}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_row_scroll_skips_offscreen_cards_and_recovers_across_switches(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(800, 600) as page,
    ):
        page.clock.install()
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            "() => document.querySelectorAll('#gridView .device-card').length === 4",
            timeout=10_000,
        )

        # Switch to row-scroll so the 4th card (mock-ipad-01) overflows offscreen
        toggle = page.locator("#btnToggleMobileChrome")
        if toggle.is_visible() and toggle.get_attribute("aria-expanded") != "true":
            toggle.click()
        page.click('[data-grid-layout="row-scroll"]')
        assert page.get_attribute("#gridView", "data-layout") == "row-scroll"
        flush_animation_frames(page)

        offscreen_serials = page.evaluate(
            """() => {
                const grid = document.getElementById('gridView');
                const gr = grid.getBoundingClientRect();
                return [...grid.querySelectorAll('.device-card')]
                    .filter((c) => c.getBoundingClientRect().left >= gr.right)
                    .map((c) => c.getAttribute('data-serial'))
                    .filter(Boolean);
            }"""
        )
        assert "mock-ipad-01" in offscreen_serials, (
            f"Expected mock-ipad-01 to be offscreen at 800x600, got {offscreen_serials}"
        )

        polled_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                polled_serials.append(path.split("/")[3])

        page.on("request", on_request)

        # Offscreen card must receive zero screenshot requests across Live ticks
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: len([s for s in polled_serials if s != "mock-ipad-01"]) >= 3,
            timeout_ms=5_000,
        )
        page.clock.run_for(2_000)
        assert "mock-ipad-01" not in polled_serials, (
            f"Offscreen card mock-ipad-01 should not be polled, got {polled_serials}"
        )
        visible_hits = [s for s in polled_serials if s != "mock-ipad-01"]
        assert len(visible_hits) >= 3, (
            f"Expected visible cards to keep polling in row-scroll, got {polled_serials}"
        )

        # Scroll #gridView horizontally to reveal mock-ipad-01
        polled_serials.clear()
        page.evaluate(
            """() => {
                const grid = document.getElementById('gridView');
                grid.scrollLeft = grid.scrollWidth;
            }"""
        )

        # Newly revealed card should load immediately and keep polling on Live ticks
        wait_for_page_event_until(
            page,
            "request",
            lambda: polled_serials.count("mock-ipad-01") >= 1,
            timeout_ms=5_000,
        )
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: polled_serials.count("mock-ipad-01") >= 2,
            timeout_ms=5_000,
        )

        assert polled_serials.count("mock-ipad-01") >= 2, (
            f"Expected revealed mock-ipad-01 to load and poll, got {polled_serials}"
        )

        # Switch row-scroll -> fit-all -> grid-2x2 -> compare -> grid
        def _expand_if_compact() -> None:
            btn = page.locator("#btnToggleMobileChrome")
            if btn.is_visible() and btn.get_attribute("aria-expanded") == "false":
                btn.click()

        _expand_if_compact()
        page.click('[data-grid-layout="fit-all"]')
        assert page.get_attribute("#gridView", "data-layout") == "fit-all"
        _expand_if_compact()
        page.click('[data-grid-layout="grid-2x2"]')
        assert page.get_attribute("#gridView", "data-layout") == "grid-2x2"
        _expand_if_compact()
        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareSlots .compare-slot", timeout=10_000)
        _expand_if_compact()
        page.click('[data-view="grid"]')
        page.wait_for_selector("#gridView .device-card", timeout=10_000)
        _expand_if_compact()
        page.click('[data-grid-layout="fit-all"]')
        flush_animation_frames(page)

        # Confirm visible cards resume polling cleanly without duplicate timers
        polled_serials.clear()
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: len(polled_serials) >= 4,
            timeout_ms=5_000,
        )
        page.clock.run_for(600)
        assert len(polled_serials) >= 4, (
            f"Expected visible cards to resume polling after switches, got {polled_serials}"
        )
        assert len(polled_serials) <= 8, (
            f"Unexpected duplicate polling timers after view/layout switches: {polled_serials}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_live_touch_open_aborts_in_flight_grid_screenshots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_page: BrowserPageFactory,
) -> None:
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 0.0)
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    fleet = app.state.runtime.fleet
    real_take_screenshot = fleet.take_screenshot
    slow_mode = {"enabled": False}
    shot_gate = AsyncGate()

    async def delayed_take_screenshot(serial: str, *args: Any, **kwargs: Any) -> bytes:
        if slow_mode["enabled"]:
            await shot_gate.wait()
        return await real_take_screenshot(serial, *args, **kwargs)

    fleet.take_screenshot = delayed_take_screenshot

    try:
        with (
            run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
            browser_page(1280, 800) as page,
        ):
            page.clock.install()
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_function(
                """() => {
                    const sel = '#gridView img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
                }""",
                timeout=10_000,
            )

            # Gate subsequent Grid screenshot fetches so Live Monitor ticks stay in flight
            slow_mode["enabled"] = True
            in_flight_shots: list[Any] = []
            failed_shots: list[tuple[str, str]] = []
            post_open_responses: list[tuple[str, int]] = []
            modal_opened = {"value": False}

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.endswith("/screenshot") and not modal_opened["value"]:
                    in_flight_shots.append(req)

            def on_request_failed(req: Any) -> None:
                path = urlparse(req.url).path
                if path.endswith("/screenshot"):
                    failed_shots.append((path, req.failure or ""))

            def on_response(resp: Any) -> None:
                path = urlparse(resp.url).path
                if path.endswith("/screenshot") and modal_opened["value"]:
                    post_open_responses.append((path, resp.status))

            page.on("request", on_request)
            page.on("requestfailed", on_request_failed)
            page.on("response", on_response)

            # Advance virtual clock so Live Monitor starts a sweep with all 4 requests in flight
            page.clock.run_for(1_600)
            wait_for_page_event_until(
                page,
                "request",
                lambda: len(in_flight_shots) >= 4,
                timeout_ms=5_000,
            )
            assert len(in_flight_shots) == 4, (
                f"Expected 4 in-flight Grid screenshot requests, got {len(in_flight_shots)}"
            )

            # Open Live Touch while those 4 Grid screenshot requests are still pending
            modal_opened["value"] = True
            page.click('.btn-open-fullscreen[data-fullscreen-serial="mock-android-01"]')
            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

            # Every pre-open Grid screenshot request must abort immediately
            wait_for_page_event_until(
                page,
                "requestfailed",
                lambda: len(failed_shots) >= 4,
                timeout_ms=5_000,
            )

            assert len(failed_shots) == 4, (
                f"Expected all 4 pre-open screenshot requests to abort, got {failed_shots}"
            )
            assert all("ERR_ABORTED" in reason for _, reason in failed_shots), (
                f"Expected net::ERR_ABORTED failures, got {failed_shots}"
            )

            # Advance virtual clock and verify zero Grid screenshots complete while open
            page.clock.run_for(2_000)
            assert post_open_responses == [], (
                f"Expected zero Grid screenshot completions after open, got {post_open_responses}"
            )
    finally:
        shot_gate.release()


@pytest.mark.ui
@pytest.mark.ui_qa
def test_live_touch_defers_websocket_refreshes_and_replays_coalesced_on_close(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        ws_holder: dict[str, Any] = {"ws": None}

        def handle_ws(ws: Any) -> None:
            ws_holder["ws"] = ws

        page.route_web_socket("**/ws/events*", handle_ws)
        page.goto(base_url, wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const sel = '#gridView img[data-preview-serial]';
                const imgs = [...document.querySelectorAll(sel)];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )
        assert ws_holder["ws"] is not None, "Expected WebSocket client connection"

        # Open Live Touch modal
        page.click('.btn-open-fullscreen[data-fullscreen-serial="mock-android-01"]')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        while_open_requests: list[str] = []
        after_close_requests: list[str] = []
        modal_closed = {"value": False}

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path in ("/api/devices", "/api/jobs") or path.endswith("/screenshot"):
                if modal_closed["value"]:
                    after_close_requests.append(path)
                else:
                    while_open_requests.append(path)

        page.on("request", on_request)

        # Emit all 4 WebSocket event types while Live Touch is open
        ws_events = [
            {
                "type": "qa_sync_completed",
                "payload": {"serials": ["mock-android-01", "mock-android-02"]},
            },
            {
                "type": "visual_qa_completed",
                "payload": {"issues_by_serial": {"mock-ios-01": []}},
            },
            {
                "type": "job_updated",
                "payload": {"status": "completed", "serial": "mock-ipad-01"},
            },
            {
                "type": "lock_changed",
                "payload": {"serial": "mock-android-01", "locked": True},
            },
        ]
        for event in ws_events:
            ws_holder["ws"].send(json.dumps(event))

        # Advance virtual clock past debounce and polling windows; zero Grid traffic may fire
        page.clock.run_for(2_000)
        assert while_open_requests == [], (
            f"Expected zero Grid requests while Live Touch is open, got {while_open_requests}"
        )

        # Close Live Touch modal; queued WebSocket updates must replay in one coalesced refresh
        modal_closed["value"] = True
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        wait_for_page_event_until(
            page,
            "request",
            lambda: (
                after_close_requests.count("/api/devices") >= 1
                and after_close_requests.count("/api/jobs") >= 1
                and sum(1 for p in after_close_requests if p.endswith("/screenshot")) >= 4
            ),
            timeout_ms=5_000,
        )

        # Advance past another debounce window to ensure no duplicate replays occurred
        page.clock.run_for(400)
        assert after_close_requests.count("/api/devices") == 1, (
            f"Expected 1 coalesced /api/devices refresh after close, got {after_close_requests}"
        )
        assert after_close_requests.count("/api/jobs") == 1, (
            f"Expected 1 coalesced /api/jobs refresh after close, got {after_close_requests}"
        )
        shot_replays = [p for p in after_close_requests if p.endswith("/screenshot")]
        assert len(shot_replays) >= 4, (
            f"Expected Live Monitor polling to resume after close, got {after_close_requests}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_live_touch_close_aborts_wda_requests_cleanly_with_zero_stale_toasts(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    class SlowMockWdaClient:
        def __init__(self) -> None:
            self.delay_status = False
            self.gate = AsyncGate()

        async def get_status(self) -> dict[str, Any]:
            if self.delay_status:
                await self.gate.wait()
            return {"ready": True, "windowSize": {"width": 390, "height": 844}}

        async def tap(self, x: float, y: float) -> dict[str, Any]:
            await self.gate.wait()
            return {"status": "ok", "x": x, "y": y}

        async def swipe(
            self,
            from_x: float,
            from_y: float,
            to_x: float,
            to_y: float,
            duration: float = 0.25,
        ) -> dict[str, Any]:
            await self.gate.wait()
            return {
                "status": "ok",
                "from_x": from_x,
                "from_y": from_y,
                "to_x": to_x,
                "to_y": to_y,
                "duration": duration,
            }

        async def execute_action(
            self, action: str, params: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            await self.gate.wait()
            return {"status": "ok", "action": action, "params": params or {}}

        async def execute_input_text(
            self, text: str, *, clear_first: bool = False
        ) -> dict[str, Any]:
            await self.gate.wait()
            return {"status": "ok", "text": text, "clear_first": clear_first}

    wda_mock = SlowMockWdaClient()
    app = create_app(driver_mode="mock", output_dir=tmp_path, wda_client=wda_mock)

    # Tiny valid 1x1 PNG for mocked MJPEG stream image so #liveTouchWdaImg renders cleanly
    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    with (
        run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
        browser_page(1280, 800) as page,
    ):
        # Spy on HTMLImageElement.prototype.src assignments and removeAttribute('src')
        page.add_init_script(
            """(() => {
                window.__wdaImgEmptySrcSets = 0;
                window.__wdaImgRemoveSrcCalls = 0;
                window.__wdaContainerRemovals = 0;
                const srcDesc = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
                if (srcDesc && srcDesc.set) {
                    Object.defineProperty(HTMLImageElement.prototype, 'src', {
                        configurable: true,
                        enumerable: srcDesc.enumerable,
                        get: srcDesc.get,
                        set(val) {
                            if (this.id === 'liveTouchWdaImg' && val === '') {
                                window.__wdaImgEmptySrcSets += 1;
                            }
                            return srcDesc.set.call(this, val);
                        },
                    });
                }
                const origRemoveAttr = Element.prototype.removeAttribute;
                Element.prototype.removeAttribute = function(name) {
                    if (this.id === 'liveTouchWdaImg' && name === 'src') {
                        window.__wdaImgRemoveSrcCalls += 1;
                    }
                    return origRemoveAttr.call(this, name);
                };
                const origRemove = Element.prototype.remove;
                Element.prototype.remove = function() {
                    if (this.id === 'liveTouchWdaContainer') {
                        window.__wdaContainerRemovals += 1;
                    }
                    return origRemove.call(this);
                };
            })();"""
        )

        page.route(
            "**/wda/mjpeg*",
            lambda route: route.fulfill(
                status=200,
                content_type="image/png",
                body=tiny_png,
            ),
        )

        failed_paths: list[tuple[str, str]] = []
        started_paths: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if (
                path.endswith("/wda/tap")
                or path.endswith("/wda/swipe")
                or path.endswith("/wda/status")
                or path.endswith("/action")
                or path.endswith("/input-text")
            ):
                started_paths.append(path)

        def on_request_failed(req: Any) -> None:
            path = urlparse(req.url).path
            if (
                path.endswith("/wda/tap")
                or path.endswith("/wda/swipe")
                or path.endswith("/wda/status")
                or path.endswith("/action")
                or path.endswith("/input-text")
            ):
                failed_paths.append((path, req.failure or ""))

        page.on("request", on_request)
        page.on("requestfailed", on_request_failed)

        page.goto(base_url, wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const sel = '#gridView img[data-preview-serial]';
                const imgs = [...document.querySelectorAll(sel)];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )

        def open_ios_live_touch() -> None:
            page.click('.btn-open-fullscreen[data-fullscreen-serial="mock-ios-01"]')
            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        # 1) Close via #btnCloseLiveTouch while /wda/tap, /wda/swipe, /action, and /input-text
        #    are all in flight; verify teardown runs once and img.src = '' is never set.
        open_ios_live_touch()
        page.wait_for_selector("#liveTouchWdaImg", timeout=5_000)
        box = page.locator("#liveTouchWdaImg").bounding_box()
        assert box is not None and box["width"] > 0 and box["height"] > 0

        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2

        started_paths.clear()
        failed_paths.clear()

        # Trigger /wda/tap
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.up()

        # Trigger /wda/swipe
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx, cy - 60, steps=4)
        page.mouse.up()

        # Trigger /action (Home button)
        page.click('#liveTouchToolbar [data-lt-action="nav_home"]')

        # Trigger /input-text
        page.click('#liveTouchToolbar [data-lt-popover="text"]')
        page.fill("#liveTouchTextInput", "hello")
        page.click('#liveTouchTextForm button[type="submit"]')

        try:
            wait_for_page_event_until(
                page,
                "request",
                lambda: len(started_paths) >= 4,
                timeout_ms=5_000,
            )
            assert any(p.endswith("/wda/tap") for p in started_paths)
            assert any(p.endswith("/wda/swipe") for p in started_paths)
            assert any(p.endswith("/action") for p in started_paths)
            assert any(p.endswith("/input-text") for p in started_paths)

            page.click("#btnCloseLiveTouch")
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

            wait_for_page_event_until(
                page,
                "requestfailed",
                lambda: len(failed_paths) >= 4,
                timeout_ms=5_000,
            )

            assert len(failed_paths) == 4, (
                f"Expected 4 aborted Live Touch requests, got {failed_paths}"
            )
            assert all("ERR_ABORTED" in reason for _, reason in failed_paths), (
                f"Expected net::ERR_ABORTED on close, got {failed_paths}"
            )

            # Verify img.src = '' was never set and teardown ran exactly once
            teardown_stats = page.evaluate(
                """() => ({
                    emptySrcSets: window.__wdaImgEmptySrcSets,
                    removeSrcCalls: window.__wdaImgRemoveSrcCalls,
                    containerRemovals: window.__wdaContainerRemovals,
                    toastCount: document.querySelectorAll('#toastStack .toast').length,
                })"""
            )
            assert teardown_stats["emptySrcSets"] == 0, (
                f"teardownLiveTouchWdaView must not assign img.src = '', got {teardown_stats}"
            )
            assert teardown_stats["removeSrcCalls"] == 1, (
                f"Expected img.removeAttribute('src') once on close, got {teardown_stats}"
            )
            assert teardown_stats["containerRemovals"] == 1, (
                f"Expected single teardown on #btnCloseLiveTouch, got {teardown_stats}"
            )
            assert teardown_stats["toastCount"] == 0, (
                f"Expected zero stale toasts on #toastStack after close, got {teardown_stats}"
            )

            # 2) Dismiss via Escape while /wda/status is in flight
            wda_mock.delay_status = True
            started_paths.clear()
            failed_paths.clear()
            open_ios_live_touch()

            wait_for_page_event_until(
                page,
                "request",
                lambda: any(p.endswith("/wda/status") for p in started_paths),
                timeout_ms=5_000,
            )
            assert any(p.endswith("/wda/status") for p in started_paths)

            page.keyboard.press("Escape")
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

            wait_for_page_event_until(
                page,
                "requestfailed",
                lambda: any(p.endswith("/wda/status") for p, _ in failed_paths),
                timeout_ms=5_000,
            )
            assert any(
                p.endswith("/wda/status") and "ERR_ABORTED" in reason
                for p, reason in failed_paths
            ), f"Expected /wda/status abort on Escape, got {failed_paths}"
            assert page.locator("#toastStack .toast").count() == 0

            # 3) Dismiss via backdrop click while /wda/tap is in flight
            wda_mock.delay_status = False
            started_paths.clear()
            failed_paths.clear()
            open_ios_live_touch()
            page.wait_for_selector("#liveTouchWdaImg", timeout=5_000)
            box = page.locator("#liveTouchWdaImg").bounding_box()
            assert box is not None
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
            page.mouse.up()

            wait_for_page_event_until(
                page,
                "request",
                lambda: any(p.endswith("/wda/tap") for p in started_paths),
                timeout_ms=5_000,
            )
            assert any(p.endswith("/wda/tap") for p in started_paths)

            # Click backdrop outside the dialog bounds (top-left corner of viewport)
            page.mouse.click(4, 4)
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

            wait_for_page_event_until(
                page,
                "requestfailed",
                lambda: any(p.endswith("/wda/tap") for p, _ in failed_paths),
                timeout_ms=5_000,
            )
            assert any(
                p.endswith("/wda/tap") and "ERR_ABORTED" in reason for p, reason in failed_paths
            ), f"Expected /wda/tap abort on backdrop click, got {failed_paths}"

            flush_animation_frames(page)
            assert page.locator("#toastStack .toast").count() == 0
        finally:
            wda_mock.gate.release()


@pytest.mark.ui
@pytest.mark.ui_qa
def test_disconnected_device_prunes_blob_urls_state_and_stops_404_polling(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    fleet = app.state.runtime.fleet

    @app.post("/_test/emit-refresh")
    async def _emit_refresh() -> dict[str, bool]:
        await fleet.broadcast("devices_changed", {})
        return {"ok": True}

    def trigger_refresh(page: Any) -> None:
        page.evaluate("() => fetch('/_test/emit-refresh', { method: 'POST' })")

    with (
        run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page_errors: list[str] = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.add_init_script(
            """(() => {
                window.__createdBlobUrls = [];
                window.__revokedBlobUrls = [];
                const origCreate = URL.createObjectURL.bind(URL);
                const origRevoke = URL.revokeObjectURL.bind(URL);
                URL.createObjectURL = (obj) => {
                    const url = origCreate(obj);
                    window.__createdBlobUrls.push(url);
                    return url;
                };
                URL.revokeObjectURL = (url) => {
                    window.__revokedBlobUrls.push(url);
                    return origRevoke(url);
                };
            })();"""
        )

        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )

        # Ensure mock-android-01 is selected and capture its active blob URL
        page.wait_for_selector(
            '#gridView .device-card.is-selected[data-serial="mock-android-01"]',
            timeout=5_000,
        )
        dropped_blob_url = page.evaluate(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-android-01"]'
                );
                return img ? img.src : '';
            }"""
        )
        assert dropped_blob_url.startswith("blob:")

        # Switch to Compare View where mock-android-01 occupies slot 0
        page.click('[data-view="compare"]')
        page.wait_for_function(
            """() => {
                const slots = [...document.querySelectorAll('#compareSlots .compare-slot')];
                return slots.some((s) => s.getAttribute('data-serial') === 'mock-android-01');
            }""",
            timeout=10_000,
        )

        # Disconnect mock-android-01 from the mock fleet and trigger refresh
        dropped_device = fleet.driver._devices.pop("mock-android-01")
        trigger_refresh(page)

        page.wait_for_function(
            """(revokedTarget) => {
                const slots = [...document.querySelectorAll('#compareSlots .compare-slot')];
                const serials = slots.map((s) => s.getAttribute('data-serial')).filter(Boolean);
                const selected = document.querySelector('#compareSlots .compare-slot.is-selected');
                return (
                    !serials.includes('mock-android-01') &&
                    serials.length === 3 &&
                    selected !== null &&
                    selected.getAttribute('data-serial') !== 'mock-android-01' &&
                    window.__revokedBlobUrls.includes(revokedTarget)
                );
            }""",
            arg=dropped_blob_url,
            timeout=10_000,
        )

        # Confirm zero follow-up screenshot requests or 404 responses for disconnected serial
        screenshot_requests: list[tuple[str, dict[str, str]]] = []
        screenshot_404s: list[str] = []
        in_flight_screenshots: set[Any] = set()

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                in_flight_screenshots.add(req)
                screenshot_requests.append((path.split("/")[3], dict(req.headers)))

        def on_response(resp: Any) -> None:
            path = urlparse(resp.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                in_flight_screenshots.discard(resp.request)
                if resp.status == 404:
                    screenshot_404s.append(path.split("/")[3])

        def on_request_failed(req: Any) -> None:
            in_flight_screenshots.discard(req)

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("requestfailed", on_request_failed)

        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: len(screenshot_requests) >= 3,
            timeout_ms=5_000,
        )
        page.clock.run_for(2_000)
        assert not any(serial == "mock-android-01" for serial, _ in screenshot_requests), (
            f"Disconnected device was still polled: {screenshot_requests}"
        )
        assert screenshot_404s == [], f"Unexpected 404 screenshot polls: {screenshot_404s}"
        assert len(screenshot_requests) >= 3, (
            f"Expected active devices to continue polling, got {screenshot_requests}"
        )

        # Reconnect mock-android-01 and verify pruned ETag cache (no stale If-None-Match)
        screenshot_requests.clear()
        fleet.driver._devices["mock-android-01"] = dropped_device
        page.click('[data-view="grid"]')
        trigger_refresh(page)
        page.wait_for_function(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-android-01"]'
                );
                return Boolean(img && img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )
        reconnected_reqs = [
            headers for serial, headers in screenshot_requests if serial == "mock-android-01"
        ]
        assert reconnected_reqs, "Expected screenshot fetch after mock-android-01 reconnected"
        assert "if-none-match" not in reconnected_reqs[0], (
            f"Expected pruned previewEtags after disconnect, got headers={reconnected_reqs[0]}"
        )

        # Disconnect all devices at once and verify clean empty state without errors or 404s
        active_blob_urls = page.evaluate(
            """() => [...document.querySelectorAll('#gridView img[data-preview-serial]')]
                .map((img) => img.src)
                .filter((src) => src.startsWith('blob:'))"""
        )
        assert len(active_blob_urls) == 4
        fleet.driver._devices.clear()
        screenshot_requests.clear()
        screenshot_404s.clear()
        trigger_refresh(page)

        page.wait_for_function(
            """(expectedRevoked) => {
                const cards = document.querySelectorAll('#gridView .device-card').length;
                const title = document.getElementById('inspectorDeviceTitle')?.textContent || '';
                return (
                    cards === 0 &&
                    title === 'No devices' &&
                    expectedRevoked.every((url) => window.__revokedBlobUrls.includes(url))
                );
            }""",
            arg=active_blob_urls,
            timeout=10_000,
        )

        # Compare View with zero devices must render cleanly and emit zero screenshot polls
        if in_flight_screenshots:
            wait_for_page_event_until(
                page,
                "response",
                lambda: not in_flight_screenshots,
                timeout_ms=5_000,
            )
        screenshot_requests.clear()
        screenshot_404s.clear()
        page.click('[data-view="compare"]')
        page.clock.run_for(2_000)
        assert screenshot_requests == [], (
            f"Unexpected screenshot polls with zero devices: {screenshot_requests}"
        )
        assert screenshot_404s == [], (
            f"Unexpected 404 screenshot polls with zero devices: {screenshot_404s}"
        )
        assert page_errors == [], f"Unexpected page errors during disconnect flow: {page_errors}"


def _add_extra_mock_devices(app: Any, target_count: int) -> None:
    driver = app.state.runtime.fleet.driver
    if target_count <= 4:
        return
    for idx in range(5, target_count + 1):
        serial = f"mock-android-{idx:02d}"
        driver._devices[serial] = DeviceInfo(
            serial=serial,
            name=f"Pixel Extra {idx:02d} (Mock)",
            os="Android 15",
            browser="Chrome 134",
            viewport="412x915 · 2.6x",
            width=412,
            height=915,
            dpr=2.6,
            form_factor=DeviceFormFactor.PHONE,
            protocol="Playwright CDP",
            usb_port=f"1-1.{idx}",
            battery_pct=82,
            charging_cutoff_80=True,
            thermal_headroom=0.95,
            shizuku_status="ShizukuPlus v2 active",
            adb_reverse="tcp:3000 -> tcp:3000",
            status=DeviceStatus.IDLE,
            latency_ms=42,
            lcp_sec=0.9,
            current_url="http://localhost:3000/checkout",
        )


async def test_device_screenshot_enforces_cross_device_semaphore_and_bypasses_on_cache_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify default and clamping behavior of DEVICELAB_SCREENSHOT_CONCURRENCY
    monkeypatch.delenv("DEVICELAB_SCREENSHOT_CONCURRENCY", raising=False)
    assert api_server.get_screenshot_concurrency() == 4
    monkeypatch.setenv("DEVICELAB_SCREENSHOT_CONCURRENCY", "0")
    assert api_server.get_screenshot_concurrency() == 1
    monkeypatch.setenv("DEVICELAB_SCREENSHOT_CONCURRENCY", "99")
    assert api_server.get_screenshot_concurrency() == 12
    monkeypatch.setenv("DEVICELAB_SCREENSHOT_CONCURRENCY", "invalid")
    assert api_server.get_screenshot_concurrency() == 4

    monkeypatch.setenv("DEVICELAB_SCREENSHOT_CONCURRENCY", "2")
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 5.0)
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    _add_extra_mock_devices(app, 6)
    fleet = app.state.runtime.fleet
    real_take_screenshot = fleet.take_screenshot

    active = 0
    max_active = 0
    release_gate = asyncio.Event()
    gate_enabled = False
    two_entered = asyncio.Event()
    entered_count = 0

    async def tracked_take_screenshot(serial: str, *args: Any, **kwargs: Any) -> bytes:
        nonlocal active, max_active, entered_count
        active += 1
        max_active = max(max_active, active)
        try:
            if gate_enabled:
                entered_count += 1
                if entered_count >= 2:
                    two_entered.set()
                await release_gate.wait()
            else:
                await asyncio.sleep(0.08)
            return await real_take_screenshot(serial, *args, **kwargs)
        finally:
            active -= 1

    fleet.take_screenshot = tracked_take_screenshot

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1) 6 concurrent cache-miss captures across distinct serials must cap at 2
        serials = [
            "mock-android-01",
            "mock-android-02",
            "mock-ios-01",
            "mock-ipad-01",
            "mock-android-05",
            "mock-android-06",
        ]
        responses = await asyncio.gather(
            *(
                client.get(f"/api/devices/{s}/screenshot?max_edge=480&format=webp")
                for s in serials
            )
        )
        assert all(r.status_code == 200 for r in responses)
        assert max_active == 2, f"Expected peak concurrency 2, got {max_active}"
        cached_etag = responses[0].headers["etag"]

        # 2) Saturate the 2-slot semaphore with fresh cache misses on 2 other serials,
        #    and verify cache hits (200) and 304 Not Modified return immediately without blocking.
        gate_enabled = True
        entered_count = 0
        two_entered.clear()
        release_gate.clear()

        blocker1 = asyncio.create_task(
            client.get("/api/devices/mock-android-05/screenshot?max_edge=480&format=webp&fresh=1")
        )
        blocker2 = asyncio.create_task(
            client.get("/api/devices/mock-android-06/screenshot?max_edge=480&format=webp&fresh=1")
        )
        await asyncio.wait_for(two_entered.wait(), timeout=2.0)

        cache_hit = await asyncio.wait_for(
            client.get("/api/devices/mock-android-01/screenshot?max_edge=480&format=webp"),
            timeout=0.5,
        )
        assert cache_hit.status_code == 200
        assert cache_hit.headers["etag"] == cached_etag

        cache_304 = await asyncio.wait_for(
            client.get(
                "/api/devices/mock-android-01/screenshot?max_edge=480&format=webp",
                headers={"If-None-Match": cached_etag},
            ),
            timeout=0.5,
        )
        assert cache_304.status_code == 304
        assert cache_304.content == b""

        release_gate.set()
        b1, b2 = await asyncio.gather(blocker1, blocker2)
        assert b1.status_code == 200
        assert b2.status_code == 200


async def test_device_screenshot_releases_semaphore_before_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_SCREENSHOT_CONCURRENCY", "1")
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 5.0)
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    fleet = app.state.runtime.fleet
    real_take_screenshot = fleet.take_screenshot
    real_encode = api_server._encode_preview_with_etag

    loop = asyncio.get_running_loop()
    first_encode_started = asyncio.Event()
    second_device_entered = asyncio.Event()
    release_first_encode = threading.Event()
    encode_lock = threading.Lock()
    gated_first = False
    capture_counts: dict[str, int] = {}

    async def tracked_take_screenshot(serial: str, *args: Any, **kwargs: Any) -> bytes:
        capture_counts[serial] = capture_counts.get(serial, 0) + 1
        if serial == "mock-android-02":
            second_device_entered.set()
        return await real_take_screenshot(serial, *args, **kwargs)

    def gated_encode(*args: Any, **kwargs: Any) -> tuple[bytes, str, str]:
        nonlocal gated_first
        should_gate = False
        with encode_lock:
            if not gated_first:
                gated_first = True
                should_gate = True
        if should_gate:
            loop.call_soon_threadsafe(first_encode_started.set)
            assert release_first_encode.wait(timeout=5.0), (
                "Timed out waiting to release encode gate"
            )
        return real_encode(*args, **kwargs)

    fleet.take_screenshot = tracked_take_screenshot
    monkeypatch.setattr(api_server, "_encode_preview_with_etag", gated_encode)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        req1 = asyncio.create_task(
            client.get("/api/devices/mock-android-01/screenshot?max_edge=480&format=webp")
        )
        req1_dup: asyncio.Task[httpx.Response] | None = None
        req2: asyncio.Task[httpx.Response] | None = None
        try:
            await asyncio.wait_for(first_encode_started.wait(), timeout=2.0)

            req1_dup = asyncio.create_task(
                client.get("/api/devices/mock-android-01/screenshot?max_edge=480&format=webp")
            )
            req2 = asyncio.create_task(
                client.get("/api/devices/mock-android-02/screenshot?max_edge=480&format=webp")
            )

            # With DEVICELAB_SCREENSHOT_CONCURRENCY=1, mock-android-02 can only enter
            # take_screenshot while mock-android-01 is still encoding if the semaphore
            # was released immediately after take_screenshot completed.
            await asyncio.wait_for(second_device_entered.wait(), timeout=1.0)
        finally:
            release_first_encode.set()

        pending = [req1]
        if req1_dup is not None:
            pending.append(req1_dup)
        if req2 is not None:
            pending.append(req2)
        responses = await asyncio.gather(*pending)
        assert all(r.status_code == 200 for r in responses)
        assert responses[0].headers["etag"] == responses[1].headers["etag"]
        assert capture_counts == {"mock-android-01": 1, "mock-android-02": 1}


async def test_ios_screenshot_semaphore_guardrail_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", raising=False)
    assert ios_webkit.get_ios_screenshot_concurrency() == 2
    sem_default = ios_webkit.get_ios_screenshot_semaphore()
    assert isinstance(sem_default, asyncio.Semaphore)
    assert ios_webkit.get_ios_screenshot_semaphore() is sem_default

    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "0")
    assert ios_webkit.get_ios_screenshot_concurrency() == 1
    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "20")
    assert ios_webkit.get_ios_screenshot_concurrency() == 8
    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "not-a-number")
    assert ios_webkit.get_ios_screenshot_concurrency() == 2


@pytest.mark.ui
@pytest.mark.ui_qa
def test_fit_all_12_devices_caps_concurrent_screenshots_at_4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_page: BrowserPageFactory,
) -> None:
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 0.0)
    # Raise backend semaphore above 4 so this test proves the frontend pool enforces <= 4
    monkeypatch.setenv("DEVICELAB_SCREENSHOT_CONCURRENCY", "12")
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    _add_extra_mock_devices(app, 12)
    fleet = app.state.runtime.fleet
    real_take_screenshot = fleet.take_screenshot

    server_active = 0
    peak_server_active = 0

    async def slow_take_screenshot(serial: str, *args: Any, **kwargs: Any) -> bytes:
        nonlocal server_active, peak_server_active
        server_active += 1
        peak_server_active = max(peak_server_active, server_active)
        try:
            await asyncio.sleep(0.15)
            return await real_take_screenshot(serial, *args, **kwargs)
        finally:
            server_active -= 1

    fleet.take_screenshot = slow_take_screenshot

    with (
        run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
        browser_page(1440, 900) as page,
    ):
        page.add_init_script(
            """(() => {
                window.__shotFetchActive = 0;
                window.__shotFetchPeak = 0;
                const origFetch = window.fetch.bind(window);
                window.fetch = (...args) => {
                    const url = typeof args[0] === 'string' ? args[0] : (args[0]?.url || '');
                    const isShot = /\\/api\\/devices\\/[^/]+\\/screenshot/.test(url);
                    if (!isShot) return origFetch(...args);
                    window.__shotFetchActive += 1;
                    window.__shotFetchPeak = Math.max(
                        window.__shotFetchPeak,
                        window.__shotFetchActive
                    );
                    return origFetch(...args).finally(() => {
                        window.__shotFetchActive -= 1;
                    });
                };
            })();"""
        )

        total_completed = 0

        def on_response(resp: Any) -> None:
            nonlocal total_completed
            if urlparse(resp.url).path.endswith("/screenshot"):
                total_completed += 1

        page.clock.install()
        page.on("response", on_response)

        page.goto(base_url, wait_until="domcontentloaded")
        page.wait_for_function(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                return imgs.length === 12 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=15_000,
        )
        assert page.get_attribute("#gridView", "data-layout") == "fit-all"

        # Advance virtual clock for at least one subsequent Live Monitor sweep across all 12 cards
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "response",
            lambda: total_completed >= 24,
            timeout_ms=10_000,
        )

        peak_fetch = page.evaluate("() => window.__shotFetchPeak")
        assert total_completed >= 24, f"Expected >=24 completed screenshots, got {total_completed}"
        assert 1 <= peak_fetch <= 4, (
            f"Expected peak concurrent browser screenshot fetches <= 4, got {peak_fetch}"
        )
        assert 1 <= peak_server_active <= 4, (
            f"Expected peak concurrent server screenshot captures <= 4, got {peak_server_active}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_hung_and_failing_device_times_out_enters_backoff_without_stalling_fleet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_page: BrowserPageFactory,
) -> None:
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 0.0)
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    _add_extra_mock_devices(app, 12)
    fleet = app.state.runtime.fleet
    real_take_screenshot = fleet.take_screenshot

    hung_mode: dict[str, Any] = {"hang": True, "release": None}

    async def flaky_take_screenshot(serial: str, *args: Any, **kwargs: Any) -> bytes:
        if serial == "mock-android-01" and hung_mode["hang"]:
            evt = hung_mode["release"]
            if evt is None:
                evt = asyncio.Event()
                hung_mode["release"] = evt
            await evt.wait()
        return await real_take_screenshot(serial, *args, **kwargs)

    fleet.take_screenshot = flaky_take_screenshot

    @app.post("/_test/emit-refresh-shots")
    async def _emit_refresh_shots() -> dict[str, bool]:
        await fleet.broadcast("qa_sync_completed", {"serials": []})
        return {"ok": True}

    @app.post("/_test/recover-hung-device")
    async def _recover_hung_device() -> dict[str, bool]:
        hung_mode["hang"] = False
        evt = hung_mode["release"]
        if evt is not None:
            evt.set()
        return {"ok": True}

    with (
        run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
        browser_page(1440, 900) as page,
    ):
        failed_serials: list[tuple[str, str]] = []
        requested_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                requested_serials.append(path.split("/")[3])

        def on_request_failed(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                failed_serials.append((path.split("/")[3], req.failure or ""))

        page.clock.install()
        page.on("request", on_request)
        page.on("requestfailed", on_request_failed)

        try:
            page.goto(base_url, wait_until="domcontentloaded")

            # The 11 healthy devices must load previews quickly without waiting on hung device
            page.wait_for_function(
                """() => {
                    const sel = '#gridView img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    if (imgs.length !== 12) return false;
                    const healthy = imgs.filter(
                        (img) => img.getAttribute('data-preview-serial') !== 'mock-android-01'
                    );
                    return (
                        healthy.length === 11 &&
                        healthy.every((img) => img.src.startsWith('blob:'))
                    );
                }""",
                timeout=4_000,
            )

            # Advance virtual clock past the 5000ms frontend timeout so mock-android-01 aborts
            page.clock.run_for(5_100)
            wait_for_page_event_until(
                page,
                "requestfailed",
                lambda: any(s == "mock-android-01" for s, _ in failed_serials),
                timeout_ms=5_000,
            )

            assert any(
                s == "mock-android-01" and "ERR_ABORTED" in reason for s, reason in failed_serials
            ), f"Expected mock-android-01 timeout abort, got {failed_serials}"

            # Immediately trigger a refreshAll sweep while mock-android-01 is within its 1000ms
            # backoff; the 11 healthy devices must refresh while mock-android-01 is skipped.
            requested_serials.clear()
            page.evaluate("() => fetch('/_test/emit-refresh-shots', { method: 'POST' })")
            page.clock.run_for(200)
            wait_for_page_event_until(
                page,
                "request",
                lambda: len([s for s in requested_serials if s != "mock-android-01"]) >= 11,
                timeout_ms=5_000,
            )

            healthy_refreshed = [s for s in requested_serials if s != "mock-android-01"]
            assert len(healthy_refreshed) >= 11, (
                f"Expected all 11 healthy devices to refresh without stalling, "
                f"got {requested_serials}"
            )
            assert "mock-android-01" not in requested_serials[:11], (
                f"Expected backed-off mock-android-01 to be skipped during immediate sweep, "
                f"got {requested_serials}"
            )

            # Once mock-android-01 recovers, advance past backoff/tick so its preview loads
            page.evaluate("() => fetch('/_test/recover-hung-device', { method: 'POST' })")
            page.clock.run_for(2_500)
            page.wait_for_function(
                """() => {
                    const img = document.querySelector(
                        '#gridView img[data-preview-serial="mock-android-01"]'
                    );
                    return Boolean(img && img.src.startsWith('blob:'));
                }""",
                timeout=8_000,
            )
        finally:
            page.evaluate("() => fetch('/_test/recover-hung-device', { method: 'POST' })")


@pytest.mark.ui
@pytest.mark.ui_qa
def test_live_touch_open_aborts_queued_and_active_12_device_grid_screenshots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_page: BrowserPageFactory,
) -> None:
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 0.0)
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    _add_extra_mock_devices(app, 12)
    fleet = app.state.runtime.fleet
    real_take_screenshot = fleet.take_screenshot
    slow_mode = {"enabled": False}
    shot_gate = AsyncGate()

    async def delayed_take_screenshot(serial: str, *args: Any, **kwargs: Any) -> bytes:
        if slow_mode["enabled"]:
            await shot_gate.wait()
        return await real_take_screenshot(serial, *args, **kwargs)

    fleet.take_screenshot = delayed_take_screenshot

    try:
        with (
            run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
            browser_page(1440, 900) as page,
        ):
            page.clock.install()
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_function(
                """() => {
                    const sel = '#gridView img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    return imgs.length === 12 && imgs.every((img) => img.src.startsWith('blob:'));
                }""",
                timeout=15_000,
            )

            slow_mode["enabled"] = True
            pre_open_shots: list[str] = []
            post_open_shots: list[str] = []
            failed_shots: list[tuple[str, str]] = []
            modal_opened = {"value": False}

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.endswith("/screenshot"):
                    if modal_opened["value"]:
                        post_open_shots.append(path)
                    else:
                        pre_open_shots.append(path)

            def on_request_failed(req: Any) -> None:
                path = urlparse(req.url).path
                if path.endswith("/screenshot"):
                    failed_shots.append((path, req.failure or ""))

            page.on("request", on_request)
            page.on("requestfailed", on_request_failed)

            # Advance virtual clock so the 4-slot pool fills for the 12-device Live Monitor sweep
            page.clock.run_for(1_600)
            wait_for_page_event_until(
                page,
                "request",
                lambda: len(pre_open_shots) >= 4,
                timeout_ms=5_000,
            )
            assert len(pre_open_shots) == 4, (
                f"Expected 4 in-flight grid screenshots before Live Touch open, "
                f"got {pre_open_shots}"
            )

            # Open Live Touch Modal while 4 requests are active and 8 are queued
            modal_opened["value"] = True
            page.click('.btn-open-fullscreen[data-fullscreen-serial="mock-android-01"]')
            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

            wait_for_page_event_until(
                page,
                "requestfailed",
                lambda: len(failed_shots) >= 4,
                timeout_ms=5_000,
            )

            assert len(failed_shots) == 4, (
                f"Expected all 4 active grid screenshots to abort, got {failed_shots}"
            )
            assert all("ERR_ABORTED" in reason for _, reason in failed_shots), (
                f"Expected net::ERR_ABORTED failures, got {failed_shots}"
            )

            # Zero queued or new grid screenshot requests may be emitted while Live Touch is open
            page.clock.run_for(2_000)
            assert post_open_shots == [], (
                f"Expected zero new grid screenshot requests while Live Touch is open, "
                f"got {post_open_shots}"
            )

            # Closing Live Touch Modal resumes grid screenshot polling cleanly
            slow_mode["enabled"] = False
            shot_gate.release()
            page.click("#btnCloseLiveTouch")
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
            page.clock.run_for(1_600)
            wait_for_page_event_until(
                page,
                "request",
                lambda: len(post_open_shots) >= 4,
                timeout_ms=5_000,
            )
            assert len(post_open_shots) >= 4, (
                f"Expected grid polling to resume after Live Touch close, got {post_open_shots}"
            )
    finally:
        shot_gate.release()


@pytest.mark.ui
@pytest.mark.ui_qa
def test_paused_grid_observer_skips_cached_reentry_and_compare_switch_but_loads_uncached(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(800, 600) as page,
    ):
        page.clock.install()
        page.add_init_script("localStorage.setItem('devicelab.gridLayout', 'row-scroll');")
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                const loaded = imgs.filter((img) => img.src.startsWith('blob:'));
                return imgs.length === 4 && loaded.length >= 2;
            }""",
            timeout=10_000,
        )
        assert page.get_attribute("#gridView", "data-layout") == "row-scroll"

        # Confirm mock-ipad-01 starts offscreen and uncached
        initial_ipad_src = page.evaluate(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-ipad-01"]'
                );
                return img ? img.getAttribute('src') || '' : '';
            }"""
        )
        assert not initial_ipad_src.startswith("blob:"), (
            f"Expected offscreen mock-ipad-01 to start uncached, got {initial_ipad_src!r}"
        )

        # Pause Live Monitor (expand mobile chrome bar at 800x600 if collapsed)
        toggle = page.locator("#btnToggleMobileChrome")
        if toggle.is_visible() and toggle.get_attribute("aria-expanded") != "true":
            toggle.click()
        page.click("#btnLiveMonitor")
        page.wait_for_function(
            """() => document.getElementById('btnLiveMonitor')
                ?.getAttribute('aria-pressed') === 'false'""",
            timeout=5_000,
        )
        flush_animation_frames(page)

        polled_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                polled_serials.append(path.split("/")[3])

        page.on("request", on_request)

        # 1) Scrolling an uncached card into view while paused must still lazy-load it once
        page.evaluate(
            """() => {
                const grid = document.getElementById('gridView');
                grid.scrollLeft = grid.scrollWidth;
            }"""
        )
        page.wait_for_function(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-ipad-01"]'
                );
                return Boolean(img && img.src.startsWith('blob:'));
            }""",
            timeout=5_000,
        )
        assert polled_serials.count("mock-ipad-01") == 1, (
            f"Expected uncached mock-ipad-01 to lazy-load once while paused, got {polled_serials}"
        )

        # 2) Re-entering already-cached cards via horizontal scroll must emit zero fetches
        polled_serials.clear()
        page.evaluate("() => { document.getElementById('gridView').scrollLeft = 0; }")
        flush_animation_frames(page)
        page.evaluate(
            """() => {
                const grid = document.getElementById('gridView');
                grid.scrollLeft = grid.scrollWidth;
            }"""
        )
        flush_animation_frames(page)
        page.clock.run_for(400)
        assert polled_serials == [], (
            f"Expected zero screenshot fetches on cached card scroll re-entry while paused, "
            f"got {polled_serials}"
        )

        # 3) Switching Grid -> Compare -> Grid while paused must emit zero fetches for cached cards
        page.evaluate("() => { document.getElementById('gridView').scrollLeft = 0; }")
        flush_animation_frames(page)
        polled_serials.clear()
        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareSlots .compare-slot", timeout=5_000)
        flush_animation_frames(page)
        toggle_btn = page.locator("#btnToggleMobileChrome")
        if toggle_btn.is_visible() and toggle_btn.get_attribute("aria-expanded") == "false":
            toggle_btn.click()
        page.click('[data-view="grid"]')
        page.wait_for_selector("#gridView .device-card", timeout=5_000)
        flush_animation_frames(page)
        page.clock.run_for(600)
        assert polled_serials == [], (
            f"Expected zero screenshot fetches on Compare-to-Grid switch while paused, "
            f"got {polled_serials}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_zero_dimension_grid_fallback_returns_empty_and_avoids_full_fleet_fetch(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=6) as (base_url, _, _),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        # Keep gridVisibilityObserverReady false and force #gridView to 0x0 before layout settles
        page.add_init_script(
            """(() => {
                window.IntersectionObserver = class NoopIntersectionObserver {
                    observe() {}
                    unobserve() {}
                    disconnect() {}
                };
                const style = document.createElement('style');
                style.id = 'zero-dim-grid-test-style';
                style.textContent =
                    '#gridView { width: 0 !important; height: 0 !important; ' +
                    'min-height: 0 !important; overflow: hidden !important; ' +
                    'padding: 0 !important; }';
                document.addEventListener('DOMContentLoaded', () => {
                    document.head.appendChild(style);
                });
            })();"""
        )

        polled_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                polled_serials.append(path.split("/")[3])

        page.on("request", on_request)
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            "() => document.querySelectorAll('#gridView .device-card').length === 6",
            timeout=10_000,
        )

        # Advance virtual clock across a full Live Monitor interval while #gridView is 0x0
        page.clock.run_for(2_200)
        assert polled_serials == [], (
            f"Expected zero screenshot fetches while #gridView has 0x0 dimensions, "
            f"got {polled_serials}"
        )

        # Once #gridView regains real dimensions, fallback detects visible cards and fetches them
        page.evaluate("() => document.getElementById('zero-dim-grid-test-style')?.remove()")
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: len(set(polled_serials)) >= 6,
            timeout_ms=5_000,
        )

        assert len(set(polled_serials)) == 6, (
            f"Expected visible cards to fetch once #gridView has non-zero dimensions, "
            f"got {polled_serials}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_clear_preview_etags_invalidates_in_flight_pre_mutation_screenshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_page: BrowserPageFactory,
) -> None:
    import io

    from PIL import Image

    def _solid_png(rgb: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), rgb).save(buf, format="PNG")
        return buf.getvalue()

    red_png = _solid_png((220, 20, 20))
    green_png = _solid_png((20, 200, 40))

    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 0.0)
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    fleet = app.state.runtime.fleet
    real_take_screenshot = fleet.take_screenshot

    pre_entered = threading.Event()
    pre_finished = threading.Event()
    phase: dict[str, Any] = {
        "mode": "normal",
        "release_pre": None,
        "pre_count": 0,
        "post_count": 0,
    }

    async def controlled_take_screenshot(serial: str, *args: Any, **kwargs: Any) -> bytes:
        if serial == "mock-android-01":
            if phase["mode"] == "gate_pre":
                return red_png
            if phase["mode"] == "post":
                phase["post_count"] += 1
                return green_png
        return await real_take_screenshot(serial, *args, **kwargs)

    fleet.take_screenshot = controlled_take_screenshot

    @app.middleware("http")
    async def _hold_pre_mutation_screenshot(request: Any, call_next: Any) -> Any:
        is_target = request.url.path == "/api/devices/mock-android-01/screenshot"
        if is_target and phase["mode"] == "gate_pre" and phase["pre_count"] == 0:
            # Capture red_png first so Fleet.session lock is released before holding the response
            response = await call_next(request)
            phase["pre_count"] += 1
            if phase["release_pre"] is None:
                phase["release_pre"] = asyncio.Event()
            pre_entered.set()
            try:
                await phase["release_pre"].wait()
            finally:
                pre_finished.set()
            return response
        return await call_next(request)

    @app.post("/_test/set-phase/{mode}")
    async def _set_phase(mode: str) -> dict[str, Any]:
        phase["mode"] = mode
        if mode == "release_pre":
            phase["mode"] = "post"
            if phase["release_pre"] is not None:
                phase["release_pre"].set()
        return {
            "mode": phase["mode"],
            "pre_count": phase["pre_count"],
            "post_count": phase["post_count"],
        }

    with (
        run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
        browser_page(1280, 800) as page,
    ):
        try:
            page.clock.install()
            page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_function(
                """() => {
                    const sel = '#gridView img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
                }""",
                timeout=10_000,
            )

            # Gate the next Live Monitor screenshot for mock-android-01 so it stays in flight
            page.evaluate("() => fetch('/_test/set-phase/gate_pre', { method: 'POST' })")
            page.clock.run_for(1_600)
            assert pre_entered.wait(timeout=5.0), "Expected pre-mutation screenshot to be in flight"
            assert phase["pre_count"] == 1, "Expected pre-mutation screenshot to be in flight"

            # Pause Live Monitor so no extra ticks interfere, then switch backend to post-mutation
            page.click("#btnLiveMonitor")
            page.wait_for_function(
                """() => document.getElementById('btnLiveMonitor')
                    ?.getAttribute('aria-pressed') === 'false'""",
                timeout=5_000,
            )
            page.evaluate("() => fetch('/_test/set-phase/post', { method: 'POST' })")

            # Trigger explicit URL sync mutation (calls clearPreviewEtags + scheduleRefresh)
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
                timeout=5_000,
            ):
                page.click('#urlForm button[type="submit"]')

            # Post-mutation refresh must NOT coalesce onto the hung pre-mutation promise;
            # it must issue a fresh request and render the green post-mutation frame
            page.wait_for_function(
                """() => {
                    const img = document.querySelector(
                        '#gridView img[data-preview-serial="mock-android-01"]'
                    );
                    if (!img || !img.complete || !img.naturalWidth) return false;
                    const canvas = document.createElement('canvas');
                    canvas.width = 4;
                    canvas.height = 4;
                    const ctx = canvas.getContext('2d');
                    ctx.drawImage(img, 0, 0, 4, 4);
                    const [r, g, b] = ctx.getImageData(2, 2, 1, 1).data;
                    return g > 150 && r < 80 && b < 80;
                }""",
                timeout=5_000,
            )
            assert phase["post_count"] >= 1, "Expected post-mutation screenshot request to run"

            post_src = page.evaluate(
                """() => document.querySelector(
                    '#gridView img[data-preview-serial="mock-android-01"]'
                )?.src || ''"""
            )

            # Release the stale pre-mutation (red) response and confirm it is discarded
            page.evaluate("() => fetch('/_test/set-phase/release_pre', { method: 'POST' })")
            assert pre_finished.wait(timeout=5.0), "Expected pre-mutation handler to finish"
            flush_animation_frames(page)
            page.clock.run_for(500)

            after_state = page.evaluate(
                """() => {
                    const img = document.querySelector(
                        '#gridView img[data-preview-serial="mock-android-01"]'
                    );
                    const canvas = document.createElement('canvas');
                    canvas.width = 4;
                    canvas.height = 4;
                    const ctx = canvas.getContext('2d');
                    ctx.drawImage(img, 0, 0, 4, 4);
                    const [r, g, b] = ctx.getImageData(2, 2, 1, 1).data;
                    return { src: img.src, r, g, b };
                }"""
            )
            assert after_state["src"] == post_src, (
                f"Stale pre-mutation response overwrote post-mutation blob URL: {after_state}"
            )
            assert after_state["g"] > 150 and after_state["r"] < 80, (
                f"Stale red pre-mutation frame overwrote green post-mutation frame: {after_state}"
            )
        finally:
            if phase["release_pre"] is not None:
                page.evaluate("() => fetch('/_test/set-phase/release_pre', { method: 'POST' })")


@pytest.mark.ui
@pytest.mark.ui_qa
def test_corrupt_screenshot_blob_decode_failure_preserves_valid_preview_and_etag(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        initial_etags: list[str] = []

        def on_response(resp: Any) -> None:
            path = urlparse(resp.url).path
            if path == "/api/devices/mock-android-01/screenshot" and resp.status == 200:
                etag = resp.headers.get("etag")
                if etag:
                    initial_etags.append(etag)

        page.on("response", on_response)
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )
        assert initial_etags, "Expected initial 200 screenshot ETag for mock-android-01"
        original_etag = initial_etags[0]
        original_src = page.evaluate(
            """() => document.querySelector(
                '#gridView img[data-preview-serial="mock-android-01"]'
            )?.src || ''"""
        )
        assert original_src.startswith("blob:")

        route_state: dict[str, Any] = {"corrupt_sent": False, "after_if_none_match": []}

        def intercept_screenshot(route: Any) -> None:
            if not route_state["corrupt_sent"]:
                route_state["corrupt_sent"] = True
                route.fulfill(
                    status=200,
                    content_type="image/webp",
                    headers={"ETag": '"corrupt-etag-999"', "Cache-Control": "no-store"},
                    body=b"corrupt-undecodable-webp-bytes",
                )
                return
            inm = route.request.headers.get("if-none-match", "")
            route_state["after_if_none_match"].append(inm)
            route.fulfill(
                status=304,
                headers={"ETag": original_etag, "Cache-Control": "no-store"},
                body=b"",
            )

        page.route("**/api/devices/mock-android-01/screenshot*", intercept_screenshot)

        # Advance virtual clock for corrupt 200 response AND one subsequent poll with If-None-Match
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "response",
            lambda: route_state["corrupt_sent"],
            timeout_ms=5_000,
        )
        for _ in range(3):
            if route_state["after_if_none_match"]:
                break
            flush_animation_frames(page)
            page.clock.run_for(1_600)
            wait_for_page_event_until(
                page,
                "response",
                lambda: bool(route_state["after_if_none_match"]),
                timeout_ms=2_000,
            )

        assert route_state["corrupt_sent"] is True
        assert route_state["after_if_none_match"], (
            "Expected a follow-up screenshot poll after corrupt decode rejection"
        )
        assert route_state["after_if_none_match"][0] == original_etag, (
            f"Expected original ETag {original_etag!r} to be preserved after decode failure, "
            f"got {route_state['after_if_none_match']!r}"
        )

        dom_state = page.evaluate(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-android-01"]'
                );
                return {
                    src: img?.src || '',
                    complete: Boolean(img?.complete),
                    naturalWidth: img?.naturalWidth || 0,
                };
            }"""
        )
        assert dom_state["src"] == original_src, (
            f"Expected valid preview blob URL to remain intact after decode failure, "
            f"got {dom_state}"
        )
        assert dom_state["complete"] is True and dom_state["naturalWidth"] > 0, (
            f"Expected valid decoded image to remain rendered, got {dom_state}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_grid_mode_switches_preserve_visible_serials_with_zero_extra_fetches(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(f"{base_url}/?mode=overview", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )
        assert page.get_attribute("#btnLiveMonitor", "aria-pressed") == "true"

        polled_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                polled_serials.append(path.split("/")[3])

        page.on("request", on_request)

        # Complete one scheduled Live Monitor sweep so the next 1500ms interval starts cleanly
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "response",
            lambda: len(polled_serials) >= 4,
            timeout_ms=5_000,
        )
        flush_animation_frames(page)

        # Pause virtual clock at the start of the fresh 1500ms window
        now_s = page.evaluate("() => Date.now()") / 1000.0
        page.clock.pause_at(now_s + 0.3)
        polled_serials.clear()

        # Perform 3 cockpit mode switches (overview -> qa -> fleet -> overview) inside 1s
        for mode in ("qa", "fleet", "overview"):
            page.click(f'button[data-mode="{mode}"]')
            page.wait_for_function(
                f"() => document.getElementById('gridView')?.dataset.renderedMode === '{mode}'",
                timeout=5_000,
            )
            page.clock.run_for(100)

        assert polled_serials == [], (
            f"Expected 0 extra screenshot requests across 3 mode switches with Live Monitor "
            f"enabled, got {polled_serials}"
        )

        # Cached preview images must remain rendered across rebuilds
        all_blobs = page.evaluate(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }"""
        )
        assert all_blobs is True

        # Advancing past the 1500ms cadence must still poll all 4 visible devices normally
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "request",
            lambda: len(set(polled_serials)) >= 4,
            timeout_ms=5_000,
        )
        assert len(set(polled_serials)) == 4


@pytest.mark.ui
@pytest.mark.ui_qa
def test_grid_observer_resync_fetches_scrolled_in_and_newly_connected_devices(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    # Part 1: Off-screen card scrolled into view after mode switches still fetches immediately
    with (
        run_mock_server(tmp_path, device_count=4) as (base_url, _, _),
        browser_page(800, 600) as page,
    ):
        page.clock.install()
        page.add_init_script("localStorage.setItem('devicelab.gridLayout', 'row-scroll');")
        page.goto(f"{base_url}/?mode=overview", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                const loaded = imgs.filter((img) => img.src.startsWith('blob:'));
                return imgs.length === 4 && loaded.length >= 2;
            }""",
            timeout=10_000,
        )
        assert page.get_attribute("#gridView", "data-layout") == "row-scroll"

        initial_ipad_src = page.evaluate(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-ipad-01"]'
                );
                return img ? img.getAttribute('src') || '' : '';
            }"""
        )
        assert not initial_ipad_src.startswith("blob:")

        polled_serials: list[str] = []

        def on_request(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                polled_serials.append(path.split("/")[3])

        page.on("request", on_request)

        # Complete one scheduled tick then pause clock for deterministic window
        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "response",
            lambda: len(polled_serials) >= 2,
            timeout_ms=5_000,
        )
        flush_animation_frames(page)
        now_s = page.evaluate("() => Date.now()") / 1000.0
        page.clock.pause_at(now_s + 0.3)
        polled_serials.clear()

        # Mode switch must not re-fetch already-visible cards
        page.click('button[data-mode="qa"]')
        page.wait_for_function(
            "() => document.getElementById('gridView')?.dataset.renderedMode === 'qa'",
            timeout=5_000,
        )
        page.clock.run_for(100)
        assert polled_serials == [], (
            f"Expected 0 fetches for already-visible cards on mode switch, got {polled_serials}"
        )

        # Scrolling off-screen mock-ipad-01 into view must immediately fetch it
        page.evaluate(
            """() => {
                const grid = document.getElementById('gridView');
                grid.scrollLeft = grid.scrollWidth;
            }"""
        )
        page.clock.run_for(100)
        page.wait_for_function(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-ipad-01"]'
                );
                return Boolean(img && img.src.startsWith('blob:'));
            }""",
            timeout=5_000,
        )
        assert "mock-ipad-01" in polled_serials, (
            f"Expected off-screen mock-ipad-01 to fetch immediately on scroll, got {polled_serials}"
        )

    # Part 2: Newly connected device fetches immediately without re-fetching existing visible cards,
    # and full disconnect resets observer state so reconnecting devices fetch fresh previews.
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    fleet = app.state.runtime.fleet

    @app.post("/_test/emit-refresh")
    async def _emit_refresh() -> dict[str, bool]:
        await fleet.broadcast("devices_changed", {})
        return {"ok": True}

    def trigger_refresh(page: Any) -> None:
        page.evaluate("() => fetch('/_test/emit-refresh', { method: 'POST' })")

    with (
        run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
        browser_page(1280, 800) as page,
    ):
        page.clock.install()
        page.goto(f"{base_url}/?mode=overview", wait_until="networkidle")
        page.wait_for_function(
            """() => {
                const imgs = [...document.querySelectorAll('#gridView img[data-preview-serial]')];
                return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
            }""",
            timeout=10_000,
        )

        polled_serials2: list[str] = []

        def on_request2(req: Any) -> None:
            path = urlparse(req.url).path
            if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                polled_serials2.append(path.split("/")[3])

        page.on("request", on_request2)

        page.clock.run_for(1_600)
        wait_for_page_event_until(
            page,
            "response",
            lambda: len(polled_serials2) >= 4,
            timeout_ms=5_000,
        )
        flush_animation_frames(page)
        now_s = page.evaluate("() => Date.now()") / 1000.0
        page.clock.pause_at(now_s + 0.3)
        polled_serials2.clear()

        # Connect a 5th device and broadcast devices_changed
        fleet.driver._devices["mock-android-05"] = DeviceInfo(
            serial="mock-android-05",
            name="Pixel Extra 05 (Mock)",
            os="Android 15",
            browser="Chrome 134",
            viewport="412x915 · 2.6x",
            width=412,
            height=915,
            dpr=2.6,
            form_factor=DeviceFormFactor.PHONE,
            protocol="Playwright CDP",
            usb_port="1-1.5",
            battery_pct=88,
            charging_cutoff_80=True,
            thermal_headroom=0.95,
            shizuku_status="ShizukuPlus v2 active",
            adb_reverse="tcp:3000 -> tcp:3000",
            status=DeviceStatus.IDLE,
            latency_ms=40,
            lcp_sec=0.8,
            current_url="http://localhost:3000/checkout",
        )
        trigger_refresh(page)
        page.clock.run_for(250)
        page.wait_for_function(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-android-05"]'
                );
                return (
                    document.querySelectorAll('#gridView .device-card').length === 5 &&
                    Boolean(img && img.src.startsWith('blob:'))
                );
            }""",
            timeout=5_000,
        )
        page.clock.run_for(100)
        assert polled_serials2 == ["mock-android-05"], (
            f"Expected only newly connected mock-android-05 to fetch, got {polled_serials2}"
        )

        # Disconnect all devices -> empty grid resets observer state -> reconnect fetches fresh
        saved_device = fleet.driver._devices["mock-android-01"]
        fleet.driver._devices.clear()
        polled_serials2.clear()
        trigger_refresh(page)
        page.clock.run_for(250)
        page.wait_for_function(
            "() => document.querySelectorAll('#gridView .device-card').length === 0",
            timeout=5_000,
        )
        page.clock.run_for(100)
        assert polled_serials2 == []

        fleet.driver._devices["mock-android-01"] = saved_device
        trigger_refresh(page)
        page.clock.run_for(250)
        page.wait_for_function(
            """() => {
                const img = document.querySelector(
                    '#gridView img[data-preview-serial="mock-android-01"]'
                );
                return (
                    document.querySelectorAll('#gridView .device-card').length === 1 &&
                    Boolean(img && img.src.startsWith('blob:'))
                );
            }""",
            timeout=5_000,
        )
        assert "mock-android-01" in polled_serials2, (
            f"Expected reconnecting device after empty grid to fetch fresh preview, "
            f"got {polled_serials2}"
        )


@pytest.mark.ui
@pytest.mark.ui_qa
def test_audit_modal_opens_immediately_pauses_live_monitor_and_parallelizes_followups(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)

    gate_enabled = {"post": False, "followups": False}
    post_gate = AsyncGate()
    history_gate = AsyncGate()
    diff_gate = AsyncGate()
    post_started = threading.Event()
    history_started = threading.Event()
    diff_started = threading.Event()

    @app.middleware("http")
    async def _gate_audit_requests(request: Any, call_next: Any) -> Any:
        path = request.url.path
        if gate_enabled["post"] and request.method == "POST" and path == "/api/audit-bundle":
            post_started.set()
            await post_gate.wait()
        elif gate_enabled["followups"] and request.method == "GET" and path == "/api/audit-bundles":
            history_started.set()
            await history_gate.wait()
        elif (
            gate_enabled["followups"]
            and request.method == "GET"
            and path == "/api/audit-bundles/diff"
        ):
            diff_started.set()
            await diff_gate.wait()
        return await call_next(request)

    # Pre-seed an initial bundle so a baseline can be selected before the second generation
    seed_client = TestClient(app)
    seed_resp = seed_client.post(
        "/api/audit-bundle",
        json={"url": "http://localhost:3000/checkout", "scope": "all", "sheet_mode": "single"},
        headers=AUTH_HEADERS,
    )
    assert seed_resp.status_code == 200
    baseline_id = seed_resp.json()["bundle_id"]

    try:
        with (
            run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
            browser_page(1280, 800) as page,
        ):
            page.clock.install()
            page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_function(
                """() => {
                    const sel = '#gridView img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
                }""",
                timeout=10_000,
            )

            # Open audit modal once, select the pre-seeded bundle as baseline, then close it
            page.click("#btnAuditBundle")
            page.wait_for_selector("#auditModal[open]", timeout=10_000)
            page.wait_for_function(
                f"""() => {{
                    const sel = document.getElementById('auditBaselineSelect');
                    const opts = sel ? [...sel.options] : [];
                    return opts.some((o) => o.value === {baseline_id!r});
                }}""",
                timeout=5_000,
            )
            page.select_option("#auditBaselineSelect", baseline_id)
            page.wait_for_function(
                """() => {
                    const text = document.getElementById('auditModalBody')?.textContent || '';
                    return !text.includes('差分を計算しています');
                }""",
                timeout=5_000,
            )
            page.click("#btnCloseAuditModal")
            page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

            # Gate POST /api/audit-bundle and both follow-up GET requests
            gate_enabled["post"] = True
            gate_enabled["followups"] = True
            in_flight_screenshots: list[str] = []
            post_resolved = {"value": False}

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if (
                    post_started.is_set()
                    and not post_resolved["value"]
                    and path.startswith("/api/devices/")
                    and path.endswith("/screenshot")
                ):
                    in_flight_screenshots.append(path)

            page.on("request", on_request)

            # Start audit capture while Live Monitor is active
            page.click("#btnAuditBundle")
            assert post_started.wait(timeout=5.0), "POST /api/audit-bundle did not start"

            # Advance virtual clock past multiple Live Monitor intervals while POST is in flight
            page.clock.run_for(3_500)
            assert in_flight_screenshots == [], (
                f"Expected 0 screenshot polls during POST /api/audit-bundle, "
                f"got {in_flight_screenshots}"
            )
            assert page.evaluate("() => document.getElementById('auditModal').open") is False

            # Release POST /api/audit-bundle while keeping history and diff gated
            post_resolved["value"] = True
            post_gate.release()

            # Modal must open immediately WITHOUT waiting for history or diff to resolve
            page.wait_for_selector("#auditModal[open]", timeout=5_000)
            assert history_started.wait(timeout=5.0), (
                "GET /api/audit-bundles did not start after POST /api/audit-bundle"
            )
            assert diff_started.wait(timeout=5.0), (
                "GET /api/audit-bundles/diff did not start concurrently with GET /api/audit-bundles"
            )

            # Release both follow-ups and confirm diff hydrates cleanly
            history_gate.release()
            diff_gate.release()
            page.click('[data-preview="diff"]')
            page.wait_for_function(
                """() => {
                    const body = document.getElementById('auditModalBody');
                    return Boolean(body && body.querySelector('.audit-diff-row'));
                }""",
                timeout=5_000,
            )

            # Closing modal must restore focus to #btnAuditBundle and resume Live Monitor
            resumed_shots: list[str] = []

            def on_resumed_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                    resumed_shots.append(path)

            page.on("request", on_resumed_request)
            page.click("#btnCloseAuditModal")
            page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)
            page.wait_for_function(
                "() => document.activeElement?.id === 'btnAuditBundle'",
                timeout=5_000,
            )
            page.clock.run_for(1_600)
            wait_for_page_event_until(
                page,
                "request",
                lambda: len(resumed_shots) >= 4,
                timeout_ms=5_000,
            )
            assert len(resumed_shots) >= 4
    finally:
        post_gate.release()
        history_gate.release()
        diff_gate.release()


@pytest.mark.ui
@pytest.mark.ui_qa
def test_audit_generation_failure_resumes_live_monitor_automatically(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    fail_gate = AsyncGate()
    post_started = threading.Event()

    @app.middleware("http")
    async def _fail_audit_bundle(request: Any, call_next: Any) -> Any:
        if request.method == "POST" and request.url.path == "/api/audit-bundle":
            post_started.set()
            await fail_gate.wait()
            from fastapi.responses import JSONResponse

            return JSONResponse({"detail": "simulated capture failure"}, status_code=500)
        return await call_next(request)

    try:
        with (
            run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
            browser_page(1280, 800) as page,
        ):
            page.clock.install()
            page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_function(
                """() => {
                    const sel = '#gridView img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    return imgs.length === 4 && imgs.every((img) => img.src.startsWith('blob:'));
                }""",
                timeout=10_000,
            )

            during_capture_shots: list[str] = []
            after_failure_shots: list[str] = []
            capture_failed = {"value": False}

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                    if capture_failed["value"]:
                        after_failure_shots.append(path)
                    elif post_started.is_set():
                        during_capture_shots.append(path)

            page.on("request", on_request)

            page.click("#btnAuditBundle")
            assert post_started.wait(timeout=5.0), "POST /api/audit-bundle did not start"

            # Zero polls while failing capture is still in flight
            page.clock.run_for(3_500)
            assert during_capture_shots == [], (
                f"Expected 0 screenshot polls while capture is in flight, "
                f"got {during_capture_shots}"
            )

            # Release the 500 error
            capture_failed["value"] = True
            fail_gate.release()

            # Error toast appears, modal stays closed, and Live Monitor resumes automatically
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('.toast'))"
                ".some((el) => el.textContent.includes('監査バンドル生成失敗'))",
                timeout=5_000,
            )
            assert page.evaluate("() => document.getElementById('auditModal').open") is False

            page.clock.run_for(1_600)
            wait_for_page_event_until(
                page,
                "request",
                lambda: len(after_failure_shots) >= 4,
                timeout_ms=5_000,
            )
            assert len(after_failure_shots) >= 4, (
                f"Expected Live Monitor to resume automatically after failure, "
                f"got {after_failure_shots}"
            )
    finally:
        fail_gate.release()


@pytest.mark.ui
@pytest.mark.ui_qa
def test_audit_history_selection_parallelizes_diff_and_guards_failed_load(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)

    files_gate = AsyncGate()
    gate_target = {"bundle_id": None, "fail_bundle_id": None}
    json_started = threading.Event()
    md_started = threading.Event()
    diff_started = threading.Event()

    @app.middleware("http")
    async def _gate_history_fetches(request: Any, call_next: Any) -> Any:
        path = request.url.path
        target = gate_target["bundle_id"]
        fail_id = gate_target["fail_bundle_id"]
        if fail_id and path == f"/api/audit-bundle/{fail_id}/file/audit-bundle.json":
            from fastapi.responses import JSONResponse

            return JSONResponse({"detail": "missing history file"}, status_code=500)
        if target and path == f"/api/audit-bundle/{target}/file/audit-bundle.json":
            json_started.set()
            await files_gate.wait()
        elif target and path == f"/api/audit-bundle/{target}/file/fix-plan.md":
            md_started.set()
            await files_gate.wait()
        elif (
            target
            and path == "/api/audit-bundles/diff"
            and request.query_params.get("target") == target
        ):
            diff_started.set()
        return await call_next(request)

    # Create 3 distinct historical bundles
    seed_client = TestClient(app)
    bundle_ids: list[str] = []
    for route in ("/checkout", "/pricing", "/settings"):
        resp = seed_client.post(
            "/api/audit-bundle",
            json={"url": f"http://localhost:3000{route}", "scope": "all", "sheet_mode": "single"},
            headers=AUTH_HEADERS,
        )
        assert resp.status_code == 200
        bundle_ids.append(resp.json()["bundle_id"])

    b1, b2, b3 = bundle_ids

    try:
        with (
            run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as base_url,
            browser_page(1280, 800) as page,
        ):
            page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Open audit modal (creates a 4th bundle) and select b1 as baseline
            page.click("#btnAuditBundle")
            page.wait_for_selector("#auditModal[open]", timeout=10_000)
            page.wait_for_function(
                f"""() => {{
                    const sel = document.getElementById('auditBaselineSelect');
                    return Boolean(sel && [...sel.options].some((o) => o.value === {b1!r}));
                }}""",
                timeout=5_000,
            )
            page.select_option("#auditBaselineSelect", b1)
            page.click('[data-preview="diff"]')
            page.wait_for_function(
                """() => {
                    const body = document.getElementById('auditModalBody');
                    return Boolean(body && body.querySelector('.audit-diff-row'));
                }""",
                timeout=5_000,
            )

            # Gate b2 file fetches and select b2 in history dropdown
            gate_target["bundle_id"] = b2
            page.select_option("#auditHistorySelect", b2)

            assert json_started.wait(timeout=5.0), "audit-bundle.json fetch did not start"
            assert md_started.wait(timeout=5.0), "fix-plan.md fetch did not start"
            # Diff request MUST start while audit-bundle.json and fix-plan.md are still gated
            assert diff_started.wait(timeout=5.0), (
                "GET /api/audit-bundles/diff did not start concurrently with history file fetches"
            )

            files_gate.release()
            page.wait_for_function(
                f"() => document.getElementById('auditModalBody')?.textContent?.includes({b2!r})",
                timeout=5_000,
            )
            diff_html_b2 = page.evaluate(
                "() => document.getElementById('auditModalBody')?.innerHTML || ''"
            )
            assert b2 in diff_html_b2

            # Now simulate a failed bundle load for b3 (audit-bundle.json returns 500)
            # while diff returns 200: b2's diff state must NOT be overwritten
            gate_target["bundle_id"] = None
            gate_target["fail_bundle_id"] = b3
            page.select_option("#auditHistorySelect", b3)
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('.toast'))"
                ".some((el) => el.textContent.includes('履歴バンドル読み込み失敗'))",
                timeout=5_000,
            )
            diff_html_after_fail = page.evaluate(
                "() => document.getElementById('auditModalBody')?.innerHTML || ''"
            )
            assert b2 in diff_html_after_fail
            assert b3 not in diff_html_after_fail
    finally:
        files_gate.release()







