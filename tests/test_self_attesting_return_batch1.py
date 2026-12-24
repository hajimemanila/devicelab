"""Tests for Phase 9 Batch 1: self-attesting return (all_wheels & opt-in post_hint)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceInfo, UiNode
from backend.core.orchestrator import FleetOrchestrator
from backend.mcp_server import create_mcp_server


class _FakeThreeWheelWda:
    def __init__(self, *, fail_other_index: int | None = None) -> None:
        # Unsorted IDs intentionally; x-coord order is w-am, w-hr, w-min
        self.wheel_ids = ["w-min", "w-am", "w-hr"]
        self.rects = {
            "w-am": {"x": 80.0, "y": 200.0, "width": 60.0, "height": 180.0},
            "w-hr": {"x": 160.0, "y": 200.0, "width": 60.0, "height": 180.0},
            "w-min": {"x": 240.0, "y": 200.0, "width": 60.0, "height": 180.0},
        }
        self.values = {"w-am": "午前", "w-hr": "10時", "w-min": "30分"}
        self.attr_calls: list[str] = []
        self.fail_other_index = fail_other_index

    async def find_elements(self, using: str, value: str) -> list[str]:
        return list(self.wheel_ids)

    async def get_element_rect(self, element_id: str) -> dict[str, float]:
        return dict(self.rects[element_id])

    async def get_window_size(self) -> dict[str, float]:
        return {"width": 390.0, "height": 844.0}

    async def get_element_attribute(self, element_id: str, name: str) -> str | None:
        self.attr_calls.append(element_id)
        if self.fail_other_index is not None:
            sorted_ids = ["w-am", "w-hr", "w-min"]
            if element_id == sorted_ids[self.fail_other_index]:
                raise RuntimeError("other wheel read failed")
        return self.values[element_id]

    async def set_element_value(self, element_id: str, value: str) -> dict[str, Any]:
        if element_id == "w-hr" and value in ("08", "8"):
            self.values["w-hr"] = "8時"
        else:
            self.values[element_id] = value
        return {"status": "ok"}


class _FakeRegistry:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def resolve(self, serial: str) -> Any:
        return self._mapping[serial]


class _FakeTapWda:
    async def tap(self, x_norm: float, y_norm: float) -> dict[str, Any]:
        return {"status": "ok", "ok": True}

    async def get_window_size(self) -> dict[str, float]:
        return {"width": 390.0, "height": 844.0}

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "/wda/activeAppInfo":
            return {"value": {"bundleId": "com.apple.mobiletimer"}}
        return {}


async def test_ios_set_picker_value_returns_all_wheels_sorted_without_refetching_target() -> None:
    wda = _FakeThreeWheelWda()
    drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))

    res = await drv.set_picker_value("mock-ios-01", "8", wheel_index=1)
    assert res["ok"] is True
    assert res["stage"] == "direct_value"
    assert res["all_wheels"] == ["午前", "8時", "30分"]
    # Target wheel (w-hr) read twice (initial + after direct set), NOT a 3rd time for all_wheels
    assert wda.attr_calls.count("w-hr") == 2
    assert wda.attr_calls.count("w-am") == 1
    assert wda.attr_calls.count("w-min") == 1


async def test_ios_set_picker_value_omits_all_wheels_if_other_wheel_fails() -> None:
    wda = _FakeThreeWheelWda(fail_other_index=2)
    drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))

    res = await drv.set_picker_value("mock-ios-01", "8", wheel_index=1)
    assert res["ok"] is True
    assert "all_wheels" not in res


async def test_ios_tap_element_post_hint_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    wda = _FakeTapWda()
    drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    call_idx = {"n": 0}

    pre_nodes = [
        UiNode(
            ref="n1",
            cls="XCUIElementTypeNavigationBar",
            text="世界時計",
            bounds="[0,0][390,100]",
        ),
        UiNode(
            ref="n2",
            cls="XCUIElementTypeButton",
            text="アラーム",
            bounds="[100,760][200,820]",
        ),
    ]
    post_nodes = [
        UiNode(
            ref="n1",
            cls="XCUIElementTypeNavigationBar",
            text="アラーム",
            bounds="[0,0][390,100]",
        ),
        UiNode(
            ref="n2",
            cls="XCUIElementTypeButton",
            text="アラーム",
            bounds="[100,760][200,820]",
        ),
        UiNode(
            ref="n3",
            cls="XCUIElementTypeSwitch",
            text="午前8:00",
            desc="value=1",
            bounds="[300,400][370,440]",
        ),
    ]

    async def _fake_tree(_serial: str) -> list[UiNode]:
        call_idx["n"] += 1
        return pre_nodes if call_idx["n"] <= 2 else post_nodes

    monkeypatch.setattr(drv, "get_ui_tree", _fake_tree)

    # Default False -> no post_hint
    r_off = await drv.tap_element("mock-ios-01", text="アラーム")
    assert r_off["ok"] is True
    assert "post_hint" not in r_off

    # Opt-in True -> compact post_hint included
    r_on = await drv.tap_element("mock-ios-01", text="アラーム", include_post_hint=True)
    assert r_on["ok"] is True
    assert r_on["post_hint"] == {
        "active_app": "com.apple.mobiletimer",
        "element_count": 3,
        "element_count_delta": 1,
        "nav_title": "アラーム",
    }


class _FakeU2El:
    def __init__(self, *, raise_info: bool = False) -> None:
        self._raise_info = raise_info
        self.clicked = False

    def exists(self, timeout: float = 0.0) -> bool:
        return True

    @property
    def info(self) -> dict[str, Any]:
        if self._raise_info:
            raise RuntimeError("info error")
        return {
            "bounds": {"left": 100, "top": 200, "right": 300, "bottom": 400},
            "checked": self.clicked,
        }

    def click(self) -> None:
        self.clicked = True


class _FakeU2Dev:
    def __init__(self, el: _FakeU2El) -> None:
        self._el = el

    def __call__(self, **kwargs: Any) -> _FakeU2El:
        return self._el

    @property
    def info(self) -> dict[str, Any]:
        return {"currentPackageName": "com.example.settings"}


async def test_android_tap_element_post_hint_opt_in_and_error_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    el = _FakeU2El()
    drv = AndroidAdbDriver()
    monkeypatch.setattr(drv, "_connect_u2", lambda _serial: _FakeU2Dev(el))
    monkeypatch.setattr(drv, "_invalidate_qa_cache", lambda _serial: None)

    r_off = await drv.tap_element("mock-android-01", text="Toggle")
    assert r_off["status"] == "ok"
    assert "post_hint" not in r_off

    r_on = await drv.tap_element("mock-android-01", text="Toggle", include_post_hint=True)
    assert r_on["status"] == "ok"
    assert r_on["post_hint"] == {
        "active_app": "com.example.settings",
        "element_still_present": True,
        "checked": True,
    }

    el_err = _FakeU2El(raise_info=True)
    monkeypatch.setattr(drv, "_connect_u2", lambda _serial: _FakeU2Dev(el_err))
    r_err = await drv.tap_element("mock-android-01", text="Toggle", include_post_hint=False)
    assert r_err == {"status": "ok", "selector": {"text": "Toggle"}}


async def _async_val(val: Any) -> Any:
    return val


async def test_fleet_and_mcp_forward_include_post_hint_via_composite_without_double_pulse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wda = _FakeTapWda()
    ios_drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    adb_drv = AndroidAdbDriver()
    comp = CompositeDeviceDriver([adb_drv, ios_drv])
    monkeypatch.setattr(comp, "_resolve_driver", lambda _s: _async_val(ios_drv))

    async def _fake_get_device(serial: str) -> DeviceInfo:
        return DeviceInfo(
            serial=serial,
            name="Mock iOS",
            os="iOS 27.2.1",
            browser="Safari",
            viewport="390x844",
            width=390,
            height=844,
        )

    pre_nodes = [
        UiNode(
            ref="n1",
            cls="XCUIElementTypeNavigationBar",
            text="前",
            bounds="[0,0][390,100]",
        ),
        UiNode(
            ref="n2",
            cls="XCUIElementTypeButton",
            text="保存",
            bounds="[300,50][380,90]",
        ),
    ]
    post_nodes = [
        UiNode(
            ref="n1",
            cls="XCUIElementTypeNavigationBar",
            text="後",
            bounds="[0,0][390,100]",
        ),
    ]
    seq = {"n": 0}

    async def _fake_tree(_serial: str) -> list[UiNode]:
        seq["n"] += 1
        return pre_nodes if seq["n"] == 1 else post_nodes

    monkeypatch.setattr(comp, "get_device", _fake_get_device)
    monkeypatch.setattr(ios_drv, "get_ui_tree", _fake_tree)

    fleet = Fleet(comp)
    fleet.configure_action_pulse(mode="direct")
    pulses: list[dict[str, Any]] = []

    async def _spy_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "action_pulse":
            pulses.append(dict(payload))

    monkeypatch.setattr(fleet, "broadcast", _spy_broadcast)

    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(tmp_path / "bundles")
    mcp = create_mcp_server(fleet, orchestrator, bundle_gen, wda_ios_routing=True)
    _, structured = await mcp.call_tool(
        "tap_element",
        {"serial": "mock-ios-01", "text": "保存", "include_post_hint": True},
    )
    assert structured["ok"] is True
    assert structured["post_hint"] == {
        "active_app": "com.apple.mobiletimer",
        "element_count": 1,
        "element_count_delta": -1,
        "nav_title": "後",
        "source": "ios_webkit",
    }
    assert len(pulses) == 1
    assert pulses[0]["source"] == "tap_element"


async def test_fleet_tap_element_rejects_empty_selector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wda = _FakeTapWda()
    ios_drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    fleet = Fleet(ios_drv)
    called = {"tap": 0}

    async def _fail_if_called(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called["tap"] += 1
        return {"ok": True}

    monkeypatch.setattr(ios_drv, "tap_element", _fail_if_called)

    for kwargs in (
        {},
        {"text": ""},
        {"text": "   ", "resource_id": None, "desc": ""},
    ):
        res = await fleet.tap_element("mock-ios-01", **kwargs)
        assert res["ok"] is False
        assert res["status"] == "error"
        assert res["error"] == "tap_element requires at least one of text, resource_id, or desc"
        assert res["error_code"] == "invalid_argument"
        assert res["retryable"] is False
        assert isinstance(res["recovery_hint"], str) and res["recovery_hint"]
    assert called["tap"] == 0


async def test_fleet_tap_element_normalizes_post_hint_across_android_ios_and_mock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.drivers.mock_driver import MockFleetDriver

    async def _fake_android_dev(serial: str) -> DeviceInfo:
        return DeviceInfo(
            serial=serial,
            name="Mock Android",
            os="Android 15",
            browser="Chrome",
            viewport="412x915",
            width=412,
            height=915,
        )

    async def _fake_ios_dev(serial: str) -> DeviceInfo:
        return DeviceInfo(
            serial=serial,
            name="Mock iOS",
            os="iOS 18",
            browser="Safari",
            viewport="390x844",
            width=390,
            height=844,
        )

    # 1. Android driver via Fleet -> preserves Android keys + adds source="android_adb"
    el = _FakeU2El()
    adb_drv = AndroidAdbDriver()
    monkeypatch.setattr(adb_drv, "get_device", _fake_android_dev)
    monkeypatch.setattr(adb_drv, "_connect_u2", lambda _serial: _FakeU2Dev(el))
    monkeypatch.setattr(adb_drv, "_invalidate_qa_cache", lambda _serial: None)
    adb_fleet = Fleet(adb_drv)
    android_res = await adb_fleet.tap_element(
        "mock-android-01", text="Toggle", include_post_hint=True
    )
    assert android_res["status"] == "ok"
    assert android_res["post_hint"] == {
        "active_app": "com.example.settings",
        "element_still_present": True,
        "checked": True,
        "source": "android_adb",
    }

    # 2. iOS driver via Fleet -> preserves iOS keys + adds source="ios_webkit" without screenshots
    wda = _FakeTapWda()
    ios_drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    monkeypatch.setattr(ios_drv, "get_device", _fake_ios_dev)
    pre_ios = [
        UiNode(ref="n1", cls="XCUIElementTypeNavigationBar", text="前", bounds="[0,0][390,100]"),
        UiNode(ref="n2", cls="XCUIElementTypeButton", text="保存", bounds="[300,50][380,90]"),
    ]
    post_ios = [
        UiNode(ref="n1", cls="XCUIElementTypeNavigationBar", text="後", bounds="[0,0][390,100]"),
    ]
    ios_calls = {"n": 0, "screenshots": 0}

    async def _ios_tree(_serial: str) -> list[UiNode]:
        ios_calls["n"] += 1
        return pre_ios if ios_calls["n"] == 1 else post_ios

    async def _fail_screenshot(_serial: str) -> bytes:
        ios_calls["screenshots"] += 1
        raise AssertionError("tap_element must not take extra iOS screenshots")

    monkeypatch.setattr(ios_drv, "get_ui_tree", _ios_tree)
    monkeypatch.setattr(ios_drv, "take_screenshot", _fail_screenshot)
    ios_fleet = Fleet(ios_drv)
    ios_res = await ios_fleet.tap_element("mock-ios-01", text="保存", include_post_hint=True)
    assert ios_res["ok"] is True
    assert ios_res["post_hint"] == {
        "active_app": "com.apple.mobiletimer",
        "element_count": 1,
        "element_count_delta": -1,
        "nav_title": "後",
        "source": "ios_webkit",
    }
    assert ios_calls["screenshots"] == 0

    # 3. Mock driver (no native include_post_hint) -> Fleet UI-tree fallback with fleet_fallback
    mock_drv = MockFleetDriver()
    mock_fleet = Fleet(mock_drv)
    pre_mock = [
        UiNode(ref="r0", cls="XCUIElementTypeApplication", text="DemoApp", bounds="[0,0][390,844]"),
        UiNode(ref="b1", cls="XCUIElementTypeButton", text="Pay Now", bounds="[50,500][340,560]"),
    ]
    post_mock = [
        UiNode(ref="r0", cls="XCUIElementTypeApplication", text="DemoApp", bounds="[0,0][390,844]"),
        UiNode(ref="n1", cls="XCUIElementTypeNavigationBar", text="Done", bounds="[0,0][390,100]"),
        UiNode(
            ref="t1",
            cls="XCUIElementTypeStaticText",
            text="Success",
            bounds="[50,300][340,360]",
        ),
    ]
    mock_tree_calls = {"n": 0}
    orig_mock_tap = mock_drv.tap_element
    tapped = {"done": False}

    async def _mock_tree(_serial: str, xpath: str | None = None) -> list[UiNode]:
        mock_tree_calls["n"] += 1
        return post_mock if tapped["done"] else pre_mock

    async def _wrapped_mock_tap(
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        res = await orig_mock_tap(serial, text=text, resource_id=resource_id, desc=desc)
        tapped["done"] = True
        return res

    monkeypatch.setattr(mock_drv, "get_ui_tree", _mock_tree)
    monkeypatch.setattr(mock_drv, "tap_element", _wrapped_mock_tap)
    mock_res = await mock_fleet.tap_element(
        "mock-android-01", text="Pay Now", include_post_hint=True
    )
    assert mock_res["status"] == "ok"
    assert mock_tree_calls["n"] >= 2
    assert mock_res["post_hint"] == {
        "active_app": "DemoApp",
        "element_count": 3,
        "element_count_delta": 1,
        "element_still_present": False,
        "nav_title": "Done",
        "source": "fleet_fallback",
    }


