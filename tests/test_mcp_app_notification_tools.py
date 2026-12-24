"""Tests for Fleet & MCP list_apps, open_app, and get_notifications tools."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from backend.core.drivers.android_adb import (
    AndroidAdbDriver,
    parse_dumpsys_notifications,
    parse_pm_list_packages,
)
from backend.core.drivers.base import DeviceDriver
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.models import DeviceInfo
from tests.helpers import make_mcp_stack as _make_stack


async def test_mock_android_and_ios_app_notification_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    _, fleet, mcp = _make_stack(tmp_path)

    _, third_party = await mcp.call_tool(
        "list_apps", {"serial": "mock-android-01", "include_system": False}
    )
    assert third_party["supported"] is True
    assert third_party["include_system"] is False
    assert third_party["apps"] == sorted(third_party["apps"])
    assert third_party["count"] == len(third_party["apps"])

    _, all_apps = await mcp.call_tool(
        "list_apps", {"serial": "mock-android-01", "include_system": True}
    )
    assert all_apps["supported"] is True
    assert all_apps["include_system"] is True
    assert all_apps["count"] > third_party["count"]

    _, ios_apps = await mcp.call_tool(
        "list_apps", {"serial": "mock-ios-01", "include_system": False}
    )
    assert ios_apps["supported"] is False
    assert ios_apps["apps"] == []
    assert ios_apps["count"] == 0

    _, android_open = await mcp.call_tool(
        "open_app", {"serial": "mock-android-01", "package_or_bundle_id": "com.devicelab.app"}
    )
    assert android_open["ok"] is True
    assert android_open["package_or_bundle_id"] == "com.devicelab.app"

    _, ios_open = await mcp.call_tool(
        "open_app", {"serial": "mock-ios-01", "package_or_bundle_id": "com.apple.mobilesafari"}
    )
    assert ios_open["ok"] is True
    assert ios_open["package_or_bundle_id"] == "com.apple.mobilesafari"

    _, notifs = await mcp.call_tool(
        "get_notifications", {"serial": "mock-android-01", "limit": 2}
    )
    assert notifs["supported"] is True
    assert notifs["count"] == 2
    assert len(notifs["notifications"]) == 2
    assert {"pkg", "title", "text"} <= set(notifs["notifications"][0].keys())

    ios_notifs = await fleet.get_notifications("mock-ios-01", limit=10)
    assert ios_notifs["supported"] is False
    assert ios_notifs["notifications"] == []
    assert ios_notifs["count"] == 0


def test_android_parsers_pm_and_dumpsys() -> None:
    pm_raw = "\npackage:com.example.shop\npackage:com.android.chrome\npackage:com.example.shop\n\n"
    assert parse_pm_list_packages(pm_raw) == ["com.android.chrome", "com.example.shop"]

    dumpsys_raw = """
      NotificationRecord(0xabc: pkg=com.devicelab.app user=UserHandle{0} id=1)
        extras={
          android.title=String (Deploy Ready)
          android.text=SpannableString (Preview build passed)
        }
      NotificationRecord(0xdef: pkg=com.example.shop user=UserHandle{0} id=2)
        extras={
          android.title=null
          android.text=Order #42 shipped
        }
      NotificationRecord(0x111: pkg=com.android.chrome user=UserHandle{0} id=3)
        extras={
          android.title=String (Tab synced)
          android.text=String (localhost:3000)
        }
    """
    parsed = parse_dumpsys_notifications(dumpsys_raw, limit=2)
    assert parsed == [
        {"pkg": "com.devicelab.app", "title": "Deploy Ready", "text": "Preview build passed"},
        {"pkg": "com.example.shop", "title": "", "text": "Order #42 shipped"},
    ]


async def test_android_adb_driver_app_and_notification_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver(adb_bin="adb")
    recorded_cmds: list[tuple[str, tuple[str, ...]]] = []

    async def _fake_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append((serial, args))
        if args[:4] == ("shell", "pm", "list", "packages"):
            if "-3" in args:
                return subprocess.CompletedProcess(args, 0, stdout="package:com.devicelab.app\n")
            return subprocess.CompletedProcess(
                args, 0, stdout="package:android\npackage:com.devicelab.app\n"
            )
        if args[:2] == ("shell", "monkey"):
            if "com.missing.app" in args:
                return subprocess.CompletedProcess(
                    args, 0, stdout="** No activities found to run, monkey aborted.\n"
                )
            return subprocess.CompletedProcess(args, 0, stdout="Events injected: 1\n")
        if args[:3] == ("shell", "dumpsys", "notification"):
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=(
                    "  NotificationRecord(0x1: pkg=com.devicelab.app user=UserHandle{0})\n"
                    "    android.title=String (Hello)\n"
                    "    android.text=String (World)\n"
                ),
            )
        raise AssertionError(f"Unexpected adb args: {args}")

    monkeypatch.setattr(driver, "_adb", _fake_adb)

    res_3p = await driver.list_apps("mock-android-01", include_system=False)
    assert res_3p["apps"] == ["com.devicelab.app"]
    assert recorded_cmds[-1] == ("mock-android-01", ("shell", "pm", "list", "packages", "-3"))

    res_all = await driver.list_apps("mock-android-01", include_system=True)
    assert res_all["apps"] == ["android", "com.devicelab.app"]
    assert recorded_cmds[-1] == ("mock-android-01", ("shell", "pm", "list", "packages"))

    ok_open = await driver.open_app("mock-android-01", "com.devicelab.app")
    assert ok_open["ok"] is True
    assert recorded_cmds[-1] == (
        "mock-android-01",
        (
            "shell",
            "monkey",
            "-p",
            "com.devicelab.app",
            "-c",
            "android.intent.category.LAUNCHER",
            "1",
        ),
    )

    fail_open = await driver.open_app("mock-android-01", "com.missing.app")
    assert fail_open["ok"] is False

    notifs = await driver.get_notifications("mock-android-01", limit=5)
    assert notifs["supported"] is True
    assert notifs["count"] == 1
    assert notifs["notifications"] == [
        {"pkg": "com.devicelab.app", "title": "Hello", "text": "World"}
    ]


async def test_ios_webkit_driver_app_and_notification_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVICELAB_WDA_ENDPOINTS", "{}")
    monkeypatch.setenv("DEVICELAB_WDA_MAP_FILE", "/tmp/nonexistent_wda_map_ci_sim.json")
    ios_no_wda = IosWebKitDriver(wda_client=None)
    apps = await ios_no_wda.list_apps("mock-ios-01")
    assert apps == {
        "serial": "mock-ios-01",
        "supported": False,
        "reason": "list_apps is not supported on iOS",
        "include_system": False,
        "apps": [],
        "count": 0,
    }
    notifs = await ios_no_wda.get_notifications("mock-ios-01")
    assert notifs == {
        "serial": "mock-ios-01",
        "supported": False,
        "reason": "get_notifications is not supported on iOS",
        "notifications": [],
        "count": 0,
    }
    no_wda_open = await ios_no_wda.open_app("mock-ios-01", "com.apple.mobilesafari")
    assert no_wda_open["ok"] is False
    assert no_wda_open["supported"] is False
    assert no_wda_open["reason"] == "WDA client is not configured"

    class _StubWda:
        def __init__(self) -> None:
            self.launched: list[str] = []

        async def launch_app(self, bundle_id: str) -> dict[str, Any]:
            self.launched.append(bundle_id)
            return {"status": "ok", "bundle_id": bundle_id}

    wda_stub = _StubWda()
    ios_with_wda = IosWebKitDriver(wda_client=wda_stub)
    opened = await ios_with_wda.open_app("mock-ios-01", "com.apple.mobilesafari")
    assert opened["ok"] is True
    assert opened["supported"] is True
    assert wda_stub.launched == ["com.apple.mobilesafari"]


async def test_composite_driver_delegates_app_and_notification_methods() -> None:
    class _StubDriver(MockFleetDriver):
        def __init__(self, serial_filter: str) -> None:
            super().__init__()
            self._serial_filter = serial_filter

        async def list_devices(self) -> list[DeviceInfo]:
            return [d for d in await super().list_devices() if d.serial == self._serial_filter]

    android_sub = _StubDriver("mock-android-01")
    ios_sub = _StubDriver("mock-ios-01")
    composite = CompositeDeviceDriver([android_sub, ios_sub])
    assert isinstance(composite, DeviceDriver)

    assert (await composite.list_apps("mock-android-01"))["supported"] is True
    assert (await composite.list_apps("mock-ios-01"))["supported"] is False
    assert (await composite.open_app("mock-ios-01", "com.apple.mobilesafari"))["ok"] is True
    assert (await composite.get_notifications("mock-android-01", limit=1))["count"] == 1
    assert (await composite.get_notifications("mock-ios-01"))["supported"] is False


async def test_fleet_pre_lock_validation_for_app_and_notification_tools(tmp_path: Path) -> None:
    _, fleet, _ = _make_stack(tmp_path)

    for bad_serial in ("", "../bad", "bad;serial"):
        with pytest.raises(ValueError, match="Invalid device serial"):
            await fleet.list_apps(bad_serial)
        with pytest.raises(ValueError, match="Invalid device serial"):
            await fleet.open_app(bad_serial, "com.devicelab.app")
        with pytest.raises(ValueError, match="Invalid device serial"):
            await fleet.get_notifications(bad_serial)

    for bad_flag in (1, "true", None):
        with pytest.raises(ValueError, match="include_system"):
            await fleet.list_apps("mock-android-01", include_system=bad_flag)  # type: ignore[arg-type]

    for bad_pkg in (
        "",
        "   ",
        "com.app; rm -rf /",
        "com.app foo",
        "com.app\n",
        ".com.app",
        "a" * 257,
        123,
        True,
    ):
        with pytest.raises(ValueError, match="package_or_bundle_id"):
            await fleet.open_app("mock-android-01", bad_pkg)  # type: ignore[arg-type]

    for bad_limit in (0, -1, 101, True, False, "20"):
        with pytest.raises(ValueError, match="limit"):
            await fleet.get_notifications("mock-android-01", limit=bad_limit)  # type: ignore[arg-type]

    assert fleet._locks == {}


def test_android_parsers_edge_cases() -> None:
    pm_weird = (
        "WARNING: linker unused\n"
        "package:/data/app/~~abc==/com.devicelab.app-xyz/base.apk="
        "com.devicelab.app versionCode:12\n"
        "package:com.example.shop installer=com.android.vending\n"
        "package:not valid package!!\n"
        "package:\n"
    )
    assert parse_pm_list_packages(pm_weird) == ["com.devicelab.app", "com.example.shop"]

    dumpsys_weird = (
        "  NotificationRecord(0x1: pkg=com.devicelab.app user=UserHandle{0})\r\n"
        "    android.title=SpannableStringBuilder[11] (Hello (QA))\r\n"
        "    android.text=CharSequence (null)\r\n"
        "  NotificationRecord(0x2: pkg=com.example.shop)\r\n"
        "    android.title=\r\n"
    )
    parsed = parse_dumpsys_notifications(dumpsys_weird, limit=10)
    assert parsed == [
        {"pkg": "com.devicelab.app", "title": "Hello (QA)", "text": ""},
        {"pkg": "com.example.shop", "title": "", "text": ""},
    ]
    with pytest.raises(ValueError, match="limit"):
        parse_dumpsys_notifications(dumpsys_weird, limit=True)  # type: ignore[arg-type]


async def test_android_adb_driver_failure_and_timeout_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver(adb_bin="adb")

    async def _nonzero_adb(
        _serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("shell", "monkey"):
            return subprocess.CompletedProcess(args, 0, stdout="monkey aborted cleanly", stderr="")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="device offline")

    monkeypatch.setattr(driver, "_adb", _nonzero_adb)
    apps_err = await driver.list_apps("mock-android-01")
    assert apps_err["ok"] is False
    assert apps_err["apps"] == []
    assert apps_err["error"] == "adb pm list packages failed (rc=1)"
    assert "device offline" not in apps_err["error"]

    notifs_err = await driver.get_notifications("mock-android-01")
    assert notifs_err["ok"] is False
    assert notifs_err["notifications"] == []
    assert notifs_err["error"] == "adb dumpsys notification failed (rc=1)"
    assert "device offline" not in notifs_err["error"]

    monkey_aborted = await driver.open_app("mock-android-01", "com.devicelab.app")
    assert monkey_aborted["ok"] is False

    async def _timeout_adb(
        _serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["adb", *args], timeout=timeout)

    monkeypatch.setattr(driver, "_adb", _timeout_adb)
    assert (await driver.list_apps("mock-android-01"))["ok"] is False
    assert (await driver.open_app("mock-android-01", "com.devicelab.app"))["returncode"] == -1
    assert (await driver.get_notifications("mock-android-01"))["ok"] is False


async def test_ios_wda_fallback_and_mock_direct_validation() -> None:
    class _FallbackWda:
        def __init__(self) -> None:
            self.activated: list[str] = []

        async def launch_app(self, _bundle_id: str) -> dict[str, Any]:
            raise RuntimeError("launch_app unsupported")

        async def activate_app(self, bundle_id: str) -> dict[str, Any]:
            self.activated.append(bundle_id)
            return {"status": "ok", "via": "activate_app"}

    fb_wda = _FallbackWda()
    ios_fb = IosWebKitDriver(wda_client=fb_wda)
    fb_res = await ios_fb.open_app("mock-ios-01", "com.apple.mobilesafari")
    assert fb_res["ok"] is True
    assert fb_res["wda_result"] == {"status": "ok", "via": "activate_app"}
    assert fb_wda.activated == ["com.apple.mobilesafari"]

    class _FailingWda:
        async def launch_app(self, _bundle_id: str) -> dict[str, Any]:
            raise RuntimeError("WDA down")

    ios_fail = IosWebKitDriver(wda_client=_FailingWda())
    fail_res = await ios_fail.open_app("mock-ios-01", "com.apple.mobilesafari")
    assert fail_res["ok"] is False
    assert fail_res["supported"] is True
    assert fail_res["reason"] == "RuntimeError"
    assert "WDA down" not in fail_res["reason"]

    mock = MockFleetDriver()
    with pytest.raises(ValueError, match="include_system"):
        await mock.list_apps("mock-android-01", include_system="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="package_or_bundle_id"):
        await mock.open_app("mock-android-01", "bad;pkg")
    with pytest.raises(ValueError, match="limit"):
        await mock.get_notifications("mock-android-01", limit=True)  # type: ignore[arg-type]


async def test_android_adb_driver_sanitizes_timeout_and_oserror_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_adb = "/Users/tester/Library/Android/sdk/platform-tools/adb"
    serial = "mock-android-01"
    secret_token = "supersecret-token-99"
    deep_link = f"myapp://callback?token={secret_token}"
    driver = AndroidAdbDriver(adb_bin=host_adb)

    async def _timeout_adb(
        clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            cmd=[host_adb, "-s", clean_serial, *args],
            timeout=timeout,
        )

    monkeypatch.setattr(driver, "_adb", _timeout_adb)

    apps_to = await driver.list_apps(serial)
    assert apps_to["ok"] is False
    assert apps_to["error"] == "TimeoutExpired (15.0s)"
    assert host_adb not in apps_to["error"]
    assert serial not in apps_to["error"]

    open_to = await driver.open_app(serial, "com.devicelab.app")
    assert open_to["ok"] is False
    assert open_to["returncode"] == -1
    assert open_to["output"] == "TimeoutExpired (15.0s)"
    assert host_adb not in open_to["output"]
    assert serial not in open_to["output"]

    dl_to = await driver.open_deep_link(serial, deep_link)
    assert dl_to["ok"] is False
    assert dl_to["error"] == "TimeoutExpired (15.0s)"
    assert host_adb not in dl_to["error"]
    assert serial not in dl_to["error"]
    assert secret_token not in dl_to["error"]

    notif_to = await driver.get_notifications(serial)
    assert notif_to["ok"] is False
    assert notif_to["error"] == "TimeoutExpired (15.0s)"
    assert host_adb not in notif_to["error"]
    assert serial not in notif_to["error"]

    async def _fnf_adb(
        _clean_serial: str, *_args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "No such file or directory", host_adb)

    monkeypatch.setattr(driver, "_adb", _fnf_adb)
    for res, field in (
        (await driver.list_apps(serial), "error"),
        (await driver.open_app(serial, "com.devicelab.app"), "output"),
        (await driver.open_deep_link(serial, deep_link), "error"),
        (await driver.get_notifications(serial), "error"),
    ):
        assert res["ok"] is False
        assert res[field] == "FileNotFoundError (errno=2)"
        assert host_adb not in res[field]
        assert secret_token not in res[field]

    async def _plain_oserror_adb(
        _clean_serial: str, *_args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        raise OSError(f"exec failed for {host_adb} with {secret_token}")

    monkeypatch.setattr(driver, "_adb", _plain_oserror_adb)
    plain_res = await driver.open_deep_link(serial, deep_link)
    assert plain_res["ok"] is False
    assert plain_res["error"] == "OSError"
    assert host_adb not in plain_res["error"]
    assert secret_token not in plain_res["error"]



@pytest.mark.asyncio
async def test_android_list_apps_resolves_webapk_metadata_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    webapk_ok = "org.chromium.webapk.ae8820001_v2"
    webapk_timeout = "org.chromium.webapk.dead00002_v2"
    normal_pkg = "com.example.app"
    calls: list[tuple[str, ...]] = []

    async def _fake_adb(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ("shell", "pm", "list"):
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout=(
                    f"package:{normal_pkg}\n"
                    f"package:{webapk_ok}\n"
                    f"package:{webapk_timeout}\n"
                ),
                stderr="",
            )
        if args == ("shell", "dumpsys", "package", webapk_ok):
            assert timeout <= 3.0
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout='          Authority: "x.com:wildcard"\n',
                stderr="",
            )
        if args == ("shell", "dumpsys", "package", webapk_timeout):
            raise subprocess.TimeoutExpired(cmd=["adb"], timeout=timeout)
        raise AssertionError(f"Unexpected adb call: {args}")

    monkeypatch.setattr(driver, "_adb", _fake_adb)
    res = await driver.list_apps("mock-android-01", include_system=False)
    assert res["ok"] is True
    assert res["apps"] == sorted([normal_pkg, webapk_ok, webapk_timeout])
    assert res["count"] == 3
    assert "known_system_apps" not in res
    assert "hint" not in res
    assert res["webapk_metadata"] == {
        webapk_ok: {"host": "x.com", "source": "dumpsys_package"}
    }


@pytest.mark.asyncio
async def test_android_list_apps_omits_webapk_metadata_when_absent_or_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    webapk_fail = "org.chromium.webapk.fail00001_v2"

    async def _fake_no_webapk(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        if args[:3] == ("shell", "pm", "list"):
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout="package:com.example.one\n",
                stderr="",
            )
        raise AssertionError(f"Unexpected dumpsys call: {args}")

    monkeypatch.setattr(driver, "_adb", _fake_no_webapk)
    res_plain = await driver.list_apps("mock-android-01", include_system=False)
    assert res_plain["ok"] is True
    assert res_plain["apps"] == ["com.example.one"]
    assert res_plain["count"] == 1
    assert "webapk_metadata" not in res_plain

    async def _fake_timeout_webapk(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        if args[:3] == ("shell", "pm", "list"):
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout=f"package:{webapk_fail}\n",
                stderr="",
            )
        raise subprocess.TimeoutExpired(cmd=["adb"], timeout=timeout)

    monkeypatch.setattr(driver, "_adb", _fake_timeout_webapk)
    res_to = await driver.list_apps("mock-android-01", include_system=False)
    assert res_to["ok"] is True
    assert res_to["apps"] == [webapk_fail]
    assert res_to["count"] == 1
    assert "webapk_metadata" not in res_to


@pytest.mark.asyncio
async def test_android_adb_driver_sanitizes_screenshot_wifi_forward_and_nonzero_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.errors import DeviceLabDriverError, DeviceLabDriverTimeoutError, ErrorCode

    host_adb = "/Users/tester/Library/Android/sdk/platform-tools/adb"
    serial = "mock-android-secret-99"
    secret_stderr = f"fatal: {host_adb} failed for {serial} token=secret-xyz"
    driver = AndroidAdbDriver(adb_bin=host_adb)

    # 1. take_screenshot: OSError, TimeoutExpired, non-zero rc
    def _raise_oserror(*_a: Any, **_kw: Any) -> Any:
        raise FileNotFoundError(2, f"No such file: {host_adb}", host_adb)

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    with pytest.raises(DeviceLabDriverError) as exc_os:
        await driver.take_screenshot(serial)
    assert exc_os.value.error_code == ErrorCode.DRIVER_SCREENSHOT_FAILED  # type: ignore[attr-defined]
    assert exc_os.value.retryable is True  # type: ignore[attr-defined]
    assert host_adb not in str(exc_os.value)
    assert serial not in str(exc_os.value)
    assert "FileNotFoundError (errno=2)" in str(exc_os.value)

    def _raise_timeout(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=[host_adb, "-s", serial], timeout=15.0)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(DeviceLabDriverTimeoutError) as exc_to:
        await driver.take_screenshot(serial)
    assert exc_to.value.error_code == ErrorCode.DRIVER_SCREENSHOT_FAILED  # type: ignore[attr-defined]
    assert serial not in str(exc_to.value)
    assert host_adb not in str(exc_to.value)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **_kw: subprocess.CompletedProcess(
            a[0], 1, stdout=b"", stderr=secret_stderr.encode()
        ),
    )
    with pytest.raises(DeviceLabDriverError, match=r"screencap failed \(rc=1\)") as exc_rc:
        await driver.take_screenshot(serial)
    assert exc_rc.value.error_code == ErrorCode.DRIVER_SCREENSHOT_FAILED  # type: ignore[attr-defined]
    assert serial not in str(exc_rc.value)
    assert host_adb not in str(exc_rc.value)
    assert "secret-xyz" not in str(exc_rc.value)

    # 2. _forward_cdp_port: non-zero rc, OSError
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **_kw: subprocess.CompletedProcess(
            a[0], 1, stdout="", stderr=secret_stderr
        ),
    )
    with pytest.raises(DeviceLabDriverError, match=r"adb forward failed \(rc=1\)") as exc_fwd:
        await driver._forward_cdp_port(serial)
    assert serial not in str(exc_fwd.value)
    assert "secret-xyz" not in str(exc_fwd.value)

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    with pytest.raises(DeviceLabDriverError) as exc_fwd_os:
        await driver._forward_cdp_port(serial)
    assert host_adb not in str(exc_fwd_os.value)
    assert serial not in str(exc_fwd_os.value)

    # 3. enable_wifi_adb: ip addr failure, tcpip failure, connect failure
    async def _fail_ip(
        _clean: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 2, stdout="", stderr=secret_stderr)

    monkeypatch.setattr(driver, "_adb", _fail_ip)
    with pytest.raises(DeviceLabDriverError, match=r"adb ip addr failed \(rc=2\)") as exc_ip:
        await driver.enable_wifi_adb(serial)
    assert serial not in str(exc_ip.value)
    assert "secret-xyz" not in str(exc_ip.value)

    with pytest.raises(DeviceLabDriverError, match=r"adb tcpip failed \(rc=2\)") as exc_tcp:
        await driver.enable_wifi_adb(serial, host="192.168.1.50", port=5555)
    assert serial not in str(exc_tcp.value)
    assert "secret-xyz" not in str(exc_tcp.value)

    async def _ok_adb(
        _clean: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _ok_adb)
    monkeypatch.setattr(
        driver,
        "_run_adb_global",
        lambda *a, **_kw: subprocess.CompletedProcess(a, 1, stdout=secret_stderr, stderr=""),
    )
    with pytest.raises(DeviceLabDriverError, match=r"adb connect failed \(rc=1\)") as exc_conn:
        await driver.enable_wifi_adb(serial, host="192.168.1.50", port=5555)
    assert serial not in str(exc_conn.value)
    assert "secret-xyz" not in str(exc_conn.value)

    # 4. Non-zero exits in list_apps, open_app, open_deep_link, get_notifications
    monkeypatch.setattr(driver, "_adb", _fail_ip)
    for res, field in (
        (await driver.list_apps(serial), "error"),
        (await driver.open_app(serial, "com.devicelab.app"), "output"),
        (await driver.open_deep_link(serial, "myapp://open?token=secret-xyz"), "error"),
        (await driver.get_notifications(serial), "error"),
    ):
        assert res["ok"] is False
        assert "rc=2" in res[field]
        assert host_adb not in res[field]
        assert serial not in res[field]
        assert "secret-xyz" not in res[field]


@pytest.mark.asyncio
async def test_android_open_app_failure_returns_structured_recovery_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.errors import ErrorCode

    driver = AndroidAdbDriver(adb_bin="/Users/tester/adb")
    serial = "mock-android-01"

    async def _no_activity_adb(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=list(args),
            returncode=0,
            stdout="** No activities found to run, monkey aborted.\n",
            stderr="",
        )

    monkeypatch.setattr(driver, "_adb", _no_activity_adb)
    no_act = await driver.open_app(serial, "com.missing.app")
    assert no_act["serial"] == f"...{serial[-4:]}"
    assert serial not in no_act["serial"]
    assert no_act["ok"] is False
    assert no_act["supported"] is True
    assert no_act["package_or_bundle_id"] == "com.missing.app"
    assert no_act["returncode"] == 0
    assert no_act["output"] == "adb monkey failed (rc=0)"
    assert "com.missing.app" in no_act["error"]
    assert no_act["error_code"] == ErrorCode.DRIVER_ACTION_FAILED
    assert no_act["retryable"] is True
    assert isinstance(no_act["recovery_hint"], str) and no_act["recovery_hint"]

    async def _timeout_adb(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["/Users/tester/adb", *args], timeout=timeout)

    monkeypatch.setattr(driver, "_adb", _timeout_adb)
    timed = await driver.open_app(serial, "com.devicelab.app")
    assert timed["ok"] is False
    assert timed["returncode"] == -1
    assert timed["output"] == "TimeoutExpired (15.0s)"
    assert timed["error"] == "TimeoutExpired (15.0s)"
    assert timed["error_code"] == ErrorCode.WAIT_TIMEOUT
    assert timed["retryable"] is True
    assert "/Users/tester/adb" not in timed["output"]
    assert "/Users/tester/adb" not in timed["error"]

    async def _oserror_adb(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "No such file", "/Users/tester/adb")

    monkeypatch.setattr(driver, "_adb", _oserror_adb)
    os_err = await driver.open_app(serial, "com.devicelab.app")
    assert os_err["ok"] is False
    assert os_err["returncode"] == -1
    assert os_err["output"] == "FileNotFoundError (errno=2)"
    assert os_err["error"] == "FileNotFoundError (errno=2)"
    assert os_err["error_code"] == ErrorCode.DRIVER_ACTION_FAILED
    assert os_err["retryable"] is True
    assert isinstance(os_err["recovery_hint"], str) and os_err["recovery_hint"]


@pytest.mark.asyncio
async def test_webapk_scope_regex_removed_and_metadata_lookup_bounded_concurrency_and_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time

    import backend.core.drivers.android_adb as adb_mod

    assert not hasattr(adb_mod, "_WEBAPK_SCOPE_URL_RE")

    driver = AndroidAdbDriver()
    pkgs = [f"org.chromium.webapk.pkg{i:02d}_v2" for i in range(10)]
    in_flight = 0
    max_in_flight = 0

    async def _concurrent_adb(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            pkg = args[-1]
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout=f'Authority: "{pkg}.example.com:wildcard"\n',
                stderr="",
            )
        finally:
            in_flight -= 1

    monkeypatch.setattr(driver, "_adb", _concurrent_adb)
    resolved = await driver._resolve_webapk_metadata("mock-android-01", pkgs)
    assert len(resolved) == 10
    assert 2 <= max_in_flight <= adb_mod._WEBAPK_LOOKUP_CONCURRENCY

    # Verify total budget caps stalled lookups while preserving fast results.
    monkeypatch.setattr(adb_mod, "_WEBAPK_TOTAL_BUDGET_SEC", 0.12)
    monkeypatch.setattr(adb_mod, "_WEBAPK_LOOKUP_TIMEOUT_SEC", 2.5)
    fast_pkg = "org.chromium.webapk.fast001_v2"
    slow_pkgs = [f"org.chromium.webapk.slow{i:02d}_v2" for i in range(6)]

    async def _budget_adb(
        _clean_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        pkg = args[-1]
        if pkg == fast_pkg:
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout='Authority: "x.com:wildcard"\n',
                stderr="",
            )
        await asyncio.sleep(2.0)
        return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _budget_adb)
    t0 = time.monotonic()
    partial = await driver._resolve_webapk_metadata("mock-android-01", [fast_pkg, *slow_pkgs])
    elapsed = time.monotonic() - t0
    assert elapsed < 0.8
    assert partial == {fast_pkg: {"host": "x.com", "source": "dumpsys_package"}}

