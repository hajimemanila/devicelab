"""Focused unit tests for FleetOrchestrator lifecycle transition guards."""

from __future__ import annotations

import asyncio

import pytest

from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceStatus, QaIssue, WebInspectResult
from backend.core.orchestrator import FleetOrchestrator
from tests.helpers import black_png_bytes as _black_png_bytes


def _drain_job_events(
    queue: asyncio.Queue[dict[str, object]],
    *,
    job_id: str | None = None,
) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    while not queue.empty():
        msg = queue.get_nowait()
        if msg.get("type") != "job_updated":
            continue
        payload = msg.get("payload")
        if not isinstance(payload, dict):
            continue
        if job_id is None or payload.get("job_id") == job_id:
            events.append(payload)
    return events


async def test_immediate_cancel_of_queued_job_finalizes_state_and_broadcasts() -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.25)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    events = fleet.subscribe()

    try:
        jobs = await orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Check checkout flow"},
            target_url="http://localhost:3000/checkout",
            wait=False,
        )
        assert len(jobs) == 1
        job = jobs[0]
        assert job.status == "queued"

        cancelled = await orchestrator.cancel("mock-android-01")
        assert cancelled is not None
        assert cancelled.job_id == job.job_id
        assert cancelled.status == "cancelled"
        assert cancelled.finished_at is not None
        assert "Job cancelled by operator" in cancelled.logs
        assert "mock-android-01" not in orchestrator._tasks

        dev = await fleet.get_device("mock-android-01")
        assert dev.status == DeviceStatus.IDLE
        assert dev.active_job is None

        job_events = _drain_job_events(events, job_id=job.job_id)
        cancelled_events = [e for e in job_events if e.get("status") == "cancelled"]
        assert len(cancelled_events) == 1
        assert cancelled_events[0]["finished_at"] == cancelled.finished_at
    finally:
        fleet.unsubscribe(events)


async def test_in_flight_cancel_finalizes_once_and_cleans_task() -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.3)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    events = fleet.subscribe()

    try:
        jobs = await orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Check checkout flow"},
            target_url="http://localhost:3000/checkout",
            wait=False,
        )
        job = jobs[0]
        # Let _run_job enter running state and await inside driver
        await asyncio.sleep(0.03)
        assert job.status == "running"

        cancelled = await orchestrator.cancel("mock-android-01")
        assert cancelled is not None
        assert cancelled.job_id == job.job_id
        assert cancelled.status == "cancelled"
        assert cancelled.finished_at is not None
        assert cancelled.logs.count("Job cancelled by operator") == 1
        assert "mock-android-01" not in orchestrator._tasks

        dev = await fleet.get_device("mock-android-01")
        assert dev.status == DeviceStatus.IDLE
        assert dev.active_job is None

        job_events = _drain_job_events(events, job_id=job.job_id)
        cancelled_events = [e for e in job_events if e.get("status") == "cancelled"]
        assert len(cancelled_events) == 1
    finally:
        fleet.unsubscribe(events)


async def test_tasks_cleaned_up_for_completed_failed_and_hitl_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    # 1. Completed job
    completed_jobs = await orchestrator.dispatch(
        "checkout",
        assignments={"mock-android-01": "Deterministic check"},
        target_url="http://localhost:3000/checkout",
        wait=True,
    )
    assert completed_jobs[0].status == "completed"
    assert completed_jobs[0].finished_at is not None
    assert "mock-android-01" not in orchestrator._tasks

    # 2. HITL required job (FLAG_SECURE route)
    hitl_jobs = await orchestrator.dispatch(
        "secure",
        assignments={"mock-ios-01": "Secure payment check"},
        target_url="http://localhost:3000/secure-pay",
        wait=True,
    )
    assert hitl_jobs[0].status == "hitl_required"
    assert hitl_jobs[0].finished_at is not None
    assert "mock-ios-01" not in orchestrator._tasks
    assert fleet.get_status_override("mock-ios-01") == DeviceStatus.HITL_REQUIRED

    # 3. Failed job
    async def _boom(serial: str, url: str, clear_cache: bool = False) -> WebInspectResult:
        raise RuntimeError("simulated inspect failure")

    monkeypatch.setattr(driver, "web_open_and_inspect", _boom)
    failed_jobs = await orchestrator.dispatch(
        "checkout",
        assignments={"mock-android-02": "Inspect failure"},
        target_url="http://localhost:3000/checkout",
        wait=True,
    )
    assert failed_jobs[0].status == "failed"
    assert failed_jobs[0].finished_at is not None
    assert "mock-android-02" not in orchestrator._tasks
    assert fleet.get_status_override("mock-android-02") == DeviceStatus.ERROR


async def test_replacement_dispatch_finalizes_prior_queued_job_and_preserves_ownership() -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.25)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    events = fleet.subscribe()

    try:
        first_jobs = await orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "First queued job"},
            target_url="http://localhost:3000/checkout",
            wait=False,
        )
        first_job = first_jobs[0]
        assert first_job.status == "queued"

        second_jobs = await orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Replacement job"},
            target_url="http://localhost:3000/checkout",
            wait=False,
        )
        second_job = second_jobs[0]
        second_task = orchestrator._tasks["mock-android-01"]

        # Prior queued job must be cleanly finalized as cancelled
        assert first_job.status == "cancelled"
        assert first_job.finished_at is not None
        assert "Job cancelled by operator" in first_job.logs
        first_cancelled = [
            e
            for e in _drain_job_events(events, job_id=first_job.job_id)
            if e.get("status") == "cancelled"
        ]
        assert len(first_cancelled) == 1

        # Replacement job owns _jobs, _tasks, active_job, and RUNNING status
        await asyncio.sleep(0.03)
        assert orchestrator._jobs["mock-android-01"] is second_job
        assert orchestrator._tasks["mock-android-01"] is second_task
        dev = await fleet.get_device("mock-android-01")
        assert dev.status == DeviceStatus.RUNNING
        assert dev.active_job == "Replacement job"

        await second_task
        assert second_job.status == "completed"
        assert "mock-android-01" not in orchestrator._tasks
    finally:
        fleet.unsubscribe(events)


async def test_stale_task_exit_does_not_clobber_replacement_job_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    stale_started = asyncio.Event()
    allow_stale_finish = asyncio.Event()
    original_get_ui_tree = driver.get_ui_tree

    async def _gated_get_ui_tree(serial: str, xpath: str | None = None):  # type: ignore[no-untyped-def]
        if not stale_started.is_set():
            stale_started.set()
            await allow_stale_finish.wait()
        return await original_get_ui_tree(serial, xpath=xpath)

    monkeypatch.setattr(driver, "get_ui_tree", _gated_get_ui_tree)

    first_jobs = await orchestrator.dispatch(
        "checkout",
        assignments={"mock-android-01": "Stale job"},
        target_url="http://localhost:3000/checkout",
        wait=False,
    )
    stale_job = first_jobs[0]
    stale_task = orchestrator._tasks["mock-android-01"]
    await stale_started.wait()

    # Simulate replacement job taking ownership of serial before stale_task finishes
    replacement_job = stale_job.model_copy(
        update={"job_id": "job-replace1", "title": "Active replacement", "status": "running"}
    )
    replacement_gate = asyncio.Event()
    replacement_task = asyncio.create_task(replacement_gate.wait())
    orchestrator._jobs["mock-android-01"] = replacement_job
    orchestrator._tasks["mock-android-01"] = replacement_task  # type: ignore[assignment]
    fleet.mark_status("mock-android-01", DeviceStatus.RUNNING)
    fleet.set_active_job("mock-android-01", replacement_job.title)

    try:
        allow_stale_finish.set()
        await stale_task

        # Stale task's completion/finally must not clobber replacement job state
        assert orchestrator._jobs["mock-android-01"] is replacement_job
        assert orchestrator._tasks["mock-android-01"] is replacement_task
        dev = await fleet.get_device("mock-android-01")
        assert dev.status == DeviceStatus.RUNNING
        assert dev.active_job == "Active replacement"
    finally:
        replacement_gate.set()
        await replacement_task


async def test_vlm_live_black_screen_during_visual_qa_preserves_hitl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    original_inspect = driver.web_open_and_inspect

    # Return non-black inspect with empty screenshot_b64 so DeviceSession.run_visual_qa
    # takes a live screenshot and detects the black screen.
    async def _inspect_no_cached_shot(
        serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        res = await original_inspect(serial, url, clear_cache=clear_cache)
        res.black_screen_detected = False
        res.screenshot_b64 = ""
        return res

    async def _black_screenshot(serial: str) -> bytes:
        return _black_png_bytes()

    monkeypatch.setattr(driver, "web_open_and_inspect", _inspect_no_cached_shot)
    monkeypatch.setattr(driver, "take_screenshot", _black_screenshot)

    jobs = await orchestrator.dispatch(
        "visual qa",
        assignments={"mock-ios-01": "Safari Visual QA check"},
        target_url="http://localhost:3000/checkout",
        wait=True,
    )
    assert len(jobs) == 1
    job = jobs[0]
    assert job.layer == "vlm"
    assert job.status == "hitl_required"
    assert job.progress == 75
    assert job.finished_at is not None
    assert any("hitl_required" in line for line in job.logs)
    assert "mock-ios-01" not in orchestrator._tasks

    vqa_state = fleet.get_visual_qa_state("mock-ios-01")
    assert vqa_state is not None
    assert vqa_state.black_screen_detected is True
    assert fleet.get_status_override("mock-ios-01") == DeviceStatus.HITL_REQUIRED
    dev = await fleet.get_device("mock-ios-01")
    assert dev.status == DeviceStatus.HITL_REQUIRED
    assert dev.active_job is None


async def test_vlm_hitl_status_override_after_visual_qa_preserves_hitl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    async def _vqa_sets_hitl_override(serial: str, url: str) -> list[QaIssue]:
        fleet.mark_status(serial, DeviceStatus.HITL_REQUIRED)
        return []

    monkeypatch.setattr(driver, "run_visual_qa", _vqa_sets_hitl_override)

    jobs = await orchestrator.dispatch(
        "visual qa",
        assignments={"mock-ios-01": "Visual QA override check"},
        target_url="http://localhost:3000/checkout",
        wait=True,
    )
    job = jobs[0]
    assert job.status == "hitl_required"
    assert job.progress == 75
    assert fleet.get_status_override("mock-ios-01") == DeviceStatus.HITL_REQUIRED


async def test_cancel_unknown_serial_and_terminal_jobs_are_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    # Unknown / never-dispatched serial returns None
    assert await orchestrator.cancel("mock-android-01") is None

    # 1. Completed job
    completed = (
        await orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Deterministic check"},
            target_url="http://localhost:3000/checkout",
            wait=True,
        )
    )[0]
    assert completed.status == "completed"

    # 2. HITL required job
    hitl = (
        await orchestrator.dispatch(
            "secure",
            assignments={"mock-ios-01": "Secure check"},
            target_url="http://localhost:3000/secure-pay",
            wait=True,
        )
    )[0]
    assert hitl.status == "hitl_required"

    # 3. Cancelled job
    driver.simulated_delay_sec = 0.25
    await orchestrator.dispatch(
        "checkout",
        assignments={"mock-ipad-01": "Cancel me"},
        target_url="http://localhost:3000/checkout",
        wait=False,
    )
    cancelled = await orchestrator.cancel("mock-ipad-01")
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    driver.simulated_delay_sec = 0.0

    # 4. Failed job
    async def _boom(serial: str, url: str, clear_cache: bool = False) -> WebInspectResult:
        raise RuntimeError("boom")

    monkeypatch.setattr(driver, "web_open_and_inspect", _boom)
    failed = (
        await orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-02": "Fail me"},
            target_url="http://localhost:3000/checkout",
            wait=True,
        )
    )[0]
    assert failed.status == "failed"

    events = fleet.subscribe()
    try:
        for serial, job in (
            ("mock-android-01", completed),
            ("mock-ios-01", hitl),
            ("mock-ipad-01", cancelled),
            ("mock-android-02", failed),
        ):
            orig_status = job.status
            orig_finished_at = job.finished_at
            orig_logs = list(job.logs)

            result = await orchestrator.cancel(serial)
            assert result is job
            assert result.status == orig_status
            assert result.finished_at == orig_finished_at
            assert result.logs == orig_logs

        assert _drain_job_events(events) == []
    finally:
        fleet.unsubscribe(events)


async def test_timeout_failure_preserves_payload_progress_and_ownership_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    events = fleet.subscribe()

    async def _timeout_inspect(
        serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        raise TimeoutError("inspect timed out")

    monkeypatch.setattr(driver, "web_open_and_inspect", _timeout_inspect)

    try:
        failed_jobs = await orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Timeout inspect"},
            target_url="http://localhost:3000/checkout",
            wait=True,
        )
        failed = failed_jobs[0]
        assert failed.status == "failed"
        assert failed.progress == 45
        assert failed.finished_at is not None
        assert any("Job failed: inspect timed out" in line for line in failed.logs)

        dev = await fleet.get_device("mock-android-01")
        assert dev.status == DeviceStatus.ERROR
        assert dev.active_job is None

        failed_events = [
            e
            for e in _drain_job_events(events, job_id=failed.job_id)
            if e.get("status") == "failed"
        ]
        assert len(failed_events) == 1
        assert failed_events[0]["progress"] == 45
        assert failed_events[0]["finished_at"] == failed.finished_at
        assert "Job failed: inspect timed out" in failed_events[0]["logs"]

        # Stale failing task must not overwrite a replacement job's status or active_job
        stale_started = asyncio.Event()
        allow_stale_fail = asyncio.Event()

        async def _gated_timeout(
            serial: str, url: str, clear_cache: bool = False
        ) -> WebInspectResult:
            stale_started.set()
            await allow_stale_fail.wait()
            raise TimeoutError("stale inspect timed out")

        monkeypatch.setattr(driver, "web_open_and_inspect", _gated_timeout)

        stale_job = (
            await orchestrator.dispatch(
                "checkout",
                assignments={"mock-android-02": "Stale timeout job"},
                target_url="http://localhost:3000/checkout",
                wait=False,
            )
        )[0]
        stale_task = orchestrator._tasks["mock-android-02"]
        await stale_started.wait()

        replacement_job = stale_job.model_copy(
            update={"job_id": "job-replace2", "title": "Active replacement", "status": "running"}
        )
        replacement_gate = asyncio.Event()
        replacement_task = asyncio.create_task(replacement_gate.wait())
        orchestrator._jobs["mock-android-02"] = replacement_job
        orchestrator._tasks["mock-android-02"] = replacement_task  # type: ignore[assignment]
        fleet.mark_status("mock-android-02", DeviceStatus.RUNNING)
        fleet.set_active_job("mock-android-02", replacement_job.title)

        try:
            allow_stale_fail.set()
            await stale_task

            assert stale_job.status == "failed"
            assert stale_job.progress == 45
            assert orchestrator._jobs["mock-android-02"] is replacement_job
            assert orchestrator._tasks["mock-android-02"] is replacement_task
            dev2 = await fleet.get_device("mock-android-02")
            assert dev2.status == DeviceStatus.RUNNING
            assert dev2.active_job == "Active replacement"

            stale_events = [
                e
                for e in _drain_job_events(events, job_id=stale_job.job_id)
                if e.get("status") == "failed"
            ]
            assert len(stale_events) == 1
            assert stale_events[0]["progress"] == 45
        finally:
            replacement_gate.set()
            await replacement_task
    finally:
        fleet.unsubscribe(events)
