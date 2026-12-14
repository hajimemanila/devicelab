"""Unit tests for Tier-2 IosWebKitDriver (all hardware/proxy interactions mocked)."""

from __future__ import annotations

import io
import json
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from backend.core.drivers import ios_webkit as ios_mod
from backend.core.drivers.ios_webkit import IosWebKitDriver, parse_usbmux_devices
from backend.core.models import DeviceFormFactor


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (60, 100), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_parse_usbmux_devices_iphone_and_ipad_mapping() -> None:
    payload = json.dumps(
        [
            {
                "UniqueDeviceID": "mock-ios-udid-01",
                "DeviceName": "Test iPhone 16 Pro",
                "ProductType": "iPhone17,1",
                "DeviceClass": "iPhone",
                "ProductVersion": "18.4",
            },
            {
                "UniqueDeviceID": "mock-ipad-udid-02",
                "DeviceName": "Test iPad Air",
                "ProductType": "iPad14,8",
                "DeviceClass": "iPad",
                "ProductVersion": "18.4",
            },
            {
                "UniqueDeviceID": "../bad-serial",
                "ProductType": "iPhone16,1",
            },
        ]
    )
    devices = parse_usbmux_devices(payload, {"mock-ios-udid-01": "http://localhost:3000/pricing"})
    assert len(devices) == 2

    iphone, ipad = devices
    assert iphone.serial == "mock-ios-udid-01"
    assert iphone.name == "Test iPhone 16 Pro"
    assert iphone.os == "iOS 18.4"
    assert iphone.form_factor == DeviceFormFactor.PHONE
    assert (iphone.width, iphone.height) == (402, 874)
    assert iphone.viewport == "402x874"
    assert iphone.browser == "Safari"
    assert iphone.protocol == "WebKit Inspector"
    assert iphone.capabilities == ["visual_qa"]
    assert iphone.current_url == "http://localhost:3000/pricing"

    assert ipad.serial == "mock-ipad-udid-02"
    assert ipad.name == "Test iPad Air"
    assert ipad.os == "iPadOS 18.4"
    assert ipad.form_factor == DeviceFormFactor.TABLET
    assert (ipad.width, ipad.height) == (820, 1180)
    assert ipad.viewport == "820x1180"
    assert ipad.capabilities == ["visual_qa"]


@pytest.mark.asyncio
async def test_ios_driver_list_devices_handles_missing_binary_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver()

    # FileNotFoundError -> safe empty list
    def _missing(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("pymobiledevice3 not found")

    monkeypatch.setattr(ios_mod.subprocess, "run", _missing)
    assert await driver.list_devices() == []

    # TimeoutExpired -> safe empty list
    def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="pymobiledevice3", timeout=10.0)

    monkeypatch.setattr(ios_mod.subprocess, "run", _timeout)
    assert await driver.list_devices() == []

    # Non-zero exit -> safe empty list
    def _nonzero(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="err")

    monkeypatch.setattr(ios_mod.subprocess, "run", _nonzero)
    assert await driver.list_devices() == []

    # Valid stdout JSON -> parsed devices
    sample = json.dumps(
        [
            {
                "UniqueDeviceID": "mock-ios-udid-01",
                "DeviceName": "Lab iPhone",
                "ProductType": "iPhone16,1",
                "DeviceClass": "iPhone",
                "ProductVersion": "18.3",
            }
        ]
    )

    def _ok(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=sample, stderr="")

    monkeypatch.setattr(ios_mod.subprocess, "run", _ok)
    listed = await driver.list_devices()
    assert len(listed) == 1
    assert listed[0].serial == "mock-ios-udid-01"
    assert listed[0].form_factor == DeviceFormFactor.PHONE


@pytest.mark.asyncio
async def test_ios_driver_list_devices_omits_no_color_flag_and_strips_ansi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver()
    captured: dict[str, Any] = {}
    ansi_stdout = (
        "\x1b[32m[\x1b[0m\n"
        '  {"UniqueDeviceID": "mock-ios-udid-99", '
        '"DeviceName": "ANSI iPhone", '
        '"ProductType": "iPhone16,1", '
        '"DeviceClass": "iPhone", '
        '"ProductVersion": "18.4"}\n'
        "\x1b[32m]\x1b[0m\n"
    )

    def _ok(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env") or {}
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=ansi_stdout, stderr="")

    monkeypatch.setattr(ios_mod.subprocess, "run", _ok)
    listed = await driver.list_devices()
    assert "--no-color" not in captured["cmd"]
    assert captured["cmd"][-2:] == ["usbmux", "list"]
    assert captured["env"].get("NO_COLOR") == "1"
    assert len(listed) == 1
    assert listed[0].serial == "mock-ios-udid-99"
    assert listed[0].name == "ANSI iPhone"
    assert listed[0].os == "iOS 18.4"


@pytest.mark.asyncio
async def test_ios_driver_webkit_proxy_inspect_scroll_and_visual_qa(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver(proxy_port=9221)
    sent_commands: list[dict[str, Any]] = []

    class _FakeWs:
        def __init__(self) -> None:
            self._queue: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            sent_commands.append(msg)
            method = msg["method"]
            if method == "Runtime.evaluate":
                if "scrollTo" in msg["params"]["expression"]:
                    val: Any = 65
                else:
                    val = {
                        "readyState": "complete",
                        "lcpSec": 0.92,
                        "scrollWidth": 520,
                        "innerWidth": 393,
                        "innerHeight": 852,
                        "overflowSelector": ".wide-table",
                        "overflowBbox": {"left": 0.0, "top": 20.0, "width": 100.0, "height": 15.0},
                    }
                reply = {"id": msg["id"], "result": {"result": {"value": val}}}
            else:
                reply = {"id": msg["id"], "result": {}}
            self._queue.append(json.dumps(reply))

        async def recv(self) -> str:
            return self._queue.pop(0)

    @asynccontextmanager
    async def _fake_ws_connect(ws_url: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        assert ws_url == "ws://127.0.0.1:9221/devtools/page/1"
        yield _FakeWs()

    async def _fake_targets() -> list[dict[str, Any]]:
        return [
            {
                "type": "page",
                "deviceId": "mock-ios-udid-01",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9221/devtools/page/1",
            }
        ]

    async def _fake_shot(serial: str) -> bytes:
        return _png_bytes((40, 80, 120))

    monkeypatch.setattr(driver, "_fetch_proxy_targets", _fake_targets)
    monkeypatch.setattr(ios_mod.websockets, "connect", _fake_ws_connect)
    monkeypatch.setattr(driver, "take_screenshot", _fake_shot)

    res = await driver.web_open_and_inspect(
        "mock-ios-udid-01", "http://localhost:3000/checkout", clear_cache=True
    )
    assert res.serial == "mock-ios-udid-01"
    assert res.url == "http://localhost:3000/checkout"
    assert res.lcp_sec == 0.92
    assert res.black_screen_detected is False
    assert len(res.qa_issues) == 1
    assert res.qa_issues[0].id == "ios-horizontal-overflow-1"
    assert res.qa_issues[0].selector == ".wide-table"
    assert [c["method"] for c in sent_commands] == [
        "Network.clearBrowserCache",
        "Page.navigate",
        "Runtime.evaluate",
    ]

    # set_scroll runs window.scrollTo via Runtime.evaluate
    scroll_res = await driver.set_scroll("mock-ios-udid-01", 65)
    assert scroll_res == {"status": "ok", "serial": "mock-ios-udid-01", "scroll_percent": 65}
    assert sent_commands[-1]["method"] == "Runtime.evaluate"
    assert "scrollTo" in sent_commands[-1]["params"]["expression"]

    # run_visual_qa propagates overflow issue and detects black screen when screenshot is blank
    issues = await driver.run_visual_qa("mock-ios-udid-01", "http://localhost:3000/checkout")
    assert len(issues) == 1
    assert issues[0].id == "ios-horizontal-overflow-1"

    async def _black_shot(serial: str) -> bytes:
        return _png_bytes((0, 0, 0))

    monkeypatch.setattr(driver, "take_screenshot", _black_shot)
    black_issues = await driver.run_visual_qa("mock-ios-udid-01", "http://localhost:3000/secure")
    assert len(black_issues) == 1
    assert black_issues[0].id == "ios-black-screen"


@pytest.mark.asyncio
async def test_ios_driver_degrades_gracefully_when_proxy_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver(proxy_port=9221)

    async def _empty_targets() -> list[dict[str, Any]]:
        return []

    async def _fake_shot(serial: str) -> bytes:
        return _png_bytes((20, 40, 80))

    monkeypatch.setattr(driver, "_fetch_proxy_targets", _empty_targets)
    monkeypatch.setattr(driver, "take_screenshot", _fake_shot)

    res = await driver.web_open_and_inspect("mock-ios-udid-01", "http://localhost:3000/checkout")
    assert res.serial == "mock-ios-udid-01"
    assert res.latency_ms == 80
    assert res.lcp_sec == 1.1
    assert res.black_screen_detected is False
    assert res.qa_issues == []

    scroll_res = await driver.set_scroll("mock-ios-udid-01", 150)
    assert scroll_res == {"status": "ok", "serial": "mock-ios-udid-01", "scroll_percent": 100}


@pytest.mark.asyncio
async def test_ios_driver_rejects_invalid_serial_and_url() -> None:
    driver = IosWebKitDriver()
    for bad_serial in ("../etc/passwd", "abc;rm -rf /", ""):
        with pytest.raises(ValueError):
            await driver.get_device(bad_serial)
        with pytest.raises(ValueError):
            await driver.set_scroll(bad_serial, 10)

    for bad_url in ("javascript:alert(1)", "file:///etc/passwd", ""):
        with pytest.raises(ValueError):
            await driver.web_open_and_inspect("mock-ios-udid-01", bad_url)
        with pytest.raises(ValueError):
            await driver.run_visual_qa("mock-ios-udid-01", bad_url)


@pytest.mark.asyncio
async def test_take_screenshot_writes_and_reads_temp_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver()
    captured: dict[str, Any] = {}
    expected_png = _png_bytes((20, 40, 80))

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env", {})
        out_path = Path(cmd[-1])
        out_path.write_bytes(expected_png)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr("backend.core.drivers.ios_webkit.subprocess.run", _fake_run)

    result = await driver.take_screenshot("mock-ios-udid-01")
    assert result == expected_png
    assert captured["cmd"][1:6] == ["developer", "dvt", "screenshot", "--udid", "mock-ios-udid-01"]
    assert captured["cmd"][-1] != "-"
    assert captured["cmd"][-1].endswith(".png")
    assert captured["env"].get("NO_COLOR") == "1"
    assert not Path(captured["cmd"][-1]).exists()
