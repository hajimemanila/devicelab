"""Unit tests for FleetOrchestrator per-serial dispatch locks, task isolation, and validation."""

from __future__ import annotations

import asyncio

import pytest

from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import FleetJobState
from backend.core.orchestrator import FleetOrchestrator


async def test_concurrent_replacement_on_one_serial_leaves_zero_orphaned_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.35)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    active_runs: set[str] = set()
    original_run_job = orchestrator._run_job

    async def _tracked_run_job(job: FleetJobState, target_url: str) -> None:
        active_runs.add(job.job_id)
        try:
            await original_run_job(job, target_url)
        finally:
            active_runs.discard(job.job_id)

    monkeypatch.setattr(orchestrator, "_run_job", _tracked_run_job)

    # Start an initial job on mock-android-01
    initial_jobs = await orchestrator.dispatch(
        "checkout",
        assignments={"mock-android-01": "Initial job"},
        target_url="http://localhost:3000/checkout",
        wait=False,
    )
    assert len(initial_jobs) == 1
    await asyncio.sleep(0.02)

    # Launch two concurrent replacement dispatches targeting the same serial
    first_jobs, second_jobs = await asyncio.gather(
        orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Concurrent replacement A"},
            target_url="http://localhost:3000/checkout",
            wait=False,
        ),
        orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Concurrent replacement B"},
            target_url="http://localhost:3000/checkout",
            wait=False,
        ),
    )

    assert len(first_jobs) == 1
    assert len(second_jobs) == 1
    assert first_jobs[0].job_id != second_jobs[0].job_id

    # Yield to let the winning task enter _run_job; at most one active task should exist
    await asyncio.sleep(0.03)
    assert len(active_runs) <= 1
    assert "mock-android-01" in orchestrator._tasks
    assert not orchestrator._tasks["mock-android-01"].done()

    # Cancelling mock-android-01 must stop the single active task and leave zero orphans
    cancelled = await orchestrator.cancel("mock-android-01")
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    await asyncio.sleep(0.02)

    assert active_runs == set()
    assert "mock-android-01" not in orchestrator._tasks
    assert orchestrator._serial_locks == {}
    assert orchestrator._serial_lock_waiters == {}


async def test_concurrent_wait_true_dispatches_return_isolated_job_states() -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.15)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    res_a, res_b = await asyncio.gather(
        orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Caller A flow"},
            target_url="http://localhost:3000/checkout",
            wait=True,
        ),
        orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Caller B flow"},
            target_url="http://localhost:3000/checkout",
            wait=True,
        ),
    )

    assert len(res_a) == 1
    assert len(res_b) == 1
    job_a, job_b = res_a[0], res_b[0]

    assert job_a is not job_b
    assert job_a.job_id != job_b.job_id
    assert job_a.instruction == "Caller A flow"
    assert job_b.instruction == "Caller B flow"
    assert {job_a.status, job_b.status} == {"cancelled", "completed"}
    assert "mock-android-01" not in orchestrator._tasks
    assert orchestrator._serial_locks == {}
    assert orchestrator._serial_lock_waiters == {}


async def test_cross_serial_dispatch_runs_in_parallel_during_slow_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.05)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    android_cancel_entered = asyncio.Event()
    release_android_cancel = asyncio.Event()
    original_broadcast = fleet.broadcast

    async def _slow_cancel_broadcast(event_type: str, payload: dict[str, object]) -> None:
        if (
            event_type == "job_updated"
            and payload.get("serial") == "mock-android-01"
            and payload.get("status") == "cancelled"
            and not android_cancel_entered.is_set()
        ):
            android_cancel_entered.set()
            await release_android_cancel.wait()
        await original_broadcast(event_type, payload)

    monkeypatch.setattr(fleet, "broadcast", _slow_cancel_broadcast)

    # Start a long-running job on mock-android-01
    driver.simulated_delay_sec = 0.4
    await orchestrator.dispatch(
        "checkout",
        assignments={"mock-android-01": "Slow-to-cancel Android job"},
        target_url="http://localhost:3000/checkout",
        wait=False,
    )
    await asyncio.sleep(0.02)

    # Trigger replacement on mock-android-01 which will stall inside cancellation cleanup
    driver.simulated_delay_sec = 0.0
    android_replace_task = asyncio.create_task(
        orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Android replacement"},
            target_url="http://localhost:3000/checkout",
            wait=True,
        )
    )
    await asyncio.wait_for(android_cancel_entered.wait(), timeout=2.0)

    try:
        # Dispatching to mock-ios-01 must complete without waiting on mock-android-01
        ios_jobs = await asyncio.wait_for(
            orchestrator.dispatch(
                "checkout",
                assignments={"mock-ios-01": "Independent iOS job"},
                target_url="http://localhost:3000/checkout",
                wait=True,
            ),
            timeout=2.0,
        )
        assert len(ios_jobs) == 1
        assert ios_jobs[0].serial == "mock-ios-01"
        assert ios_jobs[0].status == "completed"
        assert not android_replace_task.done()
    finally:
        release_android_cancel.set()

    android_jobs = await asyncio.wait_for(android_replace_task, timeout=2.0)
    assert len(android_jobs) == 1
    assert android_jobs[0].serial == "mock-android-01"
    assert android_jobs[0].status == "completed"
    assert orchestrator._serial_locks == {}
    assert orchestrator._serial_lock_waiters == {}


async def test_explicit_empty_assignments_dispatches_nothing_and_touches_no_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    devices = await fleet.list_devices()
    assert orchestrator.plan_assignments("checkout", devices, assignments={}) == []

    list_devices_called = False
    original_list_devices = fleet.list_devices

    async def _guarded_list_devices():  # type: ignore[no-untyped-def]
        nonlocal list_devices_called
        list_devices_called = True
        return await original_list_devices()

    monkeypatch.setattr(fleet, "list_devices", _guarded_list_devices)

    jobs = await orchestrator.dispatch("checkout", assignments={}, wait=True)
    assert jobs == []
    assert list_devices_called is False
    assert orchestrator.list_jobs() == []
    assert orchestrator._serial_locks == {}
    assert fleet._locks == {}

    # Backward compatibility: assignments=None still dispatches to all connected devices
    all_jobs = await orchestrator.dispatch("checkout", assignments=None, wait=True)
    assert list_devices_called is True
    assert len(all_jobs) == len(devices)
    assert all(j.status == "completed" for j in all_jobs)
    assert orchestrator._serial_locks == {}


async def test_non_string_instruction_and_assignments_rejected_before_list_devices_or_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.35)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    devices = await fleet.list_devices()

    # Direct plan_assignments validation
    for bad_instruction in (None, 123, ["checkout"]):
        with pytest.raises(ValueError, match="Invalid instruction"):
            orchestrator.plan_assignments(bad_instruction, devices)  # type: ignore[arg-type]

    for bad_assignments in (["not-a-dict"], "not-a-dict", 42):
        with pytest.raises(ValueError, match="Invalid assignments"):
            orchestrator.plan_assignments(
                "checkout",
                devices,
                assignments=bad_assignments,  # type: ignore[arg-type]
            )

    for bad_value in (None, 123, ["check"]):
        with pytest.raises(ValueError, match="Invalid assignment instruction"):
            orchestrator.plan_assignments(
                "checkout",
                devices,
                assignments={"mock-android-01": bad_value},  # type: ignore[dict-item]
            )

    # Start an active job so we verify invalid inputs never cancel it or call list_devices
    running_jobs = await orchestrator.dispatch(
        "checkout",
        assignments={"mock-android-01": "Keep running"},
        target_url="http://localhost:3000/checkout",
        wait=False,
    )
    active_task = orchestrator._tasks["mock-android-01"]
    active_job_id = running_jobs[0].job_id
    await asyncio.sleep(0.02)

    list_devices_called = False
    original_list_devices = fleet.list_devices

    async def _guarded_list_devices():  # type: ignore[no-untyped-def]
        nonlocal list_devices_called
        list_devices_called = True
        return await original_list_devices()

    monkeypatch.setattr(fleet, "list_devices", _guarded_list_devices)

    try:
        for bad_instruction in (None, 123):
            with pytest.raises(ValueError, match="Invalid instruction"):
                await orchestrator.dispatch(
                    bad_instruction,  # type: ignore[arg-type]
                    assignments={"mock-android-01": "Valid"},
                )
            with pytest.raises(ValueError, match="Invalid instruction"):
                await orchestrator.dispatch(
                    bad_instruction,  # type: ignore[arg-type]
                    assignments={},
                )

        for bad_value in (None, 123):
            with pytest.raises(ValueError, match="Invalid assignment instruction"):
                await orchestrator.dispatch(
                    "checkout",
                    assignments={"mock-android-01": bad_value},  # type: ignore[dict-item]
                )

        with pytest.raises(ValueError, match="Invalid assignments"):
            await orchestrator.dispatch(
                "checkout",
                assignments=["mock-android-01"],  # type: ignore[arg-type]
            )

        assert list_devices_called is False
        assert not active_task.done()
        assert orchestrator._jobs["mock-android-01"].job_id == active_job_id
        assert orchestrator._serial_locks == {}
    finally:
        cancelled = await orchestrator.cancel("mock-android-01")
        assert cancelled is not None
        assert cancelled.status == "cancelled"
        assert orchestrator._serial_locks == {}


async def test_cancel_serializes_with_inflight_dispatch_and_never_allocates_for_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.25)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    # Unknown and invalid serials must never allocate per-serial locks
    assert await orchestrator.cancel("unknown-serial-01") is None
    assert orchestrator._serial_locks == {}
    with pytest.raises(ValueError):
        await orchestrator.cancel("../bad")
    assert orchestrator._serial_locks == {}

    # Serialize cancel against an in-flight dispatch paused inside queued broadcast
    queued_broadcast_entered = asyncio.Event()
    release_queued_broadcast = asyncio.Event()
    original_broadcast = fleet.broadcast

    async def _gated_broadcast(event_type: str, payload: dict[str, object]) -> None:
        if (
            event_type == "job_updated"
            and payload.get("serial") == "mock-android-01"
            and payload.get("status") == "queued"
            and not queued_broadcast_entered.is_set()
        ):
            queued_broadcast_entered.set()
            await release_queued_broadcast.wait()
        await original_broadcast(event_type, payload)

    monkeypatch.setattr(fleet, "broadcast", _gated_broadcast)

    dispatch_task = asyncio.create_task(
        orchestrator.dispatch(
            "checkout",
            assignments={"mock-android-01": "Queued job"},
            target_url="http://localhost:3000/checkout",
            wait=False,
        )
    )
    await asyncio.wait_for(queued_broadcast_entered.wait(), timeout=2.0)

    cancel_task = asyncio.create_task(orchestrator.cancel("mock-android-01"))
    await asyncio.sleep(0.02)
    assert not cancel_task.done()

    release_queued_broadcast.set()
    dispatched_jobs = await asyncio.wait_for(dispatch_task, timeout=2.0)
    cancelled_job = await asyncio.wait_for(cancel_task, timeout=2.0)

    assert len(dispatched_jobs) == 1
    assert cancelled_job is dispatched_jobs[0]
    assert cancelled_job.status == "cancelled"
    assert "mock-android-01" not in orchestrator._tasks
    assert orchestrator._serial_locks == {}
    assert orchestrator._serial_lock_waiters == {}
