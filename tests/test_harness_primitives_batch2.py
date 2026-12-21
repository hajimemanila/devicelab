"""Tests for Phase 8 Batch 2: set_picker_value, Stall Circuit Breaker, and MCP tool #31."""

from __future__ import annotations

from typing import Any

import pytest

import backend.mcp_server as mcp_server_module
from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.ios_webkit import (
    IosWebKitDriver,
    _build_direct_picker_candidates,
    _format_picker_hint,
    _parse_numeric_token,
    _picker_value_matches,
)
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import STALL_NO_CHANGE_LIMIT, Fleet
from backend.core.models import DeviceStatus
from backend.core.orchestrator import FleetOrchestrator


class _FakePickerWda:
    def __init__(
        self,
        *,
        values: list[str],
        direct_works: bool = False,
        step_delta_by_offset: dict[float, int] | None = None,
        frozen: bool = False,
    ) -> None:
        self.wheel_values = list(values)
        self.wheel_ids = [f"wheel-{i}" for i in range(len(values))]
        self.direct_works = direct_works
        self.step_delta_by_offset = step_delta_by_offset or {}
        self.frozen = frozen
        self.calls: list[tuple[str, Any]] = []

    async def find_elements(self, using: str, value: str) -> list[str]:
        assert using == "class name"
        assert value == "XCUIElementTypePickerWheel"
        # Intentionally return unsorted order to verify x-coordinate sorting
        return list(reversed(self.wheel_ids))

    async def get_element_rect(self, element_id: str) -> dict[str, float]:
        idx = self.wheel_ids.index(element_id)
        return {"x": 80.0 + idx * 90.0, "y": 200.0, "width": 70.0, "height": 180.0}

    async def get_element_attribute(self, element_id: str, name: str) -> str | None:
        idx = self.wheel_ids.index(element_id)
        return f"{self.wheel_values[idx]}時" if self.wheel_values[idx].isdigit() else (
            self.wheel_values[idx]
        )

    async def set_element_value(self, element_id: str, value: str) -> dict[str, Any]:
        self.calls.append(("set_element_value", (element_id, value)))
        if self.direct_works:
            idx = self.wheel_ids.index(element_id)
            self.wheel_values[idx] = value
        return {"status": "ok"}

    async def select_picker_wheel_value(
        self, element_id: str, order: str = "next", offset: float = 0.12
    ) -> dict[str, Any]:
        self.calls.append(("select_picker_wheel_value", (element_id, order, round(offset, 2))))
        if self.frozen:
            return {"status": "ok"}
        idx = self.wheel_ids.index(element_id)
        cur = int(self.wheel_values[idx])
        delta = self.step_delta_by_offset.get(round(offset, 2), 1)
        new_val = cur + delta if order == "next" else cur - delta
        self.wheel_values[idx] = str(new_val)
        return {"status": "ok"}


class _FakeRegistry:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def resolve(self, serial: str) -> Any:
        return self._mapping[serial]


# 1. iOS set_picker_value 3-stage hybrid convergence
async def test_ios_picker_stage1_direct_value_succeeds() -> None:
    wda = _FakePickerWda(values=["7", "30", "AM"], direct_works=True)
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    res = await driver.set_picker_value("mock-ios-01", "8", wheel_index=0)
    assert res["ok"] is True
    assert res["stage"] == "direct_value"
    assert res["steps"] == 1
    assert res["wheel_count"] == 3
    assert res["after"] == "8時"


async def test_ios_picker_stage2_handles_overshoot_reversal() -> None:
    # Starts at 6, offset 0.12 jumps by +2 -> lands on 8; test starting at 7 -> 9 -> reverse -> 8
    wda = _FakePickerWda(
        values=["7", "30", "AM"],
        direct_works=False,
        step_delta_by_offset={0.12: 2, 0.08: 1},
    )
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    res = await driver.set_picker_value("mock-ios-01", "8", wheel_index=0, max_steps=10)
    assert res["ok"] is True
    assert res["stage"] == "adaptive_step"
    assert res["after"] == "8時"
    # Verify reversal to previous with smaller offset occurred
    step_calls = [c[1] for c in wda.calls if c[0] == "select_picker_wheel_value"]
    assert step_calls[0] == ("wheel-0", "next", 0.12)
    assert step_calls[1] == ("wheel-0", "previous", 0.08)


async def test_ios_picker_stage3_exhausts_safely_on_frozen_wheel() -> None:
    wda = _FakePickerWda(values=["7", "30", "AM"], direct_works=False, frozen=True)
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    res = await driver.set_picker_value("mock-ios-01", "8", wheel_index=0, max_steps=20)
    assert res["ok"] is False
    assert res["stage"] == "exhausted"
    assert res["recommend_hitl"] is True
    assert res["steps"] < 20


# 2. MockFleetDriver / native_workflow set_picker & MCP tool #31
async def test_mcp_set_picker_value_and_workflow_step(tmp_path) -> None:
    assert len(mcp_server_module.TOOL_TAGS) == 31
    assert mcp_server_module.TOOL_TAGS["set_picker_value"] == "fleet"

    mock = MockFleetDriver()
    fleet = Fleet(mock)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(tmp_path / "bundles")
    mcp = mcp_server_module.create_mcp_server(fleet, orchestrator, bundle_gen)

    _, res = await mcp.call_tool(
        "set_picker_value",
        {"serial": "mock-ios-01", "target_value": "8", "wheel_index": 0},
    )
    assert res["ok"] is True
    assert res["after"] == "8"

    wf = await fleet.run_native_workflow(
        "mock-ios-01",
        [{"action": "set_picker", "target_value": "45", "wheel_index": 1}],
        hitl_on_failure=False,
    )
    assert wf["status"] == "completed"
    assert wf["completed_steps"] == 1
    assert mock._picker_values["mock-ios-01"][1] == "45"


# 3. Stall Circuit Breaker & workflow early abort
async def test_stall_circuit_breaker_trips_resets_and_escalates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet = Fleet(MockFleetDriver())
    events: list[tuple[str, dict[str, Any]]] = []

    async def _spy_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, dict(payload)))

    monkeypatch.setattr(fleet, "broadcast", _spy_broadcast)

    for i in range(STALL_NO_CHANGE_LIMIT - 1):
        out = await fleet.record_action_outcome(
            "mock-ios-01",
            action_sig="tap_ocr:Save",
            screen_changed=False,
            escalate_on_stall=True,
        )
        assert out["circuit_breaker_tripped"] is False
        assert out["consecutive_no_change"] == i + 1

    # Reset on real screen change
    reset_out = await fleet.record_action_outcome(
        "mock-ios-01",
        action_sig="tap_ocr:Save",
        screen_changed=True,
        escalate_on_stall=True,
    )
    assert reset_out["circuit_breaker_tripped"] is False
    assert reset_out["consecutive_no_change"] == 0

    # Trip after STALL_NO_CHANGE_LIMIT consecutive no-change outcomes
    for _ in range(STALL_NO_CHANGE_LIMIT):
        tripped = await fleet.record_action_outcome(
            "mock-ios-01",
            action_sig="tap_ocr:Save",
            screen_changed=False,
            escalate_on_stall=True,
        )
    assert tripped["circuit_breaker_tripped"] is True
    assert fleet.get_status_override("mock-ios-01") == DeviceStatus.HITL_REQUIRED
    focus_events = [p for et, p in events if et == "cockpit_focus"]
    assert len(focus_events) == 1
    assert focus_events[0]["source"] == "circuit_breaker"


async def test_workflow_aborts_remaining_steps_when_circuit_breaker_trips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet = Fleet(MockFleetDriver())
    calls: list[str] = []

    async def _stalled_tap_ocr(serial: str, pattern: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(pattern)
        stall = await fleet.record_action_outcome(
            serial, action_sig=f"tap_ocr:{pattern}", screen_changed=False
        )
        out: dict[str, Any] = {"ok": True, "screen_changed": False, "stall_state": stall}
        if stall["circuit_breaker_tripped"]:
            out["circuit_breaker_tripped"] = True
        return out

    monkeypatch.setattr(fleet, "tap_ocr_text", _stalled_tap_ocr)

    wf = await fleet.run_native_workflow(
        "mock-ios-01",
        [
            {"action": "tap_ocr", "pattern": "A"},
            {"action": "tap_ocr", "pattern": "B"},
            {"action": "tap_ocr", "pattern": "C"},
            {"action": "tap_ocr", "pattern": "D"},
        ],
        hitl_on_failure=False,
    )
    assert wf["ok"] is False
    assert wf["status"] == "stalled"
    assert wf["circuit_breaker_tripped"] is True
    assert wf["recommended_action"] == "escalate_hitl_or_change_strategy"
    assert calls == ["A", "B", "C"]  # D was never executed!


# 4. Phase 8.1: Generic picker format normalization, adaptive offset, and format_hint
def test_picker_value_matches_and_numeric_token() -> None:
    assert _parse_numeric_token("00分") == ("", "00", 0, "分", 2)
    assert _parse_numeric_token("8時") == ("", "8", 8, "時", 0)
    assert _parse_numeric_token("08") == ("", "08", 8, "", 2)
    assert _parse_numeric_token("5:00") is None
    assert _parse_numeric_token("午前") is None

    assert _picker_value_matches("00分", "0分") is True
    assert _picker_value_matches("00分", "0") is True
    assert _picker_value_matches("08", "8") is True
    assert _picker_value_matches("8時", "8分") is False
    assert _picker_value_matches("5:00", "5") is False

    assert _build_direct_picker_candidates("54分", "0分") == ["00", "0", "00分"]
    assert _build_direct_picker_candidates("06分", "0分") == ["00", "0", "00分"]
    assert _build_direct_picker_candidates("10時", "8") == ["08", "8", "8時"]
    assert _build_direct_picker_candidates("7時", "8") == ["8", "8時"]
    assert _build_direct_picker_candidates("午後", "午前") == ["午前"]
    assert _format_picker_hint("40分") == "numeric(width=2, suffix='分', example='40分')"
    assert _format_picker_hint("午前") == "label(example='午前')"


class _StrictFormatPickerWda(_FakePickerWda):
    """Fake WDA that only accepts exact zero-padded '00分' on direct set."""

    def __init__(
        self,
        *,
        values: list[str],
        suffix: str = "分",
        accept_direct: set[str] | None = None,
        step_delta_by_offset: dict[float, int] | None = None,
        frozen: bool = False,
    ) -> None:
        super().__init__(
            values=values,
            direct_works=False,
            step_delta_by_offset=step_delta_by_offset,
            frozen=frozen,
        )
        self.suffix = suffix
        self.accept_direct = accept_direct or set()

    async def get_element_attribute(self, element_id: str, name: str) -> str | None:
        idx = self.wheel_ids.index(element_id)
        val = self.wheel_values[idx]
        if val.isdigit():
            return f"{int(val):02d}{self.suffix}"
        return val

    async def set_element_value(self, element_id: str, value: str) -> dict[str, Any]:
        self.calls.append(("set_element_value", (element_id, value)))
        if value in self.accept_direct:
            idx = self.wheel_ids.index(element_id)
            self.wheel_values[idx] = value
        return {"status": "ok"}

    async def select_picker_wheel_value(
        self, element_id: str, order: str = "next", offset: float = 0.12
    ) -> dict[str, Any]:
        self.calls.append(("select_picker_wheel_value", (element_id, order, round(offset, 2))))
        if self.frozen:
            return {"status": "ok"}
        idx = self.wheel_ids.index(element_id)
        cur = int(self.wheel_values[idx].rstrip(self.suffix))
        delta = self.step_delta_by_offset.get(round(offset, 2), 1)
        new_val = max(0, cur + delta if order == "next" else cur - delta)
        self.wheel_values[idx] = str(new_val)
        return {"status": "ok"}


async def test_ios_picker_stage1_normalizes_zero_padded_candidate() -> None:
    wda = _StrictFormatPickerWda(values=["54"], suffix="分", accept_direct={"00"})
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    res = await driver.set_picker_value("mock-ios-01", "0分", wheel_index=0)
    assert res["ok"] is True
    assert res["stage"] == "direct_value"
    assert res["steps"] == 1
    assert res["after"] == "00分"
    assert res["current_value"] == "00分"
    assert res["format_hint"] == "numeric(width=2, suffix='分', example='00分')"
    assert wda.calls[0] == ("set_element_value", ("wheel-0", "00"))


async def test_ios_picker_stage2_uses_larger_initial_offset_for_far_target() -> None:
    # From 54 -> 00 (diff=54): initial offset 0.18 jumps by 10/step, overshoots on 0?, shrinks
    wda = _StrictFormatPickerWda(
        values=["54"],
        suffix="分",
        accept_direct=set(),
        step_delta_by_offset={0.18: 20, 0.14: 5, 0.12: 2, 0.08: 1},
    )
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    res = await driver.set_picker_value("mock-ios-01", "00分", wheel_index=0, max_steps=15)
    assert res["ok"] is True
    assert res["stage"] == "adaptive_step"
    assert res["after"] == "00分"
    step_calls = [c[1] for c in wda.calls if c[0] == "select_picker_wheel_value"]
    assert step_calls[0] == ("wheel-0", "previous", 0.18)
    # 54 -> 34 -> 14 -> 0 (max clamped to 0) in only 3 adaptive steps!
    assert len(step_calls) <= 4
    assert res["format_hint"] == "numeric(width=2, suffix='分', example='00分')"


async def test_ios_picker_stage3_exhausted_includes_format_hint() -> None:
    wda = _StrictFormatPickerWda(values=["40"], suffix="分", frozen=True)
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    res = await driver.set_picker_value("mock-ios-01", "0分", wheel_index=0, max_steps=10)
    assert res["ok"] is False
    assert res["stage"] == "exhausted"
    assert res["current_value"] == "40分"
    assert res["format_hint"] == "numeric(width=2, suffix='分', example='40分')"
