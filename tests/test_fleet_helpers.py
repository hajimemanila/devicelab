"""Unit tests for extracted module-private helpers and Fleet edge cases."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import (
    MAX_BATCH_STEP_WAIT_SEC,
    Fleet,
    _attach_partial_failure_payload,
    _parse_and_validate_batch_steps,
    _require_driver_method,
)
from backend.core.models import ActionStep
from backend.core.security import MAX_BATCH_STEPS, MAX_BATCH_WAIT_SEC


class _MinimalDriver(MockFleetDriver):
    """Driver without optional swipe, set_soft_keyboard, or perform_action methods."""

    swipe = None  # type: ignore[assignment]
    set_soft_keyboard = None  # type: ignore[assignment]
    perform_action = None  # type: ignore[assignment]


async def test_optional_driver_methods_raise_not_implemented_before_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _MinimalDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    session_entered = False
    original_session = fleet.session

    def _guarded_session(target_serial: str, operation: str = "op"):
        nonlocal session_entered
        session_entered = True
        return original_session(target_serial, operation)

    monkeypatch.setattr(fleet, "session", _guarded_session)

    with pytest.raises(NotImplementedError, match="^Driver does not support swipe gestures$"):
        await fleet.swipe(serial, 10.0, 20.0, 80.0, 20.0)

    with pytest.raises(
        NotImplementedError, match="^Driver does not support soft-keyboard toggling$"
    ):
        await fleet.set_soft_keyboard(serial, visible=True)

    with pytest.raises(
        NotImplementedError, match="^Driver does not support unified device actions$"
    ):
        await fleet.perform_action(serial, "back")

    assert session_entered is False
    assert fleet._locks == {}

    # DeviceSession also delegates to _require_driver_method with exact messages
    monkeypatch.setattr(fleet, "session", original_session)
    async with fleet.session(serial, "capability_probe") as sess:
        with pytest.raises(NotImplementedError, match="^Driver does not support swipe gestures$"):
            await sess.swipe(10.0, 20.0, 80.0, 20.0)
        with pytest.raises(
            NotImplementedError, match="^Driver does not support soft-keyboard toggling$"
        ):
            await sess.set_soft_keyboard(visible=False)
        with pytest.raises(
            NotImplementedError, match="^Driver does not support unified device actions$"
        ):
            await sess.perform_action("home")

    # Direct helper check for missing attribute as well as non-callable attribute
    with pytest.raises(NotImplementedError, match="^missing op$"):
        _require_driver_method(driver, "nonexistent_method", "missing op")


async def test_wait_for_element_timeout_paths_preserve_payload_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    # Path 1: Polling exhausts deadline across multiple attempts
    res_poll = await fleet.wait_for_element(
        serial,
        text="Does Not Exist",
        timeout_sec=0.12,
        poll_interval_sec=0.05,
    )
    assert res_poll["found"] is False
    assert res_poll["serial"] == serial
    assert res_poll["element"] is None
    assert res_poll["attempts"] >= 1
    assert isinstance(res_poll["elapsed_sec"], float)
    expected_timeout_keys = {
        "ok",
        "found",
        "timed_out",
        "serial",
        "attempts",
        "elapsed_sec",
        "element",
        "error",
        "error_code",
        "retryable",
        "recovery_hint",
        "visible_candidates",
        "candidate_count",
    }
    assert set(res_poll.keys()) == expected_timeout_keys

    # Path 2: Single attempt exceeds remaining deadline via asyncio.wait_for TimeoutError
    async def _slow_ui_tree(target_serial: str, xpath: str | None = None) -> list[Any]:
        await asyncio.sleep(5.0)
        return []

    monkeypatch.setattr(fleet, "get_ui_tree", _slow_ui_tree)
    res_wait_for = await fleet.wait_for_element(
        serial,
        text="Slow Element",
        timeout_sec=0.1,
        poll_interval_sec=0.05,
    )
    assert res_wait_for["found"] is False
    assert res_wait_for["serial"] == serial
    assert res_wait_for["element"] is None
    assert res_wait_for["attempts"] == 1
    assert isinstance(res_wait_for["elapsed_sec"], float)
    assert set(res_wait_for.keys()) == expected_timeout_keys


async def test_wait_for_notification_timeout_and_unsupported_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    # Path 1: Polling exhausts deadline with no matching notification
    async def _empty_notifications(target_serial: str, *, limit: int = 20) -> dict[str, Any]:
        return {"supported": True, "notifications": []}

    monkeypatch.setattr(fleet, "get_notifications", _empty_notifications)
    res_poll = await fleet.wait_for_notification(
        serial,
        query="never-arrives",
        timeout_s=0.12,
        poll_interval_s=0.05,
    )
    assert res_poll["found"] is False
    assert res_poll["timed_out"] is True
    assert res_poll["serial"] == serial
    assert res_poll["notification"] is None
    assert res_poll["otp_codes"] == []
    assert isinstance(res_poll["elapsed_s"], float)
    assert set(res_poll.keys()) == {
        "found",
        "timed_out",
        "serial",
        "elapsed_s",
        "notification",
        "otp_codes",
    }

    # Path 2: Single attempt times out inside asyncio.wait_for
    async def _slow_notifications(target_serial: str, *, limit: int = 20) -> dict[str, Any]:
        await asyncio.sleep(5.0)
        return {"supported": True, "notifications": []}

    monkeypatch.setattr(fleet, "get_notifications", _slow_notifications)
    res_wait_for = await fleet.wait_for_notification(
        serial,
        query="never-arrives",
        timeout_s=0.1,
        poll_interval_s=0.05,
    )
    assert res_wait_for["found"] is False
    assert res_wait_for["timed_out"] is True
    assert res_wait_for["serial"] == serial
    assert res_wait_for["notification"] is None
    assert res_wait_for["otp_codes"] == []
    assert isinstance(res_wait_for["elapsed_s"], float)

    # Path 3: Driver reports supported=False -> immediate early return without timed_out
    calls = 0

    async def _unsupported_notifications(
        target_serial: str, *, limit: int = 20
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"supported": False, "reason": "iOS does not expose notifications"}

    monkeypatch.setattr(fleet, "get_notifications", _unsupported_notifications)
    res_unsupported = await fleet.wait_for_notification(
        serial,
        query="anything",
        timeout_s=1.0,
        poll_interval_s=0.05,
    )
    assert calls == 1
    assert res_unsupported["found"] is False
    assert res_unsupported["timed_out"] is False
    assert res_unsupported["supported"] is False
    assert res_unsupported["reason"] == "iOS does not expose notifications"
    assert res_unsupported["serial"] == serial
    assert res_unsupported["notification"] is None
    assert res_unsupported["otp_codes"] == []
    assert isinstance(res_unsupported["elapsed_s"], float)


async def test_partial_failure_payload_helper_and_broadcast_fallback_class_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Direct helper checks: empty failed list leaves payload unchanged
    clean_payload: dict[str, Any] = {"url": "http://localhost:3000/checkout"}
    assert _attach_partial_failure_payload(clean_payload, []) is clean_payload
    assert "failed_serials" not in clean_payload
    assert "errors" not in clean_payload

    # Non-empty failed list falls back to exception class name when str(exc) is empty
    class _SilentFailureError(RuntimeError):
        pass

    failed_payload: dict[str, Any] = {"url": "http://localhost:3000/checkout"}
    _attach_partial_failure_payload(
        failed_payload,
        [("mock-ios-01", _SilentFailureError()), ("mock-ipad-01", RuntimeError("timeout"))],
    )
    assert failed_payload["failed_serials"] == ["mock-ios-01", "mock-ipad-01"]
    assert failed_payload["errors"] == {
        "mock-ios-01": "_SilentFailureError",
        "mock-ipad-01": "timeout",
    }

    # End-to-end broadcast check on web_sync_and_inspect and run_visual_qa
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"
    original_inspect = driver.web_open_and_inspect
    original_qa = driver.run_visual_qa

    async def _flaky_inspect(serial: str, target_url: str, clear_cache: bool = False):
        if serial == "mock-ios-01":
            raise _SilentFailureError()
        return await original_inspect(serial, target_url, clear_cache=clear_cache)

    async def _flaky_qa(serial: str, target_url: str):
        if serial == "mock-ios-01":
            raise _SilentFailureError()
        return await original_qa(serial, target_url)

    monkeypatch.setattr(driver, "web_open_and_inspect", _flaky_inspect)
    monkeypatch.setattr(driver, "run_visual_qa", _flaky_qa)

    queue = fleet.subscribe()
    try:
        await fleet.web_sync_and_inspect(["mock-android-01", "mock-ios-01"], url)
        qa_map = await fleet.run_visual_qa(["mock-android-01", "mock-ios-01"], url)
    finally:
        fleet.unsubscribe(queue)

    events: list[dict[str, Any]] = []
    while not queue.empty():
        events.append(queue.get_nowait())

    sync_events = [e for e in events if e["type"] == "qa_sync_completed"]
    qa_events = [e for e in events if e["type"] == "visual_qa_completed"]
    assert len(sync_events) == 1
    assert sync_events[0]["payload"] == {
        "url": url,
        "serials": ["mock-android-01"],
        "count": 1,
        "failed_serials": ["mock-ios-01"],
        "errors": {"mock-ios-01": "_SilentFailureError"},
    }
    assert len(qa_events) == 1
    assert qa_events[0]["payload"] == {
        "url": url,
        "issues_by_serial": {"mock-android-01": len(qa_map["mock-android-01"])},
        "failed_serials": ["mock-ios-01"],
        "errors": {"mock-ios-01": "_SilentFailureError"},
    }


def test_parse_and_validate_batch_steps_edge_cases() -> None:
    # Step count limit
    with pytest.raises(ValueError, match="Too many batch steps"):
        _parse_and_validate_batch_steps(
            [{"action": "wait", "seconds": 0.0}] * (MAX_BATCH_STEPS + 1)
        )

    # Boolean scroll percent rejected for both dict and model_construct ActionStep
    for bad_scroll in (
        {"action": "scroll", "percent": True},
        {"action": "scroll", "percent": False},
        ActionStep.model_construct(action="scroll", percent=True),
    ):
        with pytest.raises(
            ValueError, match=r"Invalid percent: .* \(must be an integer between 0 and 100\)"
        ):
            _parse_and_validate_batch_steps([bad_scroll])

    # Boolean wait seconds rejected for both dict and model_construct ActionStep
    for bad_wait in (
        {"action": "wait", "seconds": True},
        {"action": "wait", "seconds": False},
        ActionStep.model_construct(action="wait", seconds=False),
    ):
        with pytest.raises(
            ValueError,
            match=(
                rf"Invalid wait duration: .* "
                rf"\(must be between 0\.0 and {MAX_BATCH_STEP_WAIT_SEC:.1f}s\)"
            ),
        ):
            _parse_and_validate_batch_steps([bad_wait])

    # Per-step wait bounds and cumulative MAX_BATCH_WAIT_SEC
    for bad_sec in (-0.01, float("nan"), float("inf"), MAX_BATCH_STEP_WAIT_SEC + 0.1):
        with pytest.raises(ValueError, match="Invalid wait duration"):
            _parse_and_validate_batch_steps([{"action": "wait", "seconds": bad_sec}])

    with pytest.raises(
        ValueError,
        match=rf"Total wait duration 40\.00s exceeds maximum of {MAX_BATCH_WAIT_SEC:.2f}s",
    ):
        _parse_and_validate_batch_steps(
            [{"action": "wait", "seconds": MAX_BATCH_STEP_WAIT_SEC}] * 4
        )

    # open_url missing and invalid URLs
    with pytest.raises(ValueError, match="^open_url step requires url$"):
        _parse_and_validate_batch_steps([{"action": "open_url"}])
    with pytest.raises(ValueError):
        _parse_and_validate_batch_steps([{"action": "open_url", "url": "javascript:alert(1)"}])

    # Valid mixed list returns parsed ActionSteps and index-keyed validated URLs
    parsed, urls = _parse_and_validate_batch_steps(
        [
            {"action": "tap", "text": "Pay Now"},
            {"action": "open_url", "url": "http://localhost:3000/checkout"},
            ActionStep(action="scroll", percent=50),
            {"action": "wait", "seconds": 0.5},
        ]
    )
    assert len(parsed) == 4
    assert all(isinstance(step, ActionStep) for step in parsed)
    assert urls == {1: "http://localhost:3000/checkout"}


@pytest.mark.asyncio
async def test_fleet_sanitizes_partial_failure_action_history_and_workflow_errors(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import subprocess

    from backend.core.action_history_store import ActionHistoryStore

    secret_path = "/Users/tester/.devicelab/private.sock"
    secret_msg = f"boom at {secret_path} token=secret-fleet-99"

    # 1. _attach_partial_failure_payload redacts OS/subprocess details and paths
    payload: dict[str, Any] = {}
    _attach_partial_failure_payload(
        payload,
        [
            ("mock-android-01", FileNotFoundError(2, secret_msg, secret_path)),
            ("mock-ios-01", subprocess.TimeoutExpired(cmd=[secret_path], timeout=9.0)),
            ("mock-ipad-01", ValueError(f"Bad config {secret_path}")),
        ],
    )
    assert payload["errors"]["mock-android-01"] == "FileNotFoundError (errno=2)"
    assert payload["errors"]["mock-ios-01"] == "TimeoutExpired (9.0s)"
    assert secret_path not in payload["errors"]["mock-ipad-01"]
    assert "Bad config" in payload["errors"]["mock-ipad-01"]

    # 2. _run_with_action_history stores sanitized error while logging raw exception
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    store = ActionHistoryStore(db_path=tmp_path / "action_history.db", enabled=True)
    fleet.configure_action_history(store=store, enabled=True)

    async def _fail_driver_tap(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise RuntimeError(secret_msg)

    monkeypatch.setattr(driver, "tap_element", _fail_driver_tap)
    with caplog.at_level("WARNING"), pytest.raises(RuntimeError):
        await fleet.tap_element("mock-android-01", text="Submit")

    history = store.list_actions(limit=5, order="desc")["items"]
    assert history
    assert history[0]["ok"] is False
    assert history[0]["details"]["error"] == "RuntimeError"
    assert secret_path not in history[0]["details"]["error"]
    assert "secret-fleet-99" not in history[0]["details"]["error"]
    assert any("secret-fleet-99" in rec.message for rec in caplog.records)

    # 3. run_native_workflow sanitizes step exceptions while logging raw exception
    async def _fail_tap(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise OSError(13, secret_msg)

    monkeypatch.setattr(driver, "tap_element", _fail_tap)
    wf_res = await fleet.run_native_workflow(
        "mock-android-01",
        [{"action": "tap_element", "text": "Submit"}],
        workflow_name="sanitize-wf",
        hitl_on_failure=False,
    )
    assert wf_res["ok"] is False
    assert wf_res["error"] == "PermissionError (errno=13)"
    assert secret_path not in wf_res["error"]
    assert "secret-fleet-99" not in wf_res["error"]
