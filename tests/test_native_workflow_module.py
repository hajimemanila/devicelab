"""Deterministic tests for Phase 4 native workflows, OTP template chaining, and HITL handoff."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from backend import mcp_server as mcp_server_module
from backend.core import fleet as fleet_module
from backend.core.models import DeviceStatus, UiNode
from backend.modules.native_workflow import (
    OTP_REDACTED_VALUE,
    redact_otp_payload,
    redact_otp_text,
    validate_native_workflow_steps,
)
from tests.conftest import MockApiClient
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
    assert result["captured_otp"] == OTP_REDACTED_VALUE
    assert result["otp_captured"] is True
    serialized_result = json.dumps(result)
    assert "739104" not in serialized_result
    assert "739-104" not in serialized_result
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
        assert missing_otp_res["captured_otp"] is None
        assert missing_otp_res["otp_captured"] is False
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
    api_client: MockApiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, token, auth = api_client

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
    assert ok_resp.json()["captured_otp"] is None
    assert ok_resp.json()["otp_captured"] is False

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
    assert native_names == {"list_devices", "run_native_workflow", "open_deep_link"}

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


def test_otp_redaction_helpers() -> None:
    assert redact_otp_text("Code is 739-104 (739104)", ["739104"]) == (
        "Code is [REDACTED] ([REDACTED])"
    )
    assert redact_otp_text("No secrets here", []) == "No secrets here"
    assert redact_otp_text("", ["739104"]) == ""

    payload = {
        "notification": {
            "title": "Code 482-913",
            "text": "Enter 482913 now",
            "otp_codes": ["482913"],
        },
        "nested": ("482-913", 123, None),
    }
    redacted = redact_otp_payload(payload, ["482913"])
    assert redacted == {
        "notification": {
            "title": "Code [REDACTED]",
            "text": "Enter [REDACTED] now",
            "otp_codes": ["[REDACTED]"],
        },
        "nested": ("[REDACTED]", 123, None),
    }
    assert redact_otp_payload(payload, []) is payload


async def test_native_workflow_redacts_multiple_otps_across_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _ = make_mcp_stack(tmp_path)
    recorded_inputs: list[str] = []
    orig_input_text_safe = driver.input_text_safe

    async def _spy_input(
        serial: str, text: str, *, resource_id: str | None = None, clear_first: bool = True
    ) -> dict[str, Any]:
        recorded_inputs.append(text)
        return await orig_input_text_safe(
            serial, text, resource_id=resource_id, clear_first=clear_first
        )

    notif_batches = iter(
        [
            [
                {
                    "pkg": "com.bank.auth",
                    "title": "Step 1 OTP",
                    "text": "First code: 111-222",
                }
            ],
            [
                {
                    "pkg": "com.bank.auth",
                    "title": "Step 2 OTP",
                    "text": "Second code: 333444",
                }
            ],
        ]
    )

    async def _two_otp_notifs(serial: str, *, limit: int = 20) -> dict[str, Any]:
        del limit
        items = next(notif_batches)
        return {
            "serial": serial,
            "supported": True,
            "notifications": items,
            "count": len(items),
        }

    monkeypatch.setattr(driver, "input_text_safe", _spy_input)
    monkeypatch.setattr(driver, "get_notifications", _two_otp_notifs)

    result = await fleet.run_native_workflow(
        "mock-android-01",
        [
            {"action": "wait_for_notification", "package": "com.bank.auth", "otp_only": True},
            {"action": "input_text", "text": "A:{{otp}}"},
            {"action": "wait_for_notification", "package": "com.bank.auth", "otp_only": True},
            {"action": "input_text", "text": "B:{{otp}}"},
        ],
        workflow_name="multi-otp",
    )
    assert result["status"] == "completed"
    assert result["captured_otp"] == OTP_REDACTED_VALUE
    assert result["otp_captured"] is True
    assert recorded_inputs == ["A:111222", "B:333444"]

    serialized = json.dumps(result)
    for secret in ("111222", "111-222", "333444", "333-444"):
        assert secret not in serialized


def test_http_and_ws_redact_otp_on_success_and_input_exception(
    api_client: MockApiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, token, auth = api_client
    driver = app.state.runtime.fleet.driver

    async def _otp_notifs(serial: str, *, limit: int = 20) -> dict[str, Any]:
        del limit
        return {
            "serial": serial,
            "supported": True,
            "notifications": [
                {
                    "pkg": "com.bank.auth",
                    "title": "Security Code",
                    "text": "Your verification code is 482-913",
                }
            ],
            "count": 1,
        }

    monkeypatch.setattr(driver, "get_notifications", _otp_notifs)

    steps = [
        {
            "action": "wait_for_notification",
            "package": "com.bank.auth",
            "otp_only": True,
            "timeout_s": 1.0,
            "poll_interval_s": 0.1,
        },
        {
            "action": "input_text",
            "text": "PIN:{{otp}}",
            "resource_id": "com.devicelab.app:id/coupon_input",
        },
    ]

    ok_resp = client.post(
        "/api/devices/mock-android-01/native-workflow",
        json={"steps": steps, "hitl_on_failure": True, "workflow_name": "verify-otp-leak"},
        headers=auth,
    )
    assert ok_resp.status_code == 200
    ok_body = ok_resp.json()
    assert ok_body["status"] == "completed"
    assert ok_body["captured_otp"] == OTP_REDACTED_VALUE
    assert ok_body["otp_captured"] is True
    ok_serialized = json.dumps(ok_body)
    assert "482913" not in ok_serialized
    assert "482-913" not in ok_serialized

    async def _exploding_input(
        _serial: str, text: str, *, resource_id: str | None = None, clear_first: bool = True
    ) -> dict[str, Any]:
        del resource_id, clear_first
        raise RuntimeError(f"driver failed while entering {text}")

    monkeypatch.setattr(driver, "input_text_safe", _exploding_input)

    with client.websocket_connect(f"/ws/events?token={token}") as ws:
        fail_resp = client.post(
            "/api/devices/mock-android-01/native-workflow",
            json={"steps": steps, "hitl_on_failure": True, "workflow_name": "verify-otp-hitl"},
            headers=auth,
        )
        assert fail_resp.status_code == 200
        fail_body = fail_resp.json()
        assert fail_body["status"] == "hitl_required"
        assert fail_body["captured_otp"] == OTP_REDACTED_VALUE
        assert fail_body["otp_captured"] is True
        assert OTP_REDACTED_VALUE in fail_body["error"]
        fail_serialized = json.dumps(fail_body)
        assert "482913" not in fail_serialized
        assert "482-913" not in fail_serialized

        focus_event = None
        for _ in range(10):
            ev = ws.receive_json()
            if ev.get("type") == "cockpit_focus":
                focus_event = ev
                break
        assert focus_event is not None
        assert OTP_REDACTED_VALUE in focus_event["payload"]["reason"]
        focus_serialized = json.dumps(focus_event)
        assert "482913" not in focus_serialized
        assert "482-913" not in focus_serialized


async def test_native_workflow_container_and_action_validation(tmp_path: Path) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)

    non_list_inputs: list[Any] = [
        None,
        "keyevent",
        {"action": "keyevent", "key": "KEYCODE_HOME"},
        ({"action": "keyevent", "key": "KEYCODE_HOME"},),
        123,
    ]
    for bad_steps in non_list_inputs:
        with pytest.raises(ValueError, match="steps must be a list of step dictionaries"):
            validate_native_workflow_steps(bad_steps)
        with pytest.raises(ValueError, match="steps must be a list of step dictionaries"):
            await fleet.run_native_workflow("mock-android-01", bad_steps)

    non_dict_step_lists: list[tuple[list[Any], str]] = [
        (["not-a-dict"], "Step 0: must be a dictionary"),
        ([123], "Step 0: must be a dictionary"),
        ([None], "Step 0: must be a dictionary"),
        (
            [{"action": "keyevent", "key": "KEYCODE_HOME"}, ["nested"]],
            "Step 1: must be a dictionary",
        ),
    ]
    for bad_steps, expected_msg in non_dict_step_lists:
        with pytest.raises(ValueError, match=expected_msg):
            validate_native_workflow_steps(bad_steps)
        with pytest.raises(ValueError, match=expected_msg):
            await fleet.run_native_workflow("mock-android-01", bad_steps)

    invalid_action_steps: list[dict[str, Any]] = [
        {},
        {"action": ""},
        {"action": "   "},
        {"action": None},
        {"action": 123},
        {"action": ["keyevent"]},
        {"action": "KEYEVENT", "key": "KEYCODE_HOME"},
        {"action": "SWIPE_ROW", "anchor_text": "Row Item"},
        {"action": "HANDLE_ALERT"},
    ]
    for bad_step in invalid_action_steps:
        with pytest.raises(ValueError, match="unsupported action"):
            validate_native_workflow_steps([bad_step])
        with pytest.raises(ValueError, match="unsupported action"):
            await fleet.run_native_workflow("mock-android-01", [bad_step])

    assert fleet._locks == {}


async def test_native_workflow_swipe_row_validation_and_runtime_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _ = make_mcp_stack(tmp_path)

    # Defaults and case/whitespace normalization + duration_ms inclusive boundaries
    normalized_defaults = validate_native_workflow_steps(
        [{"action": "swipe_row", "anchor_text": "  Invoice #42  "}]
    )
    assert normalized_defaults == [
        {
            "action": "swipe_row",
            "anchor_text": "Invoice #42",
            "direction": "left",
            "duration_ms": 350,
        }
    ]

    normalized_bounds = validate_native_workflow_steps(
        [
            {
                "action": "swipe_row",
                "anchor_text": "\tRow A\n",
                "direction": "  RiGhT  ",
                "duration_ms": 50,
            },
            {
                "action": "swipe_row",
                "anchor_text": "  Row B ",
                "direction": " LEFT ",
                "duration_ms": 3000,
            },
        ]
    )
    assert normalized_bounds == [
        {
            "action": "swipe_row",
            "anchor_text": "Row A",
            "direction": "right",
            "duration_ms": 50,
        },
        {
            "action": "swipe_row",
            "anchor_text": "Row B",
            "direction": "left",
            "duration_ms": 3000,
        },
    ]

    # Invalid anchor_text (empty, whitespace, non-string)
    for bad_anchor in ("", "   \t\n", None, 123, True, ["Invoice #42"]):
        with pytest.raises(ValueError, match="anchor_text"):
            validate_native_workflow_steps(
                [{"action": "swipe_row", "anchor_text": bad_anchor}]
            )

    # Invalid direction variants
    for bad_direction in ("up", "", "   ", None, 123, True):
        with pytest.raises(ValueError, match="direction"):
            validate_native_workflow_steps(
                [
                    {
                        "action": "swipe_row",
                        "anchor_text": "Invoice #42",
                        "direction": bad_direction,
                    }
                ]
            )

    # Invalid duration_ms bounds and types
    for bad_duration in (49, 3001, True, False, "350", 350.0, None):
        with pytest.raises(ValueError, match="duration_ms"):
            validate_native_workflow_steps(
                [
                    {
                        "action": "swipe_row",
                        "anchor_text": "Invoice #42",
                        "duration_ms": bad_duration,
                    }
                ]
            )

    # Direct Fleet.sess_swipe_row argument validation
    async with fleet.session("mock-android-01", "test-swipe-validation") as sess:
        for bad_anchor in ("", "   ", None):
            with pytest.raises(ValueError, match="anchor_text"):
                await fleet.sess_swipe_row(
                    sess, anchor_text=bad_anchor  # type: ignore[arg-type]
                )
        for bad_direction in ("up", "diagonal"):
            with pytest.raises(ValueError, match="Invalid direction"):
                await fleet.sess_swipe_row(
                    sess,
                    anchor_text="Invoice #42",
                    direction=bad_direction,  # type: ignore[arg-type]
                )
        for bad_duration in (49, 3001, True, "350", 100.5):
            with pytest.raises(ValueError, match="duration_ms"):
                await fleet.sess_swipe_row(
                    sess,
                    anchor_text="Invoice #42",
                    duration_ms=bad_duration,  # type: ignore[arg-type]
                )

    assert fleet._locks == {}

    # Runtime anchor not_found error payload (both hitl_on_failure=False and True)
    async def _empty_tree(_serial: str, xpath: str | None = None) -> list[UiNode]:
        del xpath
        return []

    monkeypatch.setattr(driver, "get_ui_tree", _empty_tree)
    monkeypatch.setattr(fleet_module, "is_black_screen", lambda _png: False)
    monkeypatch.setattr(
        fleet_module, "analyze_frame_semantics", lambda *_a, **_k: {"boxes": []}
    )

    sub_q = fleet.subscribe()
    try:
        failed_res = await fleet.run_native_workflow(
            "mock-android-01",
            [
                {"action": "swipe_row", "anchor_text": "Missing Row", "direction": "left"},
                {"action": "keyevent", "key": "KEYCODE_ENTER"},
            ],
            hitl_on_failure=False,
            workflow_name="swipe-not-found-no-hitl",
        )
        assert failed_res["status"] == "failed"
        assert failed_res["serial"] == "mock-android-01"
        assert failed_res["workflow_name"] == "swipe-not-found-no-hitl"
        assert failed_res["completed_steps"] == 0
        assert failed_res["failed_step_index"] == 0
        assert failed_res["failed_action"] == "swipe_row"
        assert failed_res["hitl_triggered"] is False
        assert failed_res["error"] == "swipe_row anchor not found: 'Missing Row'"
        assert failed_res["step_results"] == [
            {
                "step_index": 0,
                "action": "swipe_row",
                "status": "failed",
                "error": "swipe_row anchor not found: 'Missing Row'",
            }
        ]
        assert fleet._locks == {}

        no_hitl_events = []
        while not sub_q.empty():
            no_hitl_events.append(sub_q.get_nowait())
        assert not any(e["type"] == "cockpit_focus" for e in no_hitl_events)

        hitl_res = await fleet.run_native_workflow(
            "mock-android-01",
            [{"action": "swipe_row", "anchor_text": "Missing Row", "direction": "right"}],
            hitl_on_failure=True,
            workflow_name="swipe-not-found-hitl",
        )
        assert hitl_res["status"] == "hitl_required"
        assert hitl_res["completed_steps"] == 0
        assert hitl_res["failed_step_index"] == 0
        assert hitl_res["failed_action"] == "swipe_row"
        assert hitl_res["hitl_triggered"] is True
        assert hitl_res["error"] == "swipe_row anchor not found: 'Missing Row'"
        assert fleet._locks == {}

        hitl_events = []
        while not sub_q.empty():
            hitl_events.append(sub_q.get_nowait())
        focus_events = [e for e in hitl_events if e["type"] == "cockpit_focus"]
        assert len(focus_events) == 1
        assert focus_events[0]["payload"]["serial"] == "mock-android-01"
        assert focus_events[0]["payload"]["source"] == "native_workflow"
        assert focus_events[0]["payload"]["failed_action"] == "swipe_row"
        assert focus_events[0]["payload"]["reason"] == "swipe_row anchor not found: 'Missing Row'"

        dev = await fleet.get_device("mock-android-01")
        assert dev.status == DeviceStatus.HITL_REQUIRED
    finally:
        fleet.unsubscribe(sub_q)


async def test_native_workflow_handle_alert_validation_and_runtime_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _ = make_mcp_stack(tmp_path)

    # Defaults and case/whitespace normalization
    assert validate_native_workflow_steps([{"action": "handle_alert"}]) == [
        {"action": "handle_alert", "alert_action": "accept", "optional": True}
    ]
    assert validate_native_workflow_steps(
        [
            {"action": "handle_alert", "alert_action": "  AcCePt  ", "optional": False},
            {"action": "handle_alert", "alert_action": "\tDISMISS\n", "optional": True},
        ]
    ) == [
        {"action": "handle_alert", "alert_action": "accept", "optional": False},
        {"action": "handle_alert", "alert_action": "dismiss", "optional": True},
    ]

    # Invalid alert_action and optional types
    for bad_alert_action in ("", "   ", None, 123, True):
        with pytest.raises(ValueError, match="alert_action"):
            validate_native_workflow_steps(
                [{"action": "handle_alert", "alert_action": bad_alert_action}]
            )

    for bad_optional in ("yes", 1, 0, None):
        with pytest.raises(ValueError, match="optional"):
            validate_native_workflow_steps(
                [{"action": "handle_alert", "optional": bad_optional}]
            )

    # optional=True on no_alert continues cleanly to subsequent steps
    opt_res = await fleet.run_native_workflow(
        "mock-ios-01",
        [
            {"action": "handle_alert", "alert_action": "accept", "optional": True},
            {"action": "keyevent", "key": "KEYCODE_ENTER"},
        ],
        hitl_on_failure=False,
        workflow_name="alert-optional-continue",
    )
    assert opt_res["status"] == "completed"
    assert opt_res["completed_steps"] == 2
    assert opt_res["failed_step_index"] is None
    assert opt_res["failed_action"] is None
    assert opt_res["error"] is None
    assert opt_res["hitl_triggered"] is False
    assert opt_res["step_results"][0]["action"] == "handle_alert"
    assert opt_res["step_results"][0]["result"]["ok"] is True
    assert opt_res["step_results"][0]["result"]["status"] == "no_alert"
    assert opt_res["step_results"][0]["result"]["optional"] is True
    assert opt_res["step_results"][1]["action"] == "keyevent"
    assert fleet._locks == {}

    # optional=False on no_alert with hitl_on_failure=False vs True
    sub_q = fleet.subscribe()
    try:
        req_no_hitl = await fleet.run_native_workflow(
            "mock-ios-01",
            [
                {"action": "handle_alert", "alert_action": "dismiss", "optional": False},
                {"action": "keyevent", "key": "KEYCODE_ENTER"},
            ],
            hitl_on_failure=False,
            workflow_name="alert-required-no-hitl",
        )
        assert req_no_hitl["status"] == "failed"
        assert req_no_hitl["completed_steps"] == 0
        assert req_no_hitl["failed_step_index"] == 0
        assert req_no_hitl["failed_action"] == "handle_alert"
        assert req_no_hitl["error"] == "handle_alert failed"
        assert req_no_hitl["hitl_triggered"] is False
        assert req_no_hitl["step_results"] == [
            {
                "step_index": 0,
                "action": "handle_alert",
                "status": "failed",
                "error": "handle_alert failed",
            }
        ]
        assert fleet._locks == {}

        events_no_hitl = []
        while not sub_q.empty():
            events_no_hitl.append(sub_q.get_nowait())
        assert not any(e["type"] == "cockpit_focus" for e in events_no_hitl)

        req_hitl = await fleet.run_native_workflow(
            "mock-ios-01",
            [{"action": "handle_alert", "alert_action": "dismiss", "optional": False}],
            hitl_on_failure=True,
            workflow_name="alert-required-hitl",
        )
        assert req_hitl["status"] == "hitl_required"
        assert req_hitl["completed_steps"] == 0
        assert req_hitl["failed_step_index"] == 0
        assert req_hitl["failed_action"] == "handle_alert"
        assert req_hitl["error"] == "handle_alert failed"
        assert req_hitl["hitl_triggered"] is True
        assert fleet._locks == {}

        events_hitl = []
        while not sub_q.empty():
            events_hitl.append(sub_q.get_nowait())
        focus_events = [e for e in events_hitl if e["type"] == "cockpit_focus"]
        assert len(focus_events) == 1
        assert focus_events[0]["payload"]["mode"] == "live_touch"
        assert focus_events[0]["payload"]["serial"] == "mock-ios-01"
        assert focus_events[0]["payload"]["source"] == "native_workflow"
        assert focus_events[0]["payload"]["workflow_name"] == "alert-required-hitl"
        assert focus_events[0]["payload"]["failed_step_index"] == 0
        assert focus_events[0]["payload"]["failed_action"] == "handle_alert"
        assert focus_events[0]["payload"]["reason"] == "handle_alert failed"

        dev = await fleet.get_device("mock-ios-01")
        assert dev.status == DeviceStatus.HITL_REQUIRED
    finally:
        fleet.unsubscribe(sub_q)

    # optional=True still fails cleanly when the driver returns a real error
    driver_error_cases: list[tuple[dict[str, Any], str]] = [
        (
            {"ok": False, "status": "error", "error": "WDA alert endpoint crashed"},
            "WDA alert endpoint crashed",
        ),
        (
            {"ok": True, "status": "failed", "reason": "permission controller unresponsive"},
            "permission controller unresponsive",
        ),
        (
            {"ok": False, "status": "error"},
            "handle_alert failed",
        ),
    ]
    for fake_response, expected_error in driver_error_cases:
        async def _failing_alert(
            _serial: str, action: str = "accept", _resp: dict[str, Any] = fake_response
        ) -> dict[str, Any]:
            del action
            return dict(_resp)

        monkeypatch.setattr(driver, "handle_system_alert", _failing_alert)
        err_res = await fleet.run_native_workflow(
            "mock-ios-01",
            [
                {"action": "handle_alert", "alert_action": "accept", "optional": True},
                {"action": "keyevent", "key": "KEYCODE_ENTER"},
            ],
            hitl_on_failure=False,
            workflow_name="alert-optional-driver-error",
        )
        assert err_res["status"] == "failed"
        assert err_res["completed_steps"] == 0
        assert err_res["failed_step_index"] == 0
        assert err_res["failed_action"] == "handle_alert"
        assert err_res["error"] == expected_error
        assert err_res["hitl_triggered"] is False
        assert fleet._locks == {}


async def test_native_workflow_curated_multiword_aliases_and_app_candidates_forwarding(
    tmp_path: Path,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)

    # validate_native_workflow_steps accepts curated multi-word aliases
    validated = validate_native_workflow_steps(
        [
            {"action": "open_app", "package": "App Store"},
            {"action": "open_app", "package": "Play Store"},
            {"action": "open_app", "package": "  Google Chrome  "},
        ]
    )
    assert validated == [
        {"action": "open_app", "package": "App Store"},
        {"action": "open_app", "package": "Play Store"},
        {"action": "open_app", "package": "Google Chrome"},
    ]

    # Unsupported or unsafe multi-word strings are still rejected pre-lock
    for bad_pkg in ("com.app foo", "Unknown Friendly App", "App Store; id", "Play Store\n", ""):
        with pytest.raises(ValueError, match="open_app"):
            validate_native_workflow_steps([{"action": "open_app", "package": bad_pkg}])

    # run_native_workflow succeeds with curated multi-word aliases per platform
    ios_wf = await fleet.run_native_workflow(
        "mock-ios-01",
        [{"action": "open_app", "package": "App Store"}],
        hitl_on_failure=False,
        workflow_name="ios-app-store",
    )
    assert ios_wf["status"] == "completed"
    assert ios_wf["step_results"][0]["result"]["package_or_bundle_id"] == "com.apple.AppStore"
    assert ios_wf["step_results"][0]["result"]["resolved_from"] == "App Store"

    android_wf = await fleet.run_native_workflow(
        "mock-android-01",
        [
            {"action": "open_app", "package": "Play Store"},
            {"action": "open_app", "package": "Google Chrome"},
        ],
        hitl_on_failure=False,
        workflow_name="android-curated-aliases",
    )
    assert android_wf["status"] == "completed"
    assert android_wf["step_results"][0]["result"]["package_or_bundle_id"] == "com.android.vending"
    assert android_wf["step_results"][1]["result"]["package_or_bundle_id"] == "com.android.chrome"

    # Failing Android open_app step forwards app_candidates and structured recovery fields
    failed_wf = await fleet.run_native_workflow(
        "mock-android-01",
        [{"action": "open_app", "package": "NotInstalledApp"}],
        hitl_on_failure=False,
        workflow_name="android-missing-app",
    )
    assert failed_wf["ok"] is False
    assert failed_wf["status"] == "failed"
    assert failed_wf["failed_action"] == "open_app"
    assert "NotInstalledApp" in failed_wf["error"]
    assert isinstance(failed_wf.get("app_candidates"), list)
    assert len(failed_wf["app_candidates"]) > 0
    assert any(c["package"] == "com.devicelab.app" for c in failed_wf["app_candidates"])



