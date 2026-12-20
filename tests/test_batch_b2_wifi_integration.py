"""Unit & API tests for Batch B-2 USB/Wi-Fi dedup, JSON store, and Wi-Fi REST APIs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.drivers.android_adb import (
    AndroidAdbDriver,
    deduplicate_usb_wifi_devices,
)
from backend.core.models import DeviceFormFactor
from backend.core.wifi_store import (
    WifiTargetStore,
    select_preferred_ipv4,
    validate_wifi_host,
    validate_wifi_target,
)
from tests.helpers import make_test_device


def test_wifi_store_atomic_upsert_remove_merge_and_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store_path = tmp_path / "wifi_targets.json"
    store = WifiTargetStore(path=store_path)

    with pytest.raises(ValueError):
        validate_wifi_target("-bad:5555")
    with pytest.raises(ValueError):
        validate_wifi_target("192.0.2.10:0")
    with pytest.raises(ValueError):
        validate_wifi_target("192.0.2.10:70000")
    with pytest.raises(ValueError):
        validate_wifi_target("no-port")
    with pytest.raises(ValueError):
        validate_wifi_host("-evil")

    entry = store.upsert("100.64.0.10:5555", hardware_serial="mock-hw-01")
    assert entry["target"] == "100.64.0.10:5555"
    assert entry["hardware_serial"] == "mock-hw-01"
    assert store_path.is_file()
    raw = json.loads(store_path.read_text(encoding="utf-8"))
    assert raw["targets"][0]["target"] == "100.64.0.10:5555"

    # Re-registering same hardware_serial replaces stale target
    store.upsert("100.64.0.11:5555", hardware_serial="mock-hw-01")
    assert store.list_targets() == ["100.64.0.11:5555"]

    # Merge with DEVICELAB_ADB_WIFI_TARGETS deduplicates cleanly
    monkeypatch.setenv("DEVICELAB_ADB_WIFI_TARGETS", "192.0.2.20:5555,100.64.0.11:5555")
    assert store.merge_with_env() == ["192.0.2.20:5555", "100.64.0.11:5555"]

    removed = store.remove(hardware_serial="mock-hw-01")
    assert removed == ["100.64.0.11:5555"]
    assert store.list_targets() == []


def test_select_preferred_ipv4_prefers_tailscale_then_wlan_private() -> None:
    sample_with_tailscale = "\n".join(
        [
            "1: lo    inet 127.0.0.1/8 scope host lo",
            "15: wlan0    inet 192.0.2.50/24 brd 192.0.2.255 scope global wlan0",
            "20: tun0    inet 100.64.12.34/32 scope global tun0",
        ]
    )
    assert select_preferred_ipv4(sample_with_tailscale) == "100.64.12.34"

    sample_lan_only = "\n".join(
        [
            "1: lo    inet 127.0.0.1/8 scope host lo",
            "2: eth0    inet 169.254.1.5/16 scope link eth0",
            "3: eth1    inet 10.0.0.25/24 scope global eth1",
            "15: wlan0    inet 192.168.10.42/24 brd 192.168.10.255 scope global wlan0",
        ]
    )
    assert select_preferred_ipv4(sample_lan_only) == "192.168.10.42"


def test_usb_wifi_dedup_prefers_usb_and_falls_back_to_wifi() -> None:
    usb = make_test_device(
        serial="usb-pad-01",
        name="MockPad",
        os="Android SDK 37",
        browser="Chrome",
        viewport="1200x2000",
        width=1200,
        height=2000,
        form_factor=DeviceFormFactor.TABLET,
        protocol="Playwright CDP",
    )
    wifi = make_test_device(
        serial="100.64.0.10:5555",
        name="MockPad",
        os="Android SDK 37",
        browser="Chrome",
        viewport="1200x2000",
        width=1200,
        height=2000,
        form_factor=DeviceFormFactor.TABLET,
        protocol="Playwright CDP",
    )
    other_usb = make_test_device(
        serial="usb-phone-02",
        name="MockPad",
        os="Android SDK 37",
        browser="Chrome",
        viewport="1200x2000",
        width=1200,
        height=2000,
        form_factor=DeviceFormFactor.TABLET,
        protocol="Playwright CDP",
    )
    hw_map = {
        "usb-pad-01": "HW-PAD-01",
        "100.64.0.10:5555": "HW-PAD-01",
        "usb-phone-02": "HW-PHONE-02",
    }

    merged = deduplicate_usb_wifi_devices([usb, wifi, other_usb], hw_map)
    assert [d.serial for d in merged] == ["usb-pad-01", "usb-phone-02"]
    assert merged[0].connection_type == "usb"
    assert merged[0].wifi_target == "100.64.0.10:5555"
    assert merged[1].connection_type == "usb"
    assert merged[1].wifi_target is None

    # USB unplugged -> Wi-Fi device appears as automatic fallback
    wifi_only = make_test_device(
        serial="100.64.0.10:5555",
        name="MockPad",
        os="Android SDK 37",
        browser="Chrome",
        viewport="1200x2000",
        width=1200,
        height=2000,
        form_factor=DeviceFormFactor.TABLET,
        protocol="Playwright CDP",
    )
    fallback = deduplicate_usb_wifi_devices([wifi_only, other_usb], hw_map)
    assert [d.serial for d in fallback] == ["100.64.0.10:5555", "usb-phone-02"]
    assert fallback[0].connection_type == "wifi"
    assert fallback[0].wifi_target == "100.64.0.10:5555"


def test_wifi_enable_and_disable_api_auth_store_and_adb_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = WifiTargetStore(path=tmp_path / "wifi_targets.json")
    driver = AndroidAdbDriver(wifi_store=store)
    adb_calls: list[tuple[str, ...]] = []
    global_calls: list[tuple[str, ...]] = []

    async def _fake_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        adb_calls.append((serial, *args))
        if args == ("shell", "getprop", "ro.serialno"):
            return subprocess.CompletedProcess(
                args=[driver.adb_bin, "-s", serial, *args],
                returncode=0,
                stdout="HW-MOCK-PAD\n",
                stderr="",
            )
        if args == ("shell", "ip", "-o", "-4", "addr", "show"):
            return subprocess.CompletedProcess(
                args=[driver.adb_bin, "-s", serial, *args],
                returncode=0,
                stdout=(
                    "1: lo    inet 127.0.0.1/8 scope host lo\n"
                    "15: wlan0    inet 192.168.10.20/24 scope global wlan0\n"
                    "21: tun0    inet 100.64.55.66/32 scope global tun0\n"
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(
            args=[driver.adb_bin, "-s", serial, *args],
            returncode=0,
            stdout="restarting in TCP mode port: 5555\n",
            stderr="",
        )

    def _fake_global(*args: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
        global_calls.append(args)
        if args[0] == "connect":
            return subprocess.CompletedProcess(
                args=[driver.adb_bin, *args],
                returncode=0,
                stdout=f"connected to {args[1]}\n",
                stderr="",
            )
        return subprocess.CompletedProcess(
            args=[driver.adb_bin, *args],
            returncode=0,
            stdout="disconnected\n",
            stderr="",
        )

    monkeypatch.setattr(driver, "_adb", _fake_adb)
    monkeypatch.setattr(driver, "_run_adb_global", _fake_global)

    app = create_app(driver_mode="mock", api_token="tok-b2")
    # Inject our AndroidAdbDriver stub for the Wi-Fi routes
    app.state.runtime.fleet.driver = driver
    headers = {"Authorization": "Bearer tok-b2"}

    events: list[dict] = []
    orig_broadcast = app.state.runtime.fleet.broadcast

    async def _capture_broadcast(event_type: str, payload: dict) -> None:
        events.append({"type": event_type, "payload": payload})
        await orig_broadcast(event_type, payload)

    monkeypatch.setattr(app.state.runtime.fleet, "broadcast", _capture_broadcast)

    with TestClient(app) as client:
        # Both mutating routes must require Bearer auth
        assert client.post("/api/devices/usb-pad-01/wifi/enable", json={}).status_code == 401
        assert client.post("/api/devices/usb-pad-01/wifi/disable", json={}).status_code == 401

        r_en = client.post(
            "/api/devices/usb-pad-01/wifi/enable",
            json={},
            headers=headers,
        )
        assert r_en.status_code == 200
        assert r_en.json() == {
            "status": "ok",
            "serial": "usb-pad-01",
            "target": "100.64.55.66:5555",
            "hardware_serial": "HW-MOCK-PAD",
        }
        assert ("usb-pad-01", "tcpip", "5555") in adb_calls
        assert ("connect", "100.64.55.66:5555") in global_calls
        assert store.list_targets() == ["100.64.55.66:5555"]
        assert events[-1]["type"] == "devices_changed"

        # Disable removes from store, disconnects target, and switches USB back to usb mode
        r_dis = client.post(
            "/api/devices/usb-pad-01/wifi/disable",
            json={},
            headers=headers,
        )
        assert r_dis.status_code == 200
        assert r_dis.json() == {
            "status": "ok",
            "serial": "usb-pad-01",
            "removed_targets": ["100.64.55.66:5555"],
        }
        assert ("disconnect", "100.64.55.66:5555") in global_calls
        assert ("usb-pad-01", "usb") in adb_calls
        assert store.list_targets() == []
        assert events[-1]["type"] == "devices_changed"
