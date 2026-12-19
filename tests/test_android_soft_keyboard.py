"""Unit & API contract tests for Android soft keyboard controls (Batch A-2)."""

from __future__ import annotations

import asyncio
import subprocess

from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.drivers.android_adb import AndroidAdbDriver, parse_ime_shown


def test_parse_ime_shown() -> None:
    assert parse_ime_shown("  mInputShown=true\n") is True
    assert parse_ime_shown("  mInputShown=false\n") is False
    assert parse_ime_shown("") is False


def test_android_set_soft_keyboard_hides_only_when_shown(monkeypatch) -> None:
    driver = AndroidAdbDriver()
    calls: list[tuple[str, ...]] = []
    ime_state = {"shown": True}

    async def _fake_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        calls.append((serial, *args))
        if args == ("shell", "dumpsys", "input_method"):
            return subprocess.CompletedProcess(
                args=[driver.adb_bin, "-s", serial, *args],
                returncode=0,
                stdout=f"mInputShown={'true' if ime_state['shown'] else 'false'}\n",
                stderr="",
            )
        if args == ("shell", "input", "keyevent", "KEYCODE_BACK"):
            ime_state["shown"] = False
            return subprocess.CompletedProcess(
                args=[driver.adb_bin, "-s", serial, *args],
                returncode=0,
                stdout="",
                stderr="",
            )
        raise AssertionError(f"Unexpected adb command: {args}")

    monkeypatch.setattr(driver, "_adb", _fake_adb)

    # Toggle while shown -> hides via KEYCODE_BACK and verifies read-back
    res = asyncio.run(driver.set_soft_keyboard("mock-android-01", visible=None))
    assert res == {
        "serial": "mock-android-01",
        "status": "ok",
        "soft_keyboard_visible": False,
        "requested_visible": False,
        "action": "hide",
    }
    assert ("mock-android-01", "shell", "input", "keyevent", "KEYCODE_BACK") in calls

    # Hide again while already hidden -> no KEYCODE_BACK sent (no accidental back navigation)
    calls.clear()
    res_hide_noop = asyncio.run(driver.set_soft_keyboard("mock-android-01", visible=False))
    assert res_hide_noop["action"] == "noop"
    assert res_hide_noop["soft_keyboard_visible"] is False
    assert ("mock-android-01", "shell", "input", "keyevent", "KEYCODE_BACK") not in calls

    # Request show while hidden -> honest read-back without root/hack
    res_show = asyncio.run(driver.set_soft_keyboard("mock-android-01", visible=True))
    assert res_show["action"] == "show_requested"
    assert res_show["requested_visible"] is True
    assert res_show["soft_keyboard_visible"] is False


def test_soft_keyboard_and_keyevent_api_contract() -> None:
    app = create_app(driver_mode="mock", api_token="tok-a2")
    headers = {"Authorization": "Bearer tok-a2"}
    with TestClient(app) as client:
        r_enter = client.post(
            "/api/devices/mock-android-01/keyevent",
            json={"keycode": "KEYCODE_ENTER"},
            headers=headers,
        )
        assert r_enter.status_code == 200
        assert r_enter.json()["keycode"] == "KEYCODE_ENTER"

        r_del = client.post(
            "/api/devices/mock-android-01/keyevent",
            json={"keycode": "KEYCODE_DEL"},
            headers=headers,
        )
        assert r_del.status_code == 200
        assert r_del.json()["keycode"] == "KEYCODE_DEL"

        r_ime_on = client.post(
            "/api/devices/mock-android-01/soft-keyboard",
            json={},
            headers=headers,
        )
        assert r_ime_on.status_code == 200
        assert r_ime_on.json()["soft_keyboard_visible"] is True

        r_ime_off = client.post(
            "/api/devices/mock-android-01/soft-keyboard",
            json={"visible": False},
            headers=headers,
        )
        assert r_ime_off.status_code == 200
        assert r_ime_off.json()["soft_keyboard_visible"] is False
