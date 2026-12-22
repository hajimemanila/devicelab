"""Deterministic tests for Phase 12 Batch 1: session helpers, batch_actions v2, and parity."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from backend import mcp_server as mcp_server_module
from backend.core.action_history_store import ActionHistoryStore
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet, _action_history_active, _parse_and_validate_batch_steps
from backend.core.models import ActionStep, UiNode
from backend.modules.native_workflow import SUPPORTED_WORKFLOW_ACTIONS
from backend.wda_proxy import WdaUnavailableError


def _sample_alarm_nodes() -> list[UiNode]:
    return [
        UiNode(
            ref="n1",
            **{"class": "XCUIElementTypeApplication"},
            text="Clock",
            bounds="[0,0][390,844]",
        ),
        UiNode(
            ref="n2",
            **{"class": "XCUIElementTypeNavigationBar"},
            text="Alarm",
            bounds="[0,44][390,96]",
        ),
        UiNode(
            ref="n3",
            **{"class": "XCUIElementTypeStaticText"},
            text="08:00",
            bounds="[20,200][120,240]",
        ),
        UiNode(
            ref="n4",
            **{"class": "XCUIElementTypeSwitch"},
            text="Enable",
            bounds="[300,200][370,240]",
            clickable=True,
        ),
        UiNode(
            ref="n5",
            **{"class": "XCUIElementTypeStaticText"},
            text="09:30",
            bounds="[20,320][120,360]",
        ),
        UiNode(
            ref="n6",
            **{"class": "XCUIElementTypeSwitch"},
            text="Enable",
            bounds="[300,320][370,360]",
            clickable=True,
        ),
    ]


def _fake_ocr_result(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {
        "width": 390,
        "height": 844,
        "orientation": "portrait",
        "dhash": "0123456789abcdef",
        "boxes": [
            {
                "id": 1,
                "text": "Save Alarm",
                "confidence": 0.98,
                "bbox_norm": [0.7, 0.05, 0.95, 0.1],
                "bbox_pct": [70.0, 5.0, 95.0, 10.0],
                "center_pct": [82.5, 7.5],
            }
        ],
        "element_count": 1,
    }


@pytest.mark.asyncio
async def test_batch_actions_v2_single_lock_no_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    events = fleet.subscribe()

    session_entries = 0
    orig_session = fleet.session

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _counting_session(serial: str, operation: str = "op"):
        nonlocal session_entries
        session_entries += 1
        async with orig_session(serial, operation) as sess:
            yield sess

    monkeypatch.setattr(fleet, "session", _counting_session)
    monkeypatch.setattr(
        driver, "get_ui_tree", lambda _serial, xpath=None: _async_val(_sample_alarm_nodes())
    )
    monkeypatch.setattr("backend.core.fleet.is_black_screen", lambda _png: False)
    monkeypatch.setattr("backend.core.fleet.analyze_frame_semantics", _fake_ocr_result)

    out = await asyncio.wait_for(
        fleet.batch_actions(
            "mock-android-01",
            [
                {
                    "action": "input_text",
                    "text": "Morning",
                    "resource_id": "com.devicelab.app:id/coupon_input",
                },
                {"action": "dismiss_keyboard"},
                {
                    "action": "tap",
                    "text": "Enable",
                    "near_text": "08:00",
                    "include_post_hint": True,
                },
                {
                    "action": "set_picker",
                    "target_value": "8",
                    "wheel_index": 0,
                    "max_steps": 10,
                    "order": "auto",
                },
                {
                    "action": "tap_ocr",
                    "pattern": "Save Alarm",
                    "min_confidence": 0.5,
                    "occurrence": 0,
                },
            ],
            return_ui_tree=False,
        ),
        timeout=5.0,
    )

    assert out["status"] == "ok"
    assert out["executed"] == 5
    assert "failed_step" not in out
    assert session_entries == 1
    assert not fleet.get_lock_state("mock-android-01")["locked"]

    tap_step = out["results"][2]["result"]
    assert tap_step["anchor_text"] == "08:00"
    assert tap_step["matched_ref"] == "n4"
    assert tap_step["post_hint"]["active_app"] == "Clock"

    ocr_step = out["results"][4]["result"]
    assert ocr_step["ok"] is True
    assert ocr_step["matched"]["text"] == "Save Alarm"

    emitted_events: list[str] = []
    while not events.empty():
        ev = events.get_nowait()
        if isinstance(ev, dict) and isinstance(ev.get("type"), str):
            emitted_events.append(ev["type"])
    assert "soft_keyboard_changed" in emitted_events
    assert len(mcp_server_module.TOOL_TAGS) == 32


@pytest.mark.asyncio
async def test_batch_actions_v2_aborts_on_failure_with_failed_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    monkeypatch.setattr("backend.core.fleet.is_black_screen", lambda _png: False)
    monkeypatch.setattr("backend.core.fleet.analyze_frame_semantics", _fake_ocr_result)

    wait_called = False
    orig_sleep = asyncio.sleep

    async def _track_sleep(delay: float) -> None:
        nonlocal wait_called
        wait_called = True
        await orig_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", _track_sleep)

    out = await fleet.batch_actions(
        "mock-android-01",
        [
            {"action": "dismiss_keyboard"},
            {"action": "tap_ocr", "pattern": "DoesNotExist"},
            {"action": "wait", "seconds": 0.01},
        ],
        return_ui_tree=False,
    )

    assert out["status"] == "failed"
    assert out["ok"] is False
    assert out["failed_step"] == 2
    assert out["executed"] == 2
    assert wait_called is False


@pytest.mark.asyncio
async def test_batch_actions_v2_records_single_action_history_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    store = ActionHistoryStore(db_path=tmp_path / "action_history.db", enabled=True)
    fleet.configure_action_history(store=store, enabled=True)

    monkeypatch.setattr(
        driver, "get_ui_tree", lambda _serial, xpath=None: _async_val(_sample_alarm_nodes())
    )
    monkeypatch.setattr("backend.core.fleet.is_black_screen", lambda _png: False)
    monkeypatch.setattr("backend.core.fleet.analyze_frame_semantics", _fake_ocr_result)

    out = await fleet.batch_actions(
        "mock-android-01",
        [
            {"action": "dismiss_keyboard"},
            {"action": "tap", "text": "Enable", "near_text": "08:00"},
            {"action": "set_picker", "text": "9"},
            {"action": "tap_ocr", "pattern": "Save"},
        ],
        return_ui_tree=False,
    )

    assert out["status"] == "ok"
    assert out["executed"] == 4
    data = store.list_actions(limit=20, order="desc")
    assert data["count"] == 1
    rows = data["items"]
    assert len(rows) == 1
    assert rows[0]["action"] == "batch_actions"
    assert rows[0]["ok"] is True


@pytest.mark.asyncio
async def test_native_workflow_parity_near_text_and_dismiss_keyboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "dismiss_keyboard" in SUPPORTED_WORKFLOW_ACTIONS
    assert len(SUPPORTED_WORKFLOW_ACTIONS) >= 11

    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    monkeypatch.setattr(
        driver, "get_ui_tree", lambda _serial, xpath=None: _async_val(_sample_alarm_nodes())
    )

    out = await fleet.run_native_workflow(
        "mock-android-01",
        [
            {"action": "dismiss_keyboard"},
            {"action": "tap_element", "text": "Enable", "near_text": "09:30"},
        ],
        hitl_on_failure=False,
        workflow_name="parity_check",
    )

    assert out["status"] == "completed"
    assert out["completed_steps"] == 2
    assert out["step_results"][0]["action"] == "dismiss_keyboard"
    assert out["step_results"][1]["action"] == "tap_element"
    assert out["step_results"][1]["result"]["anchor_text"] == "09:30"
    assert out["step_results"][1]["result"]["matched_ref"] == "n6"


def test_batch_actions_v2_prevalidation_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="Invalid OCR regex pattern"):
        _parse_and_validate_batch_steps([{"action": "tap_ocr", "pattern": "[unclosed"}])

    with pytest.raises(ValueError, match="OCR pattern must be a non-empty string"):
        _parse_and_validate_batch_steps([{"action": "tap_ocr", "pattern": "   "}])

    with pytest.raises(ValueError, match=r"set_picker step requires target_value"):
        _parse_and_validate_batch_steps([{"action": "set_picker"}])

    with pytest.raises(ValueError, match=r"Invalid wheel_index"):
        _parse_and_validate_batch_steps(
            [{"action": "set_picker", "target_value": "8", "wheel_index": True}]
        )

    with pytest.raises(ValueError, match=r"Invalid max_steps"):
        _parse_and_validate_batch_steps(
            [{"action": "set_picker", "target_value": "8", "max_steps": False}]
        )

    with pytest.raises(ValueError, match=r"Invalid min_confidence"):
        _parse_and_validate_batch_steps(
            [{"action": "tap_ocr", "pattern": "OK", "min_confidence": True}]
        )

    with pytest.raises(ValueError, match=r"Invalid occurrence"):
        _parse_and_validate_batch_steps(
            [{"action": "tap_ocr", "pattern": "OK", "occurrence": True}]
        )

    parsed, _ = _parse_and_validate_batch_steps(
        [
            {"action": "dismiss_keyboard"},
            {"action": "set_picker", "text": "12"},
            ActionStep(action="tap_ocr", pattern="Confirm"),
        ]
    )
    assert [s.action for s in parsed] == ["dismiss_keyboard", "set_picker", "tap_ocr"]


def _make_isolated_fleet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[MockFleetDriver, Fleet, ActionHistoryStore]:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    store = ActionHistoryStore(db_path=tmp_path / "action_history.db", enabled=True)
    fleet.configure_action_history(store=store, enabled=True)
    monkeypatch.setattr(
        driver, "get_ui_tree", lambda _serial, xpath=None: _async_val(_sample_alarm_nodes())
    )
    return driver, fleet, store


def _mid_sequence_steps(middle_step: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "action": "input_text",
            "text": "Before",
            "resource_id": "com.devicelab.app:id/before",
        },
        middle_step,
        {
            "action": "input_text",
            "text": "After",
            "resource_id": "com.devicelab.app:id/after",
        },
    ]


def _step_for_action(action_name: str) -> tuple[dict[str, Any], str]:
    if action_name == "dismiss_keyboard":
        return {"action": "dismiss_keyboard"}, "set_soft_keyboard"
    if action_name == "swipe_row":
        return (
            {
                "action": "swipe_row",
                "anchor_text": "08:00",
                "direction": "left",
                "duration_ms": 250,
            },
            "swipe",
        )
    if action_name == "handle_alert":
        return {"action": "handle_alert", "alert_action": "accept", "optional": False}, (
            "handle_system_alert"
        )
    raise AssertionError(f"Unexpected action_name: {action_name}")


def _assert_locks_and_history_released(fleet: Fleet) -> None:
    assert fleet._locks == {}
    assert fleet._lock_states == {}
    assert fleet._lock_waiters == {}
    assert _action_history_active.get() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action_name", "driver_response"),
    [
        (
            "dismiss_keyboard",
            {
                "ok": False,
                "status": "failed",
                "soft_keyboard_visible": True,
                "error": "ime_busy",
            },
        ),
        (
            "swipe_row",
            {
                "ok": False,
                "status": "failed",
                "error": "swipe_rejected",
            },
        ),
        (
            "handle_alert",
            {
                "ok": False,
                "status": "unsupported",
                "reason": "alert_api_unavailable",
            },
        ),
        (
            "handle_alert",
            {
                "ok": False,
                "status": "error",
                "error": "wda_alert_error",
            },
        ),
    ],
    ids=[
        "dismiss_keyboard_ok_false",
        "swipe_row_driver_swipe_failed",
        "handle_alert_unsupported",
        "handle_alert_error",
    ],
)
async def test_batch_actions_v2_mid_sequence_soft_failure_aborts_and_releases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action_name: str,
    driver_response: dict[str, Any],
) -> None:
    driver, fleet, store = _make_isolated_fleet(tmp_path, monkeypatch)
    events = fleet.subscribe()
    middle_step, driver_method = _step_for_action(action_name)

    async def _soft_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return dict(driver_response)

    monkeypatch.setattr(driver, driver_method, _soft_fail)

    out = await fleet.batch_actions(
        "mock-android-01",
        _mid_sequence_steps(middle_step),
        return_ui_tree=False,
    )

    assert out["status"] == "failed"
    assert out["ok"] is False
    assert out["failed_step"] == 2
    assert out["executed"] == 2
    assert len(out["results"]) == 2
    assert out["results"][1]["action"] == action_name
    assert driver._inputs["mock-android-01"]["com.devicelab.app:id/before"] == "Before"
    assert "com.devicelab.app:id/after" not in driver._inputs["mock-android-01"]

    emitted_types: list[str] = []
    while not events.empty():
        ev = events.get_nowait()
        if isinstance(ev, dict) and isinstance(ev.get("type"), str):
            emitted_types.append(ev["type"])
    assert "soft_keyboard_changed" not in emitted_types

    _assert_locks_and_history_released(fleet)

    data = store.list_actions(limit=20, order="desc")
    assert data["count"] == 1
    rows = data["items"]
    assert len(rows) == 1
    assert rows[0]["action"] == "batch_actions"
    assert rows[0]["ok"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("action_name", ["handle_alert", "swipe_row", "dismiss_keyboard"])
@pytest.mark.parametrize(
    "exc_cls",
    [RuntimeError, WdaUnavailableError, asyncio.TimeoutError],
    ids=["runtime_error", "wda_unavailable", "timeout_error"],
)
async def test_batch_actions_v2_mid_sequence_exception_propagates_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action_name: str,
    exc_cls: type[Exception],
) -> None:
    driver, fleet, store = _make_isolated_fleet(tmp_path, monkeypatch)
    middle_step, driver_method = _step_for_action(action_name)
    err_msg = f"injected {exc_cls.__name__} in {action_name}"

    async def _raise_error(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise exc_cls(err_msg)

    monkeypatch.setattr(driver, driver_method, _raise_error)

    with pytest.raises(exc_cls, match=err_msg):
        await fleet.batch_actions(
            "mock-android-01",
            _mid_sequence_steps(middle_step),
            return_ui_tree=False,
        )

    assert driver._inputs["mock-android-01"]["com.devicelab.app:id/before"] == "Before"
    assert "com.devicelab.app:id/after" not in driver._inputs["mock-android-01"]

    _assert_locks_and_history_released(fleet)

    data = store.list_actions(limit=20, order="desc")
    assert data["count"] == 1
    rows = data["items"]
    assert len(rows) == 1
    assert rows[0]["action"] == "batch_actions"
    assert rows[0]["ok"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("action_name", ["handle_alert", "swipe_row", "dismiss_keyboard"])
async def test_batch_actions_v2_mid_sequence_task_cancel_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action_name: str,
) -> None:
    driver, fleet, store = _make_isolated_fleet(tmp_path, monkeypatch)
    middle_step, driver_method = _step_for_action(action_name)
    entered = asyncio.Event()
    blocker = asyncio.Event()

    async def _block_until_cancelled(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        entered.set()
        await blocker.wait()
        return {"ok": True}

    monkeypatch.setattr(driver, driver_method, _block_until_cancelled)

    task = asyncio.create_task(
        fleet.batch_actions(
            "mock-android-01",
            _mid_sequence_steps(middle_step),
            return_ui_tree=False,
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert driver._inputs["mock-android-01"]["com.devicelab.app:id/before"] == "Before"
    assert "com.devicelab.app:id/after" not in driver._inputs["mock-android-01"]

    _assert_locks_and_history_released(fleet)

    # Verify single-row cancelled failure logging with ok=False.
    data = store.list_actions(limit=20, order="desc")
    assert data["count"] == 1
    rows = data["items"]
    assert len(rows) == 1
    assert rows[0]["action"] == "batch_actions"
    assert rows[0]["ok"] is False
    assert rows[0]["details"]["error"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("action_name", ["handle_alert", "swipe_row", "dismiss_keyboard"])
async def test_batch_actions_v2_mid_sequence_wait_for_timeout_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action_name: str,
) -> None:
    driver, fleet, store = _make_isolated_fleet(tmp_path, monkeypatch)
    middle_step, driver_method = _step_for_action(action_name)
    entered = asyncio.Event()
    blocker = asyncio.Event()

    async def _block_forever(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        entered.set()
        await blocker.wait()
        return {"ok": True}

    monkeypatch.setattr(driver, driver_method, _block_forever)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            fleet.batch_actions(
                "mock-android-01",
                _mid_sequence_steps(middle_step),
                return_ui_tree=False,
            ),
            timeout=0.05,
        )

    assert entered.is_set()
    assert driver._inputs["mock-android-01"]["com.devicelab.app:id/before"] == "Before"
    assert "com.devicelab.app:id/after" not in driver._inputs["mock-android-01"]

    _assert_locks_and_history_released(fleet)

    # Verify single-row cancelled failure logging with ok=False.
    data = store.list_actions(limit=20, order="desc")
    assert data["count"] == 1
    rows = data["items"]
    assert len(rows) == 1
    assert rows[0]["action"] == "batch_actions"
    assert rows[0]["ok"] is False
    assert rows[0]["details"]["error"] == "cancelled"


async def _async_val[T](value: T) -> T:
    return value
