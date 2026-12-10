"""Contract tests for FastMCP tools and tag filtering using MockFleetDriver."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator
from backend.mcp_server import create_mcp_server


def _build_mcp(tmp_path: Path, include_tags: set[str] | None = None):
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(output_root=tmp_path)
    return create_mcp_server(fleet, orchestrator, bundle_gen, include_tags=include_tags)


async def test_mcp_tag_filtering(tmp_path: Path) -> None:
    qa_only = _build_mcp(tmp_path, include_tags={"qa"})
    qa_names = {t.name for t in await qa_only.list_tools()}
    assert qa_names == {
        "list_devices",
        "web_sync_and_inspect",
        "run_visual_qa",
        "export_audit_bundle",
    }

    full = _build_mcp(tmp_path, include_tags=None)
    full_names = {t.name for t in await full.list_tools()}
    assert len(full_names) == 10


async def test_mcp_tools_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = _build_mcp(tmp_path)

    _, devices = await mcp.call_tool("list_devices", {})
    assert len(devices["result"]) == 4

    _, inspect = await mcp.call_tool(
        "web_sync_and_inspect",
        {"serials": ["mock-ios-01"], "url": "http://localhost:3000/checkout"},
    )
    assert inspect["result"][0]["qa_issues"][0]["label"] == "QA-01"

    _, vqa = await mcp.call_tool(
        "run_visual_qa",
        {"serials": ["mock-android-02"], "url": "http://localhost:3000/checkout"},
    )
    assert vqa["mock-android-02"][0]["id"] == "android-horizontal-overflow"

    _, bundle = await mcp.call_tool(
        "export_audit_bundle",
        {"scope": "issues", "sheet_mode": "single", "url": "http://localhost:3000/checkout"},
    )
    assert bundle["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
    assert bundle["audit_json"]["scope"] == "issues"
    assert bundle["audit_json"]["serials"] is None

    _, filtered_bundle = await mcp.call_tool(
        "export_audit_bundle",
        {
            "scope": "all",
            "sheet_mode": "single",
            "url": "http://localhost:3000/checkout",
            "serials": ["mock-ios-01"],
        },
    )
    filtered_serials = [d["serial"] for d in filtered_bundle["audit_json"]["devices"]]
    assert filtered_serials == ["mock-ios-01"]
    assert filtered_bundle["audit_json"]["scope"] == "all"
    assert filtered_bundle["audit_json"]["serials"] == ["mock-ios-01"]
    persisted_json = json.loads(Path(filtered_bundle["json_path"]).read_text(encoding="utf-8"))
    assert persisted_json["scope"] == "all"
    assert persisted_json["serials"] == ["mock-ios-01"]

    with pytest.raises(Exception, match="Invalid device serial"):
        await mcp.call_tool(
            "export_audit_bundle",
            {"serials": ["../bad;serial"], "url": "http://localhost:3000/checkout"},
        )

    _, tree = await mcp.call_tool("get_ui_tree", {"serial": "mock-android-01"})
    classes = {n["class"] for n in tree["result"]}
    assert "android.widget.EditText" in classes

    _, tap_res = await mcp.call_tool(
        "tap_element", {"serial": "mock-android-01", "text": "Pay Now"}
    )
    assert tap_res["status"] == "ok"

    _, input_res = await mcp.call_tool(
        "input_text_safe",
        {
            "serial": "mock-android-01",
            "text": "DEVICELAB",
            "resource_id": "com.devicelab.app:id/coupon_input",
        },
    )
    assert input_res["value"] == "DEVICELAB"

    _, batch_res = await mcp.call_tool(
        "batch_actions",
        {
            "serial": "mock-android-01",
            "steps": [{"action": "scroll", "percent": 50}, {"action": "wait", "seconds": 0.01}],
        },
    )
    assert batch_res["executed"] == 2

    _, jobs = await mcp.call_tool(
        "dispatch_fleet_jobs",
        {"instruction": "全端末で /checkout の導線を並列検証"},
    )
    assert len(jobs["result"]) == 4

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    with pytest.raises(Exception, match="DEVICELAB_ALLOW_WRITE"):
        await mcp.call_tool("hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3})

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    _, vbus_res = await mcp.call_tool(
        "hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3}
    )
    assert json.loads(json.dumps(vbus_res))["status"] == "ok"


async def test_mcp_export_audit_bundle_does_not_block_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mcp = _build_mcp(tmp_path)

    started = threading.Event()
    release = threading.Event()
    unblocked_by_concurrent_task = False
    original_generate = AuditBundleGenerator.generate

    def blocking_generate(
        self: AuditBundleGenerator, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        nonlocal unblocked_by_concurrent_task
        started.set()
        unblocked_by_concurrent_task = release.wait(timeout=2.0)
        return original_generate(self, *args, **kwargs)

    monkeypatch.setattr(AuditBundleGenerator, "generate", blocking_generate)

    export_task = asyncio.create_task(
        mcp.call_tool(
            "export_audit_bundle",
            {
                "scope": "issues",
                "sheet_mode": "single",
                "url": "http://localhost:3000/checkout",
            },
        )
    )
    try:
        deadline = time.monotonic() + 2.0
        while not started.is_set():
            assert time.monotonic() < deadline, "AuditBundleGenerator.generate did not start"
            await asyncio.sleep(0.01)

        assert not export_task.done(), (
            "export_audit_bundle blocked the event loop instead of offloading to a thread"
        )
        _, devices = await mcp.call_tool("list_devices", {})
        assert len(devices["result"]) == 4
        assert not export_task.done()
    finally:
        release.set()

    _, bundle = await export_task
    assert bundle["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
    assert unblocked_by_concurrent_task is True
