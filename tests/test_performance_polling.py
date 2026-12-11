"""Regression tests for ETag/304 screenshots, async offloading, and Live polling efficiency."""

from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
import uvicorn
from fastapi.testclient import TestClient

import backend.api_server as api_server
import backend.core.fleet as fleet_mod
from backend.api_server import create_app
from backend.core.models import DeviceFormFactor, DeviceInfo, DeviceStatus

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


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _run_mock_server(tmp_path: Path, *, device_count: int = 4) -> Iterator[str]:
    prev_driver = os.environ.get("DEVICELAB_DRIVER")
    os.environ["DEVICELAB_DRIVER"] = "mock"
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    driver = app.state.runtime.fleet.driver

    if device_count > 4:
        for idx in range(5, device_count + 1):
            serial = f"mock-android-{idx:02d}"
            driver._devices[serial] = DeviceInfo(  # noqa: SLF001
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
            raise RuntimeError("Timed out waiting for DeviceLab server to start")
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


@pytest.mark.ui
def test_live_polling_preserves_dom_nodes_and_uses_304_not_modified(tmp_path: Path) -> None:
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    with _run_mock_server(tmp_path, device_count=4) as base_url, sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            shot_statuses: list[tuple[str, int]] = []

            def on_response(resp: Any) -> None:
                path = urlparse(resp.url).path
                if path.endswith("/screenshot"):
                    shot_statuses.append((path, resp.status))

            page.on("response", on_response)
            page.goto(base_url, wait_until="networkidle")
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

            # Wait for at least one Live polling sweep (~1.5s interval)
            page.wait_for_function(
                "() => true",
                timeout=5_000,
            )
            deadline = time.monotonic() + 5.0
            while len(shot_statuses) < 4 and time.monotonic() < deadline:
                page.wait_for_timeout(150)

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
            page.wait_for_timeout(300)
            sync_200s = [p for p, st in shot_statuses if st == 200]
            assert len(sync_200s) >= 4, (
                f"Expected 200 OK shots after explicit sync, got {shot_statuses}"
            )
        finally:
            if page is not None:
                page.close()
            browser.close()


@pytest.mark.ui
def test_compare_view_live_polling_only_fetches_visible_slots(tmp_path: Path) -> None:
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    with _run_mock_server(tmp_path, device_count=6) as base_url, sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(base_url, wait_until="networkidle")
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

            # Wait for at least one Live polling sweep in Compare View
            deadline = time.monotonic() + 5.0
            while len(polled_serials) < 3 and time.monotonic() < deadline:
                page.wait_for_timeout(150)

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
        finally:
            if page is not None:
                page.close()
            browser.close()


@pytest.mark.ui
def test_audit_modal_pauses_live_monitor_and_resumes_on_close(tmp_path: Path) -> None:
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    with _run_mock_server(tmp_path, device_count=4) as base_url, sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(base_url, wait_until="networkidle")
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
            # Allow any in-flight screenshot request started before modal open to finish
            page.wait_for_timeout(250)

            polled_serials: list[str] = []

            def on_request(req: Any) -> None:
                path = urlparse(req.url).path
                if path.startswith("/api/devices/") and path.endswith("/screenshot"):
                    polled_serials.append(path.split("/")[3])

            page.on("request", on_request)

            # Live Monitor must emit zero screenshot requests while auditModal is open
            page.wait_for_timeout(3500)
            assert polled_serials == [], (
                f"Expected zero screenshot requests while auditModal is open, got {polled_serials}"
            )

            # Closing auditModal must automatically resume Live Monitor polling
            page.click("#btnCloseAuditModal")
            page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

            deadline = time.monotonic() + 5.0
            while len(polled_serials) < 4 and time.monotonic() < deadline:
                page.wait_for_timeout(150)

            assert len(polled_serials) >= 4, (
                f"Expected Live Monitor to resume polling after auditModal close, "
                f"got {polled_serials}"
            )
        finally:
            if page is not None:
                page.close()
            browser.close()


@pytest.mark.ui
def test_row_scroll_skips_offscreen_cards_and_recovers_across_switches(tmp_path: Path) -> None:
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

    with _run_mock_server(tmp_path, device_count=4) as base_url, sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 800, "height": 600})
            page.goto(base_url, wait_until="networkidle")
            page.wait_for_function(
                "() => document.querySelectorAll('#gridView .device-card').length === 4",
                timeout=10_000,
            )

            # Switch to row-scroll so the 4th card (mock-ipad-01) overflows offscreen
            page.click('[data-grid-layout="row-scroll"]')
            assert page.get_attribute("#gridView", "data-layout") == "row-scroll"
            page.wait_for_timeout(300)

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
            page.wait_for_timeout(3500)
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
            deadline = time.monotonic() + 5.0
            while polled_serials.count("mock-ipad-01") < 2 and time.monotonic() < deadline:
                page.wait_for_timeout(150)

            assert polled_serials.count("mock-ipad-01") >= 2, (
                f"Expected revealed mock-ipad-01 to load and poll, got {polled_serials}"
            )

            # Switch row-scroll -> fit-all -> grid-2x2 -> compare -> grid
            page.click('[data-grid-layout="fit-all"]')
            assert page.get_attribute("#gridView", "data-layout") == "fit-all"
            page.click('[data-grid-layout="grid-2x2"]')
            assert page.get_attribute("#gridView", "data-layout") == "grid-2x2"
            page.click('[data-view="compare"]')
            page.wait_for_selector("#compareSlots .compare-slot", timeout=10_000)
            page.click('[data-view="grid"]')
            page.wait_for_selector("#gridView .device-card", timeout=10_000)
            page.click('[data-grid-layout="fit-all"]')
            page.wait_for_timeout(300)

            # Confirm visible cards resume polling cleanly without duplicate timers
            polled_serials.clear()
            page.wait_for_timeout(2200)
            assert len(polled_serials) >= 4, (
                f"Expected visible cards to resume polling after switches, got {polled_serials}"
            )
            assert len(polled_serials) <= 8, (
                f"Unexpected duplicate polling timers after view/layout switches: {polled_serials}"
            )
        finally:
            if page is not None:
                page.close()
            browser.close()

