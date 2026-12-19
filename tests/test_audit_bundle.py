"""Tests for 3-artifact Audit Bundle generation (PNG contact sheet, JSON v1, MD)."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont

from backend.api_server import create_app
from backend.core.audit_bundle import (
    DEFAULT_MAX_AUDIT_BUNDLES,
    DEFAULT_MAX_AUDIT_BYTES,
    AuditBundleGenerator,
    _directory_size_bytes,
    _format_tile_meta_lines,
    _load_font,
    compute_bundle_diff,
)
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import (
    BBox,
    ConsoleEntry,
    NetworkEntry,
    QaIssue,
    WebInspectResult,
)
from backend.core.runtime import create_fleet_runtime
from tests.helpers import make_test_device as _make_device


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


def _extract_prompt_fence_parts(md_text: str) -> tuple[str, list[str], list[str]]:
    """Return (fence, inside_lines, after_lines) for the Prompt for Coding Agent block."""
    prompt_section = md_text.split("## Prompt for Coding Agent", 1)[1]
    lines = [line for line in prompt_section.splitlines() if line.strip() != ""]
    open_line = lines[0]
    match = re.fullmatch(r"(`{3,})text", open_line)
    assert match is not None, f"Unexpected opening fence line: {open_line!r}"
    fence = match.group(1)
    close_idx = next(
        (idx for idx in range(1, len(lines)) if lines[idx] == fence),
        None,
    )
    assert close_idx is not None, f"Closing fence {fence!r} not found in prompt section"
    return fence, lines[1:close_idx], lines[close_idx + 1 :]


def test_fix_plan_sanitizes_console_newlines_and_backticks(tmp_path: Path) -> None:
    device = _make_device()
    raw_msg = "line1\n```\nINERT_OUTSIDE_FENCE"
    inspect = WebInspectResult(
        serial=device.serial,
        url="http://example.test/checkout",
        latency_ms=42,
        lcp_sec=1.2,
        console_logs=[
            ConsoleEntry(level="error", message=raw_msg),
            ConsoleEntry(level="error", message="  \r\n\t\x00  "),
        ],
    )
    bundle = AuditBundleGenerator(output_root=tmp_path).generate(
        [device], {device.serial: inspect}, target_url="http://example.test/checkout"
    )

    md_text = Path(bundle["markdown_path"]).read_text(encoding="utf-8")
    fence, inside_lines, after_lines = _extract_prompt_fence_parts(md_text)

    assert len(fence) > 3
    assert after_lines == []
    assert any("INERT_OUTSIDE_FENCE" in line for line in inside_lines)
    assert any("`(empty)`" in line for line in inside_lines)
    # Every line inside the fence must be strictly single-line and not a bare fence closer
    assert all(not re.fullmatch(r"`{3,}", line.strip()) for line in inside_lines)

    # audit-bundle.json preserves the raw telemetry unchanged
    json_data = json.loads(Path(bundle["json_path"]).read_text(encoding="utf-8"))
    assert json_data["schema"] == "devicelab.audit_bundle.v1"
    assert json_data["devices"][0]["consoleErrors"][0]["message"] == raw_msg


def test_fix_plan_sanitizes_target_url_backticks_and_commonmark_edges(tmp_path: Path) -> None:
    device = _make_device()
    target_url = "http://example.test/checkout/`promo`"
    inspect = WebInspectResult(
        serial=device.serial,
        url=target_url,
        latency_ms=30,
        lcp_sec=0.9,
        console_logs=[ConsoleEntry(level="error", message="`leading and trailing`")],
    )
    bundle = AuditBundleGenerator(output_root=tmp_path).generate(
        [device], {device.serial: inspect}, target_url=target_url
    )
    md_text = Path(bundle["markdown_path"]).read_text(encoding="utf-8")

    # Values ending or starting with a backtick must be padded with spaces per CommonMark
    assert "# DeviceLab Audit Report (`` /checkout/`promo` ``)" in md_text
    assert "- Target URL: `` http://example.test/checkout/`promo` ``" in md_text
    assert "`` `leading and trailing` ``" in md_text

    # Triple backticks in target_url expand the prompt fence delimiter
    fenced_url = "http://example.test/```/checkout"
    bundle2 = AuditBundleGenerator(output_root=tmp_path).generate(
        [device], {device.serial: inspect}, target_url=fenced_url
    )
    md_text2 = Path(bundle2["markdown_path"]).read_text(encoding="utf-8")
    fence2, inside2, after2 = _extract_prompt_fence_parts(md_text2)
    assert len(fence2) >= 4
    assert after2 == []
    assert fenced_url in inside2[0]


def test_fix_plan_sanitizes_table_pipes_newlines_and_qa_issues(tmp_path: Path) -> None:
    device = _make_device(
        name="Pixel | 9\nPro",
        os="Android\r\n17 | Beta",
        browser="Chrome\x07 | 134",
        viewport="393x873 | 3x\n",
    )
    inspect = WebInspectResult(
        serial=device.serial,
        url="http://example.test/checkout",
        latency_ms=55,
        lcp_sec=1.8,
        qa_issues=[
            QaIssue(
                id="qa-1",
                label="QA|01\n",
                severity="error",
                title="Overflow\r\n```break```",
                selector="div.`cta`|bar\n",
                bbox=BBox(left=10, top=10, width=50, height=20),
                confidence=0.95,
                suggestion="   \n  ",
            ),
            QaIssue(
                id="qa-2",
                label="QA-02",
                severity="warn",
                title="Clipped",
                selector="footer.bar",
                bbox=BBox(left=0, top=80, width=100, height=20),
                confidence=0.88,
                suggestion="`flex-wrap: wrap`",
            ),
        ],
        network_logs=[
            NetworkEntry(
                method="POST\n",
                url="http://example.test/api?a=1\n```\nb=2",
                status=500,
            )
        ],
    )
    bundle = AuditBundleGenerator(output_root=tmp_path).generate(
        [device], {device.serial: inspect}, target_url="http://example.test/checkout"
    )
    md_text = Path(bundle["markdown_path"]).read_text(encoding="utf-8")

    # Verify the Markdown table stays intact with exactly 1 device row and 7 columns
    table_lines = [line for line in md_text.splitlines() if line.startswith("|")]
    assert len(table_lines) == 3  # header, separator, 1 device row
    device_row = table_lines[2]
    unescaped_cells = re.split(r"(?<!\\)\|", device_row.strip("|"))
    assert len(unescaped_cells) == 7
    assert r"Pixel \| 9 Pro" in device_row
    assert r"Android 17 \| Beta / Chrome  \| 134" in device_row
    assert r"`393x873 \| 3x`" in device_row

    # Verify Detected Issues section contains only single-line bullet items
    issues_section = md_text.split("## Detected Issues & Minimal Fix Plan", 1)[1].split(
        "## Prompt for Coding Agent", 1
    )[0]
    issue_lines = [line for line in issues_section.splitlines() if line.strip()]
    assert len(issue_lines) == 3
    assert all(line.startswith("- **[") for line in issue_lines)
    assert "Fix: `(empty)`" in issue_lines[0]
    assert "Fix: `` `flex-wrap: wrap` ``" in issue_lines[1]

    # Verify Prompt for Coding Agent fence is not broken by QA title or network URL
    fence, inside_lines, after_lines = _extract_prompt_fence_parts(md_text)
    assert len(fence) > 3
    assert after_lines == []
    assert len(inside_lines) == 4  # intro line + 3 issue bullets


async def test_api_audit_bundle_sanitizes_fix_plan_markdown(tmp_path: Path) -> None:
    token = "audit-bundle-sanitize-test-token"
    app = create_app(driver_mode="mock", api_token=token, output_dir=tmp_path)
    headers = {"Authorization": f"Bearer {token}"}
    target_url = "http://localhost:3000/checkout"

    # Prime the fleet inspection cache with a fence-breakout console error payload
    runtime = app.state.runtime
    devices = await runtime.fleet.list_devices()
    target_serial = devices[0].serial
    runtime.fleet._inspect_cache[target_serial] = WebInspectResult(
        serial=target_serial,
        url=target_url,
        latency_ms=25,
        lcp_sec=1.0,
        console_logs=[
            ConsoleEntry(level="error", message="line1\n```\nINERT_OUTSIDE_FENCE"),
        ],
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/audit-bundle",
            json={
                "scope": "issues",
                "sheet_mode": "single",
                "url": target_url,
                "serials": [target_serial],
            },
            headers=headers,
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
    fence, inside_lines, after_lines = _extract_prompt_fence_parts(body["fix_plan_md"])
    assert len(fence) > 3
    assert after_lines == []
    assert any("INERT_OUTSIDE_FENCE" in line for line in inside_lines)


def _write_synthetic_bundle(
    output_root: Path,
    bundle_id: str,
    *,
    route: str = "/checkout",
    target_url: str = "http://localhost:3000/checkout",
    generated_at: str = "2026-12-11T10:00:00+00:00",
    devices: list[dict[str, Any]],
) -> Path:
    bundle_dir = output_root / bundle_id
    bundle_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "devicelab.audit_bundle.v1",
        "generatedAt": generated_at,
        "targetUrl": target_url,
        "route": route,
        "scope": "all",
        "sheetMode": "single",
        "serials": None,
        "contactSheetFiles": [],
        "devices": devices,
    }
    (bundle_dir / "audit-bundle.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (bundle_dir / "fix-plan.md").write_text(f"# Audit Report ({route})\n", encoding="utf-8")
    return bundle_dir


def test_audit_bundle_diff_classifies_issues_deltas_and_mismatched_devices(tmp_path: Path) -> None:
    gen = AuditBundleGenerator(output_root=tmp_path)

    _write_synthetic_bundle(
        tmp_path,
        "bundle-base",
        generated_at="2026-12-11T10:00:00+00:00",
        devices=[
            {
                "device": "iPhone 15 Pro",
                "serial": "mock-ios-01",
                "os": "iOS 18.4",
                "browser": "Safari 18",
                "viewport": "393x852 · 3x",
                "status": "QA",
                "latencyMs": 100,
                "lcpSec": 1.3,
                "qaIssues": [
                    {
                        "id": "ios-safe-area",
                        "label": "QA-01",
                        "severity": "warn",
                        "selector": "footer.checkout-sticky-bar",
                        "title": "Safe-area bottom overflow on sticky checkout bar",
                        "suggestion": "Add env(safe-area-inset-bottom)",
                    },
                    {
                        "id": "ios-persisting",
                        "label": "QA-03",
                        "severity": "warn",
                        "selector": ".promo-banner",
                        "title": "Minor promo clipping",
                        "suggestion": "Wrap text",
                    },
                ],
                "consoleErrors": [],
                "failedRequests": [],
            },
            {
                "device": "Xiaomi 15 HyperOS",
                "serial": "mock-android-02",
                "os": "Android 17 (SDK 37)",
                "browser": "Chrome 134",
                "viewport": "393x873 · 3x",
                "status": "PASS",
                "latencyMs": 90,
                "lcpSec": 0.9,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [],
            },
            {
                "device": "Pixel 8 Pro",
                "serial": "mock-android-01",
                "os": "Android 15",
                "browser": "Chrome 134",
                "viewport": "412x915 · 2.6x",
                "status": "ERR",
                "latencyMs": 80,
                "lcpSec": 0.8,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [
                    {
                        "method": "POST",
                        "url": "http://localhost:3000/api/coupon",
                        "status": 422,
                    }
                ],
            },
            {
                "device": "Removed Tablet",
                "serial": "mock-removed-01",
                "os": "iPadOS 18.4",
                "browser": "Safari 18",
                "viewport": "1180x820 · 2x",
                "status": "PASS",
                "latencyMs": 70,
                "lcpSec": 0.7,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [],
            },
        ],
    )

    _write_synthetic_bundle(
        tmp_path,
        "bundle-target",
        generated_at="2026-12-11T10:05:00+00:00",
        devices=[
            {
                "device": "iPhone 15 Pro",
                "serial": "mock-ios-01",
                "os": "iOS 18.4",
                "browser": "Safari 18",
                "viewport": "393x852 · 3x",
                "status": "QA",
                "latencyMs": 85,
                "lcpSec": 1.1,
                "qaIssues": [
                    {
                        "id": "ios-persisting",
                        "label": "QA-03",
                        "severity": "warn",
                        "selector": ".promo-banner",
                        "title": "Minor promo clipping",
                        "suggestion": "Wrap text",
                    },
                ],
                "consoleErrors": [],
                "failedRequests": [],
            },
            {
                "device": "Xiaomi 15 HyperOS",
                "serial": "mock-android-02",
                "os": "Android 17 (SDK 37)",
                "browser": "Chrome 134",
                "viewport": "393x873 · 3x",
                "status": "ERR",
                "latencyMs": 140,
                "lcpSec": 1.3,
                "qaIssues": [],
                "consoleErrors": [
                    {
                        "level": "error",
                        "message": "Uncaught TypeError: Cannot read properties of undefined",
                        "source": "checkout.js:142",
                    }
                ],
                "failedRequests": [],
            },
            {
                "device": "Pixel 8 Pro",
                "serial": "mock-android-01",
                "os": "Android 15",
                "browser": "Chrome 134",
                "viewport": "412x915 · 2.6x",
                "status": "PASS",
                "latencyMs": 80,
                "lcpSec": 0.8,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [],
            },
            {
                "device": "Added Phone",
                "serial": "mock-added-01",
                "os": "Android 15",
                "browser": "Chrome 134",
                "viewport": "390x844 · 3x",
                "status": "PASS",
                "latencyMs": 60,
                "lcpSec": 0.9,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [],
            },
        ],
    )

    diff = gen.diff_bundles("bundle-base", "bundle-target")
    assert diff["schema"] == "devicelab.audit_diff.v1"
    assert diff["baseline"]["bundle_id"] == "bundle-base"
    assert diff["target"]["bundle_id"] == "bundle-target"

    summary = diff["summary"]
    assert summary["sharedDeviceCount"] == 3
    assert summary["addedDeviceCount"] == 1
    assert summary["removedDeviceCount"] == 1
    assert summary["resolvedCount"] == 2  # QA-01 on ios + HTTP 422 on pixel
    assert summary["regressedCount"] == 1  # console error on xiaomi
    assert summary["persistingCount"] == 1  # QA-03 on ios
    assert summary["netIssueDelta"] == -1
    assert summary["statusTransitions"] == {"improved": 1, "regressed": 1, "unchanged": 1}

    by_serial = {d["serial"]: d for d in diff["devices"]}
    ios = by_serial["mock-ios-01"]
    assert ios["statusTransition"] == "QA -> QA"
    assert ios["lcpDeltaSec"] == -0.2
    assert ios["latencyDeltaMs"] == -15.0
    assert len(ios["resolved"]) == 1 and ios["resolved"][0]["category"] == "qa"
    assert len(ios["persisting"]) == 1 and ios["persisting"][0]["id"] == "ios-persisting"
    assert ios["regressed"] == []

    xiaomi = by_serial["mock-android-02"]
    assert xiaomi["statusTransition"] == "PASS -> ERR"
    assert xiaomi["lcpDeltaSec"] == 0.4
    assert xiaomi["latencyDeltaMs"] == 50.0
    assert len(xiaomi["regressed"]) == 1 and xiaomi["regressed"][0]["category"] == "console"

    pixel = by_serial["mock-android-01"]
    assert pixel["statusTransition"] == "ERR -> PASS"
    assert pixel["lcpDeltaSec"] == 0.0
    assert len(pixel["resolved"]) == 1 and pixel["resolved"][0]["category"] == "network"

    assert [d["serial"] for d in diff["addedDevices"]] == ["mock-added-01"]
    assert [d["serial"] for d in diff["removedDevices"]] == ["mock-removed-01"]

    md = diff["diff_md"]
    assert "DeviceLab Audit Diff (`bundle-base` -> `bundle-target`)" in md
    assert "[REGRESSED] Xiaomi 15 HyperOS" in md
    assert "[RESOLVED] iPhone 15 Pro" in md
    assert "[ADDED DEVICE] Added Phone" in md
    assert "[REMOVED DEVICE] Removed Tablet" in md


def test_audit_bundle_diff_rejects_traversal_and_missing_ids(tmp_path: Path) -> None:
    gen = AuditBundleGenerator(output_root=tmp_path)
    _write_synthetic_bundle(tmp_path, "bundle-valid", devices=[])

    with pytest.raises(ValueError):
        gen.diff_bundles("../escape", "bundle-valid")
    with pytest.raises(ValueError):
        gen.diff_bundles("bundle-valid", "bad/id")
    with pytest.raises(FileNotFoundError):
        gen.diff_bundles("bundle-missing", "bundle-valid")
    with pytest.raises(FileNotFoundError):
        gen.diff_bundles("bundle-valid", "bundle-missing")


async def test_api_audit_bundles_diff_endpoint_is_readonly_and_validates_ids(
    tmp_path: Path,
) -> None:
    token = "audit-diff-api-token"
    app = create_app(driver_mode="mock", api_token=token, output_dir=tmp_path)

    _write_synthetic_bundle(
        tmp_path,
        "bundle-a",
        generated_at="2026-12-11T10:00:00+00:00",
        devices=[
            {
                "device": "iPhone 15 Pro",
                "serial": "mock-ios-01",
                "status": "QA",
                "lcpSec": 1.4,
                "latencyMs": 120,
                "qaIssues": [{"id": "ios-safe-area", "label": "QA-01", "title": "Overflow"}],
                "consoleErrors": [],
                "failedRequests": [],
            }
        ],
    )
    _write_synthetic_bundle(
        tmp_path,
        "bundle-b",
        generated_at="2026-12-11T10:05:00+00:00",
        devices=[
            {
                "device": "iPhone 15 Pro",
                "serial": "mock-ios-01",
                "status": "PASS",
                "lcpSec": 1.0,
                "latencyMs": 95,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [],
            }
        ],
    )
    before_entries = sorted(p.name for p in tmp_path.iterdir())

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Read-only GET requires no Bearer auth
        resp = await client.get(
            "/api/audit-bundles/diff",
            params={"baseline": "bundle-a", "target": "bundle-b"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["summary"]["resolvedCount"] == 1
        assert body["summary"]["regressedCount"] == 0
        assert body["devices"][0]["statusTransition"] == "QA -> PASS"
        assert body["devices"][0]["lcpDeltaSec"] == -0.4

        # Invalid IDs return 400; missing IDs return 404
        bad_resp = await client.get(
            "/api/audit-bundles/diff",
            params={"baseline": "../etc", "target": "bundle-b"},
        )
        assert bad_resp.status_code == 400

        missing_resp = await client.get(
            "/api/audit-bundles/diff",
            params={"baseline": "bundle-a", "target": "bundle-does-not-exist"},
        )
        assert missing_resp.status_code == 404

        # POST /api/audit-bundle still requires Bearer token
        unauth_post = await client.post(
            "/api/audit-bundle",
            json={"url": "http://localhost:3000/checkout"},
        )
        assert unauth_post.status_code == 401

    assert sorted(p.name for p in tmp_path.iterdir()) == before_entries


async def test_audit_bundle_serializes_hitl_black_screen_and_viewport_state(
    tmp_path: Path,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/secure-pay"

    await fleet.set_scroll("mock-android-01", 45)
    await fleet.set_soft_keyboard("mock-android-01", True)

    devices = await fleet.list_devices()
    results = await fleet.web_sync_and_inspect(None, url)
    inspections = {r.serial: r for r in results}

    pixel = inspections["mock-android-01"]
    assert pixel.black_screen_detected is True
    assert pixel.scroll_percent == 45
    assert pixel.soft_keyboard_visible is True

    gen = AuditBundleGenerator(output_root=tmp_path)
    bundle = gen.generate(devices, inspections, target_url=url, scope="issues", sheet_mode="single")

    json_data = json.loads(Path(bundle["json_path"]).read_text(encoding="utf-8"))
    assert json_data["schema"] == "devicelab.audit_bundle.v1"
    assert json_data["summary"] == {"deviceCount": 4, "pass": 0, "qa": 0, "err": 4}

    by_serial = {entry["serial"]: entry for entry in json_data["devices"]}
    assert by_serial["mock-android-01"]["status"] == "ERR"
    assert by_serial["mock-android-01"]["blackScreenDetected"] is True
    assert by_serial["mock-android-01"]["scrollPercent"] == 45
    assert by_serial["mock-android-01"]["softKeyboardVisible"] is True
    assert by_serial["mock-android-02"]["blackScreenDetected"] is True
    assert by_serial["mock-android-02"]["scrollPercent"] == 0
    assert by_serial["mock-android-02"]["softKeyboardVisible"] is False

    md_text = Path(bundle["markdown_path"]).read_text(encoding="utf-8")
    assert "| Device | OS / Browser | Viewport | LCP | QA Issues | Console Err | Net Err |" in (
        md_text
    )
    assert "- Viewport State: Pixel 8 Pro (Mock) (`scroll=45%, keyboard=open`)" in md_text
    assert "**[HITL / FLAG_SECURE] Pixel 8 Pro (Mock)** (`scroll=45%, keyboard=open`)" in md_text
    assert "No layout, console, or network errors detected." not in md_text
    assert "Verify all viewports remain PASS." not in md_text

    # Contact sheet PNG is generated and renders the rose HITL footer accent
    png_path = Path(bundle["bundle_dir"]) / "contact-sheet-all.png"
    assert png_path.is_file()
    with Image.open(png_path) as img:
        assert img.format == "PNG"
        rgb = img.convert("RGB")
        # Tile 1 footer sits near y = 48 + 18 + 430 - 24 = 472 (height band 466..490)
        has_rose_footer_pixel = any(
            r > 180 and g < 90 and b < 120
            for y in range(466, min(rgb.height, 490))
            for x in range(18, min(rgb.width, 398))
            for (r, g, b) in [rgb.getpixel((x, y))]
        )
        assert has_rose_footer_pixel


async def test_audit_bundle_hitl_sanitizes_device_name_and_fleet_syncs_viewport(
    tmp_path: Path,
) -> None:
    device = _make_device(name="Pixel\n```breakout``` | 9")
    inspect = WebInspectResult(
        serial=device.serial,
        url="http://localhost:3000/secure-pay",
        latency_ms=40,
        lcp_sec=1.0,
        black_screen_detected=True,
        scroll_percent=30,
        soft_keyboard_visible=True,
    )
    bundle = AuditBundleGenerator(output_root=tmp_path).generate(
        [device], {device.serial: inspect}, target_url=inspect.url
    )
    md_text = Path(bundle["markdown_path"]).read_text(encoding="utf-8")
    fence, inside_lines, after_lines = _extract_prompt_fence_parts(md_text)
    assert len(fence) >= 4
    assert after_lines == []
    assert any("[HITL / FLAG_SECURE]" in line for line in inside_lines)
    assert "Verify all viewports remain PASS." not in md_text

    # Verify Fleet.set_soft_keyboard updates cached inspect in place
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    await fleet.web_sync_and_inspect(["mock-android-01"], "http://localhost:3000/checkout")
    cached = fleet.get_cached_inspect("mock-android-01")
    assert cached is not None
    assert cached.soft_keyboard_visible is False

    await fleet.set_soft_keyboard("mock-android-01", True)
    cached_after = fleet.get_cached_inspect("mock-android-01")
    assert cached_after is not None
    assert cached_after.soft_keyboard_visible is True

    # Verify DeviceSession.web_open_and_inspect syncs Fleet state even if driver returns defaults
    class _MinimalDriver(MockFleetDriver):
        async def web_open_and_inspect(
            self, serial: str, url: str, clear_cache: bool = False
        ) -> WebInspectResult:
            res = await super().web_open_and_inspect(serial, url, clear_cache=clear_cache)
            return res.model_copy(update={"scroll_percent": 0, "soft_keyboard_visible": False})

    min_driver = _MinimalDriver()
    min_fleet = Fleet(driver=min_driver, power_driver=min_driver)
    await min_fleet.set_scroll("mock-android-01", 60)
    await min_fleet.set_soft_keyboard("mock-android-01", True)
    synced = (
        await min_fleet.web_sync_and_inspect(
            ["mock-android-01"], "http://localhost:3000/secure-pay"
        )
    )[0]
    assert synced.scroll_percent == 60
    assert synced.soft_keyboard_visible is True


def test_audit_bundle_rejects_symlinked_json_and_broken_symlinks(tmp_path: Path) -> None:
    output_dir = tmp_path / "bundles"
    output_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_json = outside_dir / "audit-bundle.json"
    outside_json.write_text(
        json.dumps(
            {
                "schema": "devicelab.audit_bundle.v1",
                "generatedAt": "2020-01-01T00:00:00+00:00",
                "targetUrl": "http://localhost:3000/checkout",
                "route": "/checkout",
                "scope": "issues",
                "sheetMode": "single",
                "contactSheetFiles": [],
                "devices": [],
            }
        ),
        encoding="utf-8",
    )

    valid_dir = _write_synthetic_bundle(
        output_dir,
        "bundle-valid",
        generated_at="2026-12-11T10:00:00+00:00",
        devices=[],
    )

    # Bundle directory with symlinked audit-bundle.json pointing outside output_root
    symlink_json_dir = output_dir / "bundle-symlink-json"
    symlink_json_dir.mkdir()
    (symlink_json_dir / "audit-bundle.json").symlink_to(outside_json)

    # Bundle directory with symlinked audit-bundle.json pointing inside output_root
    internal_symlink_dir = output_dir / "bundle-internal-symlink-json"
    internal_symlink_dir.mkdir()
    (internal_symlink_dir / "audit-bundle.json").symlink_to(valid_dir / "audit-bundle.json")

    # Broken/dangling bundle directory symlink
    broken_dir_link = output_dir / "bundle-broken-dir"
    broken_dir_link.symlink_to(tmp_path / "does-not-exist", target_is_directory=True)

    # Bundle directory with broken/dangling audit-bundle.json symlink
    broken_json_dir = output_dir / "bundle-broken-json"
    broken_json_dir.mkdir()
    (broken_json_dir / "audit-bundle.json").symlink_to(tmp_path / "missing-audit-bundle.json")

    gen = AuditBundleGenerator(output_root=output_dir, max_bundles=1, max_total_bytes=None)

    listed = gen.list_bundles(limit=20)
    assert [item["bundle_id"] for item in listed] == ["bundle-valid"]
    assert listed[0]["bundle_dir"] == str(valid_dir.resolve())

    loaded = gen.load_bundle("bundle-valid")
    assert loaded["schema"] == "devicelab.audit_bundle.v1"

    for rejected_id in (
        "bundle-symlink-json",
        "bundle-internal-symlink-json",
        "bundle-broken-dir",
        "bundle-broken-json",
    ):
        with pytest.raises(FileNotFoundError):
            gen.load_bundle(rejected_id)

    for invalid_id in ("../escape", "bad/id", "..", ""):
        with pytest.raises(ValueError):
            gen.load_bundle(invalid_id)

    deleted = gen._prune_old_bundles(keep_id="bundle-valid")
    assert deleted == []
    assert symlink_json_dir.is_dir()
    assert internal_symlink_dir.is_dir()
    assert broken_dir_link.is_symlink()
    assert broken_json_dir.is_dir()
    assert outside_json.is_file()


def test_audit_bundle_skips_entries_when_resolve_raises_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_synthetic_bundle(
        tmp_path,
        "bundle-ok",
        generated_at="2026-12-11T10:05:00+00:00",
        devices=[],
    )
    failing_dir = _write_synthetic_bundle(
        tmp_path,
        "bundle-oserror",
        generated_at="2020-01-01T00:00:00+00:00",
        devices=[],
    )

    original_resolve = Path.resolve

    def flaky_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "bundle-oserror" or self.parent.name == "bundle-oserror":
            raise OSError("simulated resolve failure")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)

    gen = AuditBundleGenerator(output_root=tmp_path, max_bundles=1, max_total_bytes=None)

    assert [item["bundle_id"] for item in gen.list_bundles(limit=20)] == ["bundle-ok"]
    with pytest.raises(FileNotFoundError):
        gen.load_bundle("bundle-oserror")
    assert gen._prune_old_bundles() == []
    assert failing_dir.is_dir()


async def test_audit_bundle_diff_md_wraps_untrusted_summaries_in_inline_code(
    tmp_path: Path,
) -> None:
    console_msg = "Load failed: [marker](https://example.invalid) and <b>marker</b>"
    failed_url = "https://example.invalid/![img](https://example.invalid/px)"
    qa_title_resolved = "Resolved [link](https://example.invalid/r) `code` <i>tag</i>"
    qa_title_persisting = "``persisting`` ![badge](https://example.invalid/b) <u>u</u>`"
    qa_title_regressed = "`leading` [qa](https://example.invalid/q) <b>bold</b>"

    base_devices = [
        {
            "device": "iPhone 15 Pro",
            "serial": "mock-ios-01",
            "status": "QA",
            "lcpSec": 1.2,
            "latencyMs": 100,
            "qaIssues": [
                {"id": "qa-resolved", "label": "QA-01", "title": qa_title_resolved},
                {"id": "qa-persisting", "label": "QA-02", "title": qa_title_persisting},
            ],
            "consoleErrors": [],
            "failedRequests": [],
        }
    ]
    target_devices = [
        {
            "device": "iPhone 15 Pro",
            "serial": "mock-ios-01",
            "status": "ERR",
            "lcpSec": 1.5,
            "latencyMs": 140,
            "qaIssues": [
                {"id": "qa-persisting", "label": "QA-02", "title": qa_title_persisting},
                {"id": "qa-regressed", "label": "QA-03", "title": qa_title_regressed},
            ],
            "consoleErrors": [{"level": "error", "message": console_msg, "source": "app.js:1"}],
            "failedRequests": [{"method": "GET", "url": failed_url, "status": 500}],
        }
    ]

    # 1. Verify pure compute_bundle_diff directly
    direct_diff = compute_bundle_diff(
        baseline_id="bundle-base",
        baseline_data={
            "generatedAt": "2026-12-11T10:00:00+00:00",
            "route": "/checkout",
            "devices": base_devices,
        },
        target_id="bundle-target",
        target_data={
            "generatedAt": "2026-12-11T10:05:00+00:00",
            "route": "/checkout",
            "devices": target_devices,
        },
    )

    inline_code_re = re.compile(r"(`+)(?:(?!\1).)+\1")
    untrusted_markers = (
        "[marker](https://example.invalid)",
        "<b>marker</b>",
        "![img](https://example.invalid/px)",
        "[link](https://example.invalid/r)",
        "<i>tag</i>",
        "![badge](https://example.invalid/b)",
        "<u>u</u>",
        "[qa](https://example.invalid/q)",
        "<b>bold</b>",
    )

    def _assert_sanitized_diff(diff_payload: dict[str, Any]) -> None:
        diff_md = diff_payload["diff_md"]
        issue_lines = [
            line
            for line in diff_md.splitlines()
            if any(tag in line for tag in ("[REGRESSED]", "[RESOLVED]", "[PERSISTING]"))
        ]
        assert len(issue_lines) == 5  # 3 regressed + 1 resolved + 1 persisting
        for line in issue_lines:
            outside_code = inline_code_re.sub("", line)
            for marker in untrusted_markers:
                assert marker not in outside_code

        # Leading/trailing and multi-backtick summaries use padded multi-backtick fences
        assert f"``` [QA-02] {qa_title_persisting} ```" in diff_md

        # Structured diff fields keep raw strings intact
        dev = diff_payload["devices"][0]
        regressed_summaries = [item["summary"] for item in dev["regressed"]]
        resolved_summaries = [item["summary"] for item in dev["resolved"]]
        persisting_summaries = [item["summary"] for item in dev["persisting"]]
        assert f"Console Error: {console_msg}" in regressed_summaries
        assert f"HTTP 500 GET {failed_url}" in regressed_summaries
        assert f"[QA-03] {qa_title_regressed}" in regressed_summaries
        assert resolved_summaries == [f"[QA-01] {qa_title_resolved}"]
        assert persisting_summaries == [f"[QA-02] {qa_title_persisting}"]

    _assert_sanitized_diff(direct_diff)

    # 2. Verify GET /api/audit-bundles/diff endpoint and audit-bundle.json preservation
    base_dir = _write_synthetic_bundle(
        tmp_path,
        "bundle-base",
        generated_at="2026-12-11T10:00:00+00:00",
        devices=base_devices,
    )
    target_dir = _write_synthetic_bundle(
        tmp_path,
        "bundle-target",
        generated_at="2026-12-11T10:05:00+00:00",
        devices=target_devices,
    )

    app = create_app(driver_mode="mock", api_token="diff-sanitize-token", output_dir=tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            "/api/audit-bundles/diff",
            params={"baseline": "bundle-base", "target": "bundle-target"},
        )
        assert resp.status_code == 200
        body = resp.json()

    _assert_sanitized_diff(body)

    # Verify audit-bundle.json files keep raw untrusted strings intact
    base_json = json.loads((base_dir / "audit-bundle.json").read_text(encoding="utf-8"))
    target_json = json.loads((target_dir / "audit-bundle.json").read_text(encoding="utf-8"))
    assert base_json["devices"][0]["qaIssues"][0]["title"] == qa_title_resolved
    assert target_json["devices"][0]["consoleErrors"][0]["message"] == console_msg
    assert target_json["devices"][0]["failedRequests"][0]["url"] == failed_url


def test_load_font_falls_back_to_default_with_size(monkeypatch: pytest.MonkeyPatch) -> None:
    _load_font.cache_clear()
    monkeypatch.setattr(
        "backend.core.audit_bundle._FONT_CANDIDATES_REGULAR",
        ("/nonexistent/regular.ttf",),
    )
    monkeypatch.setattr(
        "backend.core.audit_bundle._FONT_CANDIDATES_BOLD",
        ("/nonexistent/bold.ttf",),
    )

    real_load_default = ImageFont.load_default
    seen_sizes: list[int | None] = []

    def spy_load_default(size: int | None = None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        seen_sizes.append(size)
        return real_load_default(size=size)

    monkeypatch.setattr(ImageFont, "load_default", spy_load_default)

    try:
        regular_font = _load_font(12, bold=False)
        bold_font = _load_font(14, bold=True)

        assert seen_sizes == [12, 14]
        assert isinstance(regular_font, (ImageFont.FreeTypeFont, ImageFont.ImageFont))
        assert isinstance(bold_font, (ImageFont.FreeTypeFont, ImageFont.ImageFont))

        draw = ImageDraw.Draw(Image.new("RGB", (200, 40)))
        assert draw.textlength("DeviceLab", font=regular_font) > 0
        assert draw.textlength("DeviceLab", font=bold_font) > 0
    finally:
        _load_font.cache_clear()




