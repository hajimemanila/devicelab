"""Tests for Fleet & MCP get_screenshot and wait_for_element tools."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from backend.core.models import DeviceStatus, UiNode
from tests.helpers import black_png_bytes as _black_png_bytes
from tests.helpers import make_mcp_stack as _make_stack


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


async def test_tap_ocr_text_dismiss_keyboard_on_stall_retries_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.automations.vision_assist import OcrBox

    driver, fleet, mcp = _make_stack(tmp_path)
    serial = "mock-ios-01"
    tap_count = 0
    dismiss_calls = 0
    delta_calls = 0

    async def _fake_capture(
        target: str, **kwargs: object
    ) -> tuple[bool, list[OcrBox], str, int, None]:
        return (
            True,
            [OcrBox(id=1, text="Submit", confidence=0.98, bbox_norm=(0.4, 0.7, 0.6, 0.76))],
            "portrait",
            1234,
            None,
        )

    async def _spy_tap(target: str, x_pct: float, y_pct: float) -> dict[str, object]:
        nonlocal tap_count
        tap_count += 1
        return {"ok": True, "status": "ok", "x_pct": x_pct, "y_pct": y_pct}

    async def _spy_delta(target: str, **kwargs: object) -> dict[str, object]:
        nonlocal delta_calls
        delta_calls += 1
        # First delta reports no change; after keyboard dismissal, retry produces a screen change.
        return {"ok": True, "screen_changed": delta_calls >= 2}

    async def _spy_keyboard(target: str, visible: bool | None = None) -> dict[str, object]:
        nonlocal dismiss_calls
        if visible is False:
            dismiss_calls += 1
        return {"ok": True, "status": "ok", "soft_keyboard_visible": False}

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _fake_capture)
    monkeypatch.setattr(driver, "tap_coordinates", _spy_tap)
    monkeypatch.setattr(fleet, "get_screen_delta", _spy_delta)
    monkeypatch.setattr(fleet, "set_soft_keyboard", _spy_keyboard)

    _, res = await mcp.call_tool(
        "tap_ocr_text",
        {
            "serial": serial,
            "pattern": "Submit",
            "observe_delta": True,
            "dismiss_keyboard_on_stall": True,
        },
    )
    assert res["ok"] is True
    assert res["keyboard_dismissed"] is True
    assert res["screen_changed"] is True
    assert dismiss_calls == 1
    assert tap_count == 2


async def test_scroll_to_ocr_anchor_reports_tap_failure_when_tap_on_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.automations.vision_assist import OcrBox

    driver, fleet, _ = _make_stack(tmp_path)
    serial = "mock-ios-01"

    async def _fake_capture(
        target: str, **kwargs: object
    ) -> tuple[bool, list[OcrBox], str, int, None]:
        return (
            True,
            [OcrBox(id=1, text="Checkout", confidence=0.95, bbox_norm=(0.2, 0.4, 0.8, 0.5))],
            "portrait",
            42,
            None,
        )

    async def _failing_tap(target: str, x_pct: float, y_pct: float) -> dict[str, object]:
        return {"ok": False, "status": "unsupported_tap", "reason": "WDA session unavailable"}

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _fake_capture)
    monkeypatch.setattr(driver, "tap_coordinates", _failing_tap)

    res = await fleet.scroll_to_ocr_anchor(
        serial, "Checkout", tap_on_match=True, hitl_on_not_found=False
    )
    assert res["ok"] is False
    assert res["found"] is True
    assert "WDA session unavailable" in res["error"]
    assert res["tap"]["status"] == "unsupported_tap"


async def test_near_text_and_tap_ocr_hold_single_session_lock_across_read_and_tap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    from backend.automations.vision_assist import OcrBox

    driver, fleet, _ = _make_stack(tmp_path)
    serial = "mock-ios-01"
    session_acquires = 0
    orig_session = fleet.session

    @asynccontextmanager
    async def _counting_session(target: str, operation: str = "op"):
        nonlocal session_acquires
        session_acquires += 1
        async with orig_session(target, operation) as sess:
            yield sess

    monkeypatch.setattr(fleet, "session", _counting_session)

    # 1. _tap_element_near_text: UI tree read + coordinate tap in 1 session lock
    nodes = [
        UiNode(
            ref="r0",
            **{"class": "XCUIElementTypeApplication"},
            text="App",
            bounds="[0,0][400,800]",
        ),
        UiNode(
            ref="a1",
            **{"class": "XCUIElementTypeStaticText"},
            text="8:00",
            bounds="[20,200][150,260]",
        ),
        UiNode(
            ref="b1",
            **{"class": "XCUIElementTypeSwitch"},
            text="On",
            bounds="[300,200][380,260]",
        ),
    ]

    async def _fake_tree(target: str, xpath: str | None = None) -> list[UiNode]:
        return nodes

    monkeypatch.setattr(driver, "get_ui_tree", _fake_tree)
    near_res = await fleet.tap_element(serial, text="On", near_text="8:00")
    assert near_res.get("status") == "ok" or near_res.get("ok") is True
    assert session_acquires == 1

    # 2. _tap_ocr_text_impl: OCR capture + coordinate tap in 1 session lock
    session_acquires = 0

    async def _fake_capture(
        target: str, **kwargs: object
    ) -> tuple[bool, list[OcrBox], str, int, None]:
        assert kwargs.get("sess") is not None
        return (
            True,
            [OcrBox(id=1, text="Continue", confidence=0.99, bbox_norm=(0.3, 0.5, 0.7, 0.6))],
            "portrait",
            99,
            None,
        )

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _fake_capture)
    ocr_res = await fleet.tap_ocr_text(serial, "Continue", hitl_on_not_found=False)
    assert ocr_res["ok"] is True
    assert session_acquires == 1

