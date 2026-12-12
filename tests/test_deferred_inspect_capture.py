"""Regression tests for deferred inspect-cache screenshot capture on scroll/keyboard actions."""

from __future__ import annotations

import base64
import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import backend.core.fleet as fleet_mod
from backend.api_server import create_app
from backend.core.models import DeviceStatus
from backend.mcp_server import create_mcp_server

TOKEN = "deferred-capture-test-token"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}
TARGET_URL = "http://localhost:3000/checkout"


def _make_solid_png(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (240, 460), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_scroll_and_soft_keyboard_avoid_double_capture_when_inspect_cache_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    fleet = app.state.runtime.fleet
    driver = fleet.driver
    serial = "mock-android-01"

    # Warm _inspect_cache via QA sync
    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": TARGET_URL, "serials": [serial]},
        headers=AUTH_HEADERS,
    )
    assert sync_resp.status_code == 200
    assert fleet.get_cached_inspect(serial) is not None
    assert not fleet.is_inspect_screenshot_stale(serial)

    counts = {"take_screenshot": 0, "is_black_screen": 0, "b64_encode": 0}
    real_take = driver.take_screenshot
    real_black = fleet_mod.is_black_screen
    real_b64 = fleet_mod._b64_encode_ascii

    async def spy_take(target_serial: str) -> bytes:
        counts["take_screenshot"] += 1
        return await real_take(target_serial)

    def spy_black(png: bytes) -> bool:
        counts["is_black_screen"] += 1
        return real_black(png)

    def spy_b64(data: bytes) -> str:
        counts["b64_encode"] += 1
        return real_b64(data)

    monkeypatch.setattr(driver, "take_screenshot", spy_take)
    monkeypatch.setattr(fleet_mod, "is_black_screen", spy_black)
    monkeypatch.setattr(fleet_mod, "_b64_encode_ascii", spy_b64)

    # 1. POST /scroll must perform 0 screenshot/black-screen/b64 operations
    scroll_resp = client.post(
        f"/api/devices/{serial}/scroll",
        json={"percent": 50},
        headers=AUTH_HEADERS,
    )
    assert scroll_resp.status_code == 200
    assert scroll_resp.json()["scroll_percent"] == 50
    assert counts == {"take_screenshot": 0, "is_black_screen": 0, "b64_encode": 0}
    assert fleet.is_inspect_screenshot_stale(serial)
    cached = fleet.get_cached_inspect(serial)
    assert cached is not None
    assert cached.scroll_percent == 50
    assert cached.screenshot_b64

    # Subsequent GET /screenshot captures exactly once
    shot_resp = client.get(f"/api/devices/{serial}/screenshot?max_edge=480&format=webp")
    assert shot_resp.status_code == 200
    assert counts["take_screenshot"] == 1
    assert counts["is_black_screen"] == 1
    assert counts["b64_encode"] == 0

    # 2. POST /soft-keyboard must perform 0 screenshot/black-screen/b64 operations
    counts = {"take_screenshot": 0, "is_black_screen": 0, "b64_encode": 0}
    kbd_resp = client.post(
        f"/api/devices/{serial}/soft-keyboard",
        json={"visible": True},
        headers=AUTH_HEADERS,
    )
    assert kbd_resp.status_code == 200
    assert kbd_resp.json()["soft_keyboard_visible"] is True
    assert counts == {"take_screenshot": 0, "is_black_screen": 0, "b64_encode": 0}
    assert fleet.is_inspect_screenshot_stale(serial)

    # Subsequent GET /screenshot?fresh=true captures exactly once
    fresh_shot = client.get(
        f"/api/devices/{serial}/screenshot?max_edge=480&format=webp&fresh=true"
    )
    assert fresh_shot.status_code == 200
    assert counts["take_screenshot"] == 1
    assert counts["is_black_screen"] == 1
    assert counts["b64_encode"] == 0

    # 3. GET /inspect without include_screenshot does not trigger lazy refresh
    counts = {"take_screenshot": 0, "is_black_screen": 0, "b64_encode": 0}
    inspect_no_shot = client.get(
        f"/api/devices/{serial}/inspect",
        params={"url": TARGET_URL, "include_screenshot": "false"},
    )
    assert inspect_no_shot.status_code == 200
    assert "screenshot_b64" not in inspect_no_shot.json()
    assert counts == {"take_screenshot": 0, "is_black_screen": 0, "b64_encode": 0}
    assert fleet.is_inspect_screenshot_stale(serial)

    # 4. GET /inspect with include_screenshot=true refreshes lazily once and clears stale flag
    inspect_with_shot = client.get(
        f"/api/devices/{serial}/inspect",
        params={"url": TARGET_URL, "include_screenshot": "true"},
    )
    assert inspect_with_shot.status_code == 200
    assert inspect_with_shot.json()["screenshot_b64"]
    assert counts == {"take_screenshot": 1, "is_black_screen": 1, "b64_encode": 1}
    assert not fleet.is_inspect_screenshot_stale(serial)


async def test_audit_bundle_and_mcp_export_refresh_stale_inspect_screenshots(
    tmp_path: Path,
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    runtime = app.state.runtime
    fleet = runtime.fleet
    serial = "mock-android-01"

    # Initial QA sync at scroll=0%, keyboard hidden
    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": TARGET_URL, "serials": [serial]},
        headers=AUTH_HEADERS,
    )
    assert sync_resp.status_code == 200
    cached_initial = fleet.get_cached_inspect(serial)
    assert cached_initial is not None
    initial_b64 = cached_initial.screenshot_b64
    assert initial_b64

    initial_bundle_resp = client.post(
        "/api/audit-bundle",
        json={"url": TARGET_URL, "scope": "all", "sheet_mode": "single", "serials": [serial]},
        headers=AUTH_HEADERS,
    )
    assert initial_bundle_resp.status_code == 200
    initial_bundle = initial_bundle_resp.json()
    initial_sheet = client.get(
        f"/api/audit-bundle/{initial_bundle['bundle_id']}/file/"
        f"{initial_bundle['contact_sheet_files'][0]}"
    ).content

    # Scroll to 50% and show soft keyboard -> inspect screenshot becomes stale
    assert (
        client.post(
            f"/api/devices/{serial}/scroll", json={"percent": 50}, headers=AUTH_HEADERS
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/devices/{serial}/soft-keyboard",
            json={"visible": True},
            headers=AUTH_HEADERS,
        ).status_code
        == 200
    )
    assert fleet.is_inspect_screenshot_stale(serial)
    # Invariant: cached.screenshot_b64 stays populated until refreshed
    assert fleet.get_cached_inspect(serial).screenshot_b64 == initial_b64  # type: ignore[union-attr]

    # REST POST /api/audit-bundle refreshes stale screenshot and renders updated contact sheet
    expected_post_action_png = await fleet.driver.take_screenshot(serial)
    expected_post_action_b64 = base64.b64encode(expected_post_action_png).decode("ascii")

    post_bundle_resp = client.post(
        "/api/audit-bundle",
        json={"url": TARGET_URL, "scope": "all", "sheet_mode": "single", "serials": [serial]},
        headers=AUTH_HEADERS,
    )
    assert post_bundle_resp.status_code == 200
    assert not fleet.is_inspect_screenshot_stale(serial)
    cached_after_rest = fleet.get_cached_inspect(serial)
    assert cached_after_rest is not None
    assert cached_after_rest.screenshot_b64 != initial_b64
    assert cached_after_rest.screenshot_b64 == expected_post_action_b64
    post_bundle = post_bundle_resp.json()
    rest_sheet = client.get(
        f"/api/audit-bundle/{post_bundle['bundle_id']}/file/"
        f"{post_bundle['contact_sheet_files'][0]}"
    ).content
    assert rest_sheet != initial_sheet

    # Mutate again (scroll 100%, keyboard hidden) and verify MCP export_audit_bundle refreshes it
    assert (
        client.post(
            f"/api/devices/{serial}/scroll", json={"percent": 100}, headers=AUTH_HEADERS
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/devices/{serial}/soft-keyboard",
            json={"visible": False},
            headers=AUTH_HEADERS,
        ).status_code
        == 200
    )
    assert fleet.is_inspect_screenshot_stale(serial)

    expected_mcp_png = await fleet.driver.take_screenshot(serial)
    expected_mcp_b64 = base64.b64encode(expected_mcp_png).decode("ascii")

    mcp = create_mcp_server(fleet, runtime.orchestrator, runtime.bundle_gen)
    _, mcp_bundle = await mcp.call_tool(
        "export_audit_bundle",
        {"scope": "all", "sheet_mode": "single", "url": TARGET_URL, "serials": [serial]},
    )
    assert not fleet.is_inspect_screenshot_stale(serial)
    cached_after_mcp = fleet.get_cached_inspect(serial)
    assert cached_after_mcp is not None
    assert cached_after_mcp.screenshot_b64 == expected_mcp_b64
    assert cached_after_mcp.screenshot_b64 != expected_post_action_b64
    mcp_sheet = client.get(
        f"/api/audit-bundle/{mcp_bundle['bundle_id']}/file/"
        f"{mcp_bundle['contact_sheet_files'][0]}"
    ).content
    assert mcp_sheet != rest_sheet


@pytest.mark.parametrize("action", ["scroll", "soft_keyboard"])
def test_black_screen_detection_after_scroll_or_keyboard_on_screenshot_audit_and_vqa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)
    fleet = app.state.runtime.fleet
    driver = fleet.driver
    serial = "mock-android-01"
    black_png = _make_solid_png((0, 0, 0))

    async def return_black_png(target_serial: str) -> bytes:
        assert target_serial == serial
        return black_png

    def _trigger_action() -> None:
        if action == "scroll":
            resp = client.post(
                f"/api/devices/{serial}/scroll", json={"percent": 50}, headers=AUTH_HEADERS
            )
        else:
            resp = client.post(
                f"/api/devices/{serial}/soft-keyboard",
                json={"visible": True},
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200

    # 1. GET /screenshot marks HITL_REQUIRED when screen turns black after action
    assert (
        client.post(
            "/api/qa/sync",
            json={"url": TARGET_URL, "serials": [serial]},
            headers=AUTH_HEADERS,
        ).status_code
        == 200
    )
    monkeypatch.setattr(driver, "take_screenshot", return_black_png)
    _trigger_action()

    shot_resp = client.get(f"/api/devices/{serial}/screenshot?fresh=true")
    assert shot_resp.status_code == 200
    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert devices[serial]["status"] == DeviceStatus.HITL_REQUIRED

    # 2. Lazy POST /api/audit-bundle marks HITL_REQUIRED when screen turns black after action
    fleet.mark_status(serial, DeviceStatus.IDLE)
    _trigger_action()
    bundle_resp = client.post(
        "/api/audit-bundle",
        json={"url": TARGET_URL, "scope": "all", "sheet_mode": "single", "serials": [serial]},
        headers=AUTH_HEADERS,
    )
    assert bundle_resp.status_code == 200
    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert devices[serial]["status"] == DeviceStatus.HITL_REQUIRED
    cached = fleet.get_cached_inspect(serial)
    assert cached is not None
    assert cached.black_screen_detected is True

    # 3. POST /api/qa/visual re-checks is_black_screen when stale instead of trusting cached verdict
    fleet.mark_status(serial, DeviceStatus.IDLE)
    cached.black_screen_detected = False
    _trigger_action()
    assert fleet.is_inspect_screenshot_stale(serial)

    vqa_resp = client.post(
        "/api/qa/visual",
        json={"url": TARGET_URL, "serials": [serial]},
        headers=AUTH_HEADERS,
    )
    assert vqa_resp.status_code == 200
    assert vqa_resp.json() == {serial: []}
    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert devices[serial]["status"] == DeviceStatus.HITL_REQUIRED
    assert cached.black_screen_detected is True


async def test_collect_inspections_for_audit_demotes_failed_and_mismatched_refreshes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.drivers.mock_driver import MockFleetDriver

    driver = MockFleetDriver()
    fleet = fleet_mod.Fleet(driver=driver, power_driver=driver)
    fresh_serial = "mock-android-01"
    none_refresh_serial = "mock-android-02"
    url_mismatch_serial = "mock-ios-01"
    missing_serial = "mock-ios-02"
    selected = [fresh_serial, none_refresh_serial, url_mismatch_serial]

    # Seed cache for the three selected devices, then mark two as stale.
    await fleet.web_sync_and_inspect(selected, TARGET_URL)
    await fleet.set_scroll(none_refresh_serial, 40)
    await fleet.set_scroll(url_mismatch_serial, 60)

    assert not fleet.is_inspect_screenshot_stale(fresh_serial)
    assert fleet.is_inspect_screenshot_stale(none_refresh_serial)
    assert fleet.is_inspect_screenshot_stale(url_mismatch_serial)
    assert fleet.get_cached_inspect(missing_serial) is None

    async def fake_refresh(serial: str) -> object | None:
        if serial == none_refresh_serial:
            return None
        if serial == url_mismatch_serial:
            cached = fleet.get_cached_inspect(serial)
            assert cached is not None
            return cached.model_copy(update={"url": "http://localhost:3000/other"})
        raise AssertionError(f"Unexpected refresh for {serial}")

    sync_calls: list[tuple[list[str] | None, str]] = []
    original_sync = fleet.web_sync_and_inspect

    async def spy_sync(
        serials: list[str] | None, url: str, clear_cache: bool = False
    ) -> list[object]:
        sync_calls.append((list(serials) if serials is not None else None, url))
        return await original_sync(serials, url, clear_cache=clear_cache)

    monkeypatch.setattr(fleet, "refresh_stale_inspect_screenshot", fake_refresh)
    monkeypatch.setattr(fleet, "web_sync_and_inspect", spy_sync)

    devices, inspections = await fleet.collect_inspections_for_audit(TARGET_URL, selected)

    assert [d.serial for d in devices] == selected
    assert set(inspections) == set(selected)
    assert missing_serial not in inspections
    assert sync_calls == [([none_refresh_serial, url_mismatch_serial], TARGET_URL)]
    assert all(res.url == TARGET_URL for res in inspections.values())

