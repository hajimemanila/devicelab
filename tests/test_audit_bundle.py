"""Tests for 3-artifact Audit Bundle generation (PNG contact sheet, JSON v1, MD)."""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image

from backend.core.audit_bundle import AuditBundleGenerator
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
