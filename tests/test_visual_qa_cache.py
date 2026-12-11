"""Regression tests for dedicated Visual QA state cache and preview refresh."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceStatus

TOKEN = "visual-qa-cache-test-token"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def test_fresh_visual_qa_persists_issues_in_api_devices(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Fresh app has no cached inspections yet
    before = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert before["mock-ios-01"]["qa_issues"] == []
    assert before["mock-android-02"]["qa_issues"] == []

    # Run Visual QA directly without prior /api/qa/sync
    resp = client.post(
        "/api/qa/visual",
        json={"url": "http://localhost:3000/checkout"},
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 200

    after = {d["serial"]: d for d in client.get("/api/devices").json()}
    ios_issues = after["mock-ios-01"]["qa_issues"]
    android_issues = after["mock-android-02"]["qa_issues"]
    assert len(ios_issues) == 1
    assert ios_issues[0]["label"] == "QA-01"
    assert ios_issues[0]["id"] == "ios-safe-area"
    assert len(android_issues) == 1
    assert android_issues[0]["label"] == "QA-02"
    assert android_issues[0]["id"] == "android-horizontal-overflow"

    # Must not insert partial records into _inspect_cache
    assert app.state.runtime.fleet.get_cached_inspect("mock-ios-01") is None
    assert app.state.runtime.fleet.get_cached_inspect("mock-android-02") is None


def test_visual_qa_url_change_replaces_stale_issues_and_evicts_inspect_cache(
    tmp_path: Path,
) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Sync /checkout first (populates _inspect_cache including console errors on mock-android-02)
    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": "http://localhost:3000/checkout"},
        headers=AUTH_HEADERS,
    )
    assert sync_resp.status_code == 200

    synced = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert synced["mock-ios-01"]["qa_issues"][0]["id"] == "ios-safe-area"
    assert synced["mock-android-02"]["qa_issues"][0]["id"] == "android-horizontal-overflow"
    assert synced["mock-android-02"]["console_errors"] == 1
    assert synced["mock-android-02"]["network_errors"] == 1
    assert synced["mock-android-01"]["network_errors"] == 0

    # Switch to /pricing via Visual QA only
    vqa_resp = client.post(
        "/api/qa/visual",
        json={"url": "http://localhost:3000/pricing"},
        headers=AUTH_HEADERS,
    )
    assert vqa_resp.status_code == 200

    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert [i["id"] for i in devices["mock-ios-01"]["qa_issues"]] == ["ios-table-clip"]
    assert devices["mock-android-02"]["qa_issues"] == []
    assert devices["mock-android-02"]["console_errors"] == 0
    assert devices["mock-android-02"]["network_errors"] == 0
    assert devices["mock-android-02"]["status"] == DeviceStatus.IDLE
    assert app.state.runtime.fleet.get_cached_inspect("mock-ios-01") is None
    assert app.state.runtime.fleet.get_cached_inspect("mock-android-02") is None


def test_visual_qa_invalidates_preview_cache_on_url_change(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Prime both _inspect_cache and preview_cache with /checkout screenshot
    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": "http://localhost:3000/checkout"},
        headers=AUTH_HEADERS,
    )
    assert sync_resp.status_code == 200

    shot_checkout = client.get("/api/devices/mock-ios-01/screenshot")
    assert shot_checkout.status_code == 200

    # Immediately run Visual QA for /pricing (within PREVIEW_CACHE_TTL_SEC)
    vqa_resp = client.post(
        "/api/qa/visual",
        json={"url": "http://localhost:3000/pricing"},
        headers=AUTH_HEADERS,
    )
    assert vqa_resp.status_code == 200

    # Screenshot endpoint must bypass previous preview cache and return updated image
    shot_pricing = client.get("/api/devices/mock-ios-01/screenshot")
    assert shot_pricing.status_code == 200
    assert shot_pricing.content != shot_checkout.content


def test_visual_qa_flag_secure_without_prior_sync_transitions_to_hitl(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    vqa_resp = client.post(
        "/api/qa/visual",
        json={"url": "http://localhost:3000/secure-pay", "serials": ["mock-ios-01"]},
        headers=AUTH_HEADERS,
    )
    assert vqa_resp.status_code == 200
    assert vqa_resp.json() == {"mock-ios-01": []}

    devices = {d["serial"]: d for d in client.get("/api/devices").json()}
    assert devices["mock-ios-01"]["status"] == DeviceStatus.HITL_REQUIRED
    assert devices["mock-ios-01"]["qa_issues"] == []


async def test_visual_qa_skips_vlm_driver_when_black_screen_already_present() -> None:
    class _SpyDriver(MockFleetDriver):
        def __init__(self) -> None:
            super().__init__()
            self.visual_qa_calls = 0

        async def run_visual_qa(self, serial: str, url: str):  # type: ignore[override]
            self.visual_qa_calls += 1
            return await super().run_visual_qa(serial, url)

    driver = _SpyDriver()
    fleet = Fleet(driver=driver, power_driver=driver)

    # Put device on /secure-pay without populating _inspect_cache
    driver._devices["mock-ios-01"].current_url = "http://localhost:3000/secure-pay"

    res = await fleet.run_visual_qa(["mock-ios-01"], "http://localhost:3000/secure-pay")
    assert res == {"mock-ios-01": []}
    assert driver.visual_qa_calls == 0

    dev = await fleet.get_device("mock-ios-01")
    assert dev.status == DeviceStatus.HITL_REQUIRED
    vqa_state = fleet.get_visual_qa_state("mock-ios-01")
    assert vqa_state is not None
    assert vqa_state.black_screen_detected is True
    assert vqa_state.qa_issues == []


def test_audit_bundle_after_fresh_visual_qa_runs_full_inspection(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token=TOKEN, output_dir=tmp_path)
    client = TestClient(app)

    # Fresh Visual QA scan without prior sync
    vqa_resp = client.post(
        "/api/qa/visual",
        json={"url": "http://localhost:3000/checkout"},
        headers=AUTH_HEADERS,
    )
    assert vqa_resp.status_code == 200
    assert app.state.runtime.fleet.get_cached_inspect("mock-android-02") is None

    # Audit bundle must still perform full inspection and populate console, network, and LCP
    bundle_resp = client.post(
        "/api/audit-bundle",
        json={"url": "http://localhost:3000/checkout", "scope": "all", "sheet_mode": "single"},
        headers=AUTH_HEADERS,
    )
    assert bundle_resp.status_code == 200
    audit_json = bundle_resp.json()["audit_json"]
    devices_by_serial = {d["serial"]: d for d in audit_json["devices"]}

    android = devices_by_serial["mock-android-02"]
    assert android["lcpSec"] > 0
    assert len(android["consoleErrors"]) >= 1
    assert len(android["failedRequests"]) >= 1
    assert len(android["qaIssues"]) == 1
    assert android["qaIssues"][0]["id"] == "android-horizontal-overflow"

    ios = devices_by_serial["mock-ios-01"]
    assert ios["lcpSec"] > 0
    assert len(ios["qaIssues"]) == 1
    assert ios["qaIssues"][0]["id"] == "ios-safe-area"
