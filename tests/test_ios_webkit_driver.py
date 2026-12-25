"""Unit tests for Tier-2 IosWebKitDriver (all hardware/proxy interactions mocked)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from backend.core.drivers import ios_webkit as ios_mod
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.ios_webkit import (
    IosWebKitDriver,
    get_ios_screenshot_concurrency,
    parse_usbmux_devices,
)
from backend.core.models import DeviceFormFactor
from tests.conftest import ApiClientFactory
from tests.helpers import make_solid_png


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
        return make_solid_png((40, 80, 120), width=60, height=100)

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
        return make_solid_png((0, 0, 0), width=60, height=100)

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
        return make_solid_png((20, 40, 80), width=60, height=100)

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
    expected_png = make_solid_png((20, 40, 80), width=60, height=100)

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
    expected_png = make_solid_png((20, 40, 80), width=60, height=100)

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
    ios_png = make_solid_png((10, 20, 30), width=60, height=100)
    android_png = make_solid_png((40, 50, 60), width=60, height=100)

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
    with pytest.raises(KeyError, match="iOS device not connected") as exc_empty:
        await driver.get_device("nonexistent-ios-01")
    assert "nonexistent-ios-01" not in str(exc_empty.value)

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

    with pytest.raises(KeyError, match="iOS device not connected") as exc_missing:
        await driver.get_device("nonexistent-ios-02")
    assert "nonexistent-ios-02" not in str(exc_missing.value)


def test_ios_api_unknown_serial_returns_404_without_state_leak(
    tmp_path: Path,
    make_api_client: ApiClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned_cmds: list[list[str]] = []

    def _no_devices(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        spawned_cmds.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(ios_mod.subprocess, "run", _no_devices)

    api = make_api_client(
        driver_mode="ios",
        api_token=None,
        output_dir=tmp_path / "audit_output",
        raise_server_exceptions=False,
    )
    app = api.app
    with api.client as client:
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
    monkeypatch.setattr(
        driver,
        "take_screenshot",
        AsyncMock(return_value=make_solid_png((20, 40, 80), width=60, height=100)),
    )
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
    monkeypatch.setattr(
        driver,
        "take_screenshot",
        AsyncMock(return_value=make_solid_png((20, 40, 80), width=60, height=100)),
    )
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
    monkeypatch.setattr(
        driver,
        "take_screenshot",
        AsyncMock(return_value=make_solid_png((20, 40, 80), width=60, height=100)),
    )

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


def _overflow_eval_reply(selector: str = ".wide-table") -> dict[str, Any]:
    return {
        "id": 1,
        "result": {
            "result": {
                "value": json.dumps(
                    {
                        "readyState": "complete",
                        "lcpSec": 0.45,
                        "scrollWidth": 520,
                        "innerWidth": 393,
                        "overflowSelector": selector,
                        "overflowBbox": {
                            "left": 0.0,
                            "top": 10.0,
                            "width": 100.0,
                            "height": 12.0,
                        },
                    }
                )
            }
        },
    }


@pytest.mark.asyncio
async def test_run_visual_qa_hits_recent_cache_after_web_open_and_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    wda_client = SimpleNamespace(
        open_url=AsyncMock(side_effect=RuntimeError("WDA unavailable")),
        activate_app=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)

    ensure_fg = AsyncMock(return_value=True)
    resolve_ws = AsyncMock(return_value="ws://127.0.0.1:9222/devtools/page/1")
    send_cmds = AsyncMock(return_value=[_overflow_eval_reply(".hero-banner")])
    take_shot = AsyncMock(return_value=make_solid_png((40, 80, 120), width=60, height=100))

    monkeypatch.setattr(driver, "_ensure_safari_foreground", ensure_fg)
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", resolve_ws)
    monkeypatch.setattr(driver, "_send_inspector_commands", send_cmds)
    monkeypatch.setattr(driver, "take_screenshot", take_shot)

    res = await driver.web_open_and_inspect("mock-ios-udid-01", "https://example.com/qa")
    assert len(res.qa_issues) == 1
    assert res.qa_issues[0].selector == ".hero-banner"

    cached_issues = await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/qa")
    assert len(cached_issues) == 1
    assert cached_issues[0].selector == ".hero-banner"
    assert take_shot.await_count == 1
    assert ensure_fg.await_count == 1
    assert resolve_ws.await_count == 1
    assert send_cmds.await_count == 1

    # Mutating the returned list must not corrupt cached driver state.
    cached_issues.clear()
    second_hit = await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/qa")
    assert len(second_hit) == 1
    assert second_hit[0].selector == ".hero-banner"
    assert take_shot.await_count == 1
    assert send_cmds.await_count == 1


@pytest.mark.asyncio
async def test_run_visual_qa_populates_cache_on_direct_eval_miss_for_repeat_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    driver = IosWebKitDriver(proxy_port=9221)
    driver._current_urls["mock-ios-udid-01"] = "https://example.com/qa"

    ensure_fg = AsyncMock(return_value=True)
    resolve_ws = AsyncMock(return_value="ws://127.0.0.1:9222/devtools/page/1")
    send_cmds = AsyncMock(return_value=[_overflow_eval_reply(".pricing-grid")])
    take_shot = AsyncMock(return_value=make_solid_png((40, 80, 120), width=60, height=100))

    monkeypatch.setattr(driver, "_ensure_safari_foreground", ensure_fg)
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", resolve_ws)
    monkeypatch.setattr(driver, "_send_inspector_commands", send_cmds)
    monkeypatch.setattr(driver, "take_screenshot", take_shot)

    first = await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/qa")
    assert len(first) == 1
    assert first[0].selector == ".pricing-grid"
    assert take_shot.await_count == 1
    assert send_cmds.await_count == 1

    second = await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/qa")
    assert len(second) == 1
    assert second[0].selector == ".pricing-grid"
    assert take_shot.await_count == 1
    assert send_cmds.await_count == 1
    assert ensure_fg.await_count == 1
    assert resolve_ws.await_count == 1


@pytest.mark.asyncio
async def test_run_visual_qa_cache_misses_on_different_url_or_ttl_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    now = [100.0]
    monkeypatch.setattr(ios_mod.time, "monotonic", lambda: now[0])

    wda_client = SimpleNamespace(
        open_url=AsyncMock(return_value={"status": "ok"}),
        activate_app=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)
    ensure_fg = AsyncMock(return_value=True)
    resolve_ws = AsyncMock(return_value="ws://127.0.0.1:9222/devtools/page/1")
    send_cmds = AsyncMock(return_value=[_overflow_eval_reply(".card")])
    take_shot = AsyncMock(return_value=make_solid_png((40, 80, 120), width=60, height=100))

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(driver, "_ensure_safari_foreground", ensure_fg)
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", resolve_ws)
    monkeypatch.setattr(driver, "_send_inspector_commands", send_cmds)
    monkeypatch.setattr(driver, "take_screenshot", take_shot)
    monkeypatch.setattr(ios_mod.asyncio, "sleep", _fast_sleep)

    await driver.web_open_and_inspect("mock-ios-udid-01", "https://example.com/page-a")
    assert take_shot.await_count == 1

    # Different URL misses cache and delegates to web_open_and_inspect.
    await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/page-b")
    assert take_shot.await_count == 2
    assert send_cmds.await_count == 2

    # Within TTL -> cache hit for page-b.
    now[0] = 100.0 + ios_mod._QA_CACHE_TTL_SEC - 0.1
    await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/page-b")
    assert take_shot.await_count == 2
    assert send_cmds.await_count == 2

    # Past TTL -> cache miss and fresh direct evaluation + screenshot.
    now[0] = 100.0 + ios_mod._QA_CACHE_TTL_SEC + 0.1
    await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/page-b")
    assert take_shot.await_count == 3
    assert send_cmds.await_count == 3
    assert ensure_fg.await_count == 1


@pytest.mark.asyncio
async def test_qa_cache_invalidated_by_set_scroll_open_app_and_clear_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    wda_client = SimpleNamespace(
        open_url=AsyncMock(return_value={"status": "ok"}),
        launch_app=AsyncMock(return_value={"status": "ok"}),
        activate_app=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)
    ensure_fg = AsyncMock(return_value=True)
    resolve_ws = AsyncMock(return_value="ws://127.0.0.1:9222/devtools/page/1")
    send_cmds = AsyncMock(return_value=[_overflow_eval_reply(".table")])
    take_shot = AsyncMock(return_value=make_solid_png((40, 80, 120), width=60, height=100))

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(driver, "_ensure_safari_foreground", ensure_fg)
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", resolve_ws)
    monkeypatch.setattr(driver, "_send_inspector_commands", send_cmds)
    monkeypatch.setattr(driver, "take_screenshot", take_shot)
    monkeypatch.setattr(ios_mod.asyncio, "sleep", _fast_sleep)

    # Populate cache for two devices to also verify per-serial isolation.
    await driver.web_open_and_inspect("mock-ios-udid-01", "https://example.com/qa")
    await driver.web_open_and_inspect("mock-ios-udid-02", "https://example.com/qa")
    assert "mock-ios-udid-01" in driver._recent_qa_cache
    assert "mock-ios-udid-02" in driver._recent_qa_cache
    assert take_shot.await_count == 2

    # 1. set_scroll invalidates only the scrolled serial.
    await driver.set_scroll("mock-ios-udid-01", 50)
    assert "mock-ios-udid-01" not in driver._recent_qa_cache
    assert "mock-ios-udid-02" in driver._recent_qa_cache
    await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/qa")
    assert take_shot.await_count == 3

    # Serial 02 still hits its cache.
    await driver.run_visual_qa("mock-ios-udid-02", "https://example.com/qa")
    assert take_shot.await_count == 3

    # 2. open_app invalidates the serial's cache.
    open_res = await driver.open_app("mock-ios-udid-01", "com.apple.Preferences")
    assert open_res["ok"] is True
    assert "mock-ios-udid-01" not in driver._recent_qa_cache
    await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/qa")
    assert take_shot.await_count == 4

    # 3. web_open_and_inspect(..., clear_cache=True) invalidates prior cache even if new eval fails.
    send_cmds.side_effect = RuntimeError("Inspector disconnected")
    await driver.web_open_and_inspect(
        "mock-ios-udid-01", "https://example.com/qa", clear_cache=True
    )
    assert "mock-ios-udid-01" not in driver._recent_qa_cache
    assert take_shot.await_count == 5

    send_cmds.side_effect = None
    await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/qa")
    assert take_shot.await_count == 6


@pytest.mark.asyncio
async def test_web_open_and_inspect_skips_qa_cache_on_black_screen_or_eval_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    wda_client = SimpleNamespace(
        open_url=AsyncMock(return_value={"status": "ok"}),
        activate_app=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)
    ensure_fg = AsyncMock(return_value=True)
    resolve_ws = AsyncMock(return_value="ws://127.0.0.1:9222/devtools/page/1")
    send_cmds = AsyncMock(return_value=[_overflow_eval_reply(".modal")])
    take_shot = AsyncMock(return_value=make_solid_png((0, 0, 0), width=60, height=100))

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(driver, "_ensure_safari_foreground", ensure_fg)
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", resolve_ws)
    monkeypatch.setattr(driver, "_send_inspector_commands", send_cmds)
    monkeypatch.setattr(driver, "take_screenshot", take_shot)
    monkeypatch.setattr(ios_mod.asyncio, "sleep", _fast_sleep)

    # Case A: black screen must not be cached so run_visual_qa still detects live black screen.
    res_black = await driver.web_open_and_inspect("mock-ios-udid-01", "https://example.com/secure")
    assert res_black.black_screen_detected is True
    assert "mock-ios-udid-01" not in driver._recent_qa_cache

    issues_black = await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/secure")
    assert len(issues_black) == 1
    assert issues_black[0].id == "ios-black-screen"
    assert take_shot.await_count == 2
    assert "mock-ios-udid-01" not in driver._recent_qa_cache

    # Case B: failed _IOS_INSPECT_JS evaluation (eval_metrics is None) must not be cached.
    take_shot.return_value = make_solid_png((40, 80, 120), width=60, height=100)
    send_cmds.return_value = [{"id": 1, "error": {"code": -32000, "message": "eval failed"}}]
    res_fail = await driver.web_open_and_inspect("mock-ios-udid-01", "https://example.com/flaky")
    assert res_fail.qa_issues == []
    assert "mock-ios-udid-01" not in driver._recent_qa_cache

    # Subsequent run_visual_qa re-checks live state and recovers.
    send_cmds.return_value = [_overflow_eval_reply(".recovered")]
    issues_recovered = await driver.run_visual_qa("mock-ios-udid-01", "https://example.com/flaky")
    assert len(issues_recovered) == 1
    assert issues_recovered[0].selector == ".recovered"
    assert take_shot.await_count == 4
    assert "mock-ios-udid-01" in driver._recent_qa_cache


@pytest.mark.asyncio
async def test_ios_webkit_driver_sanitizes_errors_across_methods(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from backend.core.errors import DeviceLabDriverError, ErrorCode

    serial = "mock-ios-secret-udid-01"
    secret_path = "/Users/tester/.devicelab/wda.sock"
    secret_detail = f"raw failure at {secret_path} for {serial} stderr=secret-blob"

    # Keep global semaphore concurrency invariant at 2.
    monkeypatch.delenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", raising=False)
    assert get_ios_screenshot_concurrency() == 2

    class _ExplodingWda:
        async def get_source(self) -> str:
            raise OSError(61, secret_detail)

        async def tap(self, _x: float, _y: float) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

        async def swipe(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

        async def dismiss_keyboard(self) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

        async def accept_alert(self) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

        async def _request_with_session(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

        async def open_url(self, _url: str) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

        async def launch_app(self, _bundle_id: str) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

    driver = IosWebKitDriver(wda_client=_ExplodingWda())  # type: ignore[arg-type]

    # take_screenshot: OSError and non-zero returncode omit raw path/stderr/serial
    def _raise_os(*_a: Any, **_kw: Any) -> Any:
        raise FileNotFoundError(2, secret_detail, secret_path)

    monkeypatch.setattr(ios_mod.subprocess, "run", _raise_os)
    with caplog.at_level("WARNING"), pytest.raises(DeviceLabDriverError) as exc_shot_os:
        await driver.take_screenshot(serial)
    assert exc_shot_os.value.error_code == ErrorCode.DRIVER_SCREENSHOT_FAILED  # type: ignore[attr-defined]
    assert secret_path not in str(exc_shot_os.value)
    assert "secret-blob" not in str(exc_shot_os.value)
    assert "FileNotFoundError (errno=2)" in str(exc_shot_os.value)

    monkeypatch.setattr(
        ios_mod.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 1, stdout=b"", stderr=secret_detail.encode()
        ),
    )
    with pytest.raises(DeviceLabDriverError, match=r"iOS screenshot capture failed \(rc=1\)") as e:
        await driver.take_screenshot(serial)
    assert secret_path not in str(e.value)
    assert "secret-blob" not in str(e.value)

    # get_ui_tree
    with pytest.raises(DeviceLabDriverError, match="iOS WDA get_source failed") as exc_tree:
        await driver.get_ui_tree(serial)
    assert secret_path not in str(exc_tree.value)
    assert "secret-blob" not in str(exc_tree.value)
    assert "OSError (errno=61)" in str(exc_tree.value)

    # tap_coordinates, swipe, set_soft_keyboard, handle_system_alert
    tap_res = await driver.tap_coordinates(serial, 50.0, 50.0)
    assert tap_res["ok"] is False
    assert tap_res["reason"] == "wda_tap_failed: RuntimeError"

    swipe_res = await driver.swipe(serial, 50.0, 70.0, 50.0, 30.0)
    assert swipe_res["ok"] is False
    assert swipe_res["reason"] == "wda_swipe_failed: RuntimeError"

    kb_res = await driver.set_soft_keyboard(serial, visible=False)
    assert kb_res["ok"] is False
    assert kb_res["reason"] == "wda_dismiss_keyboard_failed: RuntimeError"

    alert_res = await driver.handle_system_alert(serial, "accept")
    assert alert_res["ok"] is False
    assert alert_res["error"] == "RuntimeError"

    # keyevent (F5 and PAGE_DOWN)
    async def _fail_ws(*_a: Any, **_kw: Any) -> str:
        raise RuntimeError(secret_detail)

    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", _fail_ws)
    f5_res = await driver.keyevent(serial, "KEYCODE_F5")
    assert f5_res["status"] == "unsupported_tier2_keyevent"
    assert "iwdp_unavailable: RuntimeError" in f5_res["reason"]
    assert "wda_cmd_r_failed: RuntimeError" in f5_res["reason"]
    assert "wda_pull_refresh_failed: RuntimeError" in f5_res["reason"]
    assert secret_path not in f5_res["reason"]

    pgdn_res = await driver.keyevent(serial, "KEYCODE_PAGE_DOWN")
    assert pgdn_res["reason"] == "wda_swipe_failed: RuntimeError"

    # web_open_and_inspect
    async def _fake_ws(*_a: Any, **_kw: Any) -> str:
        return "ws://127.0.0.1:9221/devtools/page/1"

    async def _fail_cmds(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError(secret_detail)

    async def _ok_shot(_serial: str) -> bytes:
        return make_solid_png((20, 40, 60), width=40, height=40)

    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", _fake_ws)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fail_cmds)
    monkeypatch.setattr(driver, "take_screenshot", _ok_shot)
    web_res = await driver.web_open_and_inspect(serial, "https://example.com")
    nav_err = getattr(web_res, "navigation_error", "") or ""
    assert "WDA open_url failed: RuntimeError" in nav_err
    assert "WebKit Inspector failed: RuntimeError" in nav_err
    assert secret_path not in nav_err
    assert "secret-blob" not in nav_err

    # open_app and open_deep_link
    app_res = await driver.open_app(serial, "com.apple.mobilesafari")
    assert app_res["ok"] is False
    assert app_res["reason"] == "RuntimeError"

    dl_res = await driver.open_deep_link(serial, "https://example.com/deep")
    assert dl_res["ok"] is False
    assert dl_res["error"] == "RuntimeError"

    # Server logs still received raw diagnostics for operators.
    assert any("secret-blob" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_ios_input_text_and_picker_return_structured_wda_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.errors import ErrorCode
    from backend.wda_proxy import WdaUnavailableError

    # Keep global semaphore concurrency invariant at 2.
    monkeypatch.delenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", raising=False)
    assert get_ios_screenshot_concurrency() == 2

    serial = "mock-ios-udid-01"
    secret_msg = "WDA down at /Users/tester/wda.sock"

    # 1. input_text_safe via execute_input_text
    class _ExecWdaDown:
        async def execute_input_text(self, _text: str, *, clear_first: bool = True) -> None:
            raise WdaUnavailableError(secret_msg)

    res_exec = await IosWebKitDriver(wda_client=_ExecWdaDown()).input_text_safe(  # type: ignore[arg-type]
        serial, "hello"
    )
    assert res_exec["ok"] is False
    assert res_exec["status"] == "error"
    assert res_exec["error_code"] == ErrorCode.DRIVER_WDA_UNAVAILABLE
    assert res_exec["retryable"] is True
    assert isinstance(res_exec.get("recovery_hint"), str) and res_exec["recovery_hint"].strip()
    assert "/Users/tester" not in res_exec["error"]

    # 2. input_text_safe via keys fallback
    class _KeysWdaDown:
        async def keys(self, _text: str) -> None:
            raise WdaUnavailableError(secret_msg)

    res_keys = await IosWebKitDriver(wda_client=_KeysWdaDown()).input_text_safe(  # type: ignore[arg-type]
        serial, "hello"
    )
    assert res_keys["ok"] is False
    assert res_keys["status"] == "error"
    assert res_keys["error_code"] == ErrorCode.DRIVER_WDA_UNAVAILABLE
    assert res_keys["retryable"] is True
    assert isinstance(res_keys.get("recovery_hint"), str) and res_keys["recovery_hint"].strip()
    assert "/Users/tester" not in res_keys["error"]

    # 3. set_picker_value when find_elements raises WdaUnavailableError
    class _PickerFindDown:
        async def find_elements(self, _using: str, _value: str) -> list[str]:
            raise WdaUnavailableError(secret_msg)

        async def get_element_attribute(self, _eid: str, _name: str) -> str | None:
            return None

    res_find = await IosWebKitDriver(wda_client=_PickerFindDown()).set_picker_value(  # type: ignore[arg-type]
        serial, "8"
    )
    assert res_find["ok"] is False
    assert res_find["status"] == "error"
    assert res_find["error_code"] == ErrorCode.DRIVER_WDA_UNAVAILABLE
    assert res_find["retryable"] is True
    assert isinstance(res_find.get("recovery_hint"), str) and res_find["recovery_hint"].strip()
    assert "/Users/tester" not in res_find["error"]

    # 4. set_picker_value when initial get_element_attribute raises WdaUnavailableError
    class _PickerInitialAttrDown:
        async def find_elements(self, _using: str, _value: str) -> list[str]:
            return ["wheel-0"]

        async def get_element_attribute(self, _eid: str, _name: str) -> str | None:
            raise WdaUnavailableError(secret_msg)

    res_init = await IosWebKitDriver(wda_client=_PickerInitialAttrDown()).set_picker_value(  # type: ignore[arg-type]
        serial, "8"
    )
    assert res_init["ok"] is False
    assert res_init["status"] == "error"
    assert res_init["error_code"] == ErrorCode.DRIVER_WDA_UNAVAILABLE
    assert res_init["retryable"] is True
    assert isinstance(res_init.get("recovery_hint"), str) and res_init["recovery_hint"].strip()

    # 5. set_picker_value when post-step get_element_attribute raises WdaUnavailableError
    class _PickerStepAttrDown:
        def __init__(self) -> None:
            self._calls = 0

        async def find_elements(self, _using: str, _value: str) -> list[str]:
            return ["wheel-0"]

        async def get_element_attribute(self, _eid: str, _name: str) -> str | None:
            self._calls += 1
            if self._calls == 1:
                return "7"
            raise WdaUnavailableError(secret_msg)

        async def select_picker_wheel_value(
            self, _eid: str, order: str = "next", offset: float = 0.12
        ) -> dict[str, Any]:
            return {"status": "ok"}

    res_step = await IosWebKitDriver(wda_client=_PickerStepAttrDown()).set_picker_value(  # type: ignore[arg-type]
        serial, "8"
    )
    assert res_step["ok"] is False
    assert res_step["status"] == "error"
    assert res_step["error_code"] == ErrorCode.DRIVER_WDA_UNAVAILABLE
    assert res_step["retryable"] is True
    assert isinstance(res_step.get("recovery_hint"), str) and res_step["recovery_hint"].strip()




