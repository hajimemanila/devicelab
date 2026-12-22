"""Deterministic tests for Phase 12 Batch 3: zero-RTT iOS alert hint & handle_alert."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from backend import mcp_server as mcp_server_module
from backend.core.action_history_store import ActionHistoryStore
from backend.core.drivers.android_adb import AndroidAdbDriver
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
