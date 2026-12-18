"""Unit tests for Tier-2 IosWebKitDriver (all hardware/proxy interactions mocked)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.api_server import create_app
from backend.core.drivers import ios_webkit as ios_mod
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.ios_webkit import (
    IosWebKitDriver,
    get_ios_screenshot_concurrency,
    parse_usbmux_devices,
)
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


def test_ios_screenshot_concurrency_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", raising=False)
    assert get_ios_screenshot_concurrency() == 2

    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "invalid")
    assert get_ios_screenshot_concurrency() == 2

    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "0")
    assert get_ios_screenshot_concurrency() == 1

    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "-3")
    assert get_ios_screenshot_concurrency() == 1

    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "99")
    assert get_ios_screenshot_concurrency() == 8

    monkeypatch.setenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "4")
    assert get_ios_screenshot_concurrency() == 4


@pytest.mark.asyncio
async def test_ios_screenshot_global_semaphore_limits_peak_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", raising=False)
    driver = IosWebKitDriver()
    expected_png = _png_bytes((20, 40, 80))

    lock = threading.Lock()
    state = {"active": 0, "peak": 0, "total": 0}

    def _slow_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        with lock:
            state["active"] += 1
            state["total"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            time.sleep(0.08)
            Path(cmd[-1]).write_bytes(expected_png)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr("backend.core.drivers.ios_webkit.subprocess.run", _slow_run)

    results = await asyncio.gather(*(driver.take_screenshot(f"mock-ios-0{i}") for i in range(1, 5)))
    assert all(res == expected_png for res in results)
    assert state["total"] == 4
    assert state["peak"] == 2


@pytest.mark.asyncio
async def test_android_screenshot_not_blocked_by_ios_semaphore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", raising=False)
    ios_driver = IosWebKitDriver()
    android_driver = AndroidAdbDriver()
    ios_png = _png_bytes((10, 20, 30))
    android_png = _png_bytes((40, 50, 60))

    gate = threading.Event()
    entered_lock = threading.Lock()
    entered = {"count": 0}
    both_held = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "screencap" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=android_png, stderr=b"")
        with entered_lock:
            entered["count"] += 1
            if entered["count"] == 2:
                loop.call_soon_threadsafe(both_held.set)
        gate.wait(timeout=5.0)
        Path(cmd[-1]).write_bytes(ios_png)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    ios_tasks = [
        asyncio.create_task(ios_driver.take_screenshot("mock-ios-01")),
        asyncio.create_task(ios_driver.take_screenshot("mock-ios-02")),
    ]
    try:
        await asyncio.wait_for(both_held.wait(), timeout=2.0)
        android_result = await asyncio.wait_for(
            android_driver.take_screenshot("mock-android-01"),
            timeout=1.0,
        )
        assert android_result == android_png
    finally:
        gate.set()
        ios_results = await asyncio.gather(*ios_tasks)
        assert ios_results == [ios_png, ios_png]


@pytest.mark.asyncio
async def test_ios_driver_get_device_raises_keyerror_for_unknown_serial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver()

    # Empty device list -> KeyError
    async def _empty_devices() -> list[Any]:
        return []

    monkeypatch.setattr(driver, "list_devices", _empty_devices)
    with pytest.raises(KeyError, match="iOS device not connected: nonexistent-ios-01"):
        await driver.get_device("nonexistent-ios-01")

    # Connected device resolves, while unknown serial raises KeyError
    sample = json.dumps(
        [
            {
                "UniqueDeviceID": "mock-ios-udid-01",
                "DeviceName": "Lab iPhone",
                "ProductType": "iPhone16,1",
                "DeviceClass": "iPhone",
                "ProductVersion": "18.4",
            }
        ]
    )

    def _ok(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=sample, stderr="")

    monkeypatch.undo()
    monkeypatch.setattr(ios_mod.subprocess, "run", _ok)
    found = await driver.get_device("mock-ios-udid-01")
    assert found.serial == "mock-ios-udid-01"
    assert found.name == "Lab iPhone"

    with pytest.raises(KeyError, match="iOS device not connected: nonexistent-ios-02"):
        await driver.get_device("nonexistent-ios-02")


def test_ios_api_unknown_serial_returns_404_without_state_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned_cmds: list[list[str]] = []

    def _no_devices(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        spawned_cmds.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(ios_mod.subprocess, "run", _no_devices)

    app = create_app(driver_mode="ios", output_dir=tmp_path / "audit_output")
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/devices/nonexistent-ios-01/screenshot").status_code == 404
        assert client.get("/api/devices/nonexistent-ios-02/inspect").status_code == 404
        assert client.get("/api/devices/nonexistent-ios-03/ui-tree").status_code == 404
        assert client.get("/api/devices/bad;serial/screenshot").status_code == 400

    assert len(app.state.runtime.fleet._locks) == 0
    assert len(app.state.preview_locks) == 0
    assert len(app.state.runtime.fleet._inspect_cache) == 0
    assert len(app.state.runtime.fleet.driver._current_urls) == 0
    assert all("screenshot" not in cmd for cmd in spawned_cmds)


@pytest.mark.asyncio
async def test_web_open_and_inspect_post_wda_skips_duplicate_page_navigate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    wda_client = SimpleNamespace(
        open_url=AsyncMock(return_value={"status": "ok"}),
        activate_app=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)
    captured_commands: list[list[str]] = []

    async def _fake_resolve(serial: str, target_url: str | None = None) -> str:
        return "ws://127.0.0.1:9222/devtools/page/1"

    async def _fake_send(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        captured_commands.append([method for method, _ in commands])
        return [{"id": 1, "result": {"result": {"value": '{"lcpSec":0.42,"findings":[]}'}}}]

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", _fake_resolve)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_send)
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_png_bytes((20, 40, 80))))
    monkeypatch.setattr(ios_mod.asyncio, "sleep", _fast_sleep)

    res = await driver.web_open_and_inspect(
        "mock-ios-udid-01", "https://example.com/qa", clear_cache=False
    )
    assert res.navigated is True
    assert res.navigation_method == "wda"
    assert res.lcp_sec == 0.42
    wda_client.open_url.assert_awaited_once_with("https://example.com/qa")
    assert captured_commands == [["Runtime.evaluate"]]


@pytest.mark.asyncio
async def test_web_open_and_inspect_post_wda_clear_cache_clears_and_reloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    wda_client = SimpleNamespace(
        open_url=AsyncMock(return_value={"status": "ok"}),
        activate_app=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)
    captured_commands: list[list[str]] = []

    async def _fake_resolve(serial: str, target_url: str | None = None) -> str:
        return "ws://127.0.0.1:9222/devtools/page/1"

    async def _fake_send(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        captured_commands.append([method for method, _ in commands])
        return [
            {"id": len(commands), "result": {"result": {"value": '{"lcpSec":0.5,"findings":[]}'}}}
        ]

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", _fake_resolve)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_send)
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_png_bytes((20, 40, 80))))
    monkeypatch.setattr(ios_mod.asyncio, "sleep", _fast_sleep)

    res = await driver.web_open_and_inspect(
        "mock-ios-udid-01", "https://example.com/qa", clear_cache=True
    )
    assert res.navigated is True
    assert res.navigation_method == "wda"
    assert captured_commands == [
        ["Network.clearBrowserCache", "Page.navigate", "Runtime.evaluate"]
    ]


@pytest.mark.asyncio
async def test_web_open_and_inspect_wda_failure_falls_back_to_webkit_inspector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    wda_client = SimpleNamespace(
        open_url=AsyncMock(side_effect=RuntimeError("WDA unreachable")),
        activate_app=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)
    captured_commands: list[list[str]] = []

    async def _fake_resolve(serial: str, target_url: str | None = None) -> str:
        return "ws://127.0.0.1:9222/devtools/page/1"

    async def _fake_send(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        captured_commands.append([method for method, _ in commands])
        return [
            {"id": len(commands), "result": {"result": {"value": '{"lcpSec":0.6,"findings":[]}'}}}
        ]

    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", _fake_resolve)
    monkeypatch.setattr(driver, "_ensure_safari_foreground", AsyncMock(return_value=True))
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_send)
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_png_bytes((20, 40, 80))))

    res = await driver.web_open_and_inspect(
        "mock-ios-udid-01", "https://example.com/qa", clear_cache=False
    )
    assert res.navigated is True
    assert res.navigation_method == "webkit_inspector"
    assert captured_commands == [["Page.navigate", "Runtime.evaluate"]]


@pytest.mark.asyncio
async def test_run_visual_qa_cache_miss_skips_prechecks_before_delegating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    driver = IosWebKitDriver(proxy_port=9221)
    ensure_fg = AsyncMock(return_value=True)
    resolve_ws = AsyncMock(return_value="ws://127.0.0.1:9222/devtools/page/1")
    fake_result = SimpleNamespace(qa_issues=[], black_screen_detected=False)
    web_open = AsyncMock(return_value=fake_result)

    monkeypatch.setattr(driver, "_ensure_safari_foreground", ensure_fg)
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", resolve_ws)
    monkeypatch.setattr(driver, "web_open_and_inspect", web_open)

    issues = await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/new-page")
    assert issues == []
    ensure_fg.assert_not_awaited()
    resolve_ws.assert_not_awaited()
    web_open.assert_awaited_once_with("mock-ios-udid-01", "https://example.com/new-page")


