"""Unit tests for CompositeDeviceDriver and hybrid runtime mode."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

import backend.mcp_server as mcp_server
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.base import DeviceDriver
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.models import (
    DeviceFormFactor,
    DeviceInfo,
    QaIssue,
    UiNode,
    WebInspectResult,
)
from backend.core.runtime import create_fleet_runtime
from tests.helpers import make_test_device


class _StubDriver:
    """Minimal async DeviceDriver double that records delegated calls."""

    def __init__(
        self,
        devices: list[DeviceInfo],
        *,
        tag: str,
        fail_list: Exception | None = None,
        list_delay: float = 0.0,
    ) -> None:
        self._devices = {d.serial: d for d in devices}
        self.tag = tag
        self.fail_list = fail_list
        self.list_delay = list_delay
        self.list_calls = 0
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def list_devices(self) -> list[DeviceInfo]:
        self.list_calls += 1
        if self.list_delay > 0:
            await asyncio.sleep(self.list_delay)
        if self.fail_list is not None:
            raise self.fail_list
        return list(self._devices.values())

    async def get_device(self, serial: str) -> DeviceInfo:
        self.calls.append(("get_device", serial, {}))
        return self._devices[serial]

    async def take_screenshot(self, serial: str) -> bytes:
        self.calls.append(("take_screenshot", serial, {}))
        return f"png:{self.tag}:{serial}".encode()

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        self.calls.append(("get_ui_tree", serial, {"xpath": xpath}))
        return [
            UiNode(
                ref=f"{self.tag}-n1",
                **{"class": "android.widget.Button"},
                text=self.tag,
                bounds="[0,0][100,40]",
                clickable=True,
            )
        ]

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            ("tap_element", serial, {"text": text, "resource_id": resource_id, "desc": desc})
        )
        return {"status": "ok", "driver": self.tag, "serial": serial}

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "input_text_safe",
                serial,
                {"text": text, "resource_id": resource_id, "clear_first": clear_first},
            )
        )
        return {"status": "ok", "driver": self.tag, "serial": serial, "text": text}

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        self.calls.append(("tap_coordinates", serial, {"x_pct": x_pct, "y_pct": y_pct}))
        return {"status": "ok", "driver": self.tag, "serial": serial}

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "swipe",
                serial,
                {
                    "x1_pct": x1_pct,
                    "y1_pct": y1_pct,
                    "x2_pct": x2_pct,
                    "y2_pct": y2_pct,
                    "duration_ms": duration_ms,
                },
            )
        )
        return {"status": "ok", "driver": self.tag, "serial": serial, "duration_ms": duration_ms}

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        self.calls.append(("keyevent", serial, {"keycode": keycode}))
        return {"status": "ok", "driver": self.tag, "serial": serial, "keycode": keycode}

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        self.calls.append(("set_scroll", serial, {"percent": percent}))
        return {"status": "ok", "driver": self.tag, "serial": serial, "scroll_percent": percent}

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        self.calls.append(
            ("web_open_and_inspect", serial, {"url": url, "clear_cache": clear_cache})
        )
        return WebInspectResult(
            serial=serial,
            url=url,
            latency_ms=42,
            lcp_sec=1.1,
            screenshot_b64="",
            qa_issues=[],
        )

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]:
        self.calls.append(("run_visual_qa", serial, {"url": url}))
        return []


class _ExtendedStubDriver(_StubDriver):
    """Stub driver that also implements optional perform_action and set_soft_keyboard."""

    async def perform_action(
        self, serial: str, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.calls.append(("perform_action", serial, {"action": action, "params": params}))
        return {"status": "ok", "driver": self.tag, "serial": serial, "action": action}

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]:
        self.calls.append(("set_soft_keyboard", serial, {"visible": visible}))
        return {
            "status": "ok",
            "driver": self.tag,
            "serial": serial,
            "soft_keyboard_visible": bool(visible),
        }


async def test_composite_driver_combines_devices_and_satisfies_protocol() -> None:
    android_dev = make_test_device(
        serial="mock-android-01",
        name="Test mock-android-01",
        os="Android SDK 35",
        browser="Chrome",
        viewport="390x844",
        width=390,
        height=844,
        form_factor=DeviceFormFactor.PHONE,
    )
    ios_dev = make_test_device(
        serial="mock-ios-01",
        name="Test mock-ios-01",
        os="iOS 18.2",
        browser="Safari",
        viewport="390x844",
        width=390,
        height=844,
        form_factor=DeviceFormFactor.PHONE,
    )
    android = _ExtendedStubDriver([android_dev], tag="android")
    ios = _StubDriver([ios_dev], tag="ios")

    composite = CompositeDeviceDriver([android, ios])
    assert isinstance(composite, DeviceDriver)

    devices = await composite.list_devices()
    assert [d.serial for d in devices] == ["mock-android-01", "mock-ios-01"]
    assert android.list_calls == 1
    assert ios.list_calls == 1


async def test_composite_driver_isolates_list_devices_exceptions() -> None:
    android_dev = make_test_device(
        serial="mock-android-01",
        name="Test mock-android-01",
        os="Android SDK 35",
        browser="Chrome",
        viewport="390x844",
        width=390,
        height=844,
        form_factor=DeviceFormFactor.PHONE,
    )
    ios_dev = make_test_device(
        serial="mock-ios-01",
        name="Test mock-ios-01",
        os="iOS 18.2",
        browser="Safari",
        viewport="390x844",
        width=390,
        height=844,
        form_factor=DeviceFormFactor.PHONE,
    )

    # Android fails, iOS succeeds
    composite_ios_only = CompositeDeviceDriver(
        [
            _StubDriver([android_dev], tag="android", fail_list=RuntimeError("adb offline")),
            _StubDriver([ios_dev], tag="ios"),
        ]
    )
    devices = await composite_ios_only.list_devices()
    assert [d.serial for d in devices] == ["mock-ios-01"]

    # iOS fails, Android succeeds
    composite_android_only = CompositeDeviceDriver(
        [
            _StubDriver([android_dev], tag="android"),
            _StubDriver([ios_dev], tag="ios", fail_list=OSError("usbmux unavailable")),
        ]
    )
    devices = await composite_android_only.list_devices()
    assert [d.serial for d in devices] == ["mock-android-01"]


async def test_composite_driver_routes_per_device_calls_to_owning_driver() -> None:
    android_dev = make_test_device(
        serial="mock-android-01",
        name="Test mock-android-01",
        os="Android SDK 35",
        browser="Chrome",
        viewport="390x844",
        width=390,
        height=844,
        form_factor=DeviceFormFactor.PHONE,
    )
    ios_dev = make_test_device(
        serial="mock-ios-01",
        name="Test mock-ios-01",
        os="iOS 18.2",
        browser="Safari",
        viewport="390x844",
        width=390,
        height=844,
        form_factor=DeviceFormFactor.PHONE,
    )
    android = _ExtendedStubDriver([android_dev], tag="android")
    ios = _StubDriver([ios_dev], tag="ios")
    composite = CompositeDeviceDriver([android, ios])

    # Cold call before list_devices() triggers a single refresh and routes properly
    shot_android = await composite.take_screenshot("mock-android-01")
    assert shot_android == b"png:android:mock-android-01"
    assert android.list_calls == 1
    assert ios.list_calls == 1

    # Subsequent calls hit the cached routing map without re-listing
    shot_ios = await composite.take_screenshot("mock-ios-01")
    assert shot_ios == b"png:ios:mock-ios-01"
    assert android.list_calls == 1
    assert ios.list_calls == 1

    dev_a = await composite.get_device("mock-android-01")
    dev_i = await composite.get_device("mock-ios-01")
    assert dev_a.serial == "mock-android-01"
    assert dev_i.serial == "mock-ios-01"

    inspect_a = await composite.web_open_and_inspect(
        "mock-android-01", "http://localhost:3000/checkout", clear_cache=True
    )
    inspect_i = await composite.web_open_and_inspect(
        "mock-ios-01", "http://localhost:3000/checkout", clear_cache=False
    )
    assert inspect_a.serial == "mock-android-01"
    assert inspect_i.serial == "mock-ios-01"

    assert (await composite.get_ui_tree("mock-android-01"))[0].ref == "android-n1"
    assert (await composite.get_ui_tree("mock-ios-01"))[0].ref == "ios-n1"
    assert (await composite.tap_element("mock-android-01", text="Pay"))["driver"] == "android"
    assert (await composite.input_text_safe("mock-ios-01", "hello"))["driver"] == "ios"
    assert (await composite.tap_coordinates("mock-android-01", 50.0, 50.0))["driver"] == "android"
    assert (await composite.swipe("mock-ios-01", 50.0, 80.0, 50.0, 20.0))["driver"] == "ios"
    assert (await composite.keyevent("mock-android-01", "KEYCODE_BACK"))["driver"] == "android"
    assert (await composite.set_scroll("mock-ios-01", 40))["driver"] == "ios"
    assert await composite.run_visual_qa("mock-android-01", "http://localhost:3000/checkout") == []

    # Optional methods work when supported and raise NotImplementedError otherwise
    action_res = await composite.perform_action("mock-android-01", "nav_back")
    assert action_res["driver"] == "android"
    kbd_res = await composite.set_soft_keyboard("mock-android-01", visible=True)
    assert kbd_res["soft_keyboard_visible"] is True

    with pytest.raises(NotImplementedError):
        await composite.perform_action("mock-ios-01", "nav_back")
    with pytest.raises(NotImplementedError):
        await composite.set_soft_keyboard("mock-ios-01", visible=True)

    # Confirm no cross-routing occurred
    assert all(serial == "mock-android-01" for _, serial, _ in android.calls)
    assert all(serial == "mock-ios-01" for _, serial, _ in ios.calls)


async def test_composite_driver_unknown_serial_raises_key_error() -> None:
    android = _StubDriver(
        [
            make_test_device(
                serial="mock-android-01",
                name="Test mock-android-01",
                os="Android SDK 35",
                browser="Chrome",
                viewport="390x844",
                width=390,
                height=844,
                form_factor=DeviceFormFactor.PHONE,
            )
        ],
        tag="android",
    )
    ios = _StubDriver(
        [
            make_test_device(
                serial="mock-ios-01",
                name="Test mock-ios-01",
                os="iOS 18.2",
                browser="Safari",
                viewport="390x844",
                width=390,
                height=844,
                form_factor=DeviceFormFactor.PHONE,
            )
        ],
        tag="ios",
    )
    composite = CompositeDeviceDriver([android, ios])

    with pytest.raises(KeyError, match="Device not found") as exc_unknown:
        await composite.take_screenshot("unknown-serial-99")
    assert "unknown-serial-99" not in str(exc_unknown.value)

    # Refresh was attempted once for the unknown serial
    assert android.list_calls == 1
    assert ios.list_calls == 1


def test_runtime_hybrid_mode_and_existing_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_DRIVER", "hybrid")
    hybrid_env_rt = create_fleet_runtime(output_dir=tmp_path)
    assert hybrid_env_rt.driver_mode == "hybrid"
    assert isinstance(hybrid_env_rt.fleet.driver, CompositeDeviceDriver)
    assert len(hybrid_env_rt.fleet.driver.drivers) == 2
    assert isinstance(hybrid_env_rt.fleet.driver.drivers[0], AndroidAdbDriver)
    assert isinstance(hybrid_env_rt.fleet.driver.drivers[1], IosWebKitDriver)

    hybrid_arg_rt = create_fleet_runtime(driver_mode="hybrid", output_dir=tmp_path)
    assert hybrid_arg_rt.driver_mode == "hybrid"
    assert isinstance(hybrid_arg_rt.fleet.driver, CompositeDeviceDriver)

    # Existing modes remain unchanged
    mock_rt = create_fleet_runtime(driver_mode="mock", output_dir=tmp_path)
    android_rt = create_fleet_runtime(driver_mode="android", output_dir=tmp_path)
    ios_rt = create_fleet_runtime(driver_mode="ios", output_dir=tmp_path)
    assert isinstance(mock_rt.fleet.driver, MockFleetDriver)
    assert isinstance(android_rt.fleet.driver, AndroidAdbDriver)
    assert isinstance(ios_rt.fleet.driver, IosWebKitDriver)


def test_mcp_server_cli_accepts_hybrid_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_fleet_runtime(driver_mode: str | None = None) -> Any:
        captured["driver_mode"] = driver_mode
        return create_fleet_runtime(driver_mode="mock", output_dir=tmp_path)

    class _DummyServer:
        def run(self, transport: str = "stdio") -> None:
            captured["transport"] = transport

    monkeypatch.setattr(mcp_server, "create_fleet_runtime", fake_create_fleet_runtime)
    monkeypatch.setattr(mcp_server, "create_mcp_server", lambda *a, **kw: _DummyServer())

    mcp_server.main(["--driver", "hybrid", "--transport", "stdio"])
    assert captured["driver_mode"] == "hybrid"
    assert captured["transport"] == "stdio"
