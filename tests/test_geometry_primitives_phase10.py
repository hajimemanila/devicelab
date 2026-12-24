"""Deterministic tests for Phase 10 Batch 2 geometry primitives & iOS active_app fix."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from backend.automations import vision_assist
from backend.automations.ocr_vision import OcrBox
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.models import UiNode
from tests.helpers import make_mcp_stack


class _FakeRegistry:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def resolve(self, serial: str) -> Any:
        return self._mapping.get(serial)


async def test_tap_element_near_text_picks_same_row_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"
    nodes = [
        UiNode(ref="r0", cls="XCUIElementTypeApplication", text="時計", bounds="[0,0][400,800]"),
        UiNode(
            ref="lbl7", cls="XCUIElementTypeStaticText", text="7:00", bounds="[20,100][140,140]"
        ),
        UiNode(ref="sw7", cls="XCUIElementTypeSwitch", text="オン", bounds="[300,100][380,140]"),
        UiNode(
            ref="lbl8", cls="XCUIElementTypeStaticText", text="8:00", bounds="[20,240][140,280]"
        ),
        UiNode(ref="sw8", cls="XCUIElementTypeSwitch", text="オン", bounds="[300,240][380,280]"),
        UiNode(
            ref="lbl9", cls="XCUIElementTypeStaticText", text="9:00", bounds="[20,380][140,420]"
        ),
        UiNode(ref="sw9", cls="XCUIElementTypeSwitch", text="オン", bounds="[300,380][380,420]"),
    ]
    taps: list[tuple[float, float]] = []

    async def _fake_tree(target: str, **kwargs: Any) -> list[UiNode]:
        return nodes

    async def _fake_tap_coords(target: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        taps.append((round(x_pct, 2), round(y_pct, 2)))
        return {"ok": True, "status": "ok", "x_pct": x_pct, "y_pct": y_pct}

    monkeypatch.setattr(fleet.driver, "get_ui_tree", _fake_tree)
    monkeypatch.setattr(fleet.driver, "tap_coordinates", _fake_tap_coords)

    _, structured = await mcp.call_tool(
        "tap_element",
        {"serial": serial, "text": "オン", "near_text": "8:00"},
    )
    assert structured["ok"] is True
    assert structured["matched_ref"] == "sw8"
    assert structured["anchor_ref"] == "lbl8"
    # sw8 center = (340, 260) on 400x800 -> (85.0%, 32.5%)
    assert taps == [(85.0, 32.5)]

    missing = await fleet.tap_element(serial, text="オン", near_text="11:30")
    assert missing["ok"] is False
    assert missing["status"] == "not_found"


async def test_match_ocr_pattern_and_tap_ocr_text_near_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boxes = [
        OcrBox(id=1, text="7:00", confidence=0.95, bbox_norm=(0.05, 0.15, 0.25, 0.20)),
        OcrBox(id=2, text="詳細", confidence=0.95, bbox_norm=(0.75, 0.15, 0.90, 0.20)),
        OcrBox(id=3, text="8:00", confidence=0.95, bbox_norm=(0.05, 0.35, 0.25, 0.40)),
        OcrBox(id=4, text="詳細", confidence=0.95, bbox_norm=(0.75, 0.35, 0.90, 0.40)),
        OcrBox(id=5, text="9:00", confidence=0.95, bbox_norm=(0.05, 0.55, 0.25, 0.60)),
        OcrBox(id=6, text="詳細", confidence=0.95, bbox_norm=(0.75, 0.55, 0.90, 0.60)),
        # Closer horizontally to 8:00 but on a different row (no Y overlap).
        OcrBox(id=7, text="詳細", confidence=0.95, bbox_norm=(0.10, 0.42, 0.25, 0.47)),
    ]
    matched = vision_assist.match_ocr_pattern(boxes, re.compile("詳細"), near_text="8:00")
    assert matched is not None
    assert matched.id == 4  # Same-row Y overlap beats closer non-overlapping box #7

    _, fleet, mcp = make_mcp_stack(tmp_path)
    taps: list[tuple[float, float]] = []

    async def _fake_capture(serial: str, **kwargs: Any) -> tuple[bool, Any, str, int, Any]:
        return True, boxes, "portrait", 123, None

    async def _fake_tap_coords(target: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        taps.append((round(x_pct, 2), round(y_pct, 2)))
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _fake_capture)
    monkeypatch.setattr(fleet.driver, "tap_coordinates", _fake_tap_coords)

    _, structured = await mcp.call_tool(
        "tap_ocr_text",
        {"serial": "mock-ios-01", "pattern": "詳細", "near_text": "8:00"},
    )
    assert structured["ok"] is True
    assert structured["matched"]["id"] == 4
    assert len(taps) == 1


async def test_fleet_swipe_safe_area_clamp_and_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    seen: list[tuple[float, float, float, float]] = []

    async def _fake_swipe(
        serial: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        seen.append((x1, y1, x2, y2))
        return {"ok": True, "status": "ok", "duration_ms": duration_ms}

    monkeypatch.setattr(fleet.driver, "swipe", _fake_swipe)

    await fleet.swipe("mock-android-01", 0.0, 100.0, 100.0, 0.0)
    await fleet.swipe("mock-android-01", 0.0, 100.0, 100.0, 0.0, safe_area=False)

    assert seen == [
        (8.0, 92.0, 92.0, 8.0),
        (0.0, 100.0, 100.0, 0.0),
    ]


async def test_ios_post_hint_active_app_no_session_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    class _FakeWdaNoSession:
        def __init__(self, *, should_fail: bool = False) -> None:
            self._should_fail = should_fail

        async def _request_no_session(self, method: str, path: str) -> dict[str, Any]:
            calls.append((method, path))
            if self._should_fail:
                raise RuntimeError("wda error")
            return {"value": {"bundleId": "com.apple.mobiletimer"}}

    nodes = [
        UiNode(ref="n1", cls="XCUIElementTypeApplication", text="時計", bounds="[0,0][390,844]"),
        UiNode(
            ref="n2",
            cls="XCUIElementTypeNavigationBar",
            text="アラーム",
            bounds="[0,0][390,90]",
        ),
    ]
    drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({}))

    async def _fake_tree(serial: str) -> list[UiNode]:
        return nodes

    monkeypatch.setattr(drv, "get_ui_tree", _fake_tree)

    hint_ok = await drv._build_ios_tap_post_hint(
        "mock-ios-01", _FakeWdaNoSession(should_fail=False), pre_element_count=1
    )
    assert calls == [("GET", "/wda/activeAppInfo")]
    assert hint_ok["active_app"] == "com.apple.mobiletimer"
    assert hint_ok["nav_title"] == "アラーム"
    assert hint_ok["element_count"] == 2
    assert hint_ok["element_count_delta"] == 1

    hint_fallback = await drv._build_ios_tap_post_hint(
        "mock-ios-01", _FakeWdaNoSession(should_fail=True), pre_element_count=2
    )
    assert hint_fallback["active_app"] == "時計"
    assert hint_fallback["element_count_delta"] == 0


async def test_tap_element_near_text_ios_clock_overlap_prefers_switch_and_forwards_post_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"
    nodes = [
        UiNode(ref="r0", cls="XCUIElementTypeApplication", text="時計", bounds="[0,0][390,844]"),
        UiNode(
            ref="n17",
            cls="XCUIElementTypeCell",
            text="午前8:00, アラーム",
            desc="value=0",
            bounds="[0,425][390,528]",
        ),  # area=40170
        UiNode(
            ref="n18",
            cls="XCUIElementTypeSwitch",
            text="午前8:00, アラーム",
            desc="value=0",
            bounds="[313,457][376,486]",
        ),  # area=1827 (smallest)
        UiNode(
            ref="n19",
            cls="XCUIElementTypeStaticText",
            text="午前8:00",
            bounds="[16,434][297,500]",
        ),  # area=18546
    ]
    taps: list[tuple[float, float]] = []

    async def _fake_tree(target: str, **kwargs: Any) -> list[UiNode]:
        return nodes

    async def _fake_tap_coords(target: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        taps.append((round(x_pct, 2), round(y_pct, 2)))
        return {"ok": True, "status": "ok", "x_pct": x_pct, "y_pct": y_pct}

    monkeypatch.setattr(fleet.driver, "get_ui_tree", _fake_tree)
    monkeypatch.setattr(fleet.driver, "tap_coordinates", _fake_tap_coords)

    res = await fleet.tap_element(
        serial,
        text="アラーム",
        near_text="午前8:00",
        include_post_hint=True,
    )
    assert res["ok"] is True
    assert res["matched_ref"] == "n18"
    assert res["anchor_ref"] == "n18"
    # n18 center = (344.5, 471.5) on 390x844 -> (88.33%, 55.86%)
    assert taps == [(88.33, 55.86)]
    assert res["post_hint"] == {
        "element_count": 4,
        "element_count_delta": 0,
        "active_app": "時計",
        "source": "fleet_fallback",
    }
