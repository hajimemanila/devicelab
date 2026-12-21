"""Deterministic tests for Phase 12 Batch 1: session helpers, batch_actions v2, and parity."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from backend import mcp_server as mcp_server_module
from backend.core.action_history_store import ActionHistoryStore
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet, _parse_and_validate_batch_steps
from backend.core.models import ActionStep, UiNode
from backend.modules.native_workflow import SUPPORTED_WORKFLOW_ACTIONS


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
    assert len(SUPPORTED_WORKFLOW_ACTIONS) == 11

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


async def _async_val[T](value: T) -> T:
    return value
