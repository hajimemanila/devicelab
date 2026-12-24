"""Unit tests for DeviceInfo metadata enrichment, Android probe isolation, and app aliases."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import types
from dataclasses import dataclass
from pathlib import Path

import pytest

from backend.core.app_aliases import (
    IOS_KNOWN_SYSTEM_APPS,
    is_known_alias,
    resolve_app_alias,
)
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver, parse_usbmux_devices
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceFormFactor, DeviceInfo
from backend.mcp_server import TOOL_TAGS, _is_ios_device
from tests.helpers import make_mcp_stack


@dataclass
class _StubProp:
    model: str = ""
    sdk: str = "35"
    release: str = "15"
    characteristics: str = ""
    manufacturer: str = ""
    device_name: str = ""

    def get(self, key: str) -> str:
        if key == "ro.build.version.sdk":
            return self.sdk
        if key == "ro.build.version.release":
            return self.release
        if key == "ro.build.characteristics":
            return self.characteristics
        if key == "ro.product.manufacturer":
            return self.manufacturer
        if key == "ro.product.device":
            return self.device_name
        return ""


@dataclass
class _StubAdbDevice:
    serial: str
    prop: _StubProp


def _install_stub_adbutils(
    monkeypatch: pytest.MonkeyPatch, devices: list[_StubAdbDevice]
) -> None:
    class _StubClient:
        def __init__(self, host: str = "127.0.0.1", port: int = 5037) -> None:
            self.host = host
            self.port = port

        def device_list(self) -> list[_StubAdbDevice]:
            return list(devices)

    fake_mod = types.ModuleType("adbutils")
    fake_mod.AdbClient = _StubClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "adbutils", fake_mod)


async def test_fleet_list_and_get_device_populate_metadata_and_lock_state(
    tmp_path: Path,
) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path)

    devices = await fleet.list_devices()
    by_serial = {d.serial: d for d in devices}

    android = by_serial["mock-android-01"]
    assert android.platform == "android"
    assert android.os_version == "15"
    assert android.product_type == "Pixel 8 Pro"
    assert "android" in android.aliases
    assert android.locked is False
    assert android.lock_holder is None
    assert _is_ios_device(android) is False

    ios = by_serial["mock-ios-01"]
    assert ios.platform == "ios"
    assert ios.os_version == "18.4"
    assert ios.product_type == "iPhone16,1"
    assert "iPhone16,1" in ios.aliases
    assert ios.locked is False
    assert ios.lock_holder is None
    assert _is_ios_device(ios) is True

    # While a session lock is held, both list_devices and get_device reflect locked + lock_holder.
    async with fleet.session("mock-ios-01", "voice_open_settings"):
        locked_list = {d.serial: d for d in await fleet.list_devices()}
        assert locked_list["mock-ios-01"].locked is True
        assert locked_list["mock-ios-01"].lock_holder == "voice_open_settings"
        assert locked_list["mock-android-01"].locked is False
        assert locked_list["mock-android-01"].lock_holder is None

        locked_single = await fleet.get_device("mock-ios-01")
        assert locked_single.locked is True
        assert locked_single.lock_holder == "voice_open_settings"

    # After release, lock state clears.
    unlocked = await fleet.get_device("mock-ios-01")
    assert unlocked.locked is False
    assert unlocked.lock_holder is None

    # MCP list_devices exposes all enriched fields while preserving tool count guardrail.
    assert len(TOOL_TAGS) == 32
    content, structured = await mcp.call_tool("list_devices", {})
    mcp_devs = (
        list(structured["result"])
        if isinstance(structured, dict) and "result" in structured
        else json.loads(content[0].text)
    )
    mcp_ios = next(d for d in mcp_devs if d["serial"] == "mock-ios-01")
    for key in ("platform", "os_version", "product_type", "aliases", "locked", "lock_holder"):
        assert key in mcp_ios
    assert mcp_ios["platform"] == "ios"


async def test_fleet_normalizes_platform_when_driver_omits_it() -> None:
    class _OmittedPlatformDriver(MockFleetDriver):
        async def list_devices(self) -> list[DeviceInfo]:
            devs = await super().list_devices()
            return [d.model_copy(update={"platform": ""}) for d in devs]

        async def get_device(self, serial: str) -> DeviceInfo:
            dev = await super().get_device(serial)
            return dev.model_copy(update={"platform": ""})

    fleet = Fleet(_OmittedPlatformDriver())
    listed = {d.serial: d for d in await fleet.list_devices()}
    assert listed["mock-android-01"].platform == "android"
    assert listed["mock-ios-01"].platform == "ios"
    assert listed["mock-ipad-01"].platform == "ios"

    single_ios = await fleet.get_device("mock-ios-01")
    assert single_ios.platform == "ios"
    assert _is_ios_device(single_ios) is True


async def test_android_adb_inspect_metadata_and_probe_fault_isolation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_devices = [
        _StubAdbDevice(
            serial="mock-android-ok-01",
            prop=_StubProp(
                model="Pixel 8 Pro",
                sdk="35",
                release="15",
                manufacturer="Google",
                device_name="husky",
            ),
        ),
        _StubAdbDevice(
            serial="mock-android-bad-02",
            prop=_StubProp(model="Broken Phone", sdk="34", release="14"),
        ),
        _StubAdbDevice(
            serial="192.168.1.55:5555",
            prop=_StubProp(
                model="Tab S9",
                sdk="34",
                release="14",
                characteristics="tablet",
                manufacturer="Samsung",
                device_name="tab s9",  # intentional case-insensitive duplicate of model
            ),
        ),
    ]
    _install_stub_adbutils(monkeypatch, raw_devices)
    driver = AndroidAdbDriver(adb_bin="adb")

    async def _fake_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        del timeout
        if serial == "mock-android-bad-02":
            raise RuntimeError("device transport offline")
        joined = " ".join(args)
        if "wm size" in joined:
            out = (
                "Physical size: 2560x1600\n"
                if serial == "192.168.1.55:5555"
                else "Physical size: 1080x2400\n"
            )
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
        if "dumpsys window displays" in joined:
            dpi = "320dpi" if serial == "192.168.1.55:5555" else "480dpi"
            return subprocess.CompletedProcess(
                args, 0, stdout=f"init=1080x2400 {dpi} cur=1080x2400\n", stderr=""
            )
        if "dumpsys battery" in joined:
            return subprocess.CompletedProcess(args, 0, stdout="  level: 82\n", stderr="")
        if "thermalservice" in joined:
            return subprocess.CompletedProcess(
                args, 0, stdout="Headroom in 10 seconds: 0.75\n", stderr=""
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _fake_adb)

    with caplog.at_level(logging.WARNING):
        devices = await driver.list_devices()

    assert [d.serial for d in devices] == ["mock-android-ok-01", "192.168.1.55:5555"]
    assert any("mock-android-bad-02" in rec.message for rec in caplog.records)

    phone = devices[0]
    assert phone.platform == "android"
    assert phone.os == "Android 15 (SDK 35)"
    assert phone.os_version == "15"
    assert phone.product_type == "Pixel 8 Pro"
    assert phone.dpr == 3.0
    assert phone.form_factor == DeviceFormFactor.PHONE
    assert phone.connection_type == "usb"
    assert phone.aliases == ["Pixel 8 Pro", "Google", "husky", "phone", "usb", "android"]
    for cap in ("ui_tree", "list_apps", "open_app"):
        assert cap in phone.capabilities

    tablet = devices[1]
    assert tablet.platform == "android"
    assert tablet.os_version == "14"
    assert tablet.dpr == 2.0
    assert tablet.form_factor == DeviceFormFactor.TABLET
    assert tablet.connection_type == "wifi"
    assert tablet.aliases == ["Tab S9", "Samsung", "tablet", "wifi", "android"]


def test_parse_usbmux_devices_preserves_product_type_and_aliases_when_name_generic() -> None:
    payload = json.dumps(
        [
            {
                "UniqueDeviceID": "mock-ios-generic-01",
                "DeviceName": "iPhone",
                "ProductType": "iPhone16,2",
                "DeviceClass": "iPhone",
                "ProductVersion": "18.3",
            }
        ]
    )
    devices = parse_usbmux_devices(payload)
    assert len(devices) == 1
    dev = devices[0]
    assert dev.name == "iPhone"
    assert dev.platform == "ios"
    assert dev.os == "iOS 18.3"
    assert dev.os_version == "18.3"
    assert dev.product_type == "iPhone16,2"
    assert dev.aliases == ["iPhone", "iPhone16,2", "ios"]
    assert dev.capabilities == ["visual_qa"]


def test_app_alias_catalog_strict_exact_matching() -> None:
    assert resolve_app_alias("Settings", "ios") == "com.apple.Preferences"
    assert resolve_app_alias("  settings  ", "android") == "com.android.settings"
    assert resolve_app_alias("App Store", "ios") == "com.apple.AppStore"
    assert resolve_app_alias("App Store", "android") is None
    assert resolve_app_alias("Play Store", "android") == "com.android.vending"
    assert resolve_app_alias("Play Store", "ios") is None
    assert resolve_app_alias("Safari", "ios") == "com.apple.mobilesafari"
    assert resolve_app_alias("Chrome", "android") == "com.android.chrome"
    assert resolve_app_alias("Chrome", "ios") == "com.google.chrome.ios"
    assert resolve_app_alias("Camera", "ios") == "com.apple.camera"
    assert resolve_app_alias("Messages", "ios") == "com.apple.MobileSMS"

    # Reject fuzzy/substring/unsafe inputs.
    for bad in ("Set", "Settings app", "Settings; rm -rf /", "App Store\n", "", None, 123):
        assert is_known_alias(bad) is False
        assert resolve_app_alias(bad, "ios") is None
        assert resolve_app_alias(bad, "android") is None


async def test_fleet_open_app_resolves_aliases_and_rejects_invalid_before_lock(
    tmp_path: Path,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)

    ios_settings = await fleet.open_app("mock-ios-01", "Settings")
    assert ios_settings["ok"] is True
    assert ios_settings["package_or_bundle_id"] == "com.apple.Preferences"
    assert ios_settings["resolved_from"] == "Settings"

    ios_store = await fleet.open_app("mock-ios-01", "App Store")
    assert ios_store["ok"] is True
    assert ios_store["package_or_bundle_id"] == "com.apple.AppStore"
    assert ios_store["resolved_from"] == "App Store"

    android_settings = await fleet.open_app("mock-android-01", "Settings")
    assert android_settings["ok"] is True
    assert android_settings["package_or_bundle_id"] == "com.android.settings"
    assert android_settings["resolved_from"] == "Settings"

    android_play = await fleet.open_app("mock-android-01", "Play Store")
    assert android_play["ok"] is True
    assert android_play["package_or_bundle_id"] == "com.android.vending"
    assert android_play["resolved_from"] == "Play Store"

    # Direct reverse-DNS bundle/package IDs still work without resolved_from.
    direct = await fleet.open_app("mock-android-01", "com.devicelab.app")
    assert direct["ok"] is True
    assert direct["package_or_bundle_id"] == "com.devicelab.app"
    assert "resolved_from" not in direct

    # Cross-platform or unsafe inputs fail pre-lock with ValueError mentioning package_or_bundle_id.
    fleet_fresh = Fleet(MockFleetDriver())
    for serial, bad_input in (
        ("mock-android-01", "App Store"),
        ("mock-ios-01", "Play Store"),
        ("mock-android-01", "com.app foo"),
        ("mock-ios-01", "Settings; id"),
        ("mock-ios-01", "App Store\n"),
        ("mock-android-01", "Unknown Friendly App"),
    ):
        with pytest.raises(ValueError, match="package_or_bundle_id"):
            await fleet_fresh.open_app(serial, bad_input)
    assert fleet_fresh._locks == {}


async def test_fleet_list_apps_ios_hints_preserve_driver_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path)

    _, ios_apps = await mcp.call_tool(
        "list_apps", {"serial": "mock-ios-01", "include_system": False}
    )
    assert ios_apps["supported"] is False
    assert ios_apps["apps"] == []
    assert ios_apps["count"] == 0
    assert ios_apps["known_system_apps"] == dict(IOS_KNOWN_SYSTEM_APPS)
    assert "com.apple.Preferences" in ios_apps["known_system_apps"].values()
    assert isinstance(ios_apps["hint"], str) and "open_app" in ios_apps["hint"]

    # Android list_apps does not include iOS-only hints.
    android_apps = await fleet.list_apps("mock-android-01", include_system=False)
    assert android_apps["supported"] is True
    assert "known_system_apps" not in android_apps
    assert "hint" not in android_apps

    # Direct IosWebKitDriver.list_apps remains unchanged.
    monkeypatch.setenv("DEVICELAB_WDA_ENDPOINTS", "{}")
    monkeypatch.setenv("DEVICELAB_WDA_MAP_FILE", "/tmp/nonexistent_wda_map_ci_sim.json")
    raw_ios = await IosWebKitDriver(wda_client=None).list_apps("mock-ios-01")
    assert raw_ios == {
        "serial": "mock-ios-01",
        "supported": False,
        "reason": "list_apps is not supported on iOS",
        "include_system": False,
        "apps": [],
        "count": 0,
    }


async def test_fleet_open_app_dynamic_android_webapk_and_segment_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.errors import DEFAULT_CANDIDATE_LIMIT, ErrorCode

    driver, fleet, _ = make_mcp_stack(tmp_path)
    webapk_x = "org.chromium.webapk.ae8820001_v2"
    webapk_news = "org.chromium.webapk.bb9910002_v2"
    installed = sorted(
        [
            "com.android.chrome",
            "com.discord",
            "com.devicelab.app",
            "com.example.shop",
            "com.example.alpha",
            "com.example.beta",
            webapk_x,
            webapk_news,
            *(f"com.extra.pkg{i:02d}" for i in range(12)),
        ]
    )
    webapk_meta = {
        webapk_x: {"host": "x.com", "source": "dumpsys_package"},
        webapk_news: {"host": "news.ycombinator.com", "source": "dumpsys_package"},
        "bad;pkg": {"host": "evil.example", "source": "dumpsys_package"},
    }
    launched: list[str] = []

    async def _fake_list_apps(serial: str, *, include_system: bool = False) -> dict[str, object]:
        return {
            "serial": serial,
            "ok": True,
            "supported": True,
            "include_system": include_system,
            "apps": list(installed),
            "count": len(installed),
            "webapk_metadata": dict(webapk_meta),
        }

    async def _fake_open_app(serial: str, package_or_bundle_id: str) -> dict[str, object]:
        launched.append(package_or_bundle_id)
        if package_or_bundle_id == "com.missing.app":
            return {
                "serial": serial,
                "ok": False,
                "supported": True,
                "package_or_bundle_id": package_or_bundle_id,
                "returncode": 0,
                "output": "adb monkey failed (rc=0)",
                "error": "No launchable activity found for 'com.missing.app'",
                "error_code": ErrorCode.DRIVER_ACTION_FAILED,
                "retryable": True,
                "recovery_hint": "Verify package ID and retry.",
            }
        return {
            "serial": serial,
            "ok": True,
            "supported": True,
            "package_or_bundle_id": package_or_bundle_id,
        }

    monkeypatch.setattr(driver, "list_apps", _fake_list_apps)
    monkeypatch.setattr(driver, "open_app", _fake_open_app)

    # 1. Exact WebAPK host match
    x_res = await fleet.open_app("mock-android-01", "x.com")
    assert x_res["ok"] is True
    assert x_res["package_or_bundle_id"] == webapk_x
    assert x_res["resolved_from"] == "x.com"
    assert x_res["resolution_source"] == "webapk_host"
    assert launched[-1] == webapk_x

    # 2. Unique case-insensitive package segment match
    discord_res = await fleet.open_app("mock-android-01", "Discord")
    assert discord_res["ok"] is True
    assert discord_res["package_or_bundle_id"] == "com.discord"
    assert discord_res["resolved_from"] == "Discord"
    assert discord_res["resolution_source"] == "package_segment"
    assert launched[-1] == "com.discord"

    # 3. Ambiguous token does not launch and returns bounded app_candidates
    launched_before = len(launched)
    ambig = await fleet.open_app("mock-android-01", "com")
    assert len(launched) == launched_before
    assert ambig["ok"] is False
    assert ambig["error_code"] == ErrorCode.DRIVER_ACTION_FAILED
    assert ambig["retryable"] is True
    assert isinstance(ambig["recovery_hint"], str) and ambig["recovery_hint"]
    assert isinstance(ambig["app_candidates"], list)
    assert len(ambig["app_candidates"]) == DEFAULT_CANDIDATE_LIMIT
    assert all("package" in c for c in ambig["app_candidates"])

    # 4. Zero-match single token does not launch and returns bounded app_candidates
    miss = await fleet.open_app("mock-android-01", "NonexistentApp")
    assert len(launched) == launched_before
    assert miss["ok"] is False
    assert miss["error_code"] == ErrorCode.DRIVER_ACTION_FAILED
    assert miss["retryable"] is True
    assert isinstance(miss["recovery_hint"], str) and miss["recovery_hint"]
    assert 0 < len(miss["app_candidates"]) <= DEFAULT_CANDIDATE_LIMIT

    # WebAPK host label included when WebAPK is in candidates
    x_miss = await fleet.open_app("mock-android-01", "ycombinator")
    assert x_miss["ok"] is False
    assert any(
        c.get("package") == webapk_news and c.get("host") == "news.ycombinator.com"
        for c in x_miss["app_candidates"]
    )

    # 5. Dotted missing package delegates to driver and enriches failure with app_candidates
    missing_pkg = await fleet.open_app("mock-android-01", "com.missing.app")
    assert missing_pkg["ok"] is False
    assert missing_pkg["error_code"] == ErrorCode.DRIVER_ACTION_FAILED
    assert isinstance(missing_pkg["app_candidates"], list)
    assert 0 < len(missing_pkg["app_candidates"]) <= DEFAULT_CANDIDATE_LIMIT

    # 6. Invalid package ID in webapk_metadata is ignored and never launched
    launched_before_evil = len(launched)
    await fleet.open_app("mock-android-01", "evil.example")
    assert "bad;pkg" not in launched[launched_before_evil:]

