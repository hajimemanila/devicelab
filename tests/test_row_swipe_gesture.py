"""Deterministic tests for Phase 12 Batch 2: anchor-based horizontal swipe_row gesture."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from backend import mcp_server as mcp_server_module
from backend.core.action_history_store import ActionHistoryStore
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet, _parse_and_validate_batch_steps
from backend.core.models import UiNode
from backend.modules.native_workflow import (
    SUPPORTED_WORKFLOW_ACTIONS,
    validate_native_workflow_steps,
)


def _list_nodes() -> list[UiNode]:
    return [
        UiNode(
            ref="root",
            **{"class": "XCUIElementTypeApplication"},
            text="Inbox",
            bounds="[0,0][400,1000]",
        ),
        UiNode(
            ref="row_top",
            **{"class": "XCUIElementTypeStaticText"},
            text="TopEdgeRow",
            bounds="[20,10][200,30]",  # raw y=2.0% -> clamped to 8.0%
        ),
        UiNode(
            ref="row_mid",
            **{"class": "XCUIElementTypeStaticText"},
            text="Invoice #42",
            bounds="[20,400][220,460]",  # y=43.0%
        ),
        UiNode(
            ref="btn_delete",
            **{"class": "XCUIElementTypeButton"},
            text="Delete",
            bounds="[310,400][390,460]",
            clickable=True,
        ),
        UiNode(
            ref="row_bot",
            **{"class": "XCUIElementTypeStaticText"},
            text="BottomEdgeRow",
            bounds="[20,970][220,990]",  # raw y=98.0% -> clamped to 92.0%
        ),
    ]


async def _async_val[T](value: T) -> T:
    return value


@pytest.mark.asyncio
async def test_swipe_row_ui_tree_left_right_and_safe_area_clamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    swipes: list[tuple[float, float, float, float, int]] = []

    async def _fake_swipe(
        _serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        swipes.append((x1_pct, y1_pct, x2_pct, y2_pct, duration_ms))
        return {"status": "ok", "ok": True}

    monkeypatch.setattr(driver, "get_ui_tree", lambda _s, xpath=None: _async_val(_list_nodes()))
    monkeypatch.setattr(driver, "swipe", _fake_swipe)

    async with fleet.session("mock-ios-01", "test") as sess:
        left_res = await fleet.sess_swipe_row(
            sess, anchor_text="Invoice #42", direction="left", duration_ms=350
        )
        right_res = await fleet.sess_swipe_row(
            sess, anchor_text="TopEdgeRow", direction="right", duration_ms=400
        )
        bot_res = await fleet.sess_swipe_row(
            sess, anchor_text="BottomEdgeRow", direction="left", duration_ms=300
        )

    assert left_res["ok"] is True
    assert left_res["x1_pct"] == 82.0
    assert left_res["x2_pct"] == 18.0
    assert left_res["row_y_pct"] == 43.0

    assert right_res["ok"] is True
    assert right_res["x1_pct"] == 20.0
    assert right_res["x2_pct"] == 82.0
    assert right_res["row_y_pct"] == 8.0

    assert bot_res["ok"] is True
    assert bot_res["row_y_pct"] == 92.0

    assert swipes == [
        (82.0, 43.0, 18.0, 43.0, 350),
        (20.0, 8.0, 82.0, 8.0, 400),
        (82.0, 92.0, 18.0, 92.0, 300),
    ]
    assert len(mcp_server_module.TOOL_TAGS) == 32


@pytest.mark.asyncio
async def test_swipe_row_falls_back_to_ocr_when_missing_from_ui_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    swipes: list[tuple[float, float, float, float, int]] = []

    async def _fake_swipe(
        _serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        swipes.append((x1_pct, y1_pct, x2_pct, y2_pct, duration_ms))
        return {"status": "ok", "ok": True}

    def _fake_ocr(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "boxes": [
                {
                    "id": 1,
                    "text": "Canvas Item 7",
                    "confidence": 0.95,
                    "center_pct": [45.0, 61.5],
                }
            ]
        }

    monkeypatch.setattr(driver, "get_ui_tree", lambda _s, xpath=None: _async_val([]))
    monkeypatch.setattr(driver, "swipe", _fake_swipe)
    monkeypatch.setattr("backend.core.fleet.is_black_screen", lambda _png: False)
    monkeypatch.setattr("backend.core.fleet.analyze_frame_semantics", _fake_ocr)

    async with fleet.session("mock-android-01", "test") as sess:
        res = await fleet.sess_swipe_row(sess, anchor_text="Canvas Item 7", direction="left")

    assert res["ok"] is True
    assert res["row_y_pct"] == 61.5
    assert swipes == [(82.0, 61.5, 18.0, 61.5, 350)]


@pytest.mark.asyncio
async def test_swipe_row_not_found_aborts_batch_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s, xpath=None: _async_val(_list_nodes()))
    monkeypatch.setattr("backend.core.fleet.is_black_screen", lambda _png: False)
    monkeypatch.setattr(
        "backend.core.fleet.analyze_frame_semantics", lambda *_a, **_k: {"boxes": []}
    )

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
            {"action": "swipe_row", "anchor_text": "NonExistentRow", "direction": "left"},
            {"action": "wait", "seconds": 0.01},
        ],
        return_ui_tree=False,
    )

    assert out["status"] == "failed"
    assert out["ok"] is False
    assert out["failed_step"] == 1
    assert out["executed"] == 1
    assert out["results"][0]["result"]["status"] == "not_found"
    assert out["results"][0]["result"]["ok"] is False
    assert wait_called is False


@pytest.mark.asyncio
async def test_batch_actions_swipe_row_then_near_text_single_lock_and_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s, xpath=None: _async_val(_list_nodes()))

    out = await asyncio.wait_for(
        fleet.batch_actions(
            "mock-android-01",
            [
                {"action": "swipe_row", "anchor_text": "Invoice #42", "direction": "left"},
                {"action": "tap", "text": "Delete", "near_text": "Invoice #42"},
            ],
            return_ui_tree=False,
        ),
        timeout=5.0,
    )

    assert out["status"] == "ok"
    assert out["executed"] == 2
    assert session_entries == 1
    assert not fleet.get_lock_state("mock-android-01")["locked"]
    assert out["results"][1]["result"]["matched_ref"] == "btn_delete"

    data = store.list_actions(limit=10, order="desc")
    assert data["count"] == 1
    assert data["items"][0]["action"] == "batch_actions"


@pytest.mark.asyncio
async def test_native_workflow_swipe_row_and_prevalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "swipe_row" in SUPPORTED_WORKFLOW_ACTIONS
    assert len(SUPPORTED_WORKFLOW_ACTIONS) >= 12

    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    monkeypatch.setattr(driver, "get_ui_tree", lambda _s, xpath=None: _async_val(_list_nodes()))

    wf_out = await fleet.run_native_workflow(
        "mock-android-01",
        [{"action": "swipe_row", "anchor_text": "Invoice #42", "direction": "right"}],
        hitl_on_failure=False,
        workflow_name="row_swipe_check",
    )
    assert wf_out["status"] == "completed"
    assert wf_out["completed_steps"] == 1
    assert wf_out["step_results"][0]["result"]["x1_pct"] == 20.0
    assert wf_out["step_results"][0]["result"]["x2_pct"] == 82.0

    # batch_actions pre-validation
    with pytest.raises(ValueError, match="anchor_text"):
        _parse_and_validate_batch_steps([{"action": "swipe_row"}])
    with pytest.raises(ValueError, match="anchor_text"):
        _parse_and_validate_batch_steps([{"action": "swipe_row", "anchor_text": "   "}])
    with pytest.raises(ValueError, match="direction"):
        _parse_and_validate_batch_steps(
            [{"action": "swipe_row", "anchor_text": "Invoice #42", "direction": "up"}]
        )
    with pytest.raises(ValueError, match="duration_ms"):
        _parse_and_validate_batch_steps(
            [{"action": "swipe_row", "anchor_text": "Invoice #42", "duration_ms": True}]
        )

    # native_workflow pre-validation
    with pytest.raises(ValueError, match="anchor_text"):
        validate_native_workflow_steps([{"action": "swipe_row"}])
    with pytest.raises(ValueError, match="direction"):
        validate_native_workflow_steps(
            [{"action": "swipe_row", "anchor_text": "Invoice #42", "direction": "down"}]
        )
