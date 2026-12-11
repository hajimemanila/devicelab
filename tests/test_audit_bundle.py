"""Tests for 3-artifact Audit Bundle generation (PNG contact sheet, JSON v1, MD)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from backend.api_server import create_app
from backend.core.audit_bundle import (
    DEFAULT_MAX_AUDIT_BUNDLES,
    DEFAULT_MAX_AUDIT_BYTES,
    AuditBundleGenerator,
    _directory_size_bytes,
    _format_tile_meta_lines,
    _load_font,
)
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.runtime import create_fleet_runtime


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


def test_audit_bundle_generator_validates_retention_parameters(tmp_path: Path) -> None:
    for bad_int in (0, -1, True, False, "5"):
        with pytest.raises(ValueError, match="max_bundles"):
            AuditBundleGenerator(output_root=tmp_path, max_bundles=bad_int)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="max_total_bytes"):
            AuditBundleGenerator(output_root=tmp_path, max_total_bytes=bad_int)  # type: ignore[arg-type]

    for bad_age in (0, -10, True, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="max_age_sec"):
            AuditBundleGenerator(output_root=tmp_path, max_age_sec=bad_age)  # type: ignore[arg-type]


async def test_audit_bundle_evicts_oldest_over_max_bundles_and_preserves_non_bundles(
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "bundles"
    output_dir.mkdir()
    outside_dir = tmp_path / "outside-target"
    outside_dir.mkdir()
    sentinel = outside_dir / "keep.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")
    (outside_dir / "audit-bundle.json").write_text(
        json.dumps({"generatedAt": "2020-01-01T00:00:00+00:00"}),
        encoding="utf-8",
    )

    # Non-bundle file, non-bundle directory, and symlink pointing outside output_root
    non_bundle_file = output_dir / "notes.txt"
    non_bundle_file.write_text("keep", encoding="utf-8")
    non_bundle_dir = output_dir / "scratch"
    non_bundle_dir.mkdir()
    (non_bundle_dir / "readme.txt").write_text("keep", encoding="utf-8")
    symlink_dir = output_dir / "bundle-symlink"
    symlink_dir.symlink_to(outside_dir, target_is_directory=True)

    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"
    devices = await fleet.list_devices()
    inspections = {r.serial: r for r in await fleet.web_sync_and_inspect(None, url)}

    gen = AuditBundleGenerator(output_root=output_dir, max_bundles=3, max_total_bytes=None)
    created_ids: list[str] = []
    for idx in range(5):
        bundle = gen.generate(
            devices,
            inspections,
            target_url=url,
            scope="issues",
            sheet_mode="single",
            bundle_id=f"bundle-0{idx}",
        )
        created_ids.append(bundle["bundle_id"])
        time.sleep(0.01)

    remaining_ids = [item["bundle_id"] for item in gen.list_bundles(limit=20)]
    assert remaining_ids == list(reversed(created_ids[-3:]))
    assert not (output_dir / "bundle-00").exists()
    assert not (output_dir / "bundle-01").exists()
    assert non_bundle_file.is_file()
    assert (non_bundle_dir / "readme.txt").is_file()
    assert symlink_dir.is_symlink()
    assert sentinel.is_file()


async def test_audit_bundle_enforces_max_total_bytes_and_preserves_newest(tmp_path: Path) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"
    devices = await fleet.list_devices()
    inspections = {r.serial: r for r in await fleet.web_sync_and_inspect(None, url)}

    # Measure one bundle size first
    probe_gen = AuditBundleGenerator(output_root=tmp_path / "probe", max_bundles=10)
    probe = probe_gen.generate(
        devices, inspections, target_url=url, scope="issues", sheet_mode="single", bundle_id="probe"
    )
    single_size = _directory_size_bytes(Path(probe["bundle_dir"]))
    assert single_size > 0

    quota_dir = tmp_path / "quota"
    quota_bytes = single_size * 2 + 1024
    gen = AuditBundleGenerator(output_root=quota_dir, max_bundles=50, max_total_bytes=quota_bytes)

    created_ids: list[str] = []
    for idx in range(4):
        bundle = gen.generate(
            devices,
            inspections,
            target_url=url,
            scope="issues",
            sheet_mode="single",
            bundle_id=f"quota-0{idx}",
        )
        created_ids.append(bundle["bundle_id"])
        time.sleep(0.01)

    remaining = gen.list_bundles(limit=20)
    assert [item["bundle_id"] for item in remaining] == ["quota-03", "quota-02"]
    total_bytes = sum(_directory_size_bytes(Path(item["bundle_dir"])) for item in remaining)
    assert total_bytes <= quota_bytes

    # Even when max_total_bytes is smaller than a single bundle, the newly generated one survives
    tiny_gen = AuditBundleGenerator(output_root=quota_dir, max_bundles=50, max_total_bytes=1)
    newest = tiny_gen.generate(
        devices,
        inspections,
        target_url=url,
        scope="issues",
        sheet_mode="single",
        bundle_id="quota-newest",
    )
    assert [item["bundle_id"] for item in tiny_gen.list_bundles(limit=20)] == [newest["bundle_id"]]
    assert Path(newest["archive_path"]).is_file()


async def test_audit_bundle_enforces_max_age_sec(tmp_path: Path) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"
    devices = await fleet.list_devices()
    inspections = {r.serial: r for r in await fleet.web_sync_and_inspect(None, url)}

    old_dir = tmp_path / "bundle-expired"
    old_dir.mkdir()
    expired_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    (old_dir / "audit-bundle.json").write_text(
        json.dumps(
            {
                "schema": "devicelab.audit_bundle.v1",
                "generatedAt": expired_ts,
                "targetUrl": url,
                "route": "/checkout",
                "scope": "issues",
                "sheetMode": "single",
                "contactSheetFiles": [],
                "devices": [],
            }
        ),
        encoding="utf-8",
    )

    gen = AuditBundleGenerator(output_root=tmp_path, max_bundles=50, max_age_sec=60)
    fresh = gen.generate(
        devices,
        inspections,
        target_url=url,
        scope="issues",
        sheet_mode="single",
        bundle_id="bundle-fresh",
    )
    assert not old_dir.exists()
    assert [item["bundle_id"] for item in gen.list_bundles(limit=20)] == [fresh["bundle_id"]]


def test_create_fleet_runtime_wires_audit_quota_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEVICELAB_MAX_AUDIT_BUNDLES", raising=False)
    monkeypatch.delenv("DEVICELAB_MAX_AUDIT_BYTES", raising=False)
    default_rt = create_fleet_runtime(driver_mode="mock", output_dir=tmp_path)
    assert default_rt.bundle_gen.max_bundles == DEFAULT_MAX_AUDIT_BUNDLES
    assert default_rt.bundle_gen.max_total_bytes == DEFAULT_MAX_AUDIT_BYTES

    monkeypatch.setenv("DEVICELAB_MAX_AUDIT_BUNDLES", "7")
    monkeypatch.setenv("DEVICELAB_MAX_AUDIT_BYTES", "1048576")
    custom_rt = create_fleet_runtime(driver_mode="mock", output_dir=tmp_path)
    assert custom_rt.bundle_gen.max_bundles == 7
    assert custom_rt.bundle_gen.max_total_bytes == 1048576

    monkeypatch.setenv("DEVICELAB_MAX_AUDIT_BUNDLES", "0")
    with pytest.raises(ValueError, match="DEVICELAB_MAX_AUDIT_BUNDLES"):
        create_fleet_runtime(driver_mode="mock", output_dir=tmp_path)

    monkeypatch.setenv("DEVICELAB_MAX_AUDIT_BUNDLES", "5")
    monkeypatch.setenv("DEVICELAB_MAX_AUDIT_BYTES", "not-a-number")
    with pytest.raises(ValueError, match="DEVICELAB_MAX_AUDIT_BYTES"):
        create_fleet_runtime(driver_mode="mock", output_dir=tmp_path)


async def test_api_audit_bundle_enforces_max_bundles_and_returns_404_for_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_MAX_AUDIT_BUNDLES", "3")
    token = "audit-quota-http-token"
    app = create_app(driver_mode="mock", api_token=token, output_dir=tmp_path)
    headers = {"Authorization": f"Bearer {token}"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bundle_ids: list[str] = []
        for _ in range(5):
            resp = await client.post(
                "/api/audit-bundle",
                json={
                    "url": "http://localhost:3000/checkout",
                    "scope": "issues",
                    "sheet_mode": "single",
                },
                headers=headers,
            )
            assert resp.status_code == 200
            bundle_ids.append(resp.json()["bundle_id"])
            await asyncio.sleep(0.01)

        persisted_dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
        assert len(persisted_dirs) == 3

        list_resp = await client.get("/api/audit-bundles?limit=20")
        assert list_resp.status_code == 200
        listed_ids = [item["bundle_id"] for item in list_resp.json()]
        assert listed_ids == list(reversed(bundle_ids[-3:]))

        evicted_id = bundle_ids[0]
        archive_404 = await client.get(f"/api/audit-bundle/{evicted_id}/archive")
        assert archive_404.status_code == 404
        file_404 = await client.get(f"/api/audit-bundle/{evicted_id}/file/audit-bundle.json")
        assert file_404.status_code == 404

        newest_id = bundle_ids[-1]
        archive_200 = await client.get(f"/api/audit-bundle/{newest_id}/archive")
        assert archive_200.status_code == 200
