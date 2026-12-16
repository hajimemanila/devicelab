"""Tests for Fleet & MCP get_screenshot and wait_for_element tools."""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path

import pytest
from PIL import Image

from backend import mcp_server as mcp_server_module
from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceStatus, UiNode
from backend.core.orchestrator import FleetOrchestrator
from backend.mcp_server import create_mcp_server


def _make_stack(
    tmp_path: Path, *, include_tags: set[str] | None = None
) -> tuple[MockFleetDriver, Fleet, object]:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(output_root=tmp_path)
    mcp = create_mcp_server(fleet, orchestrator, bundle_gen, include_tags=include_tags)
    return driver, fleet, mcp


def _black_png_bytes(width: int = 64, height: int = 64) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (0, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


async def test_get_screenshot_fleet_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    driver, fleet, mcp = _make_stack(tmp_path)

    info = await fleet.get_screenshot_info("mock-android-01", include_base64=True)
    assert info["serial"] == "mock-android-01"
    assert info["mime_type"] == "image/png"
    assert info["byte_length"] > 0
    assert info["width"] is not None and info["width"] > 0
    assert info["height"] is not None and info["height"] > 0
    assert info["flag_secure_suspected"] is False
    assert isinstance(info["image_base64"], str)
    assert len(base64.b64decode(info["image_base64"])) == info["byte_length"]

    no_b64 = await fleet.get_screenshot_info("mock-android-01", include_base64=False)
    assert no_b64["image_base64"] is None
    assert no_b64["byte_length"] == info["byte_length"]
    assert no_b64["width"] == info["width"]
    assert no_b64["height"] == info["height"]

    _, mcp_res = await mcp.call_tool(
        "get_screenshot", {"serial": "mock-ios-01", "include_base64": False}
    )
    assert mcp_res["serial"] == "mock-ios-01"
    assert mcp_res["image_base64"] is None
    assert mcp_res["byte_length"] > 0
    assert mcp_res["flag_secure_suspected"] is False


async def test_get_screenshot_black_screen_and_undecodable_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, mcp = _make_stack(tmp_path)

    async def _return_black(_serial: str) -> bytes:
        return _black_png_bytes(64, 64)

    monkeypatch.setattr(driver, "take_screenshot", _return_black)
    _, black_res = await mcp.call_tool("get_screenshot", {"serial": "mock-android-01"})
    assert black_res["flag_secure_suspected"] is True
    assert black_res["width"] == 64
    assert black_res["height"] == 64
    dev = await fleet.get_device("mock-android-01")
    assert dev.status == DeviceStatus.HITL_REQUIRED

    async def _return_raw(_serial: str) -> bytes:
        return b"mock-raw-bytes"

    monkeypatch.setattr(driver, "take_screenshot", _return_raw)
    raw_res = await fleet.get_screenshot_info("mock-android-02", include_base64=True)
    assert raw_res["byte_length"] == 14
    assert raw_res["width"] is None
    assert raw_res["height"] is None
    assert raw_res["flag_secure_suspected"] is False
    assert base64.b64decode(raw_res["image_base64"]) == b"mock-raw-bytes"


async def test_get_screenshot_pre_lock_validation(tmp_path: Path) -> None:
    _, fleet, _ = _make_stack(tmp_path)

    for bad_serial in ("", "../bad", "bad;serial"):
        with pytest.raises(ValueError, match="Invalid device serial"):
            await fleet.get_screenshot_info(bad_serial)

    for bad_flag in ("yes", 1, None):
        with pytest.raises(ValueError, match="include_base64"):
            await fleet.get_screenshot_info("mock-android-01", include_base64=bad_flag)  # type: ignore[arg-type]

    assert fleet._locks == {}


async def test_wait_for_element_polls_and_matches_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    driver, fleet, mcp = _make_stack(tmp_path)
    target_node = UiNode(
        ref="n99",
        **{"class": "android.widget.Button"},
        text="Confirm Order Now",
        desc="Submit checkout payment",
        resource_id="com.devicelab.app:id/confirm_order",
        bounds="[100,200][400,280]",
        clickable=True,
        editable=False,
    )

    calls = 0

    async def _delayed_tree(_serial: str, xpath: str | None = None) -> list[UiNode]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return []
        return [target_node]

    monkeypatch.setattr(driver, "get_ui_tree", _delayed_tree)

    _, res = await mcp.call_tool(
        "wait_for_element",
        {
            "serial": "mock-android-01",
            "text": "Confirm Order",
            "timeout_sec": 2.0,
            "poll_interval_sec": 0.05,
        },
    )
    assert res["found"] is True
    assert res["serial"] == "mock-android-01"
    assert res["attempts"] == 2
    assert res["elapsed_sec"] >= 0.0
    assert res["element"]["text"] == "Confirm Order Now"
    assert res["element"]["resource_id"] == "com.devicelab.app:id/confirm_order"
    assert res["element"]["class"] == "android.widget.Button"

    # Also match by exact text, resource_id, desc, and xpath-only
    calls = 1
    by_exact = await fleet.wait_for_element(
        "mock-android-01", text="Confirm Order Now", timeout_sec=0.5, poll_interval_sec=0.05
    )
    assert by_exact["found"] is True

    by_id = await fleet.wait_for_element(
        "mock-android-01",
        resource_id="com.devicelab.app:id/confirm_order",
        timeout_sec=0.5,
        poll_interval_sec=0.05,
    )
    assert by_id["found"] is True

    by_desc = await fleet.wait_for_element(
        "mock-android-01", desc="checkout payment", timeout_sec=0.5, poll_interval_sec=0.05
    )
    assert by_desc["found"] is True

    by_xpath = await fleet.wait_for_element(
        "mock-android-01", xpath=".//node", timeout_sec=0.5, poll_interval_sec=0.05
    )
    assert by_xpath["found"] is True


async def test_wait_for_element_timeout_returns_structured_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _ = _make_stack(tmp_path)

    async def _empty_tree(_serial: str, xpath: str | None = None) -> list[UiNode]:
        return []

    monkeypatch.setattr(driver, "get_ui_tree", _empty_tree)
    res = await fleet.wait_for_element(
        "mock-android-01",
        resource_id="com.devicelab.app:id/missing",
        timeout_sec=0.15,
        poll_interval_sec=0.05,
    )
    assert res["found"] is False
    assert res["serial"] == "mock-android-01"
    assert res["attempts"] >= 2
    assert res["elapsed_sec"] >= 0.1
    assert res["element"] is None


async def test_wait_for_element_pre_lock_validation(tmp_path: Path) -> None:
    _, fleet, _ = _make_stack(tmp_path)

    with pytest.raises(ValueError, match="at least one non-empty selector"):
        await fleet.wait_for_element("mock-android-01")
    with pytest.raises(ValueError, match="at least one non-empty selector"):
        await fleet.wait_for_element("mock-android-01", text="", desc="   ")

    for kwargs in (
        {"text": 123},
        {"resource_id": True},
        {"desc": False},
        {"xpath": 99},
    ):
        with pytest.raises(ValueError, match="must be a string"):
            await fleet.wait_for_element("mock-android-01", **kwargs)  # type: ignore[arg-type]

    for bad_timeout in (-1.0, 0.0, 0.05, 30.1, True, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="timeout_sec"):
            await fleet.wait_for_element(
                "mock-android-01",
                text="Pay Now",
                timeout_sec=bad_timeout,  # type: ignore[arg-type]
            )

    for bad_poll in (-0.1, 0.0, 0.01, 5.1, False, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="poll_interval_sec"):
            await fleet.wait_for_element(
                "mock-android-01",
                text="Pay Now",
                poll_interval_sec=bad_poll,  # type: ignore[arg-type]
            )

    with pytest.raises(ValueError, match="Invalid device serial"):
        await fleet.wait_for_element("../evil", text="Pay Now")

    with pytest.raises(ValueError, match="Invalid XPath"):
        await fleet.wait_for_element("mock-android-01", xpath="[invalid")

    assert fleet._locks == {}


async def test_wait_for_element_releases_session_lock_during_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _ = _make_stack(tmp_path)
    first_poll_done = asyncio.Event()
    calls = 0

    async def _tree_with_signal(_serial: str, xpath: str | None = None) -> list[UiNode]:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_poll_done.set()
            return []
        return [
            UiNode(
                ref="n1",
                **{"class": "android.widget.Button"},
                text="Pay Now",
                clickable=True,
            )
        ]

    monkeypatch.setattr(driver, "get_ui_tree", _tree_with_signal)

    wait_task = asyncio.create_task(
        fleet.wait_for_element(
            "mock-android-01",
            text="Pay Now",
            timeout_sec=1.5,
            poll_interval_sec=0.3,
        )
    )
    await asyncio.wait_for(first_poll_done.wait(), timeout=0.5)
    await asyncio.sleep(0.02)

    async def _acquire_hitl() -> None:
        async with fleet.session("mock-android-01", "hitl_intervention"):
            pass

    await asyncio.wait_for(_acquire_hitl(), timeout=0.15)
    result = await asyncio.wait_for(wait_task, timeout=2.0)
    assert result["found"] is True
    assert result["attempts"] == 2


async def test_wait_for_element_honors_timeout_when_hitl_holds_lock(tmp_path: Path) -> None:
    _, fleet, _ = _make_stack(tmp_path)
    hitl_acquired = asyncio.Event()
    release_hitl = asyncio.Event()

    async def _hold_hitl() -> None:
        async with fleet.session("mock-android-01", "hitl_long"):
            hitl_acquired.set()
            await release_hitl.wait()

    hitl_task = asyncio.create_task(_hold_hitl())
    await asyncio.wait_for(hitl_acquired.wait(), timeout=0.5)

    res = await asyncio.wait_for(
        fleet.wait_for_element(
            "mock-android-01",
            text="Pay Now",
            timeout_sec=0.15,
            poll_interval_sec=0.05,
        ),
        timeout=0.6,
    )
    assert res["found"] is False
    assert res["element"] is None
    assert fleet.get_lock_state("mock-android-01")["locked"] is True

    release_hitl.set()
    await asyncio.wait_for(hitl_task, timeout=0.5)
    assert fleet._locks == {}


async def test_mcp_tool_registration_and_fleet_tag_filtering(tmp_path: Path) -> None:
    assert mcp_server_module.TOOL_TAGS["get_screenshot"] == "fleet"
    assert mcp_server_module.TOOL_TAGS["wait_for_element"] == "fleet"

    _, _, fleet_mcp = _make_stack(tmp_path, include_tags={"fleet"})
    fleet_tools = {t.name: t for t in await fleet_mcp.list_tools()}
    assert "get_screenshot" in fleet_tools
    assert "wait_for_element" in fleet_tools
    assert (fleet_tools["get_screenshot"].meta or {}).get("tags") == ["fleet"]
    assert (fleet_tools["wait_for_element"].meta or {}).get("tags") == ["fleet"]

    _, _, qa_mcp = _make_stack(tmp_path, include_tags={"qa"})
    qa_names = {t.name for t in await qa_mcp.list_tools()}
    assert "get_screenshot" not in qa_names
    assert "wait_for_element" not in qa_names
    assert qa_names == {
        "list_devices",
        "web_sync_and_inspect",
        "run_visual_qa",
        "export_audit_bundle",
    }
