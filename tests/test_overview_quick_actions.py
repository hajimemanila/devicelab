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
async def test_android_keyevent_unifies_scroll_to_swipe_and_routes_f5(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PgUp/PgDn always swipe on Android; F5 skips com.discord and uses keyevent otherwise."""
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

    # 1. Chrome, Discord, and unknown apps all use coordinate swipe (duration 240ms) for PgUp/PgDn.
    for pkg_output in (
        "mCurrentFocus=Window{1 u0 com.android.chrome/org.chromium.chrome.browser.Main}",
        "mCurrentFocus=Window{2 u0 com.discord/com.discord.main.MainActivity}",
        "mCurrentFocus=null\n",
    ):
        current_pkg_output = pkg_output
        commands.clear()
        res_dn = await driver.keyevent(serial, "KEYCODE_PAGE_DOWN")
        assert res_dn["status"] == "ok"
        assert res_dn["mode"] == "swipe"
        assert ("shell", "input", "swipe", "600", "1922", "600", "747", "260") in commands
        assert not any(cmd[:3] == ("shell", "input", "keyevent") for cmd in commands)
        assert ("shell", "dumpsys", "window") not in commands
        assert ("shell", "dumpsys", "activity", "activities") not in commands

        commands.clear()
        res_up = await driver.keyevent(serial, "KEYCODE_PAGE_UP")
        assert res_up["status"] == "ok"
        assert res_up["mode"] == "swipe"
        # PgUp starts at y=45% (1201 on 2670px) to stay below browser toolbars/fixed headers.
        assert res_up["y1"] >= int(2670 * 0.45)
        assert ("shell", "input", "swipe", "600", "1201", "600", "2189", "290") in commands
        assert not any(cmd[:3] == ("shell", "input", "keyevent") for cmd in commands)

    # 2. F5 checks foreground package: Discord skips; other apps use KEYCODE_REFRESH.
    current_pkg_output = "mCurrentFocus=Window{2 u0 com.discord/com.discord.main.MainActivity}"
    commands.clear()
    res_f5_discord = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5_discord["status"] == "skipped_push_app"
    assert res_f5_discord["package"] == "com.discord"
    assert not any(cmd[:2] == ("shell", "input") for cmd in commands)

    current_pkg_output = (
        "mCurrentFocus=Window{1 u0 com.android.chrome/org.chromium.chrome.browser.Main}"
    )
    commands.clear()
    res_f5_chrome = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5_chrome["status"] == "ok"
    assert res_f5_chrome["mode"] == "keyevent"
    assert res_f5_chrome["package"] == "com.android.chrome"
    assert ("shell", "input", "keyevent", "KEYCODE_REFRESH") in commands
    assert ("shell", "input", "keyevent", "KEYCODE_F5") not in commands

    current_pkg_output = "mCurrentFocus=null\n"
    commands.clear()
    res_f5_unknown = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5_unknown["status"] == "ok"
    assert res_f5_unknown["mode"] == "keyevent"
    assert res_f5_unknown["package"] is None
    assert ("shell", "input", "keyevent", "KEYCODE_REFRESH") in commands

    # 3. If KEYCODE_REFRESH exits nonzero, fall back to KEYCODE_F5.
    async def _fake_adb_no_refresh(
        target_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        assert target_serial == serial
        commands.append(args)
        if args == ("shell", "dumpsys", "window"):
            return subprocess.CompletedProcess(
                args,
                0,
                stdout="mCurrentFocus=Window{1 u0 org.mozilla.firefox/.App}",
                stderr="",
            )
        if args == ("shell", "input", "keyevent", "KEYCODE_REFRESH"):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="Unknown keycode")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _fake_adb_no_refresh)
    commands.clear()
    res_f5_fallback = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5_fallback["status"] == "ok"
    assert res_f5_fallback["mode"] == "keyevent"
    assert ("shell", "input", "keyevent", "KEYCODE_REFRESH") in commands
    assert ("shell", "input", "keyevent", "KEYCODE_F5") in commands

    # Restore fake adb and verify non-overview key skips dumpsys window inspection.
    monkeypatch.setattr(driver, "_adb", _fake_adb)
    commands.clear()
    res_enter = await driver.keyevent(serial, "KEYCODE_ENTER")
    assert res_enter["status"] == "ok"
    assert commands == [("shell", "input", "keyevent", "KEYCODE_ENTER")]


@pytest.mark.asyncio
async def test_ios_keyevent_reload_wda_swipe_and_unsupported_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """iOS supports F5 (iwdp Page.reload) and PgUp/PgDn (WDA swipe); other keys unsupported."""
    from backend.core.drivers.ios_webkit import IosWebKitDriver

    serial = "mock-ios-01"
    swipe_calls: list[tuple[float, float, float, float, float]] = []
    inspector_calls: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = []
    ws_url_value: str | None = "ws://127.0.0.1:9222/devtools/page/1"
    inspector_replies: list[dict[str, Any]] = [{"id": 1, "result": {}}]
    cmd_r_calls: list[tuple[str, str, dict[str, Any] | None]] = []
    should_fail_cmd_r = False
    should_fail_wda = False

    class _FakeWda:
        async def _request_with_session(
            self,
            method: str,
            path_template: str,
            *,
            json_body: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if should_fail_cmd_r:
                raise RuntimeError("key actions unsupported")
            cmd_r_calls.append((method, path_template, json_body))
            return {"value": None}

        async def swipe(
            self,
            fx: float,
            fy: float,
            tx: float,
            ty: float,
            duration: float = 0.25,
        ) -> dict[str, Any]:
            if should_fail_wda:
                raise RuntimeError("WDA offline")
            swipe_calls.append((fx, fy, tx, ty, duration))
            return {"status": "ok", "from": [fx, fy], "to": [tx, ty]}

    driver = IosWebKitDriver(wda_client=_FakeWda())

    async def _fake_resolve(target_serial: str, target_url: str | None = None) -> str | None:
        assert target_serial == serial
        return ws_url_value

    async def _fake_send(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        inspector_calls.append((ws_url, commands))
        return inspector_replies

    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", _fake_resolve)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_send)

    # 1. F5 with active iwdp target -> Page.reload.
    res_f5 = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5["status"] == "ok"
    assert res_f5["mode"] == "iwdp_reload"
    assert inspector_calls == [
        ("ws://127.0.0.1:9222/devtools/page/1", [("Page.reload", {"ignoreCache": False})])
    ]

    # 2. F5 without iwdp target -> WDA Cmd+R action.
    ws_url_value = None
    swipe_calls.clear()
    cmd_r_calls.clear()
    res_f5_cmd_r = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5_cmd_r["status"] == "ok"
    assert res_f5_cmd_r["mode"] == "wda_cmd_r"
    assert res_f5_cmd_r["fallback_reason"] == "no_webkit_inspector_target"
    assert len(cmd_r_calls) == 1
    assert cmd_r_calls[0][0] == "POST"
    assert cmd_r_calls[0][1] == "/session/{sid}/actions"
    assert cmd_r_calls[0][2]["actions"][0]["type"] == "key"
    assert swipe_calls == []

    # 3. F5 when both iwdp and Cmd+R fail -> WDA pull-to-refresh (0.5, 0.22 -> 0.78, dur=0.35).
    should_fail_cmd_r = True
    swipe_calls.clear()
    res_f5_fallback = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5_fallback["status"] == "ok"
    assert res_f5_fallback["mode"] == "wda_pull_refresh"
    assert "no_webkit_inspector_target" in res_f5_fallback["fallback_reason"]
    assert "wda_cmd_r_failed" in res_f5_fallback["fallback_reason"]
    assert swipe_calls == [(0.5, 0.22, 0.5, 0.78, 0.35)]

    # PgDn / PgUp -> WDA normalized swipe (0.5, 0.72 <-> 0.28, duration=0.24).
    swipe_calls.clear()
    res_dn = await driver.keyevent(serial, "KEYCODE_PAGE_DOWN")
    res_up = await driver.keyevent(serial, "KEYCODE_PAGE_UP")
    assert res_dn["status"] == "ok" and res_dn["mode"] == "wda_swipe"
    assert res_up["status"] == "ok" and res_up["mode"] == "wda_swipe"
    assert swipe_calls == [
        (0.5, 0.72, 0.5, 0.28, 0.24),
        (0.5, 0.28, 0.5, 0.72, 0.24),
    ]

    # 4. All three fail -> explicit unsupported response (no silent ok).
    should_fail_wda = True
    res_f5_err = await driver.keyevent(serial, "KEYCODE_F5")
    assert res_f5_err["status"] == "unsupported_tier2_keyevent"
    assert "no_webkit_inspector_target" in res_f5_err["reason"]
    assert "wda_cmd_r_failed" in res_f5_err["reason"]
    assert "wda_pull_refresh_failed" in res_f5_err["reason"]

    res_dn_err = await driver.keyevent(serial, "KEYCODE_PAGE_DOWN")
    assert res_dn_err["status"] == "unsupported_tier2_keyevent"
    assert "wda_swipe_failed" in res_dn_err["reason"]

    # Other keys remain unsupported.
    res_back = await driver.keyevent(serial, "KEYCODE_BACK")
    assert res_back["status"] == "unsupported_tier2_keyevent"


@pytest.mark.asyncio
@pytest.mark.parametrize("rotation_output", ["mRotation=1\n", "SurfaceOrientation: 3\n"])
async def test_android_landscape_tablet_swipe_uses_rotated_display_size(
    monkeypatch: pytest.MonkeyPatch,
    rotation_output: str,
) -> None:
    """Landscape tablet (wm size 1880x3008 + rotation 1/3) swaps to 3008x1880 for PgDn/PgUp."""
    driver = AndroidAdbDriver()
    serial = "mock-android-tab-01"
    commands: list[tuple[str, ...]] = []

    async def _fake_adb(
        target_serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        assert target_serial == serial
        commands.append(args)
        if args == ("shell", "wm", "size"):
            return subprocess.CompletedProcess(
                args, 0, stdout="Physical size: 1880x3008\n", stderr=""
            )
        if args == ("shell", "dumpsys", "window", "displays"):
            if rotation_output.startswith("SurfaceOrientation"):
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=rotation_output, stderr="")
        if args == ("shell", "dumpsys", "input"):
            return subprocess.CompletedProcess(args, 0, stdout=rotation_output, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _fake_adb)

    res_dn = await driver.keyevent(serial, "KEYCODE_PAGE_DOWN")
    assert res_dn["status"] == "ok"
    assert res_dn["mode"] == "swipe"
    assert res_dn["x1"] == 1504
    assert res_dn["y1"] == 1353
    assert res_dn["y1"] < 1880
    assert res_dn["x2"] == 1504
    assert res_dn["y2"] == 526
    assert res_dn["duration_ms"] == 260
    assert ("shell", "input", "swipe", "1504", "1353", "1504", "526", "260") in commands

    commands.clear()
    res_up = await driver.keyevent(serial, "KEYCODE_PAGE_UP")
    assert res_up["status"] == "ok"
    assert res_up["mode"] == "swipe"
    assert res_up["y1"] >= int(1880 * 0.45)
    assert (res_up["x1"], res_up["y1"], res_up["x2"], res_up["y2"]) == (1504, 846, 1504, 1541)
    assert res_up["duration_ms"] == 290
    assert ("shell", "input", "swipe", "1504", "846", "1504", "1541", "290") in commands


def test_keyevent_unsupported_reason_included_in_http_501_detail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API surfaces driver unsupported reason inside HTTP 501 detail."""
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    token = app.state.api_token
    headers = {"Authorization": f"Bearer {token}"}
    serial = "mock-ios-01"

    async def _fake_keyevent(target_serial: str, keycode: str | int) -> dict[str, Any]:
        return {
            "status": "unsupported_tier2_keyevent",
            "reason": "no_webkit_inspector_target",
        }

    monkeypatch.setattr(app.state.runtime.fleet, "keyevent", _fake_keyevent)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/devices/{serial}/keyevent",
            headers=headers,
            json={"keycode": "KEYCODE_F5"},
        )
    assert resp.status_code == 501
    assert "no_webkit_inspector_target" in resp.json()["detail"]
