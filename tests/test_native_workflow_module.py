"""Deterministic tests for Phase 4 native workflows, OTP template chaining, and HITL handoff."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from backend import mcp_server as mcp_server_module
from backend.api_server import create_app
from backend.core import fleet as fleet_module
from backend.core.models import DeviceStatus, UiNode
from tests.helpers import FakeMonotonicClock, make_mcp_stack


async def test_native_workflow_pre_lock_validation(tmp_path: Path) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)

    with pytest.raises(ValueError, match="between 1 and 20"):
        await fleet.run_native_workflow("mock-android-01", [])

    too_many = [{"action": "keyevent", "key": "KEYCODE_ENTER"} for _ in range(21)]
    with pytest.raises(ValueError, match="between 1 and 20"):
        await fleet.run_native_workflow("mock-android-01", too_many)

    for bad_step in (
        {"action": "rm_rf"},
        {"action": "open_app", "package": "bad;pkg"},
        {"action": "wait_for_element"},
        {"action": "wait_for_element", "text": "OK", "timeout_s": 99.0},
        {"action": "tap_element"},
        {"action": "input_text", "text": "   "},
        {"action": "wait_for_notification", "regex": "[unclosed"},
        {"action": "keyevent", "key": ""},
    ):
        with pytest.raises(ValueError):
            await fleet.run_native_workflow("mock-android-01", [bad_step])

    with pytest.raises(ValueError, match="Invalid device serial"):
        await fleet.run_native_workflow("../evil", [{"action": "keyevent", "key": "KEYCODE_HOME"}])

    with pytest.raises(KeyError):
        await fleet.run_native_workflow(
            "unknown-99", [{"action": "keyevent", "key": "KEYCODE_HOME"}]
        )

    with pytest.raises(ValueError, match="hitl_on_failure"):
        await fleet.run_native_workflow(
            "mock-android-01",
            [{"action": "keyevent", "key": "KEYCODE_HOME"}],
            hitl_on_failure="yes",  # type: ignore[arg-type]
        )

    assert fleet._locks == {}


async def test_native_workflow_otp_template_chaining_success_and_missing_otp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _ = make_mcp_stack(tmp_path)
    recorded_inputs: list[tuple[str, str, str | None, bool]] = []

    orig_input_text_safe = driver.input_text_safe

    async def _spy_input(
        serial: str, text: str, *, resource_id: str | None = None, clear_first: bool = True
    ) -> dict[str, Any]:
        recorded_inputs.append((serial, text, resource_id, clear_first))
        return await orig_input_text_safe(
            serial, text, resource_id=resource_id, clear_first=clear_first
        )

    async def _otp_notifs(serial: str, *, limit: int = 20) -> dict[str, Any]:
        del limit
        return {
            "serial": serial,
            "supported": True,
            "notifications": [
                {
                    "pkg": "com.bank.auth",
                    "title": "認証コード",
                    "text": "確認コードは 739-104 です",
                }
            ],
            "count": 1,
        }

    monkeypatch.setattr(driver, "input_text_safe", _spy_input)
    monkeypatch.setattr(driver, "get_notifications", _otp_notifs)

    steps = [
        {"action": "open_app", "package": "com.devicelab.app"},
        {
            "action": "wait_for_notification",
            "package": "com.bank.auth",
            "otp_only": True,
            "timeout_s": 1.0,
            "poll_interval_s": 0.1,
        },
        {
            "action": "input_text",
            "text": "OTP:{{otp}}",
            "resource_id": "com.devicelab.app:id/coupon_input",
        },
        {"action": "tap_element", "text": "Pay Now"},
        {"action": "keyevent", "key": "KEYCODE_ENTER"},
    ]

    result = await fleet.run_native_workflow(
        "mock-android-01", steps, workflow_name="checkout-otp"
    )
    assert result["status"] == "completed"
    assert result["workflow_name"] == "checkout-otp"
    assert result["completed_steps"] == 5
    assert result["failed_step_index"] is None
    assert result["failed_action"] is None
    assert result["error"] is None
    assert result["hitl_triggered"] is False
    assert result["captured_otp"] == "739104"
    assert recorded_inputs == [
        ("mock-android-01", "OTP:739104", "com.devicelab.app:id/coupon_input", True)
    ]
    assert fleet._locks == {}

    # {{otp}} before any notification fails cleanly and triggers HITL
    sub_q = fleet.subscribe()
    try:
        missing_otp_res = await fleet.run_native_workflow(
            "mock-android-01",
            [{"action": "input_text", "text": "{{otp}}"}],
            hitl_on_failure=True,
            workflow_name="missing-otp",
        )
        assert missing_otp_res["status"] == "hitl_required"
        assert missing_otp_res["failed_step_index"] == 0
        assert missing_otp_res["failed_action"] == "input_text"
        assert missing_otp_res["hitl_triggered"] is True
        events = []
        while not sub_q.empty():
            events.append(sub_q.get_nowait())
        focus_events = [e for e in events if e["type"] == "cockpit_focus"]
        assert len(focus_events) == 1
        assert focus_events[0]["payload"]["mode"] == "live_touch"
        assert focus_events[0]["payload"]["source"] == "native_workflow"
    finally:
        fleet.unsubscribe(sub_q)


async def test_native_workflow_hitl_handoff_on_timeout_exception_and_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeMonotonicClock.install(monkeypatch, fleet_module, initial=100.0)
    orig_sleep = asyncio.sleep

    async def _fake_sleep(delay: float) -> None:
        clock.advance(delay)
        await orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    driver, fleet, _ = make_mcp_stack(tmp_path)

    async def _empty_tree(_serial: str, xpath: str | None = None) -> list[UiNode]:
        del xpath
        return []

    monkeypatch.setattr(driver, "get_ui_tree", _empty_tree)

    q = fleet.subscribe()
    try:
        timed_out = await fleet.run_native_workflow(
            "mock-android-01",
            [
                {"action": "open_app", "package": "com.devicelab.app"},
                {
                    "action": "wait_for_element",
                    "text": "Never Appears",
                    "timeout_s": 0.4,
                    "poll_interval_s": 0.2,
                },
            ],
            hitl_on_failure=True,
            workflow_name="timeout-flow",
        )
        assert timed_out["status"] == "hitl_required"
        assert timed_out["completed_steps"] == 1
        assert timed_out["failed_step_index"] == 1
        assert timed_out["failed_action"] == "wait_for_element"
        assert timed_out["hitl_triggered"] is True
        assert fleet._locks == {}
        assert fleet._lock_states == {}
        assert fleet._lock_waiters == {}

        events = []
        while not q.empty():
            events.append(q.get_nowait())
        focus_events = [e for e in events if e["type"] == "cockpit_focus"]
        assert len(focus_events) == 1
        assert focus_events[0]["payload"]["mode"] == "live_touch"
        assert focus_events[0]["payload"]["serial"] == "mock-android-01"
        assert focus_events[0]["payload"]["source"] == "native_workflow"
        assert focus_events[0]["payload"]["reason"]

        dev = await fleet.get_device("mock-android-01")
        assert dev.status == DeviceStatus.HITL_REQUIRED

        # hitl_on_failure=False -> failed status, NO cockpit_focus broadcast
        no_hitl = await fleet.run_native_workflow(
            "mock-android-01",
            [{"action": "wait_for_element", "text": "Never Appears", "timeout_s": 0.2}],
            hitl_on_failure=False,
        )
        assert no_hitl["status"] == "failed"
        assert no_hitl["hitl_triggered"] is False
        more_events = []
        while not q.empty():
            more_events.append(q.get_nowait())
        assert not any(e["type"] == "cockpit_focus" for e in more_events)

        # Driver exception mid-workflow -> releases locks and broadcasts cockpit_focus
        async def _exploding_tap(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("uiautomator crashed")

        monkeypatch.setattr(driver, "tap_element", _exploding_tap)
        err_res = await fleet.run_native_workflow(
            "mock-android-01",
            [{"action": "tap_element", "text": "Pay Now"}],
            hitl_on_failure=True,
        )
        assert err_res["status"] == "hitl_required"
        assert err_res["failed_action"] == "tap_element"
        assert "uiautomator crashed" in err_res["error"]
        assert fleet._locks == {}
        assert fleet._lock_states == {}
        assert fleet._lock_waiters == {}
        exc_events = []
        while not q.empty():
            exc_events.append(q.get_nowait())
        assert any(e["type"] == "cockpit_focus" for e in exc_events)
    finally:
        fleet.unsubscribe(q)


def test_http_native_workflow_endpoint_and_ws_hitl_broadcast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "test-native-workflow-token"
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=token)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {token}"}

    # Requires Bearer auth
    assert (
        client.post(
            "/api/devices/mock-android-01/native-workflow",
            json={"steps": [{"action": "keyevent", "key": "KEYCODE_HOME"}]},
        ).status_code
        == 401
    )

    # Validation / unknown serial / bad bool
    assert (
        client.post(
            "/api/devices/mock-android-01/native-workflow",
            json={"steps": []},
            headers=auth,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/devices/mock-android-01/native-workflow",
            json={"steps": [{"action": "keyevent", "key": "KEYCODE_HOME"}], "hitl_on_failure": "y"},
            headers=auth,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/devices/unknown-99/native-workflow",
            json={"steps": [{"action": "keyevent", "key": "KEYCODE_HOME"}]},
            headers=auth,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/devices/bad serial!/native-workflow",
            json={"steps": [{"action": "keyevent", "key": "KEYCODE_HOME"}]},
            headers=auth,
        ).status_code
        == 400
    )

    # 200 completed
    ok_resp = client.post(
        "/api/devices/mock-android-01/native-workflow",
        json={
            "workflow_name": "smoke",
            "steps": [
                {"action": "open_app", "package": "com.devicelab.app"},
                {"action": "tap_element", "text": "Pay Now"},
            ],
        },
        headers=auth,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "completed"
    assert ok_resp.json()["completed_steps"] == 2

    # 200 hitl_required broadcasts cockpit_focus on /ws/events
    async def _tap_missing(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "not_found"}

    monkeypatch.setattr(app.state.runtime.fleet.driver, "tap_element", _tap_missing)
    with client.websocket_connect(f"/ws/events?token={token}") as ws:
        hitl_resp = client.post(
            "/api/devices/mock-android-01/native-workflow",
            json={
                "steps": [{"action": "tap_element", "text": "Missing Button"}],
                "hitl_on_failure": True,
                "workflow_name": "checkout-fail",
            },
            headers=auth,
        )
        assert hitl_resp.status_code == 200
        assert hitl_resp.json()["status"] == "hitl_required"
        assert hitl_resp.json()["hitl_triggered"] is True

        seen_focus = None
        for _ in range(10):
            ev = ws.receive_json()
            if ev.get("type") == "cockpit_focus":
                seen_focus = ev
                break
        assert seen_focus is not None
        assert seen_focus["payload"]["mode"] == "live_touch"
        assert seen_focus["payload"]["serial"] == "mock-android-01"
        assert seen_focus["payload"]["source"] == "native_workflow"


async def test_mcp_native_tag_isolation_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    assert mcp_server_module.TOOL_TAGS["run_native_workflow"] == "native"

    _, _, native_mcp = make_mcp_stack(tmp_path, include_tags={"native"})
    native_names = {t.name for t in await native_mcp.list_tools()}
    assert native_names == {"list_devices", "run_native_workflow"}

    for tag_set in ({"fleet"}, {"notify"}, {"qa"}, {"core"}, {"hardware"}):
        _, _, scoped_mcp = make_mcp_stack(tmp_path, include_tags=tag_set)
        scoped_names = {t.name for t in await scoped_mcp.list_tools()}
        assert "run_native_workflow" not in scoped_names
        with pytest.raises(ToolError, match="Unknown tool"):
            await scoped_mcp.call_tool(
                "run_native_workflow",
                {
                    "serial": "mock-android-01",
                    "steps": [{"action": "keyevent", "key": "KEYCODE_HOME"}],
                },
            )

    _, res = await native_mcp.call_tool(
        "run_native_workflow",
        {
            "serial": "mock-android-01",
            "workflow_name": "mcp-smoke",
            "steps": [
                {"action": "open_app", "package": "com.devicelab.app"},
                {"action": "tap_element", "text": "Pay Now"},
            ],
        },
    )
    assert res["status"] == "completed"
    assert res["completed_steps"] == 2
