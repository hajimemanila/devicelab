"""Backend API and driver tests for Overview quick actions and app-aware routing."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.drivers.android_adb import AndroidAdbDriver, _parse_foreground_package


def test_keyevent_requires_auth_and_accepts_overview_quick_keys(tmp_path: Path) -> None:
    """POST /api/devices/{serial}/keyevent requires Bearer auth and accepts F5/PgUp/PgDn."""
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    token = app.state.api_token
    headers = {"Authorization": f"Bearer {token}"}
    serial = "mock-android-01"

    with TestClient(app) as client:
        unauth = client.post(
            f"/api/devices/{serial}/keyevent",
            json={"keycode": "KEYCODE_F5"},
        )
        assert unauth.status_code == 401

        for keycode in ("KEYCODE_F5", "KEYCODE_PAGE_UP", "KEYCODE_PAGE_DOWN"):
            resp = client.post(
                f"/api/devices/{serial}/keyevent",
                headers=headers,
                json={"keycode": keycode},
            )
            assert resp.status_code == 200, (keycode, resp.text)
            payload = resp.json()
            assert payload["status"] == "ok"
            assert payload["serial"] == serial
            assert payload["keycode"] == keycode

    history = app.state.runtime.fleet.driver._tap_history[serial]
    assert history[-3:] == [
        {"keyevent": "KEYCODE_F5"},
        {"keyevent": "KEYCODE_PAGE_UP"},
        {"keyevent": "KEYCODE_PAGE_DOWN"},
    ]


@pytest.mark.parametrize(
    "status_value",
    ["unsupported_tier2_keyevent", "unsupported_platform"],
)
def test_keyevent_unsupported_driver_status_returns_501(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_value: str,
) -> None:
    """Unsupported driver responses (e.g. IosWebKitDriver) must return HTTP 501, not 200."""
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    token = app.state.api_token
    headers = {"Authorization": f"Bearer {token}"}
    serial = "mock-ios-01"

    async def _fake_keyevent(target_serial: str, keycode: str | int) -> dict[str, Any]:
        assert target_serial == serial
        return {"status": status_value}

    monkeypatch.setattr(app.state.runtime.fleet, "keyevent", _fake_keyevent)

    with TestClient(app) as client:
        resp = client.post(
            f"/api/devices/{serial}/keyevent",
            headers=headers,
            json={"keycode": "KEYCODE_F5"},
        )

    assert resp.status_code == 501, resp.text
    detail = resp.json()["detail"]
    assert status_value in detail
    assert serial in detail


def test_keyevent_skipped_push_app_returns_200_without_cache_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """skipped_push_app returns HTTP 200 and leaves preview cache intact."""
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    token = app.state.api_token
    headers = {"Authorization": f"Bearer {token}"}
    serial = "mock-android-01"
    app.state.preview_cache[(serial, 480)] = (b"cached", "etag-1", 9999.0)

    async def _fake_keyevent(target_serial: str, keycode: str | int) -> dict[str, Any]:
        assert target_serial == serial
        return {
            "status": "skipped_push_app",
            "serial": target_serial,
            "keycode": keycode,
            "package": "com.discord",
            "reason": "push_update_app",
        }

    monkeypatch.setattr(app.state.runtime.fleet, "keyevent", _fake_keyevent)

    with TestClient(app) as client:
        resp = client.post(
            f"/api/devices/{serial}/keyevent",
            headers=headers,
            json={"keycode": "KEYCODE_F5"},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "skipped_push_app"
    assert (serial, 480) in app.state.preview_cache


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            "mCurrentFocus=Window{1234abcd u0 com.discord/com.discord.main.MainActivity}",
            "com.discord",
        ),
        (
            "mCurrentFocus=null\n"
            "mFocusedApp=ActivityRecord{abc u0 com.android.chrome/org.chromium.Main t1}",
            "com.android.chrome",
        ),
        (
            "topResumedActivity=ActivityRecord{1 u0 org.mozilla.firefox/.App t9}",
            "org.mozilla.firefox",
        ),
        (
            "mResumedActivity: ActivityRecord{2 u0 com.example.reader/.Home t4}",
            "com.example.reader",
        ),
        ("mCurrentFocus=null\n", None),
        ("", None),
    ],
)
def test_parse_foreground_package(output: str, expected: str | None) -> None:
    assert _parse_foreground_package(output) == expected


@pytest.mark.asyncio
async def test_android_keyevent_routing_browser_discord_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chrome uses keyevent, Discord skips F5 & swipes PgUp/PgDn, unknown falls back to swipe."""
    driver = AndroidAdbDriver()
    serial = "mock-android-01"
    commands: list[tuple[str, ...]] = []
    current_pkg_output = ""

    async def _fake_adb(
        target_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        assert target_serial == serial
        commands.append(args)
        if args == ("shell", "dumpsys", "window"):
            return subprocess.CompletedProcess(args, 0, stdout=current_pkg_output, stderr="")
        if args == ("shell", "dumpsys", "activity", "activities"):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="unavailable")
        if args == ("shell", "wm", "size"):
            return subprocess.CompletedProcess(
                args, 0, stdout="Physical size: 1200x2670\n", stderr=""
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _fake_adb)

    # 1. Browser (Chrome): keep native keyevent for F5 / PgUp / PgDn.
    current_pkg_output = (
        "mCurrentFocus=Window{1 u0 com.android.chrome/org.chromium.chrome.browser.Main}"
    )
    for kc in ("KEYCODE_F5", "KEYCODE_PAGE_UP", "KEYCODE_PAGE_DOWN"):
        commands.clear()
        res = await driver.keyevent(serial, kc)
        assert res["status"] == "ok"
        assert res["mode"] == "keyevent"
        assert res["package"] == "com.android.chrome"
        assert ("shell", "input", "keyevent", kc) in commands
        assert not any(cmd[:3] == ("shell", "input", "swipe") for cmd in commands)

    # 2. Discord: F5 skipped (no input command), PgDn/PgUp swipe with duration 220ms.
    current_pkg_output = "mCurrentFocus=Window{2 u0 com.discord/com.discord.main.MainActivity}"
    commands.clear()
    res_f5 = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5["status"] == "skipped_push_app"
    assert res_f5["package"] == "com.discord"
    assert not any(cmd[:2] == ("shell", "input") for cmd in commands)

    commands.clear()
    res_dn = await driver.keyevent(serial, "KEYCODE_PAGE_DOWN")
    assert res_dn["status"] == "ok"
    assert res_dn["mode"] == "swipe"
    assert res_dn["package"] == "com.discord"
    assert ("shell", "input", "swipe", "600", "1922", "600", "747", "220") in commands

    commands.clear()
    res_up = await driver.keyevent(serial, "KEYCODE_PAGE_UP")
    assert res_up["status"] == "ok"
    assert res_up["mode"] == "swipe"
    assert ("shell", "input", "swipe", "600", "747", "600", "1922", "220") in commands

    # 3. Unknown app / dumpsys failure: PgDn/PgUp fall back to swipe.
    current_pkg_output = "mCurrentFocus=null\n"
    commands.clear()
    res_fallback = await driver.keyevent(serial, "KEYCODE_PAGE_DOWN")
    assert res_fallback["status"] == "ok"
    assert res_fallback["mode"] == "swipe"
    assert res_fallback["package"] is None
    assert ("shell", "input", "swipe", "600", "1922", "600", "747", "220") in commands

    # 4. Non-overview key (KEYCODE_ENTER) skips dumpsys window inspection.
    commands.clear()
    res_enter = await driver.keyevent(serial, "KEYCODE_ENTER")
    assert res_enter["status"] == "ok"
    assert commands == [("shell", "input", "keyevent", "KEYCODE_ENTER")]
