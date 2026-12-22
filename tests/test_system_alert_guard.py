"""Deterministic tests for Phase 12 Batch 3: zero-RTT iOS alert hint & handle_alert."""

from __future__ import annotations

import asyncio
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from backend import mcp_server as mcp_server_module
from backend.core.action_history_store import ActionHistoryStore
from backend.core.drivers.android_adb import AndroidAdbDriver, _parse_foreground_package
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet, _parse_and_validate_batch_steps
from backend.core.models import UiNode
from backend.modules.native_workflow import (
    SUPPORTED_WORKFLOW_ACTIONS,
    validate_native_workflow_steps,
)
from backend.wda_proxy import WdaProxyClient


async def _async_val[T](value: T) -> T:
    return value


@pytest.mark.asyncio
async def test_ios_zero_rtt_post_hint_system_alert_present_and_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver()
    wda_calls: list[tuple[str, str]] = []

    class _FakeWda:
        async def _request_no_session(self, method: str, path: str) -> dict[str, Any]:
            wda_calls.append((method, path))
            return {"value": {"bundleId": "com.example.app"}}

    alert_nodes = [
        UiNode(
            ref="n1",
            **{"class": "XCUIElementTypeApplication"},
            text="Example",
            bounds="[0,0][390,844]",
        ),
        UiNode(
            ref="n2",
            **{"class": "XCUIElementTypeAlert"},
            text="Allow Camera?",
            bounds="[40,300][350,520]",
        ),
        UiNode(
            ref="n3",
            **{"class": "XCUIElementTypeButton"},
            text="Allow",
            bounds="[200,450][330,500]",
            clickable=True,
        ),
        UiNode(
            ref="n4",
            **{"class": "XCUIElementTypeButton"},
            text="Don't Allow",
            bounds="[60,450][190,500]",
            clickable=True,
        ),
        UiNode(
            ref="n5",
            **{"class": "XCUIElementTypeStaticText"},
            text="Outside Label",
            bounds="[20,700][200,740]",
        ),
    ]
    sheet_nodes = [
        UiNode(
            ref="s1",
            **{"class": "XCUIElementTypeSheet"},
            text="",
            bounds="[0,500][390,844]",
        ),
        UiNode(
            ref="s2",
            **{"class": "XCUIElementTypeButton"},
            text="Delete Draft",
            bounds="[20,620][370,680]",
            clickable=True,
        ),
    ]
    normal_nodes = [
        UiNode(
            ref="r1",
            **{"class": "XCUIElementTypeApplication"},
            text="Example",
            bounds="[0,0][390,844]",
        ),
        UiNode(
            ref="r2",
            **{"class": "XCUIElementTypeNavigationBar"},
            text="Home",
            bounds="[0,44][390,96]",
        ),
    ]

    wda = _FakeWda()
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(alert_nodes))
    hint_alert = await driver._build_ios_tap_post_hint("mock-ios-01", wda, 2)
    assert hint_alert["system_alert"] == {
        "visible": True,
        "kind": "alert",
        "labels": ["Allow Camera?", "Allow", "Don't Allow"],
    }
    assert wda_calls == [("GET", "/wda/activeAppInfo")]

    wda_calls.clear()
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(sheet_nodes))
    hint_sheet = await driver._build_ios_tap_post_hint("mock-ios-01", wda, 1)
    assert hint_sheet["system_alert"] == {
        "visible": True,
        "kind": "sheet",
        "labels": ["Delete Draft"],
    }
    assert wda_calls == [("GET", "/wda/activeAppInfo")]

    wda_calls.clear()
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(normal_nodes))
    hint_normal = await driver._build_ios_tap_post_hint("mock-ios-01", wda, 2)
    assert "system_alert" not in hint_normal
    assert hint_normal["nav_title"] == "Home"


@pytest.mark.asyncio
async def test_wda_alert_api_normalization_and_no_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = WdaProxyClient(wda_url="http://127.0.0.1:8100")
    responses: list[dict[str, Any]] = [
        {"value": "Allow Location?"},
        {"value": None},
        {"value": None},
        {"_http_status": 404, "value": {"error": "no such alert"}},
        {"status": 27, "value": {"message": "No alert open"}},
        {"_http_status": 404, "value": {"error": "no such alert"}},
    ]

    async def _fake_req(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        return responses.pop(0)

    monkeypatch.setattr(client, "_request_with_session", _fake_req)

    assert await client.get_alert_text() == {
        "ok": True,
        "status": "ok",
        "text": "Allow Location?",
    }
    assert await client.accept_alert() == {"ok": True, "status": "ok", "action": "accept"}
    assert await client.dismiss_alert() == {"ok": True, "status": "ok", "action": "dismiss"}
    assert await client.get_alert_text() == {"ok": False, "status": "no_alert"}
    assert await client.accept_alert() == {"ok": False, "status": "no_alert"}
    assert await client.dismiss_alert() == {"ok": False, "status": "no_alert"}
    if client._http_client is not None:
        await client._http_client.aclose()


@pytest.mark.asyncio
async def test_android_permission_controller_accept_dismiss_and_no_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    perm_nodes = [
        UiNode(
            ref="p1",
            **{"class": "android.widget.TextView"},
            text="Allow App to take pictures?",
            resource_id="com.android.permissioncontroller:id/permission_message",
            bounds="[60,800][1020,900]",
        ),
        UiNode(
            ref="p2",
            **{"class": "android.widget.Button"},
            text="While using the app",
            resource_id="com.android.permissioncontroller:id/permission_allow_foreground_only_button",
            bounds="[100,1000][980,1120]",
            clickable=True,
        ),
        UiNode(
            ref="p3",
            **{"class": "android.widget.Button"},
            text="Don't allow",
            resource_id="com.android.permissioncontroller:id/permission_deny_button",
            bounds="[100,1160][980,1280]",
            clickable=True,
        ),
    ]
    tapped: list[dict[str, Any]] = []

    async def _fake_tap(
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        tapped.append({"text": text, "resource_id": resource_id, "desc": desc})
        return {"status": "ok", "ok": True}

    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(perm_nodes))
    monkeypatch.setattr(driver, "tap_element", _fake_tap)

    # Normal app in foreground -> no_alert
    monkeypatch.setattr(
        driver, "_read_foreground_package", lambda _s, **_kw: _async_val("com.example.normal")
    )
    assert (await driver.handle_system_alert("mock-android-01", "accept"))["status"] == "no_alert"

    # Permission controller in foreground -> accept / dismiss
    monkeypatch.setattr(
        driver,
        "_read_foreground_package",
        lambda _s, **_kw: _async_val("com.google.android.permissioncontroller"),
    )
    inspect_res = await driver.handle_system_alert("mock-android-01", "inspect")
    assert inspect_res["ok"] is True
    assert "Allow App to take pictures?" in inspect_res["labels"]

    acc_res = await driver.handle_system_alert("mock-android-01", "accept")
    assert acc_res["ok"] is True
    assert acc_res["matched_ref"] == "p2"

    dis_res = await driver.handle_system_alert("mock-android-01", "dismiss")
    assert dis_res["ok"] is True
    assert dis_res["matched_ref"] == "p3"
    assert len(tapped) == 2


@pytest.mark.asyncio
async def test_batch_actions_and_workflow_handle_alert_optional_and_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "handle_alert" in SUPPORTED_WORKFLOW_ACTIONS
    assert len(SUPPORTED_WORKFLOW_ACTIONS) == 13
    assert len(mcp_server_module.TOOL_TAGS) == 32

    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    store = ActionHistoryStore(db_path=tmp_path / "action_history.db", enabled=True)
    fleet.configure_action_history(store=store, enabled=True)

    session_entries = 0
    orig_session = fleet.session

    @asynccontextmanager
    async def _counting_session(serial: str, operation: str = "op"):
        nonlocal session_entries
        session_entries += 1
        async with orig_session(serial, operation) as sess:
            yield sess

    monkeypatch.setattr(fleet, "session", _counting_session)

    # optional=True with no_alert continues to next step under single lock and 1 history entry
    out_opt = await asyncio.wait_for(
        fleet.batch_actions(
            "mock-ios-01",
            [
                {"action": "handle_alert", "alert_action": "accept", "optional": True},
                {"action": "wait", "seconds": 0.0},
            ],
            return_ui_tree=False,
        ),
        timeout=5.0,
    )
    assert out_opt["status"] == "ok"
    assert out_opt["executed"] == 2
    assert out_opt["results"][0]["result"]["status"] == "no_alert"
    assert out_opt["results"][0]["result"]["ok"] is True
    assert session_entries == 1

    # optional=False with no_alert aborts and returns failed_step
    out_req = await fleet.batch_actions(
        "mock-ios-01",
        [
            {"action": "wait", "seconds": 0.0},
            {"action": "handle_alert", "alert_action": "dismiss", "optional": False},
            {"action": "wait", "seconds": 0.0},
        ],
        return_ui_tree=False,
    )
    assert out_req["status"] == "failed"
    assert out_req["ok"] is False
    assert out_req["failed_step"] == 2
    assert out_req["executed"] == 2

    # Active mock alert accepted inside native_workflow
    driver.set_mock_alert("mock-ios-01", kind="alert", text="Allow Notifications?")
    wf_out = await fleet.run_native_workflow(
        "mock-ios-01",
        [{"action": "handle_alert", "alert_action": "accept", "optional": False}],
        hitl_on_failure=False,
        workflow_name="alert_accept_check",
    )
    assert wf_out["status"] == "completed"
    assert wf_out["completed_steps"] == 1
    assert wf_out["step_results"][0]["result"]["ok"] is True

    # Confirm 1 ActionHistory row per batch_actions call (2 batch + 0 inner duplicates)
    data = store.list_actions(limit=10, order="desc")
    batch_rows = [r for r in data["items"] if r["action"] == "batch_actions"]
    assert len(batch_rows) == 2

    # Validation checks
    with pytest.raises(ValueError, match="alert_action"):
        _parse_and_validate_batch_steps([{"action": "handle_alert", "alert_action": "inspect"}])
    with pytest.raises(ValueError, match="optional"):
        _parse_and_validate_batch_steps([{"action": "handle_alert", "optional": "yes"}])
    with pytest.raises(ValueError, match="alert_action"):
        validate_native_workflow_steps([{"action": "handle_alert", "alert_action": "inspect"}])


@pytest.mark.asyncio
async def test_android_handle_system_alert_disconnect_oem_and_invalid_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    driver = AndroidAdbDriver()

    # 1. Invalid action raises ValueError
    with pytest.raises(ValueError, match="Invalid alert action"):
        await driver.handle_system_alert("mock-android-01", "invalid_action")  # type: ignore[arg-type]

    # 2. All dumpsys attempts fail (OSError / TimeoutExpired / nonzero) -> RuntimeError
    async def _adb_oserror(_serial: str, *_args: str, **_kw: Any) -> Any:
        raise OSError(2, "No such file", "FAKE_SERIAL_9999")

    monkeypatch.setattr(driver, "_adb", _adb_oserror)
    # Default raise_on_error=False stays backward compatible (returns None)
    assert await driver._read_foreground_package("mock-android-01") is None
    with pytest.raises(RuntimeError, match=r"FileNotFoundError \(errno=2\)") as os_exc:
        await driver.handle_system_alert("mock-android-01", "dismiss")
    assert "FAKE_SERIAL_9999" not in str(os_exc.value)

    async def _adb_timeout(_serial: str, *_args: str, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(
            cmd=["adb", "-s", "FAKE_SERIAL_9999", "shell", "dumpsys", "window"],
            timeout=5.0,
        )

    monkeypatch.setattr(driver, "_adb", _adb_timeout)
    with pytest.raises(RuntimeError, match="TimeoutExpired") as to_exc:
        await driver.handle_system_alert("mock-android-01", "accept")
    assert "FAKE_SERIAL_9999" not in str(to_exc.value)

    async def _adb_nonzero(_serial: str, *_args: str, **_kw: Any) -> Any:
        return subprocess.CompletedProcess(args=["adb"], returncode=1, stdout="", stderr="offline")

    monkeypatch.setattr(driver, "_adb", _adb_nonzero)
    assert await driver._read_foreground_package("mock-android-01") is None
    with pytest.raises(RuntimeError, match="adb exited 1"):
        await driver.handle_system_alert("mock-android-01", "accept")

    # 3. First dumpsys fails, second succeeds with permissioncontroller -> proceeds normally
    calls = 0

    async def _adb_second_succeeds(_serial: str, *_args: str, **_kw: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return subprocess.CompletedProcess(args=["adb"], returncode=1, stdout="", stderr="err")
        return subprocess.CompletedProcess(
            args=["adb"],
            returncode=0,
            stdout=(
                "mResumedActivity: ActivityRecord{abc u0 com.android.permissioncontroller/.Main}"
            ),
            stderr="",
        )

    perm_nodes = [
        UiNode(
            ref="d1",
            **{"class": "android.widget.Button"},
            text="Deny",
            resource_id="com.android.permissioncontroller:id/permission_deny_button",
            bounds="[10,100][200,180]",
            clickable=True,
        )
    ]
    monkeypatch.setattr(driver, "_adb", _adb_second_succeeds)
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(perm_nodes))
    monkeypatch.setattr(driver, "tap_element", lambda *_a, **_kw: _async_val({"ok": True}))
    res_ok = await driver.handle_system_alert("mock-android-01", "dismiss")
    assert res_ok["ok"] is True

    # 4. returncode == 0 with empty stdout -> no_alert (not RuntimeError)
    async def _adb_empty_ok(_serial: str, *_args: str, **_kw: Any) -> Any:
        return subprocess.CompletedProcess(args=["adb"], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _adb_empty_ok)
    res_empty = await driver.handle_system_alert("mock-android-01", "dismiss")
    assert res_empty["status"] == "no_alert"

    # 5. OEM dialog package outside permissioncontroller -> no_alert
    async def _adb_oem_pkg(_serial: str, *_args: str, **_kw: Any) -> Any:
        return subprocess.CompletedProcess(
            args=["adb"],
            returncode=0,
            stdout="mResumedActivity: ActivityRecord{abc u0 com.miui.securitycenter/.Main}",
            stderr="",
        )

    monkeypatch.setattr(driver, "_adb", _adb_oem_pkg)
    res_oem = await driver.handle_system_alert("mock-android-01", "accept")
    assert res_oem["status"] == "no_alert"


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (
            "  mCurrentFocus=Window{1234 u0 com.android.permissioncontroller/"
            "com.android.permissioncontroller.permission.ui.GrantPermissionsActivity}\n",
            "com.android.permissioncontroller",
        ),
        (
            "  mFocusedApp=ActivityRecord{abcd u0 "
            "com.google.android.permissioncontroller/.Main t12}\n",
            "com.google.android.permissioncontroller",
        ),
        (
            "  topResumedActivity=ActivityRecord{ef01 u0 com.example.app/.HomeActivity t5}\n",
            "com.example.app",
        ),
        (
            "  mResumedActivity: ActivityRecord{2345 u0 "
            "com.lbe.security.miui/.PermissionActivity t9}\n",
            "com.lbe.security.miui",
        ),
        (
            "  mResumedActivity: ActivityRecord{2345 u0 com.example.bg/.BgActivity t9}\n"
            "  mCurrentFocus=Window{1234 u0 com.android.permissioncontroller/.GrantActivity}\n",
            "com.android.permissioncontroller",
        ),
        ("", None),
        ("mCurrentFocus=null\nFocusedApplication: none\n", None),
        (
            "  mCurrentFocus=Window{1234 u0 android/com.android.internal.app.ResolverActivity}\n",
            None,
        ),
    ],
)
def test_android_parse_foreground_package_keys_and_unmatched(
    output: str,
    expected: str | None,
) -> None:
    assert _parse_foreground_package(output) == expected


@pytest.mark.asyncio
async def test_android_read_foreground_package_fallback_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    calls: list[tuple[str, ...]] = []

    # 1. dumpsys window succeeds -> returns early without calling dumpsys activity activities
    async def _adb_window_hit(_serial: str, *args: str, **_kw: Any) -> Any:
        calls.append(args)
        return subprocess.CompletedProcess(
            args=["adb", *args],
            returncode=0,
            stdout="mCurrentFocus=Window{1 u0 com.android.permissioncontroller/.Grant}\n",
            stderr="",
        )

    monkeypatch.setattr(driver, "_adb", _adb_window_hit)
    assert await driver._read_foreground_package("mock-android-01") == (
        "com.android.permissioncontroller"
    )
    assert calls == [("shell", "dumpsys", "window")]

    # 2. dumpsys window has no match -> falls back to dumpsys activity activities
    calls.clear()

    async def _adb_fallback_hit(_serial: str, *args: str, **_kw: Any) -> Any:
        calls.append(args)
        if args == ("shell", "dumpsys", "window"):
            return subprocess.CompletedProcess(
                args=["adb", *args],
                returncode=0,
                stdout="mCurrentFocus=null\n",
                stderr="",
            )
        return subprocess.CompletedProcess(
            args=["adb", *args],
            returncode=0,
            stdout=(
                "topResumedActivity=ActivityRecord{2 u0 "
                "com.google.android.permissioncontroller/.Main}\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(driver, "_adb", _adb_fallback_hit)
    assert await driver._read_foreground_package("mock-android-01") == (
        "com.google.android.permissioncontroller"
    )
    assert calls == [
        ("shell", "dumpsys", "window"),
        ("shell", "dumpsys", "activity", "activities"),
    ]

    # 3. ConnectionError (OSError subclass): None when raise_on_error=False, RuntimeError when True
    async def _adb_conn_err(_serial: str, *_args: str, **_kw: Any) -> Any:
        raise ConnectionError("adb server connection reset")

    monkeypatch.setattr(driver, "_adb", _adb_conn_err)
    assert await driver._read_foreground_package("mock-android-01") is None
    with pytest.raises(RuntimeError, match="Failed to read foreground package"):
        await driver._read_foreground_package("mock-android-01", raise_on_error=True)
    with pytest.raises(RuntimeError, match="Failed to read foreground package"):
        await driver.handle_system_alert("mock-android-01", "accept")

    # 4. Unexpected RuntimeError propagates immediately from both helpers
    async def _adb_runtime_err(_serial: str, *_args: str, **_kw: Any) -> Any:
        raise RuntimeError("unexpected adb runtime failure")

    monkeypatch.setattr(driver, "_adb", _adb_runtime_err)
    with pytest.raises(RuntimeError, match="unexpected adb runtime failure"):
        await driver._read_foreground_package("mock-android-01")
    with pytest.raises(RuntimeError, match="unexpected adb runtime failure"):
        await driver.handle_system_alert("mock-android-01", "accept")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "oem_pkg",
    [
        "com.lbe.security.miui",
        "com.miui.securitycenter",
        "com.android.systemui",
        "android",
    ],
)
async def test_android_handle_system_alert_oem_packages_return_no_alert(
    oem_pkg: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    monkeypatch.setattr(
        driver, "_read_foreground_package", lambda _s, **_kw: _async_val(oem_pkg)
    )

    async def _fail_ui_tree(_serial: str) -> list[UiNode]:
        raise AssertionError("get_ui_tree should not be called for non-permissioncontroller pkgs")

    monkeypatch.setattr(driver, "get_ui_tree", _fail_ui_tree)
    res = await driver.handle_system_alert("mock-android-01", "accept")
    assert res == {
        "ok": False,
        "status": "no_alert",
        "serial": "mock-android-01",
        "foreground_package": oem_pkg,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "nodes", "expected_ref", "expected_text", "expected_tap"),
    [
        (
            "accept",
            [
                UiNode(
                    ref="t1",
                    **{"class": "android.widget.TextView"},
                    text="Camera permission required",
                    bounds="[60,700][1020,820]",
                ),
                UiNode(
                    ref="b1",
                    **{"class": "android.widget.Button"},
                    text="While using the app",
                    bounds="[100,900][980,1020]",
                    clickable=True,
                ),
            ],
            "b1",
            "While using the app",
            {"resource_id": None, "text": "While using the app", "desc": None},
        ),
        (
            "accept",
            [
                UiNode(
                    ref="t2",
                    **{"class": "android.widget.TextView"},
                    text="カメラへのアクセス",
                    bounds="[60,700][1020,820]",
                ),
                UiNode(
                    ref="b2",
                    **{"class": "android.widget.Button"},
                    text="許可",
                    bounds="[100,900][980,1020]",
                    clickable=True,
                ),
            ],
            "b2",
            "許可",
            {"resource_id": None, "text": "許可", "desc": None},
        ),
        (
            "dismiss",
            [
                UiNode(
                    ref="t3",
                    **{"class": "android.widget.TextView"},
                    text="カメラへのアクセス",
                    bounds="[60,700][1020,820]",
                ),
                UiNode(
                    ref="b3",
                    **{"class": "android.widget.Button"},
                    text="許可しない",
                    bounds="[100,1040][980,1160]",
                    clickable=True,
                ),
            ],
            "b3",
            "許可しない",
            {"resource_id": None, "text": "許可しない", "desc": None},
        ),
        (
            "accept",
            [
                UiNode(
                    ref="b4",
                    **{"class": "android.widget.Button"},
                    text="",
                    desc="Only this time",
                    bounds="[100,900][980,1020]",
                    clickable=True,
                ),
            ],
            "b4",
            "",
            {"resource_id": None, "text": None, "desc": "Only this time"},
        ),
        (
            "dismiss",
            [
                UiNode(
                    ref="b5",
                    **{"class": "android.widget.Button"},
                    text="",
                    desc="Deny",
                    bounds="[100,1040][980,1160]",
                    clickable=True,
                ),
            ],
            "b5",
            "",
            {"resource_id": None, "text": None, "desc": "Deny"},
        ),
    ],
)
async def test_android_handle_system_alert_text_and_desc_fallback(
    action: str,
    nodes: list[UiNode],
    expected_ref: str,
    expected_text: str,
    expected_tap: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    tapped: list[dict[str, Any]] = []

    async def _fake_tap(
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        assert serial == "mock-android-01"
        tapped.append({"resource_id": resource_id, "text": text, "desc": desc})
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(
        driver,
        "_read_foreground_package",
        lambda _s, **_kw: _async_val("com.android.permissioncontroller"),
    )
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(nodes))
    monkeypatch.setattr(driver, "tap_element", _fake_tap)

    res = await driver.handle_system_alert("mock-android-01", action)  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["status"] == "ok"
    assert res["action"] == action
    assert res["matched_ref"] == expected_ref
    assert res["matched_text"] == expected_text
    assert tapped == [expected_tap]


@pytest.mark.asyncio
async def test_android_handle_system_alert_not_found_and_tap_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    monkeypatch.setattr(
        driver,
        "_read_foreground_package",
        lambda _s, **_kw: _async_val("com.google.android.permissioncontroller"),
    )

    # 1. No matching button -> status="not_found", tap_element not called
    unmatched_nodes = [
        UiNode(
            ref="u1",
            **{"class": "android.widget.TextView"},
            text="System notice",
            bounds="[60,700][1020,820]",
        ),
        UiNode(
            ref="u2",
            **{"class": "android.widget.Button"},
            text="Later",
            bounds="[100,900][980,1020]",
            clickable=True,
        ),
    ]

    async def _fail_tap(*_args: Any, **_kw: Any) -> dict[str, Any]:
        raise AssertionError("tap_element should not be called when no button matches")

    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(unmatched_nodes))
    monkeypatch.setattr(driver, "tap_element", _fail_tap)

    not_found = await driver.handle_system_alert("mock-android-01", "accept")
    assert not_found["ok"] is False
    assert not_found["status"] == "not_found"
    assert not_found["action"] == "accept"
    assert not_found["foreground_package"] == "com.google.android.permissioncontroller"
    assert "No accept button found" in not_found["error"]

    # 2. tap_element failure propagation (ok=False and error status values)
    matched_nodes = [
        UiNode(
            ref="m1",
            **{"class": "android.widget.Button"},
            text="While using the app",
            bounds="[100,900][980,1020]",
            clickable=True,
        )
    ]
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(matched_nodes))

    for tap_response, expected_status in (
        ({"ok": False}, "failed"),
        ({"ok": False, "status": "error"}, "error"),
        ({"status": "not_found"}, "not_found"),
        ({"status": "error"}, "error"),
        ({"status": "failed"}, "failed"),
    ):
        monkeypatch.setattr(
            driver,
            "tap_element",
            lambda *_a, _resp=tap_response, **_kw: _async_val(_resp),
        )
        res = await driver.handle_system_alert("mock-android-01", "accept")
        assert res["ok"] is False
        assert res["status"] == expected_status
        assert res["matched_ref"] == "m1"


@pytest.mark.asyncio
async def test_android_handle_system_alert_validation_errors() -> None:
    driver = AndroidAdbDriver()
    for bad_serial in ("", "   "):
        with pytest.raises(ValueError):
            await driver.handle_system_alert(bad_serial, "accept")
        with pytest.raises(ValueError):
            await driver._read_foreground_package(bad_serial)

    for bad_action in ("tap", "cancel"):
        with pytest.raises(ValueError, match="Invalid alert action"):
            await driver.handle_system_alert("mock-android-01", bad_action)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_android_handle_system_alert_text_fallback_requires_clickable_exact_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()
    monkeypatch.setattr(
        driver,
        "_read_foreground_package",
        lambda _s, **_kw: _async_val("com.google.android.permissioncontroller"),
    )

    tap_calls: list[dict[str, Any]] = []

    async def _record_tap(_serial: str, **kwargs: Any) -> dict[str, Any]:
        tap_calls.append(kwargs)
        return {"status": "ok", "ok": True}

    monkeypatch.setattr(driver, "tap_element", _record_tap)

    # 1. accept must ignore non-clickable title/text and clickable deny buttons ("Don't allow")
    accept_traps = [
        UiNode(
            ref="t1",
            **{"class": "android.widget.TextView"},
            text="Allow Camera access?",
            bounds="[40,300][1040,380]",
            clickable=False,
        ),
        UiNode(
            ref="t2",
            **{"class": "android.widget.TextView"},
            text="Allow",
            bounds="[40,400][1040,460]",
            clickable=False,
        ),
        UiNode(
            ref="d1",
            **{"class": "android.widget.Button"},
            text="Don't allow",
            bounds="[100,900][980,1020]",
            clickable=True,
        ),
        UiNode(
            ref="d2",
            **{"class": "android.widget.Button"},
            text="Don\u2019t allow",
            bounds="[100,1040][980,1160]",
            clickable=True,
        ),
    ]
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(accept_traps))
    res_accept_none = await driver.handle_system_alert("mock-android-01", "accept")
    assert res_accept_none["ok"] is False
    assert res_accept_none["status"] == "not_found"
    assert tap_calls == []

    # 2. dismiss must ignore non-clickable text and clickable substring-only text
    dismiss_traps = [
        UiNode(
            ref="t3",
            **{"class": "android.widget.TextView"},
            text="Don't allow notifications?",
            bounds="[40,300][1040,380]",
            clickable=False,
        ),
        UiNode(
            ref="t4",
            **{"class": "android.widget.TextView"},
            text="Deny access?",
            bounds="[40,400][1040,460]",
            clickable=False,
        ),
        UiNode(
            ref="b1",
            **{"class": "android.widget.Button"},
            text="Do not deny this",
            bounds="[100,900][980,1020]",
            clickable=True,
        ),
    ]
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s: _async_val(dismiss_traps))
    res_dismiss_none = await driver.handle_system_alert("mock-android-01", "dismiss")
    assert res_dismiss_none["ok"] is False
    assert res_dismiss_none["status"] == "not_found"
    assert tap_calls == []

    # 3. Clickable exact matches continue to work for "Allow", "Don't allow", and curly apostrophe
    for action, label in (
        ("accept", "Allow"),
        ("dismiss", "Don't allow"),
        ("dismiss", "Don\u2019t allow"),
    ):
        tap_calls.clear()
        nodes = [
            UiNode(
                ref="ok1",
                **{"class": "android.widget.Button"},
                text=label,
                bounds="[100,900][980,1020]",
                clickable=True,
            )
        ]
        monkeypatch.setattr(driver, "get_ui_tree", lambda _s, _n=nodes: _async_val(_n))
        res = await driver.handle_system_alert("mock-android-01", action)  # type: ignore[arg-type]
        assert res["ok"] is True
        assert res["matched_ref"] == "ok1"
        assert len(tap_calls) == 1
        assert tap_calls[0]["text"] == label


