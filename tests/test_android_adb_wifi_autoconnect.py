"""Deterministic unit tests for wireless ADB auto-reconnect (Batch A-1)."""

from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from backend.core.drivers.android_adb import AndroidAdbDriver, parse_adb_wifi_targets
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceFormFactor, DeviceInfo
from backend.core.runtime import FleetRuntime, autoconnect_wifi_adb_targets
from tests.helpers import FakeMonotonicClock, make_test_device


def test_parse_adb_wifi_targets_validates_and_deduplicates() -> None:
    raw = (
        " 192.168.1.50:5555 , 192.168.1.51:37219, 192.168.1.50:5555, "
        "bad-no-port, 192.168.1.1:99999, 192.168.1.1:0, $(evil):5555, -flag:5555 "
    )
    assert parse_adb_wifi_targets(raw) == ["192.168.1.50:5555", "192.168.1.51:37219"]
    assert parse_adb_wifi_targets("") == []
    assert parse_adb_wifi_targets("   ") == []


def test_wifi_autoconnect_noop_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEVICELAB_ADB_WIFI_TARGETS", raising=False)
    driver = AndroidAdbDriver()
    calls: list[tuple[Any, ...]] = []

    def _fake_global(*args: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
        calls.append((args, timeout))
        return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_run_adb_global", _fake_global)
    monkeypatch.setattr(driver, "_list_adb_devices", lambda: [])

    assert asyncio.run(driver.ensure_wifi_targets_connected()) == []
    assert asyncio.run(driver.list_devices()) == []
    assert calls == []


def test_wifi_autoconnect_connects_missing_and_offline_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeMonotonicClock(100.0)
    monkeypatch.setenv("DEVICELAB_ADB_WIFI_TARGETS", "192.168.1.50:5555,192.168.1.51:5555")
    driver = AndroidAdbDriver(
        wifi_connect_timeout_sec=2.0,
        wifi_cooldown_sec=20.0,
        clock=clock,
    )
    connect_calls: list[tuple[tuple[str, ...], float]] = []

    def _fake_global(*args: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
        connect_calls.append((args, timeout))
        if args == ("connect", "192.168.1.50:5555"):
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout="connected to 192.168.1.50:5555\n",
                stderr="",
            )
        if args == ("connect", "192.168.1.51:5555"):
            return subprocess.CompletedProcess(
                args=list(args),
                returncode=0,
                stdout="already connected to 192.168.1.51:5555\n",
                stderr="",
            )
        return subprocess.CompletedProcess(args=list(args), returncode=1, stdout="", stderr="")

    scan_count = 0

    def _fake_list_adb_devices() -> list[Any]:
        nonlocal scan_count
        scan_count += 1
        if scan_count == 1:
            return [SimpleNamespace(serial="usb-android-01")]
        return [
            SimpleNamespace(serial="usb-android-01"),
            SimpleNamespace(serial="192.168.1.50:5555"),
            SimpleNamespace(serial="192.168.1.51:5555"),
        ]

    async def _fake_inspect(dev: Any) -> DeviceInfo:
        return make_test_device(
            serial=dev.serial,
            name=dev.serial,
            os="Android SDK 37",
            browser="Chrome",
            viewport="1080x2400",
            width=1080,
            height=2400,
            form_factor=DeviceFormFactor.PHONE,
            protocol="Playwright CDP",
        )

    monkeypatch.setattr(driver, "_run_adb_global", _fake_global)
    monkeypatch.setattr(driver, "_list_adb_devices", _fake_list_adb_devices)
    monkeypatch.setattr(driver, "_inspect_device", _fake_inspect)

    devices = asyncio.run(driver.list_devices())
    assert [d.serial for d in devices] == [
        "usb-android-01",
        "192.168.1.50:5555",
        "192.168.1.51:5555",
    ]
    assert scan_count == 2
    assert sorted(connect_calls) == [
        (("connect", "192.168.1.50:5555"), 2.0),
        (("connect", "192.168.1.51:5555"), 2.0),
    ]


def test_wifi_autoconnect_cooldown_suppresses_repeated_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeMonotonicClock(10.0)
    driver = AndroidAdbDriver(
        wifi_targets=["192.168.1.99:5555"],
        wifi_connect_timeout_sec=2.0,
        wifi_cooldown_sec=20.0,
        clock=clock,
    )
    attempts = 0

    def _fake_global(*args: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        attempts += 1
        return subprocess.CompletedProcess(
            args=list(args),
            returncode=0,
            stdout="cannot connect to 192.168.1.99:5555: Connection refused\n",
            stderr="",
        )

    monkeypatch.setattr(driver, "_run_adb_global", _fake_global)

    # First attempt fails and enters 20s cooldown.
    assert asyncio.run(driver.ensure_wifi_targets_connected(existing_online=set())) == []
    assert attempts == 1

    # Within cooldown window: no retry.
    clock.advance(19.9)
    assert asyncio.run(driver.ensure_wifi_targets_connected(existing_online=set())) == []
    assert attempts == 1

    # Past cooldown window: retried once.
    clock.advance(0.2)
    assert asyncio.run(driver.ensure_wifi_targets_connected(existing_online=set())) == []
    assert attempts == 2


def test_wifi_autoconnect_timeout_isolated_from_other_targets_and_usb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeMonotonicClock(50.0)
    driver = AndroidAdbDriver(
        wifi_targets=["192.168.1.10:5555", "192.168.1.20:5555"],
        wifi_connect_timeout_sec=2.0,
        wifi_cooldown_sec=25.0,
        clock=clock,
    )

    def _fake_global(*args: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
        assert timeout == 2.0
        target = args[1]
        if target == "192.168.1.10:5555":
            raise subprocess.TimeoutExpired(cmd=[driver.adb_bin, *args], timeout=timeout)
        return subprocess.CompletedProcess(
            args=list(args),
            returncode=0,
            stdout=f"connected to {target}\n",
            stderr="",
        )

    scan_count = 0

    def _fake_list_adb_devices() -> list[Any]:
        nonlocal scan_count
        scan_count += 1
        if scan_count == 1:
            return [SimpleNamespace(serial="usb-phone-01")]
        return [
            SimpleNamespace(serial="usb-phone-01"),
            SimpleNamespace(serial="192.168.1.20:5555"),
        ]

    async def _fake_inspect(dev: Any) -> DeviceInfo:
        return make_test_device(
            serial=dev.serial,
            name=dev.serial,
            os="Android SDK 37",
            browser="Chrome",
            viewport="1080x2400",
            width=1080,
            height=2400,
            form_factor=DeviceFormFactor.PHONE,
            protocol="Playwright CDP",
        )

    monkeypatch.setattr(driver, "_run_adb_global", _fake_global)
    monkeypatch.setattr(driver, "_list_adb_devices", _fake_list_adb_devices)
    monkeypatch.setattr(driver, "_inspect_device", _fake_inspect)

    devices = asyncio.run(driver.list_devices())
    assert [d.serial for d in devices] == ["usb-phone-01", "192.168.1.20:5555"]
    # Timed-out target entered cooldown while healthy target succeeded.
    assert driver._wifi_cooldown_until["192.168.1.10:5555"] == 75.0
    assert "192.168.1.20:5555" not in driver._wifi_cooldown_until


def test_startup_autoconnect_broadcasts_devices_changed_only_on_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVICELAB_ADB_WIFI_TARGETS", "192.168.1.50:5555")
    android = AndroidAdbDriver()
    composite = CompositeDeviceDriver([android])
    fleet = Fleet(driver=composite)
    runtime = FleetRuntime(
        driver_mode="hybrid",
        fleet=fleet,
        orchestrator=None,  # type: ignore[arg-type]
        bundle_gen=None,  # type: ignore[arg-type]
    )
    queue = fleet.subscribe()

    async def _fake_connect_none(*, existing_online: set[str] | None = None) -> list[str]:
        return []

    monkeypatch.setattr(android, "ensure_wifi_targets_connected", _fake_connect_none)
    assert asyncio.run(autoconnect_wifi_adb_targets(runtime)) == []
    assert queue.empty()

    async def _fake_connect_one(*, existing_online: set[str] | None = None) -> list[str]:
        return ["192.168.1.50:5555"]

    monkeypatch.setattr(android, "ensure_wifi_targets_connected", _fake_connect_one)
    assert asyncio.run(autoconnect_wifi_adb_targets(runtime)) == ["192.168.1.50:5555"]
    event = queue.get_nowait()
    assert event["type"] == "devices_changed"
    assert event["payload"] == {
        "reason": "adb_wifi_autoconnect",
        "serials": ["192.168.1.50:5555"],
    }
