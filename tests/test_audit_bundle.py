"""Tests for 3-artifact Audit Bundle generation (PNG contact sheet, JSON v1, MD)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from backend.api_server import create_app
from backend.core.audit_bundle import AuditBundleGenerator, _format_tile_meta_lines, _load_font
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet


async def test_audit_bundle_single_sheet_and_schema(tmp_path: Path) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"

    devices = await fleet.list_devices()
    results = await fleet.web_sync_and_inspect(None, url)
    inspections = {r.serial: r for r in results}

    gen = AuditBundleGenerator(output_root=tmp_path)
    bundle = gen.generate(devices, inspections, target_url=url, scope="issues", sheet_mode="single")

    assert bundle["contact_sheet_files"] == ["contact-sheet-all.png"]
    png_path = Path(bundle["bundle_dir"]) / "contact-sheet-all.png"
    assert png_path.is_file()
    with Image.open(png_path) as img:
        assert img.format == "PNG"
        assert img.width > 300 and img.height > 300

    json_data = json.loads(Path(bundle["json_path"]).read_text(encoding="utf-8"))
    assert json_data["schema"] == "devicelab.audit_bundle.v1"
    assert json_data["targetUrl"] == url
    assert json_data["route"] == "/checkout"
    assert json_data["sheetMode"] == "single"
    # scope="issues" filters to mock-android-02 (console error + QA-02) and mock-ios-01 (QA-01)
    serials = {d["serial"] for d in json_data["devices"]}
    assert serials == {"mock-android-02", "mock-ios-01"}
    expected_keys = {
        "device",
        "serial",
        "os",
        "browser",
        "viewport",
        "protocol",
        "latencyMs",
        "lcpSec",
        "qaIssues",
        "consoleErrors",
        "failedRequests",
    }
    for item in json_data["devices"]:
        assert expected_keys <= item.keys()

    md_text = Path(bundle["markdown_path"]).read_text(encoding="utf-8")
    assert "DeviceLab Audit Report (`/checkout`)" in md_text
    assert "QA-01" in md_text
    assert "footer.checkout-sticky-bar" in md_text


async def test_audit_bundle_all_devices_per_device_sheets(tmp_path: Path) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"

    devices = await fleet.list_devices()
    results = await fleet.web_sync_and_inspect(None, url)
    inspections = {r.serial: r for r in results}

    gen = AuditBundleGenerator(output_root=tmp_path)
    bundle = gen.generate(
        devices, inspections, target_url=url, scope="all", sheet_mode="per_device"
    )

    assert len(bundle["contact_sheet_files"]) == 4
    for fname in bundle["contact_sheet_files"]:
        assert fname.startswith("sheet-mock-") and fname.endswith(".png")
        with Image.open(Path(bundle["bundle_dir"]) / fname) as img:
            assert img.format == "PNG"
    assert len(bundle["audit_json"]["devices"]) == 4

    archive_path = Path(bundle["archive_path"])
    assert archive_path.is_file()
    assert archive_path.name == f"audit-bundle-{bundle['bundle_id']}.zip"
    with zipfile.ZipFile(archive_path, "r") as zf:
        names = set(zf.namelist())
        expected = set(bundle["contact_sheet_files"]) | {"audit-bundle.json", "fix-plan.md"}
        assert names == expected
        for info in zf.infolist():
            assert info.date_time == (2026, 1, 1, 0, 0, 0)


async def test_audit_bundle_fix_plan_includes_http_422_and_net_err_column(tmp_path: Path) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"

    devices = await fleet.list_devices()
    results = await fleet.web_sync_and_inspect(None, url)
    inspections = {r.serial: r for r in results}

    gen = AuditBundleGenerator(output_root=tmp_path)
    bundle = gen.generate(devices, inspections, target_url=url, scope="issues", sheet_mode="single")
    md_text = Path(bundle["markdown_path"]).read_text(encoding="utf-8")

    assert "| Net Err |" in md_text
    assert "[HTTP 422]" in md_text
    assert "POST http://localhost:3000/checkout/api/coupon/preview" in md_text
    # Ensure HTTP 422 appears in both fix plan and coding agent prompt sections
    assert md_text.count("POST http://localhost:3000/checkout/api/coupon/preview") == 2


async def test_tile_metadata_never_truncates_xiaomi_viewport() -> None:
    driver = MockFleetDriver()
    devices = await driver.list_devices()
    xiaomi = next(d for d in devices if d.serial == "mock-android-02")

    canvas = Image.new("RGB", (400, 100))
    draw = ImageDraw.Draw(canvas)
    font = _load_font(10, bold=False)

    # Full width tile: fits on 1 line with full viewport
    lines_wide = _format_tile_meta_lines(draw, xiaomi, font, max_width=356)
    joined_wide = " · ".join(lines_wide)
    assert "Android 17 (SDK 37)" in joined_wide
    assert "Chrome 134" in joined_wide
    assert "393x873 · 3x" in joined_wide

    # Narrow constraint: wraps cleanly to 2 lines without dropping any viewport characters
    lines_narrow = _format_tile_meta_lines(draw, xiaomi, font, max_width=150)
    assert len(lines_narrow) == 2
    assert lines_narrow[1] == xiaomi.viewport


async def test_list_bundles_returns_newest_first(tmp_path: Path) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    devices = await fleet.list_devices()
    checkout_url = "http://localhost:3000/checkout"
    pricing_url = "http://localhost:3000/pricing"

    res1 = await fleet.web_sync_and_inspect(None, checkout_url)
    gen = AuditBundleGenerator(output_root=tmp_path)
    b1 = gen.generate(
        devices,
        {r.serial: r for r in res1},
        target_url=checkout_url,
        scope="issues",
        sheet_mode="single",
        bundle_id="bundle-older",
    )
    time.sleep(0.02)
    res2 = await fleet.web_sync_and_inspect(None, pricing_url)
    b2 = gen.generate(
        devices,
        {r.serial: r for r in res2},
        target_url=pricing_url,
        scope="all",
        sheet_mode="per_device",
        bundle_id="bundle-newer",
    )

    items = gen.list_bundles()
    assert [i["bundle_id"] for i in items] == [b2["bundle_id"], b1["bundle_id"]]
    assert items[0]["route"] == "/pricing"
    assert items[0]["scope"] == "all"
    assert items[0]["sheetMode"] == "per_device"
    assert items[0]["serials"] is None
    assert items[0]["bundle_dir"] == str(Path(b2["bundle_dir"]).resolve())
    assert items[0]["contactSheetCount"] == 4
    assert items[0]["fileCount"] == 7  # 4 PNGs + JSON + MD + ZIP
    assert items[0]["hasArchive"] is True
    assert items[1]["route"] == "/checkout"
    assert items[1]["scope"] == "issues"
    assert items[1]["sheetMode"] == "single"
    assert items[1]["serials"] is None
    assert items[1]["bundle_dir"] == str(Path(b1["bundle_dir"]).resolve())
    assert items[1]["fileCount"] == 4  # 1 PNG + JSON + MD + ZIP


async def test_api_audit_bundle_does_not_block_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "audit-bundle-offload-test-token"
    app = create_app(driver_mode="mock", api_token=token, output_dir=tmp_path)
    headers = {"Authorization": f"Bearer {token}"}

    started = threading.Event()
    release = threading.Event()
    unblocked_by_concurrent_request = False
    original_generate = AuditBundleGenerator.generate

    def blocking_generate(
        self: AuditBundleGenerator, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        nonlocal unblocked_by_concurrent_request
        started.set()
        unblocked_by_concurrent_request = release.wait(timeout=2.0)
        return original_generate(self, *args, **kwargs)

    monkeypatch.setattr(AuditBundleGenerator, "generate", blocking_generate)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bundle_task = asyncio.create_task(
            client.post(
                "/api/audit-bundle",
                json={
                    "scope": "issues",
                    "sheet_mode": "single",
                    "url": "http://localhost:3000/checkout",
                },
                headers=headers,
            )
        )
        try:
            deadline = time.monotonic() + 2.0
            while not started.is_set():
                assert time.monotonic() < deadline, "AuditBundleGenerator.generate did not start"
                await asyncio.sleep(0.01)

            assert not bundle_task.done(), (
                "POST /api/audit-bundle blocked the event loop instead of offloading to a thread"
            )
            health_resp = await client.get("/api/health")
            assert health_resp.status_code == 200
            assert health_resp.json()["status"] == "ok"
            assert not bundle_task.done()
        finally:
            release.set()

        bundle_resp = await bundle_task
        assert bundle_resp.status_code == 200
        assert bundle_resp.json()["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
        assert unblocked_by_concurrent_request is True


async def test_audit_bundle_persists_scope_serials_and_handles_legacy_bundles(
    tmp_path: Path,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    devices = await fleet.list_devices()
    url = "http://localhost:3000/checkout"
    results = await fleet.web_sync_and_inspect(None, url)
    inspections = {r.serial: r for r in results}

    gen = AuditBundleGenerator(output_root=tmp_path)

    # Invalid serials must be rejected via validate_serial
    with pytest.raises(ValueError, match="Invalid device serial"):
        gen.generate(
            devices,
            inspections,
            target_url=url,
            scope="all",
            sheet_mode="single",
            serials=["../bad;serial"],
        )

    # Non-empty serials are normalized, deduplicated, and written to audit-bundle.json
    filtered = gen.generate(
        [d for d in devices if d.serial in {"mock-ios-01", "mock-android-02"}],
        inspections,
        target_url=url,
        scope="all",
        sheet_mode="per_device",
        serials=["mock-ios-01", "", "mock-ios-01", "mock-android-02"],
        bundle_id="bundle-filtered",
    )
    filtered_json = json.loads(Path(filtered["json_path"]).read_text(encoding="utf-8"))
    assert filtered_json["schema"] == "devicelab.audit_bundle.v1"
    assert filtered_json["scope"] == "all"
    assert filtered_json["serials"] == ["mock-ios-01", "mock-android-02"]

    # Legacy bundle on disk without scope or serials keys
    legacy_dir = tmp_path / "bundle-legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_payload = {
        "schema": "devicelab.audit_bundle.v1",
        "generatedAt": "2025-01-01T00:00:00+00:00",
        "targetUrl": url,
        "route": "/checkout",
        "sheetMode": "single",
        "contactSheetFiles": [],
        "devices": [],
    }
    (legacy_dir / "audit-bundle.json").write_text(
        json.dumps(legacy_payload, indent=2), encoding="utf-8"
    )
    (legacy_dir / "fix-plan.md").write_text("# Legacy Report\n", encoding="utf-8")

    items = gen.list_bundles()
    by_id = {item["bundle_id"]: item for item in items}

    assert by_id["bundle-filtered"]["scope"] == "all"
    assert by_id["bundle-filtered"]["serials"] == ["mock-ios-01", "mock-android-02"]
    assert by_id["bundle-filtered"]["bundle_dir"] == str((tmp_path / "bundle-filtered").resolve())

    assert by_id["bundle-legacy"]["scope"] == "issues"
    assert by_id["bundle-legacy"]["serials"] is None
    assert by_id["bundle-legacy"]["bundle_dir"] == str(legacy_dir.resolve())
    assert by_id["bundle-legacy"]["contactSheetFiles"] == []
