"""Deterministic API, WebSocket, and MockFleetDriver Phase 2 interaction contract tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.api_server import create_app
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.base import Phase2InteractionDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet

TOKEN = "contract-test-token"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class _MinimalDriverWithoutPhase2:
    """Stub driver implementing only core methods (no swipe or set_soft_keyboard)."""

    async def list_devices(self) -> list[Any]:
        return []

    async def get_device(self, serial: str) -> Any:
        raise KeyError(serial)


def test_phase2_interaction_protocol_conformance() -> None:
    mock_driver = MockFleetDriver()
    assert isinstance(mock_driver, Phase2InteractionDriver)
    assert not isinstance(AndroidAdbDriver(), Phase2InteractionDriver)
    assert not isinstance(IosWebKitDriver(), Phase2InteractionDriver)
    assert not isinstance(_MinimalDriverWithoutPhase2(), Phase2InteractionDriver)


async def test_mock_driver_swipe_soft_keyboard_and_scroll_state() -> None:
    driver = MockFleetDriver()
    serial = "mock-android-01"

    # Initial screenshot without soft keyboard
    png_before = await driver.take_screenshot(serial)

    # Swipe history is recorded per serial
    swipe_res = await driver.swipe(serial, 50.0, 80.0, 50.0, 20.0, duration_ms=300)
    assert swipe_res["status"] == "ok"
    assert swipe_res["serial"] == serial
    assert len(driver._swipe_history[serial]) == 1
    assert driver._swipe_history[serial][0]["duration_ms"] == 300
    assert driver._swipe_history["mock-ios-01"] == []

    # Soft keyboard toggles per serial and updates rendered PNG bytes
    kbd_on = await driver.set_soft_keyboard(serial)
    assert kbd_on["status"] == "ok"
    assert kbd_on["soft_keyboard_visible"] is True
    assert kbd_on["occluded_height_px"] > 0
    assert driver._soft_keyboard_visible[serial] is True
    assert driver._soft_keyboard_visible["mock-ios-01"] is False

    png_with_kbd = await driver.take_screenshot(serial)
    assert png_with_kbd != png_before

    # Explicit false restores screenshot bytes
    kbd_off = await driver.set_soft_keyboard(serial, visible=False)
    assert kbd_off["soft_keyboard_visible"] is False
    assert kbd_off["occluded_height_px"] == 0
    png_after = await driver.take_screenshot(serial)
    assert png_after == png_before

    # Scroll state persists per serial and updates screenshot
    scroll_res = await driver.set_scroll(serial, 65)
    assert scroll_res["scroll_percent"] == 65
    assert driver._scroll_positions[serial] == 65
    png_scrolled = await driver.take_screenshot(serial)
    assert png_scrolled != png_before


def test_touch_scroll_and_soft_keyboard_endpoints(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Unauthenticated calls must be rejected with 401
    assert (
        client.post(
            "/api/devices/mock-android-01/touch", json={"x_pct": 50.0, "y_pct": 50.0}
        ).status_code
        == 401
    )
    assert (
        client.post("/api/devices/mock-android-01/scroll", json={"percent": 40}).status_code == 401
    )
    assert client.post("/api/devices/mock-android-01/soft-keyboard", json={}).status_code == 401

    # Touch endpoint returns pixel coordinates and handles unknown serials
    touch = client.post(
        "/api/devices/mock-android-01/touch",
        json={"x_pct": 50.0, "y_pct": 25.0},
        headers=AUTH_HEADERS,
    )
    assert touch.status_code == 200
    t_body = touch.json()
    assert t_body["status"] == "ok"
    assert t_body["serial"] == "mock-android-01"
    assert t_body["x"] == 206
    assert t_body["y"] == 228
    assert (
        client.post(
            "/api/devices/mock-unknown-99/touch",
            json={"x_pct": 10.0, "y_pct": 10.0},
            headers=AUTH_HEADERS,
        ).status_code
        == 404
    )

    # Scroll endpoint updates per-serial scroll_percent reflected in GET /api/devices
    scroll = client.post(
        "/api/devices/mock-android-01/scroll",
        json={"percent": 72},
        headers=AUTH_HEADERS,
    )
    assert scroll.status_code == 200
    assert scroll.json() == {"status": "ok", "serial": "mock-android-01", "scroll_percent": 72}
    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert devices["mock-android-01"]["scroll_percent"] == 72
    assert devices["mock-ios-01"]["scroll_percent"] == 0
    assert (
        client.post(
            "/api/devices/mock-unknown-99/scroll",
            json={"percent": 20},
            headers=AUTH_HEADERS,
        ).status_code
        == 404
    )

    # Soft-keyboard endpoint toggles state, reflects in GET /api/devices, and updates screenshot
    shot_off = client.get("/api/devices/mock-android-01/screenshot?format=png&max_edge=0&fresh=1")
    kbd_on = client.post(
        "/api/devices/mock-android-01/soft-keyboard", json={}, headers=AUTH_HEADERS
    )
    assert kbd_on.status_code == 200
    assert kbd_on.json()["soft_keyboard_visible"] is True
    shot_on = client.get("/api/devices/mock-android-01/screenshot?format=png&max_edge=0&fresh=1")
    assert shot_on.content != shot_off.content

    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert devices["mock-android-01"]["soft_keyboard_visible"] is True

    kbd_off = client.post(
        "/api/devices/mock-android-01/soft-keyboard",
        json={"visible": False},
        headers=AUTH_HEADERS,
    )
    assert kbd_off.status_code == 200
    assert kbd_off.json()["soft_keyboard_visible"] is False
    assert (
        client.post(
            "/api/devices/mock-unknown-99/soft-keyboard",
            json={},
            headers=AUTH_HEADERS,
        ).status_code
        == 404
    )


def test_unsupported_driver_returns_http_501(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    app.state.runtime.fleet = Fleet(driver=_MinimalDriverWithoutPhase2(), power_driver=None)  # type: ignore[arg-type]
    client = TestClient(app)

    swipe_resp = client.post(
        "/api/devices/mock-android-01/swipe",
        json={"x1_pct": 50, "y1_pct": 70, "x2_pct": 50, "y2_pct": 30},
        headers=AUTH_HEADERS,
    )
    assert swipe_resp.status_code == 501

    kbd_resp = client.post(
        "/api/devices/mock-android-01/soft-keyboard",
        json={"visible": True},
        headers=AUTH_HEADERS,
    )
    assert kbd_resp.status_code == 501


def test_visual_qa_and_serials_scoped_audit_bundle_contracts(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    assert (
        client.post("/api/qa/visual", json={"url": "http://localhost:3000/checkout"}).status_code
        == 401
    )

    vqa = client.post(
        "/api/qa/visual",
        json={
            "url": "http://localhost:3000/checkout",
            "serials": ["mock-ios-01", "mock-android-02"],
        },
        headers=AUTH_HEADERS,
    )
    assert vqa.status_code == 200
    vqa_data = vqa.json()
    assert set(vqa_data.keys()) == {"mock-ios-01", "mock-android-02"}
    assert vqa_data["mock-ios-01"][0]["label"] == "QA-01"
    assert vqa_data["mock-android-02"][0]["label"] == "QA-02"

    # Serials-scoped audit bundle restricts output strictly to requested serials
    bundle = client.post(
        "/api/audit-bundle",
        json={
            "url": "http://localhost:3000/checkout",
            "scope": "all",
            "sheet_mode": "single",
            "serials": ["mock-android-01", "mock-ios-01"],
        },
        headers=AUTH_HEADERS,
    )
    assert bundle.status_code == 200
    b_data = bundle.json()
    bundled_serials = [d["serial"] for d in b_data["audit_json"]["devices"]]
    assert bundled_serials == ["mock-android-01", "mock-ios-01"]


def test_fleet_job_cancel_and_charge_limit_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    app.state.runtime.fleet.driver.simulated_delay_sec = 0.25
    client = TestClient(app)

    # Cancel requires auth and returns 404 when no job exists
    assert client.post("/api/fleet/jobs/mock-android-01/cancel").status_code == 401
    assert (
        client.post("/api/fleet/jobs/mock-android-01/cancel", headers=AUTH_HEADERS).status_code
        == 404
    )

    # Dispatch background jobs and cancel one deterministically
    dispatch = client.post(
        "/api/fleet/dispatch",
        json={"instruction": "全端末で /checkout を並列検証", "wait": False},
        headers=AUTH_HEADERS,
    )
    assert dispatch.status_code == 200
    cancel = client.post("/api/fleet/jobs/mock-android-01/cancel", headers=AUTH_HEADERS)
    assert cancel.status_code == 200
    assert cancel.json()["serial"] == "mock-android-01"
    assert cancel.json()["status"] == "cancelled"

    # Charge-limit requires auth and DEVICELAB_ALLOW_WRITE=1
    assert (
        client.post(
            "/api/hardware/mock-android-01/charge-limit", json={"enabled": False}
        ).status_code
        == 401
    )

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    assert (
        client.post(
            "/api/hardware/mock-android-01/charge-limit",
            json={"enabled": False},
            headers=AUTH_HEADERS,
        ).status_code
        == 403
    )

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    ok = client.post(
        "/api/hardware/mock-android-01/charge-limit",
        json={"enabled": False},
        headers=AUTH_HEADERS,
    )
    assert ok.status_code == 200
    assert ok.json()["charging_cutoff_80"] is False


def test_websocket_events_auth_and_broadcast(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Missing or invalid token closes connection with policy violation code 1008
    with pytest.raises(WebSocketDisconnect) as exc_info, client.websocket_connect("/ws/events"):
        pass
    assert exc_info.value.code == 1008

    with (
        pytest.raises(WebSocketDisconnect) as bad_exc,
        client.websocket_connect("/ws/events?token=wrong-token"),
    ):
        pass
    assert bad_exc.value.code == 1008

    # Authenticated websocket receives lock_changed and soft_keyboard_changed broadcasts
    with client.websocket_connect(f"/ws/events?token={TOKEN}") as ws:
        res = client.post(
            "/api/devices/mock-android-01/soft-keyboard",
            json={"visible": True},
            headers=AUTH_HEADERS,
        )
        assert res.status_code == 200

        received_types: list[str] = []
        for _ in range(3):
            msg = ws.receive_json()
            received_types.append(msg["type"])
            if msg["type"] == "soft_keyboard_changed":
                assert msg["payload"]["serial"] == "mock-android-01"
                assert msg["payload"]["soft_keyboard_visible"] is True
                break

        assert "lock_changed" in received_types
        assert "soft_keyboard_changed" in received_types


def test_unknown_serials_do_not_leak_fleet_or_preview_locks(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    fleet = app.state.runtime.fleet
    preview_locks = app.state.preview_locks

    before_fleet_locks = len(fleet._locks)
    before_lock_states = len(fleet._lock_states)
    before_preview_locks = len(preview_locks)

    for i in range(20):
        st_ui = client.get(f"/api/devices/unknown-ui-serial-{i:04d}/ui-tree").status_code
        st_ss = client.get(f"/api/devices/unknown-ss-serial-{i:04d}/screenshot").status_code
        st_in = client.get(f"/api/devices/unknown-in-serial-{i:04d}/inspect").status_code
        assert st_ui == 404
        assert st_ss == 404
        assert st_in == 404

    assert len(fleet._locks) == before_fleet_locks
    assert len(fleet._lock_states) == before_lock_states
    assert len(preview_locks) == before_preview_locks


def test_screenshot_disconnect_evicts_preview_and_fleet_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    fleet = app.state.runtime.fleet
    preview_locks = app.state.preview_locks
    serial = "mock-android-01"

    async def disconnected_take_screenshot(target_serial: str) -> bytes:
        raise KeyError(f"Unknown device serial: {target_serial}")

    monkeypatch.setattr(fleet.driver, "take_screenshot", disconnected_take_screenshot)

    resp = client.get(f"/api/devices/{serial}/screenshot?fresh=true")
    assert resp.status_code == 404
    assert serial not in preview_locks
    assert serial not in fleet._locks
    assert serial not in fleet._lock_states


def test_real_disconnect_evicts_preview_locks_and_cache_on_404_and_list_devices(
    tmp_path: Path,
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    fleet = app.state.runtime.fleet
    preview_locks = app.state.preview_locks
    preview_cache = app.state.preview_cache

    serial_a = "mock-android-01"
    serial_b = "mock-android-02"

    assert client.get(f"/api/devices/{serial_a}/screenshot").status_code == 200
    assert client.get(f"/api/devices/{serial_b}/screenshot").status_code == 200
    assert serial_a in preview_locks
    assert serial_b in preview_locks
    assert any(k[0] == serial_a for k in preview_cache)
    assert any(k[0] == serial_b for k in preview_cache)

    # Real disconnect: get_device raises KeyError before entering _preview_lock
    fleet.driver._devices.pop(serial_a)
    resp_404 = client.get(f"/api/devices/{serial_a}/screenshot?fresh=true")
    assert resp_404.status_code == 404
    assert serial_a not in preview_locks
    assert not any(k[0] == serial_a for k in preview_cache)
    assert serial_b in preview_locks
    assert any(k[0] == serial_b for k in preview_cache)

    # Disconnect second device and verify /api/devices prunes its lock and cached frame
    fleet.driver._devices.pop(serial_b)
    devices_resp = client.get("/api/devices")
    assert devices_resp.status_code == 200
    returned_serials = {d["serial"] for d in devices_resp.json()}
    assert serial_a not in returned_serials
    assert serial_b not in returned_serials
    assert serial_b not in preview_locks
    assert not any(k[0] == serial_b for k in preview_cache)


@pytest.mark.asyncio
async def test_list_devices_preserves_locked_preview_lock_until_released(
    tmp_path: Path,
) -> None:
    import httpx

    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    fleet = app.state.runtime.fleet
    preview_locks = app.state.preview_locks
    preview_cache = app.state.preview_cache
    serial = "mock-android-01"

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        shot = await client.get(f"/api/devices/{serial}/screenshot")
        assert shot.status_code == 200
        assert serial in preview_locks
        assert any(k[0] == serial for k in preview_cache)

        fleet.driver._devices.pop(serial)
        lock = preview_locks[serial]
        await lock.acquire()
        try:
            resp_locked = await client.get("/api/devices")
            assert resp_locked.status_code == 200
            # Cache is invalidated immediately, but active lock is kept until released
            assert not any(k[0] == serial for k in preview_cache)
            assert preview_locks.get(serial) is lock
        finally:
            lock.release()

        resp_unlocked = await client.get("/api/devices")
        assert resp_unlocked.status_code == 200
        assert serial not in preview_locks
        await asyncio.sleep(0)


def test_device_inspect_cache_only_does_not_navigate_when_uncached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    fleet = app.state.runtime.fleet
    sync_calls: list[tuple[list[str] | None, str]] = []
    original_sync = fleet.web_sync_and_inspect

    async def spy_sync(
        serials: list[str] | None, url: str, *, clear_cache: bool = False
    ) -> list[Any]:
        sync_calls.append((serials, url))
        return await original_sync(serials, url, clear_cache=clear_cache)

    monkeypatch.setattr(fleet, "web_sync_and_inspect", spy_sync)

    # Uncached request with cache_only=1 must NOT invoke web_sync_and_inspect
    url = "http://localhost:3000/checkout"
    miss = client.get(
        "/api/devices/mock-android-02/inspect",
        params={"url": url, "cache_only": "1"},
    )
    assert miss.status_code == 200
    assert sync_calls == []
    miss_data = miss.json()
    assert miss_data["serial"] == "mock-android-02"
    assert miss_data["cached"] is False
    assert miss_data["qa_issues"] == []
    assert miss_data["console_logs"] == []
    assert miss_data["network_logs"] == []
    assert miss_data["network_requests"] == []
    assert "screenshot_b64" not in miss_data

    # Unknown serial with cache_only=1 returns 404 without leaking locks
    before_locks = len(fleet._locks)
    unknown = client.get(
        "/api/devices/unknown-cache-only-99/inspect",
        params={"url": url, "cache_only": "1"},
    )
    assert unknown.status_code == 404
    assert len(fleet._locks) == before_locks

    # Explicit sync populates cache
    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": url, "serials": ["mock-android-02"]},
        headers=AUTH_HEADERS,
    )
    assert sync_resp.status_code == 200
    assert len(sync_calls) == 1

    # Matching cached request returns cached payload without calling web_sync_and_inspect again
    hit = client.get(
        "/api/devices/mock-android-02/inspect",
        params={"url": url, "cache_only": "1"},
    )
    assert hit.status_code == 200
    assert len(sync_calls) == 1
    hit_data = hit.json()
    assert hit_data["cached"] is True
    assert len(hit_data["console_logs"]) >= 1
    assert len(hit_data["network_logs"]) >= 1
    assert len(hit_data["qa_issues"]) >= 1

    # Different URL with cache_only=1 still does NOT navigate
    other = client.get(
        "/api/devices/mock-android-02/inspect",
        params={"url": "http://localhost:3000/pricing", "cache_only": "1"},
    )
    assert other.status_code == 200
    assert len(sync_calls) == 1
    other_data = other.json()
    assert other_data["cached"] is False
    assert other_data["url"] == url


def test_device_capabilities_and_unified_action_endpoint(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    expected_android_caps = [
        "live_touch",
        "swipe",
        "keyevent",
        "input_text",
        "statusbar",
        "rotation",
        "wake",
        "visual_qa",
    ]
    assert devices["mock-android-01"]["capabilities"] == expected_android_caps
    assert devices["mock-android-02"]["capabilities"] == expected_android_caps
    assert devices["mock-ios-01"]["capabilities"] == ["visual_qa"]
    assert devices["mock-ipad-01"]["capabilities"] == ["visual_qa"]

    # Auth required
    unauth = client.post("/api/devices/mock-android-01/action", json={"action": "nav_home"})
    assert unauth.status_code == 401

    # Supported actions succeed on Android mock
    for action_name in (
        "nav_back",
        "nav_home",
        "nav_recents",
        "volume_up",
        "volume_down",
        "wake_or_power",
        "open_notifications",
        "open_quick_settings",
        "close_statusbar",
        "swipe_prev",
        "swipe_next",
        "rotate_toggle",
        "open_settings",
    ):
        resp = client.post(
            "/api/devices/mock-android-01/action",
            json={"action": action_name},
            headers=AUTH_HEADERS,
        )
        assert resp.status_code == 200, f"{action_name} failed: {resp.text}"
        assert resp.json()["status"] == "ok"
        assert resp.json()["action"] == action_name

    open_url_resp = client.post(
        "/api/devices/mock-android-01/action",
        json={"action": "open_url", "params": {"url": "http://localhost:3000/pricing"}},
        headers=AUTH_HEADERS,
    )
    assert open_url_resp.status_code == 200
    assert open_url_resp.json()["url"] == "http://localhost:3000/pricing"

    # Validation errors return 400
    bad_action = client.post(
        "/api/devices/mock-android-01/action",
        json={"action": "nonexistent_action"},
        headers=AUTH_HEADERS,
    )
    assert bad_action.status_code == 400

    missing_url = client.post(
        "/api/devices/mock-android-01/action",
        json={"action": "open_url", "params": {}},
        headers=AUTH_HEADERS,
    )
    assert missing_url.status_code == 400

    # iOS mock returns 501 for unsupported actions
    ios_action = client.post(
        "/api/devices/mock-ios-01/action",
        json={"action": "open_notifications"},
        headers=AUTH_HEADERS,
    )
    assert ios_action.status_code == 501


def test_audit_bundle_mixed_os_and_partial_telemetry_resilience(tmp_path: Path) -> None:
    """Audit Bundle generation handles mixed Android + iOS capabilities and partial telemetry."""
    import zipfile

    from PIL import Image

    from backend.core.audit_bundle import AuditBundleGenerator
    from backend.core.models import (
        BBox,
        ConsoleEntry,
        DeviceFormFactor,
        DeviceInfo,
        QaIssue,
        WebInspectResult,
    )

    android_dev = DeviceInfo(
        serial="mock-android-02",
        name="Xiaomi 15 HyperOS (Mock)",
        os="Android 17 (SDK 37)",
        browser="Chrome 134",
        viewport="393x873 · 3x",
        width=393,
        height=873,
        dpr=3.0,
        form_factor=DeviceFormFactor.PHONE,
        protocol="Playwright CDP",
        capabilities=["live_touch", "swipe", "keyevent", "visual_qa"],
    )
    ios_dev = DeviceInfo(
        serial="mock-ios-partial",
        name="iPhone 15 Pro (Partial)",
        os="iOS 18.4",
        browser="Safari 18",
        viewport="393x852 · 3x",
        width=393,
        height=852,
        dpr=3.0,
        form_factor=DeviceFormFactor.PHONE,
        protocol="WebKit Inspector",
        capabilities=["visual_qa"],
    )
    ipad_dev = DeviceInfo(
        serial="mock-ipad-partial",
        name="iPad Air 11 (Partial)",
        os="iPadOS 18.4",
        browser="Safari 18",
        viewport="1180x820 · 2x",
        width=1180,
        height=820,
        dpr=2.0,
        form_factor=DeviceFormFactor.TABLET,
        protocol="WebKit Inspector",
        capabilities=["visual_qa"],
    )

    inspections = {
        android_dev.serial: WebInspectResult(
            serial=android_dev.serial,
            url="http://localhost:3000/checkout",
            latency_ms=52,
            lcp_sec=1.3,
            console_logs=[ConsoleEntry(level="error", message="TypeError: null", source="app.js")],
            network_logs=[],
            screenshot_b64="not-valid-base64!!!",
            qa_issues=[],
        ),
        ios_dev.serial: WebInspectResult(
            serial=ios_dev.serial,
            url="http://localhost:3000/checkout",
            latency_ms=0,
            lcp_sec=0.0,
            console_logs=[],
            network_logs=[],
            screenshot_b64="",
            qa_issues=[
                QaIssue(
                    id="ios-safe-area",
                    label="QA-01",
                    severity="warn",
                    title="Safe-area overlap",
                    selector="footer.cta",
                    bbox=BBox(left=4, top=82, width=92, height=14),
                    confidence=0.92,
                    suggestion="Add env(safe-area-inset-bottom)",
                )
            ],
        ),
        ipad_dev.serial: WebInspectResult(
            serial=ipad_dev.serial,
            url="http://localhost:3000/checkout",
            latency_ms=61,
            lcp_sec=0.8,
            console_logs=[],
            network_logs=[],
            screenshot_b64="",
            qa_issues=[],
        ),
    }

    gen = AuditBundleGenerator(output_root=tmp_path)
    bundle = gen.generate(
        [android_dev, ios_dev, ipad_dev],
        inspections,
        target_url="http://localhost:3000/checkout",
        scope="all",
        sheet_mode="single",
        bundle_id="bundle-mixed-os",
    )

    audit_json = bundle["audit_json"]
    assert audit_json["schema"] == "devicelab.audit_bundle.v1"
    assert audit_json["summary"] == {"deviceCount": 3, "pass": 1, "qa": 1, "err": 1}

    by_serial = {d["serial"]: d for d in audit_json["devices"]}
    assert by_serial["mock-android-02"]["status"] == "ERR"
    assert by_serial["mock-ios-partial"]["status"] == "QA"
    assert by_serial["mock-ios-partial"]["capabilities"] == ["visual_qa"]
    assert by_serial["mock-ipad-partial"]["status"] == "PASS"
    assert by_serial["mock-ipad-partial"]["formFactor"] == "tablet"

    # Contact sheet PNG renders cleanly even with empty/corrupt screenshots
    png_path = Path(bundle["bundle_dir"]) / "contact-sheet-all.png"
    assert png_path.is_file()
    with Image.open(png_path) as img:
        assert img.format == "PNG"
        assert img.width > 300 and img.height > 300

    assert "PASS 1" in bundle["fix_plan_md"]
    assert "QA 1" in bundle["fix_plan_md"]
    assert "ERR 1" in bundle["fix_plan_md"]

    with zipfile.ZipFile(bundle["archive_path"], "r") as zf:
        assert set(zf.namelist()) == {
            "audit-bundle.json",
            "contact-sheet-all.png",
            "fix-plan.md",
        }

    listed = gen.list_bundles()
    assert listed[0]["bundle_id"] == "bundle-mixed-os"
    assert listed[0]["summary"] == {"pass": 1, "qa": 1, "err": 1}


_DEVICE_AND_HARDWARE_POST_ROUTES: list[tuple[str, dict[str, Any] | None]] = [
    ("/api/devices/{serial}/touch", {"x_pct": 50.0, "y_pct": 50.0}),
    (
        "/api/devices/{serial}/swipe",
        {"x1_pct": 50.0, "y1_pct": 70.0, "x2_pct": 50.0, "y2_pct": 30.0},
    ),
    ("/api/devices/{serial}/soft-keyboard", None),
    ("/api/devices/{serial}/keyevent", {"keycode": "KEYCODE_BACK"}),
    ("/api/devices/{serial}/action", {"action": "nav_home"}),
    ("/api/devices/{serial}/input-text", {"text": "hello", "clear_first": False}),
    ("/api/devices/{serial}/scroll", {"percent": 25}),
    ("/api/hardware/{serial}/vbus-cycle", {"delay_sec": 3}),
    ("/api/hardware/{serial}/charge-limit", {"enabled": True}),
]


@pytest.mark.parametrize(("path_template", "payload"), _DEVICE_AND_HARDWARE_POST_ROUTES)
def test_device_and_hardware_post_routes_reject_invalid_and_unknown_serials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path_template: str,
    payload: dict[str, Any] | None,
) -> None:
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    bad_serial_resp = client.post(
        path_template.format(serial="bad;serial"),
        json=payload,
        headers=AUTH_HEADERS,
    )
    assert bad_serial_resp.status_code == 400

    unknown_serial_resp = client.post(
        path_template.format(serial="mock-unknown-99"),
        json=payload,
        headers=AUTH_HEADERS,
    )
    assert unknown_serial_resp.status_code == 404


def test_device_post_route_edge_cases_and_cache_invalidation_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    serial = "mock-android-01"

    # Omitted request body on soft-keyboard still passes visible=None and toggles state
    no_body_resp = client.post(f"/api/devices/{serial}/soft-keyboard", headers=AUTH_HEADERS)
    assert no_body_resp.status_code == 200
    assert no_body_resp.json()["soft_keyboard_visible"] is True

    # Seed preview_cache and verify failed device route does not invalidate it
    assert client.get(f"/api/devices/{serial}/screenshot").status_code == 200
    assert any(k[0] == serial for k in app.state.preview_cache)

    bad_key_resp = client.post(
        f"/api/devices/{serial}/keyevent",
        json={"keycode": "BAD;KEY"},
        headers=AUTH_HEADERS,
    )
    assert bad_key_resp.status_code == 400
    assert any(k[0] == serial for k in app.state.preview_cache)

    # Successful hardware routes must not invalidate preview_cache
    vbus_resp = client.post(
        f"/api/hardware/{serial}/vbus-cycle",
        json={"delay_sec": 3},
        headers=AUTH_HEADERS,
    )
    assert vbus_resp.status_code == 200
    assert any(k[0] == serial for k in app.state.preview_cache)

    charge_resp = client.post(
        f"/api/hardware/{serial}/charge-limit",
        json={"enabled": False},
        headers=AUTH_HEADERS,
    )
    assert charge_resp.status_code == 200
    assert any(k[0] == serial for k in app.state.preview_cache)

    # Unmapped exceptions (e.g. ValueError on touch_device) must propagate rather than map to 400
    async def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise ValueError("unexpected driver failure")

    monkeypatch.setattr(app.state.runtime.fleet, "tap_coordinates", _boom)
    with pytest.raises(ValueError, match="unexpected driver failure"):
        client.post(
            f"/api/devices/{serial}/touch",
            json={"x_pct": 10.0, "y_pct": 20.0},
            headers=AUTH_HEADERS,
        )


def test_ui_tree_xpath_validation_and_error_mapping(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Default, empty, and whitespace-only xpath return full compressed tree
    default_resp = client.get("/api/devices/mock-android-01/ui-tree")
    assert default_resp.status_code == 200
    full_tree = default_resp.json()
    assert len(full_tree) >= 4

    for empty_xpath in ("", "   "):
        resp = client.get("/api/devices/mock-android-01/ui-tree", params={"xpath": empty_xpath})
        assert resp.status_code == 200
        assert resp.json() == full_tree

    # Valid relative selectors succeed
    rel_resp = client.get("/api/devices/mock-android-01/ui-tree", params={"xpath": "node/node"})
    assert rel_resp.status_code == 200
    assert len(rel_resp.json()) >= 4

    clickable_resp = client.get(
        "/api/devices/mock-android-01/ui-tree",
        params={"xpath": ".//node[@clickable='true']"},
    )
    assert clickable_resp.status_code == 200
    clickable_nodes = clickable_resp.json()
    assert len(clickable_nodes) >= 1
    assert all(node["clickable"] is True for node in clickable_nodes)

    # Malformed, overlong/deep, parent traversal, leading '/', and excessive '//' return HTTP 400
    for bad_xpath in (
        "[",
        ("./" * 1000) + "node",
        "node/node/../node",
        ".//node//node//node",
        "/hierarchy/node",
        "node\nnode",
    ):
        bad_resp = client.get("/api/devices/mock-android-01/ui-tree", params={"xpath": bad_xpath})
        assert bad_resp.status_code == 400

    # Unknown device serial still returns HTTP 404 (not 400)
    unknown_resp = client.get("/api/devices/mock-unknown-99/ui-tree")
    assert unknown_resp.status_code == 404





