"""Playwright layout and workflow regression tests for Compare View."""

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


@pytest.fixture(scope="module")
def live_server_url() -> Iterator[str]:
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


def _open_compare_view(page: Any, url: str) -> None:
    page.goto(url, wait_until="networkidle")
    page.wait_for_selector(".device-card", timeout=10_000)
    page.click('[data-view="compare"]')
    page.wait_for_selector("#compareSlots .compare-slot", timeout=10_000)


@pytest.mark.parametrize(
    ("viewport", "expected_cols"),
    [
        ((1280, 800), 3),
        ((700, 800), 2),
        ((390, 844), 1),
    ],
)
def test_compare_view_layout_and_responsive_breakpoints(
    live_server_url: str,
    viewport: tuple[int, int],
    expected_cols: int,
) -> None:
    width, height = viewport
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": width, "height": height})
            _open_compare_view(page, live_server_url)

            metrics = page.evaluate(
                """() => {
                    const grid = document.getElementById('gridView');
                    const toolbar = document.querySelector('.compare-toolbar');
                    const slotsWrap = document.getElementById('compareSlots');
                    const slots = [...slotsWrap.querySelectorAll('.compare-slot')];
                    const drawer = document.getElementById('inspectorDrawer');
                    const cols = getComputedStyle(slotsWrap)
                        .gridTemplateColumns.split(' ')
                        .filter(Boolean).length;
                    const firstShot = slots[0]
                        ?.querySelector('.compare-shot-wrap')
                        ?.getBoundingClientRect();
                    const slotsRect = slotsWrap.getBoundingClientRect();
                    const drawerRect = drawer.getBoundingClientRect();
                    return {
                        viewportWidth: window.innerWidth,
                        viewportHeight: window.innerHeight,
                        docScrollWidth: document.documentElement.scrollWidth,
                        gridDisplay: getComputedStyle(grid).display,
                        cols,
                        toolbarBottom: toolbar.getBoundingClientRect().bottom,
                        slotsTop: slotsRect.top,
                        slotsRight: slotsRect.right,
                        firstShotBottom: firstShot ? firstShot.bottom : 0,
                        drawerLeft: drawerRect.left,
                        drawerTop: drawerRect.top,
                        slotCount: slots.length,
                    };
                }"""
            )

            assert metrics["gridDisplay"] == "none", metrics
            assert metrics["slotCount"] == 3, metrics
            assert metrics["cols"] == expected_cols, metrics
            assert metrics["docScrollWidth"] <= metrics["viewportWidth"], metrics
            assert metrics["slotsTop"] >= metrics["toolbarBottom"] - 1, metrics

            if viewport == (1280, 800):
                assert metrics["slotsRight"] <= metrics["drawerLeft"] + 1, metrics
                assert metrics["firstShotBottom"] <= metrics["viewportHeight"], metrics
        finally:
            if page is not None:
                page.close()
            browser.close()


def test_compare_slot_telemetry_selection_and_swap(live_server_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            _open_compare_view(page, live_server_url)

            # Verify each slot shows status badge and 4-cell telemetry grid
            slot_info = page.evaluate(
                """() => {
                    const slots = [...document.querySelectorAll('#compareSlots .compare-slot')];
                    return slots.map((slot) => ({
                        serial: slot.getAttribute('data-serial'),
                        badge: slot.querySelector('.status-dot')?.textContent?.trim() || '',
                        cells: [...slot.querySelectorAll('.metric-cell')].map(
                            (c) => c.textContent.trim()
                        ),
                    }));
                }"""
            )
            assert len(slot_info) == 3
            for item in slot_info:
                assert item["badge"] in {"PASS", "QA", "ERR", "RUN", "HITL"}
                assert len(item["cells"]) == 4
                joined = " ".join(item["cells"])
                assert "ms" in joined
                assert "err" in joined
                assert "issues" in joined
                assert "%" in joined

            # Click second slot (Xiaomi 15) and confirm Inspector Drawer syncs + active border
            second_slot = page.locator("#compareSlots .compare-slot").nth(1)
            second_serial = second_slot.get_attribute("data-serial")
            second_slot.click()
            assert "is-selected" in (second_slot.get_attribute("class") or "")
            assert second_serial in page.locator("#inspectorDeviceMeta").inner_text()

            # Select slot 1's device in slot 0 -> should swap without duplicates
            slot0_before = page.locator('.compare-select[data-slot="0"]').input_value()
            slot1_before = page.locator('.compare-select[data-slot="1"]').input_value()
            page.locator('.compare-select[data-slot="0"]').select_option(slot1_before)

            slot0_after = page.locator('.compare-select[data-slot="0"]').input_value()
            slot1_after = page.locator('.compare-select[data-slot="1"]').input_value()
            slot2_after = page.locator('.compare-select[data-slot="2"]').input_value()
            assert slot0_after == slot1_before
            assert slot1_after == slot0_before
            assert len({slot0_after, slot1_after, slot2_after}) == 3
        finally:
            if page is not None:
                page.close()
            browser.close()


def test_sync_scroll_refreshes_previews_when_live_paused_and_scoped_audit_persists(
    live_server_url: str,
) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            _open_compare_view(page, live_server_url)

            # Wait for initial blob preview URLs on all 3 compare slots
            page.wait_for_function(
                """() => {
                    const sel = '#compareSlots img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    return imgs.length === 3 && imgs.every((img) => img.src.startsWith('blob:'));
                }""",
                timeout=10_000,
            )

            # Pause Live Monitor
            page.click("#btnLiveMonitor")
            assert page.locator("#btnLiveMonitor").inner_text().strip() == "Live: OFF"

            before_srcs = page.evaluate(
                """() => {
                    const sel = '#compareSlots img[data-preview-serial]';
                    return [...document.querySelectorAll(sel)].map((i) => i.src);
                }"""
            )

            # Click 50% scroll preset -> screenshots & footers update immediately while Live is OFF
            scroll_requests: list[str] = []
            page.on(
                "request",
                lambda req: scroll_requests.append(req.url)
                if req.method == "POST" and "/scroll" in req.url
                else None,
            )

            page.click('[data-scroll-preset="50"]')
            page.wait_for_function(
                """(prev) => {
                    const sel = '#compareSlots img[data-preview-serial]';
                    const imgs = [...document.querySelectorAll(sel)];
                    const lcpTexts = [...document.querySelectorAll('#compareSlots .compare-slot')]
                        .map((s) => s.textContent || '');
                    const shotsUpdated = imgs.every(
                        (img, idx) => img.src.startsWith('blob:') && img.src !== prev[idx]
                    );
                    return imgs.length === 3
                        && shotsUpdated
                        && lcpTexts.every((t) => t.includes('50%'));
                }""",
                arg=before_srcs,
                timeout=10_000,
            )
            assert len(scroll_requests) == 3
            assert len(set(scroll_requests)) == 3

            # Capture audit bundle requests to verify compared serials persist across toggles
            audit_payloads: list[dict[str, Any]] = []
            page.on(
                "request",
                lambda req: audit_payloads.append(json.loads(req.post_data or "{}"))
                if req.method == "POST" and req.url.endswith("/api/audit-bundle")
                else None,
            )

            expected_serials = [
                page.locator(f'.compare-select[data-slot="{i}"]').input_value() for i in range(3)
            ]

            page.click("#btnCompareAudit")
            page.wait_for_selector("#auditModal[open]", timeout=10_000)
            assert page.locator("#auditFilterChip").is_visible()
            chip_text = page.locator("#auditFilterChipLabel").inner_text()
            assert "3台" in chip_text

            # Toggle scope to 'all' and sheet mode to 'per_device'
            page.click('[data-scope="all"]')
            page.wait_for_timeout(300)
            page.click('[data-sheet="per_device"]')
            page.wait_for_timeout(300)

            assert len(audit_payloads) >= 3
            for payload in audit_payloads[:3]:
                assert payload["serials"] == expected_serials

            # Close modal and open global Audit Bundle -> serials resets to null
            page.click("#btnCloseAuditModal")
            page.click("#btnAuditBundle")
            page.wait_for_selector("#auditModal[open]", timeout=10_000)
            assert audit_payloads[-1]["serials"] is None
            assert not page.locator("#auditFilterChip").is_visible()
        finally:
            if page is not None:
                page.close()
            browser.close()


def test_compare_toggle_hides_grid_toolbar_and_preserves_grid_layout_mode(
    live_server_url: str,
) -> None:
    """Switching Grid -> Compare -> Grid hides grid sub-toolbar in Compare and preserves mode."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            assert page.locator("#gridToolbar").is_visible()
            page.click('[data-grid-layout="row-scroll"]')
            assert page.get_attribute("#gridView", "data-layout") == "row-scroll"

            # Switch to Compare view: grid toolbar and grid view are hidden
            page.click('[data-view="compare"]')
            page.wait_for_selector("#compareSlots .compare-slot", timeout=5_000)
            assert not page.locator("#gridToolbar").is_visible()
            assert not page.locator("#gridView").is_visible()
            assert page.locator("#compareView").is_visible()

            # Switch back to Grid view: row-scroll mode is preserved
            page.click('[data-view="grid"]')
            assert page.locator("#gridToolbar").is_visible()
            assert page.locator("#gridView").is_visible()
            assert page.get_attribute("#gridView", "data-layout") == "row-scroll"
            assert page.get_attribute('[data-grid-layout="row-scroll"]', "aria-pressed") == "true"
        finally:
            if page is not None:
                page.close()
            browser.close()


def _start_fresh_server() -> Iterator[str]:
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


@pytest.fixture()
def fresh_server_url() -> Iterator[str]:
    yield from _start_fresh_server()


def test_api_devices_exposes_network_errors_after_checkout_sync(tmp_path: Any) -> None:
    """GET /api/devices returns network_errors=1 on mock-android-02 after /checkout sync."""
    from fastapi.testclient import TestClient

    from backend.api_server import create_app

    token = "compare-network-errors-test-token"
    app = create_app(driver_mode="mock", api_token=token, output_dir=tmp_path)
    client = TestClient(app)

    before = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert before["mock-android-01"]["network_errors"] == 0
    assert before["mock-android-02"]["network_errors"] == 0
    assert before["mock-ios-01"]["network_errors"] == 0

    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": "http://localhost:3000/checkout"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert sync_resp.status_code == 200

    after = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert after["mock-android-02"]["console_errors"] == 1
    assert after["mock-android-02"]["network_errors"] == 1
    assert after["mock-android-01"]["console_errors"] == 0
    assert after["mock-android-01"]["network_errors"] == 0
    assert after["mock-ios-01"]["console_errors"] == 0
    assert after["mock-ios-01"]["network_errors"] == 0


def test_compare_view_non_selected_network_errors_three_slot_summary_and_rotation(
    fresh_server_url: str,
) -> None:
    """Verify 2 err on non-selected slot, 3-slot baseline summary deltas, and 3-slot rotation."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(fresh_server_url, wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)

            # Pause live monitor so polling doesn't race assertions
            page.click("#btnLiveMonitor")

            # Sync /checkout across all devices while mock-android-01 remains selected
            page.fill("#targetUrlInput", "http://localhost:3000/checkout")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
                timeout=10_000,
            ):
                page.click("#btnReloadAll")

            # Wait for device state update to reflect /checkout errors before opening Compare View
            page.wait_for_function(
                """() => {
                    const card = document.querySelector(
                        '.device-card[data-serial="mock-android-02"]'
                    );
                    const meta = document.querySelector('#inspectorDeviceMeta');
                    return (
                        card &&
                        card.textContent.includes('ERR') &&
                        meta &&
                        meta.textContent.includes('mock-android-01')
                    );
                }""",
                timeout=10_000,
            )

            # Track /inspect calls while switching to Compare View
            inspect_requests: list[str] = []
            page.on(
                "request",
                lambda req: inspect_requests.append(req.url)
                if "/api/devices/" in req.url and "/inspect" in req.url
                else None,
            )

            # Open Compare View without clicking mock-android-02
            page.click('[data-view="compare"]')
            page.wait_for_selector("#compareSlots .compare-slot", timeout=10_000)

            # Non-selected Slot 2 (mock-android-02) shows Errors: 2 err with (1c/1n) tooltip
            slot1_info = page.evaluate(
                """() => {
                    const slot = document.querySelector(
                        '#compareSlots .compare-slot[data-serial="mock-android-02"]'
                    );
                    if (!slot) return null;
                    const cells = [...slot.querySelectorAll('.metric-cell')];
                    const errCell = cells.find(
                        (c) => c.querySelector('.metric-label')?.textContent?.trim() === 'Errors'
                    );
                    return {
                        selected: slot.classList.contains('is-selected'),
                        errLabel: errCell?.querySelector('.metric-label')?.textContent?.trim(),
                        errValue: errCell?.querySelector('.metric-value')?.textContent?.trim(),
                        errTitle: errCell?.getAttribute('title') || '',
                    };
                }"""
            )
            assert slot1_info is not None
            assert slot1_info["selected"] is False
            assert slot1_info["errLabel"] == "Errors"
            assert slot1_info["errValue"] == "2 err"
            assert "1c/1n" in slot1_info["errTitle"]

            # No extra /inspect requests for non-selected devices when entering Compare View
            assert not any("mock-android-02" in u for u in inspect_requests), inspect_requests
            assert not any("mock-ios-01" in u for u in inspect_requests), inspect_requests

            # Baseline-anchored 3-slot summary strip shows Slot 1 baseline + Slot 2 & Slot 3 deltas
            strip = page.evaluate(
                """() => {
                    const el = document.getElementById('compareDiffStrip');
                    const base = el.querySelector('.compare-diff-baseline');
                    const targets = [...el.querySelectorAll('.compare-diff-target')].map((t) => ({
                        slot: t.getAttribute('data-slot'),
                        serial: t.getAttribute('data-serial'),
                        text: t.innerText.trim(),
                    }));
                    return {
                        baseSerial: base?.getAttribute('data-baseline-serial'),
                        baseText: base?.innerText.trim() || '',
                        targets,
                    };
                }"""
            )
            assert strip["baseSerial"] == "mock-android-01"
            assert "基準" in strip["baseText"]
            assert "Pixel 8 Pro" in strip["baseText"]
            assert len(strip["targets"]) == 2
            assert strip["targets"][0]["serial"] == "mock-android-02"
            assert "ERR +2 (1c/1n)" in strip["targets"][0]["text"]
            assert "LCP +0.4s" in strip["targets"][0]["text"]
            assert strip["targets"][1]["serial"] == "mock-ios-01"
            assert "QA +1" in strip["targets"][1]["text"]
            assert "ERR ±0" in strip["targets"][1]["text"]
            assert "LCP +0.2s" in strip["targets"][1]["text"]

            # Above-the-fold layout budget & zero horizontal overflow still hold on /checkout
            layout = page.evaluate(
                """() => {
                    const firstShot = document
                        .querySelector('#compareSlots .compare-slot .compare-shot-wrap')
                        ?.getBoundingClientRect();
                    return {
                        viewportWidth: window.innerWidth,
                        viewportHeight: window.innerHeight,
                        docScrollWidth: document.documentElement.scrollWidth,
                        firstShotBottom: firstShot ? firstShot.bottom : 0,
                    };
                }"""
            )
            assert layout["docScrollWidth"] <= layout["viewportWidth"], layout
            assert layout["firstShotBottom"] <= layout["viewportHeight"], layout

            # Clicking スロット回転 shifts [slot0, slot1, slot2] -> [slot1, slot2, slot0]
            before_slots = [
                page.locator(f'.compare-select[data-slot="{i}"]').input_value() for i in range(3)
            ]
            assert page.locator("#btnCompareSwap").inner_text().strip() == "スロット回転"
            page.click("#btnCompareSwap")

            after_slots = [
                page.locator(f'.compare-select[data-slot="{i}"]').input_value() for i in range(3)
            ]
            assert after_slots == [before_slots[1], before_slots[2], before_slots[0]]

            # Summary strip immediately re-anchors to the new Slot 1 baseline
            rotated_base = page.locator(
                "#compareDiffStrip .compare-diff-baseline"
            ).get_attribute("data-baseline-serial")
            assert rotated_base == before_slots[1]
            rotated_targets = page.evaluate(
                """() => [...document.querySelectorAll('#compareDiffStrip .compare-diff-target')]
                    .map((t) => t.getAttribute('data-serial'))"""
            )
            assert rotated_targets == [before_slots[2], before_slots[0]]
        finally:
            if page is not None:
                page.close()
            browser.close()
