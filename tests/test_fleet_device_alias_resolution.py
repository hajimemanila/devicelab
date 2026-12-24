"""Tests for deterministic Fleet device alias resolution, ambiguity candidates, and security."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Literal

import pytest

from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.errors import (
    DEFAULT_CANDIDATE_LIMIT,
    AmbiguousDeviceError,
    DeviceNotFoundError,
    ErrorCode,
)
from backend.core.fleet import Fleet
from backend.core.models import DeviceFormFactor, DeviceInfo
from backend.mcp_server import TOOL_TAGS
from tests.helpers import make_mcp_stack


class _ControllableDriver(MockFleetDriver):
    """MockFleetDriver allowing custom device lists and tracking list/action calls."""

    def __init__(self, devices: list[DeviceInfo]) -> None:
        super().__init__()
        self._custom_devices: list[DeviceInfo] = list(devices)
        self.list_calls = 0
        self.action_calls: list[tuple[str, str]] = []

    def set_devices(self, devices: list[DeviceInfo]) -> None:
        self._custom_devices = list(devices)

    async def list_devices(self) -> list[DeviceInfo]:
        self.list_calls += 1
        return [d.model_copy(deep=True) for d in self._custom_devices]

    async def get_device(self, serial: str) -> DeviceInfo:
        for dev in self._custom_devices:
            if dev.serial == serial:
                return dev.model_copy(deep=True)
        raise KeyError(f"Device not found: {serial}")

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        self.action_calls.append(("open_app", serial))
        return {"ok": True, "serial": serial, "package": package_or_bundle_id, "status": "ok"}


def _dev(
    serial: str,
    name: str,
    *,
    platform: str = "android",
    os_name: str = "Android 15",
    product_type: str | None = None,
    aliases: list[str] | None = None,
    connection_type: Literal["usb", "wifi"] | None = "usb",
    form_factor: DeviceFormFactor = DeviceFormFactor.PHONE,
) -> DeviceInfo:
    return DeviceInfo(
        serial=serial,
        name=name,
        os=os_name,
        browser="Chrome" if platform == "android" else "Safari",
        viewport="412x915",
        width=412,
        height=915,
        form_factor=form_factor,
        platform=platform,
        product_type=product_type or name,
        aliases=aliases if aliases is not None else [name, form_factor.value, platform],
        connection_type=connection_type,
    )


@pytest.mark.asyncio
async def test_resolve_serial_precedence_and_no_fuzzy_matching() -> None:
    d1 = _dev(
        "abcd-1111",
        "Pixel 8 Pro",
        product_type="husky",
        aliases=["Pixel 8 Pro", "Google", "husky", "phone", "usb", "android"],
    )
    d2 = _dev(
        "abcd-2222",
        "iPhone 15 Pro",
        platform="ios",
        os_name="iOS 18.4",
        product_type="iPhone16,1",
        aliases=["iPhone 15 Pro", "iPhone16,1", "iPhone", "ios"],
    )
    d3 = _dev(
        "wxyz-9999",
        "abcd-1111",  # name collides with d1's exact serial to verify Tier 1 > Tier 2
        product_type="Galaxy S25",
        aliases=["Galaxy S25", "Samsung", "phone", "wifi", "android"],
        connection_type="wifi",
    )
    driver = _ControllableDriver([d1, d2, d3])
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=10.0)

    # Tier 1: exact serial wins over another device's name
    assert await fleet.resolve_serial("abcd-1111") == "abcd-1111"

    # Tier 2: case-insensitive exact match on name, aliases, product_type
    assert await fleet.resolve_serial("pixel 8 pro") == "abcd-1111"
    assert await fleet.resolve_serial("  GOOGLE ") == "abcd-1111"
    assert await fleet.resolve_serial("iphone16,1") == "abcd-2222"
    assert await fleet.resolve_serial("galaxy s25") == "wxyz-9999"
    assert await fleet.resolve_serial("wifi") == "wxyz-9999"

    # Tier 3: unique case-insensitive serial prefix (>= 4 chars)
    assert await fleet.resolve_serial("WXYZ") == "wxyz-9999"
    assert await fleet.resolve_serial("abcd-2") == "abcd-2222"

    # Prefix < 4 chars must NOT match
    with pytest.raises(DeviceNotFoundError) as exc_short:
        await fleet.resolve_serial("wxy")
    assert exc_short.value.error_code == ErrorCode.DEVICE_NOT_FOUND  # type: ignore[attr-defined]
    assert len(exc_short.value.device_candidates) == 3

    # Shared 4+ char prefix raises AmbiguousDeviceError with only matching candidates
    with pytest.raises(AmbiguousDeviceError) as exc_prefix:
        await fleet.resolve_serial("abcd")
    assert exc_prefix.value.error_code == ErrorCode.AMBIGUOUS_DEVICE  # type: ignore[attr-defined]
    assert [c["serial"] for c in exc_prefix.value.device_candidates] == ["abcd-1111", "abcd-2222"]

    # No fuzzy substring or edit-distance matching
    for fuzzy_query in ("Pixel 8", "Pixel 8 Pr", "iPhone 15", "Galaxy"):
        with pytest.raises(DeviceNotFoundError):
            await fleet.resolve_serial(fuzzy_query)


@pytest.mark.asyncio
async def test_resolve_serial_refreshes_warm_cache_once_on_miss() -> None:
    d1 = _dev("usb-dev-0001", "Pixel 8 Pro")
    d2 = _dev("usb-dev-0002", "Galaxy S25", aliases=["Galaxy S25", "Samsung", "android"])
    driver = _ControllableDriver([d1])
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=60.0)

    # Warm discovery cache with only d1
    initial = await fleet.list_devices()
    assert [d.serial for d in initial] == ["usb-dev-0001"]
    assert driver.list_calls == 1

    # Plug in d2 while warm cache is still valid
    driver.set_devices([d1, d2])

    # Miss on warm cache triggers exactly one force_refresh and resolves d2
    assert await fleet.resolve_serial("Galaxy S25") == "usb-dev-0002"
    assert driver.list_calls == 2

    # Subsequent lookup hits refreshed warm cache with zero extra scans
    assert await fleet.resolve_serial("Samsung") == "usb-dev-0002"
    assert driver.list_calls == 2

    # Unknown query triggers at most one force_refresh and returns current candidates
    with pytest.raises(DeviceNotFoundError) as exc_miss:
        await fleet.resolve_serial("Nonexistent Phone")
    assert driver.list_calls == 3
    assert [c["serial"] for c in exc_miss.value.device_candidates] == [
        "usb-dev-0001",
        "usb-dev-0002",
    ]


@pytest.mark.asyncio
async def test_resolve_serial_single_device_fallback_and_candidate_bounding() -> None:
    d1 = _dev("only-dev-0001", "Pixel 8 Pro")
    driver = _ControllableDriver([d1])
    fleet = Fleet(driver=driver)

    # allow_single_fallback=False rejects empty/None
    with pytest.raises(ValueError, match="^Invalid device serial$"):
        await fleet.resolve_serial("")
    with pytest.raises(ValueError, match="^Invalid device serial$"):
        await fleet.resolve_serial(None)

    # allow_single_fallback=True selects sole connected device
    assert await fleet.resolve_serial("", allow_single_fallback=True) == "only-dev-0001"
    assert await fleet.resolve_serial(None, allow_single_fallback=True) == "only-dev-0001"
    dev = await fleet.get_device("", allow_single_fallback=True)
    assert dev.serial == "only-dev-0001"

    # Zero connected devices -> DeviceNotFoundError
    driver.set_devices([])
    fleet.invalidate_discovery_cache()
    with pytest.raises(DeviceNotFoundError) as exc_empty:
        await fleet.resolve_serial("", allow_single_fallback=True)
    assert exc_empty.value.device_candidates == []

    # > DEFAULT_CANDIDATE_LIMIT devices -> AmbiguousDeviceError bounded to DEFAULT_CANDIDATE_LIMIT
    many = [_dev(f"dev-{i:04d}", f"Phone {i}") for i in range(DEFAULT_CANDIDATE_LIMIT + 5)]
    driver.set_devices(many)
    fleet.invalidate_discovery_cache()
    with pytest.raises(AmbiguousDeviceError) as exc_many:
        await fleet.resolve_serial("", allow_single_fallback=True)
    assert len(exc_many.value.device_candidates) == DEFAULT_CANDIDATE_LIMIT
    first = exc_many.value.device_candidates[0]
    for key in ("serial", "name", "platform", "connection_type", "aliases", "locked"):
        assert key in first


@pytest.mark.asyncio
async def test_resolve_serial_rejects_shell_metacharacters_and_never_reaches_adb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called_subprocesses: list[Any] = []

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        called_subprocesses.append((args, kwargs))
        raise AssertionError("Subprocess must never be invoked for invalid device queries")

    monkeypatch.setattr("backend.core.drivers.android_adb.subprocess.run", _forbid_subprocess)
    adb_driver = AndroidAdbDriver(adb_bin="adb")
    fleet = Fleet(driver=adb_driver)

    for malicious in (
        "../bad;rm",
        "mock-android-01;rm -rf /",
        "$(whoami)",
        "pixel|cat /etc/passwd",
        "a/b",
        "bad\nserial",
        "x" * 129,
    ):
        with pytest.raises(ValueError, match="^Invalid device serial$"):
            await fleet.resolve_serial(malicious)
        with pytest.raises(ValueError, match="^Invalid device serial$"):
            await fleet.get_device(malicious)
        with pytest.raises(ValueError, match="^Invalid device serial$"):
            async with fleet.session(malicious, "op"):
                pass

    assert called_subprocesses == []


@pytest.mark.asyncio
async def test_fleet_and_mcp_alias_resolution_and_structured_recovery_payloads(
    tmp_path: Path,
) -> None:
    driver, fleet, mcp = make_mcp_stack(tmp_path)
    assert len(TOOL_TAGS) == 32

    # 1. Single-device Fleet entry points resolve friendly name, alias, and 4+ char prefix
    dev = await fleet.get_device("Pixel 8 Pro")
    assert dev.serial == "mock-android-01"
    async with fleet.session("iPhone 15 Pro (Mock)", "voice_check") as sess:
        assert sess.serial == "mock-ios-01"
    assert await fleet.resolve_serials(["Pixel 8 Pro", "mock-ipad"]) == [
        "mock-android-01",
        "mock-ipad-01",
    ]

    # 2. MCP single-device tools resolve unique friendly name / alias / prefix
    _, shot = await mcp.call_tool(
        "get_screenshot", {"serial": "Pixel 8 Pro", "include_base64": False}
    )
    assert shot["serial"] == "mock-android-01"
    assert shot["mime_type"] == "image/png"

    _, tap = await mcp.call_tool(
        "tap_element", {"serial": "iPhone16,1", "text": "Pay Now"}
    )
    assert tap["status"] == "ok"

    _, opened = await mcp.call_tool(
        "open_app", {"serial": "mock-ipad", "package_or_bundle_id": "Settings"}
    )
    assert opened["ok"] is True

    # 3. Ambiguous query ("android" matches mock-android-01 and mock-android-02)
    action_calls = 0
    orig_open_app = driver.open_app

    async def _counting_open_app(serial: str, pkg: str) -> dict[str, Any]:
        nonlocal action_calls
        action_calls += 1
        return await orig_open_app(serial, pkg)

    driver.open_app = _counting_open_app  # type: ignore[method-assign]

    _, ambig = await mcp.call_tool(
        "open_app", {"serial": "android", "package_or_bundle_id": "Settings"}
    )
    assert ambig["ok"] is False
    assert ambig["error_code"] == ErrorCode.AMBIGUOUS_DEVICE
    assert ambig["retryable"] is True
    assert isinstance(ambig["recovery_hint"], str) and ambig["recovery_hint"].strip()
    assert [c["serial"] for c in ambig["device_candidates"]] == [
        "mock-android-01",
        "mock-android-02",
    ]
    assert action_calls == 0

    # 4. Unknown alias returns device_not_found with connected device_candidates
    _, missing = await mcp.call_tool("get_screenshot", {"serial": "My Missing Phone"})
    assert missing["ok"] is False
    assert missing["error_code"] == ErrorCode.DEVICE_NOT_FOUND
    assert missing["retryable"] is True
    assert isinstance(missing["recovery_hint"], str) and missing["recovery_hint"].strip()
    assert len(missing["device_candidates"]) == 4
    candidate = missing["device_candidates"][0]
    for key in ("serial", "name", "platform", "connection_type", "aliases", "locked"):
        assert key in candidate

    # 5. Shell injection rejected cleanly as invalid_argument
    _, injected = await mcp.call_tool("get_screenshot", {"serial": "../bad;rm"})
    assert injected["ok"] is False
    assert injected["error_code"] == ErrorCode.INVALID_ARGUMENT
    assert injected["retryable"] is False
    assert "Invalid device serial" in injected["error"]
