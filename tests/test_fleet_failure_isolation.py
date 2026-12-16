"""Unit tests for per-serial failure isolation in Fleet parallel operations."""

from __future__ import annotations

import asyncio
import logging

import pytest

from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet

TARGET_URL = "http://localhost:3000/checkout"


def _drain_events(queue: asyncio.Queue[dict[str, object]]) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


async def test_web_sync_and_inspect_isolates_partial_driver_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    events = fleet.subscribe()
    healthy = "mock-android-01"
    failing = "mock-ios-01"
    original_inspect = driver.web_open_and_inspect

    async def flaky_inspect(serial: str, url: str, clear_cache: bool = False):
        if serial == failing:
            raise RuntimeError("device offline")
        return await original_inspect(serial, url, clear_cache=clear_cache)

    monkeypatch.setattr(driver, "web_open_and_inspect", flaky_inspect)

    try:
        with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
            results = await fleet.web_sync_and_inspect([healthy, failing], TARGET_URL)
    finally:
        fleet.unsubscribe(events)

    assert [r.serial for r in results] == [healthy]
    assert any(
        failing in record.getMessage() and "device offline" in record.getMessage()
        for record in caplog.records
    )

    sync_events = [e for e in _drain_events(events) if e["type"] == "qa_sync_completed"]
    assert len(sync_events) == 1
    assert sync_events[0]["payload"] == {
        "url": TARGET_URL,
        "serials": [healthy],
        "count": 1,
        "failed_serials": [failing],
        "errors": {failing: "device offline"},
    }
    assert fleet._locks == {}


async def test_web_sync_and_inspect_partial_unknown_serial_never_allocates_lock() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    events = fleet.subscribe()
    healthy = "mock-android-01"
    unknown = "unknown-device-99"

    try:
        results = await fleet.web_sync_and_inspect([healthy, unknown], TARGET_URL)
    finally:
        fleet.unsubscribe(events)

    assert [r.serial for r in results] == [healthy]
    all_events = _drain_events(events)
    lock_serials = {e["payload"]["serial"] for e in all_events if e["type"] == "lock_changed"}
    assert unknown not in lock_serials
    sync_events = [e for e in all_events if e["type"] == "qa_sync_completed"]
    assert len(sync_events) == 1
    payload = sync_events[0]["payload"]
    assert payload["serials"] == [healthy]
    assert payload["count"] == 1
    assert payload["failed_serials"] == [unknown]
    assert unknown in payload["errors"]
    assert fleet._locks == {}
    assert fleet._lock_states == {}
    assert fleet._lock_waiters == {}


async def test_run_visual_qa_isolates_partial_driver_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    events = fleet.subscribe()
    healthy = "mock-ios-01"
    failing = "mock-android-01"
    original_qa = driver.run_visual_qa

    async def flaky_qa(serial: str, url: str):
        if serial == failing:
            raise RuntimeError("vqa backend timeout")
        return await original_qa(serial, url)

    monkeypatch.setattr(driver, "run_visual_qa", flaky_qa)

    try:
        with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
            mapping = await fleet.run_visual_qa([healthy, failing], TARGET_URL)
    finally:
        fleet.unsubscribe(events)

    assert list(mapping.keys()) == [healthy]
    assert any(
        failing in record.getMessage() and "vqa backend timeout" in record.getMessage()
        for record in caplog.records
    )

    qa_events = [e for e in _drain_events(events) if e["type"] == "visual_qa_completed"]
    assert len(qa_events) == 1
    assert qa_events[0]["payload"] == {
        "url": TARGET_URL,
        "issues_by_serial": {healthy: len(mapping[healthy])},
        "failed_serials": [failing],
        "errors": {failing: "vqa backend timeout"},
    }
    assert fleet._locks == {}


async def test_collect_inspections_for_audit_isolates_stale_refresh_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    healthy = "mock-android-01"
    failing_stale = "mock-android-02"
    demoted_stale = "mock-ios-01"
    selected = [healthy, failing_stale, demoted_stale]

    await fleet.web_sync_and_inspect(selected, TARGET_URL)
    await fleet.set_scroll(failing_stale, 30)
    await fleet.set_scroll(demoted_stale, 50)

    async def flaky_refresh(serial: str):
        if serial == failing_stale:
            raise RuntimeError("adb screenshot failed")
        if serial == demoted_stale:
            return None
        raise AssertionError(f"Unexpected refresh for {serial}")

    sync_calls: list[list[str] | None] = []
    original_sync = fleet.web_sync_and_inspect

    async def spy_sync(serials: list[str] | None, url: str, clear_cache: bool = False):
        sync_calls.append(list(serials) if serials is not None else None)
        return await original_sync(serials, url, clear_cache=clear_cache)

    monkeypatch.setattr(fleet, "refresh_stale_inspect_screenshot", flaky_refresh)
    monkeypatch.setattr(fleet, "web_sync_and_inspect", spy_sync)

    with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
        devices, inspections = await fleet.collect_inspections_for_audit(TARGET_URL, selected)

    assert [d.serial for d in devices] == selected
    assert set(inspections.keys()) == {healthy, demoted_stale}
    assert failing_stale not in inspections
    assert sync_calls == [[demoted_stale]]
    assert any(
        failing_stale in record.getMessage() and "adb screenshot failed" in record.getMessage()
        for record in caplog.records
    )


async def test_collect_inspections_for_audit_isolates_missing_sync_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    cached_serial = "mock-android-01"
    failing_missing = "mock-ios-01"
    healthy_missing = "mock-ipad-01"

    # Case 1: Only missing device fails while another device is already cached
    await fleet.web_sync_and_inspect([cached_serial], TARGET_URL)
    original_inspect = driver.web_open_and_inspect

    async def flaky_inspect(serial: str, url: str, clear_cache: bool = False):
        if serial == failing_missing:
            raise RuntimeError("ios webkit disconnected")
        return await original_inspect(serial, url, clear_cache=clear_cache)

    monkeypatch.setattr(driver, "web_open_and_inspect", flaky_inspect)

    events = fleet.subscribe()
    try:
        devices, inspections = await fleet.collect_inspections_for_audit(
            TARGET_URL, [cached_serial, failing_missing]
        )
    finally:
        fleet.unsubscribe(events)

    assert [d.serial for d in devices] == [cached_serial, failing_missing]
    assert list(inspections.keys()) == [cached_serial]
    # All-fail missing sync must not emit qa_sync_completed
    sync_events = [e for e in _drain_events(events) if e["type"] == "qa_sync_completed"]
    assert sync_events == []

    # Case 2: Two missing devices where one succeeds and one fails
    devices2, inspections2 = await fleet.collect_inspections_for_audit(
        TARGET_URL, [healthy_missing, failing_missing]
    )
    assert [d.serial for d in devices2] == [failing_missing, healthy_missing]
    assert list(inspections2.keys()) == [healthy_missing]


async def test_total_failure_reraises_first_exception_without_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    events = fleet.subscribe()

    try:
        # Unknown serial -> KeyError, no broadcast, no locks allocated
        with pytest.raises(KeyError):
            await fleet.web_sync_and_inspect(["unknown-01"], TARGET_URL)
        with pytest.raises(KeyError):
            await fleet.run_visual_qa(["unknown-02"], TARGET_URL)
        assert fleet._locks == {}
        assert fleet._lock_states == {}
        assert fleet._lock_waiters == {}
        assert _drain_events(events) == []

        # All devices raise RuntimeError -> first exception re-raised, no completion broadcast
        async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
            raise RuntimeError(f"inspect failed: {serial}")

        async def fail_qa(serial: str, url: str):
            raise RuntimeError(f"qa failed: {serial}")

        monkeypatch.setattr(driver, "web_open_and_inspect", fail_inspect)
        monkeypatch.setattr(driver, "run_visual_qa", fail_qa)

        with pytest.raises(RuntimeError, match="inspect failed: mock-android-01"):
            await fleet.web_sync_and_inspect(["mock-android-01", "mock-ios-01"], TARGET_URL)
        with pytest.raises(RuntimeError, match="qa failed: mock-android-01"):
            await fleet.run_visual_qa(["mock-android-01", "mock-ios-01"], TARGET_URL)
        with pytest.raises(RuntimeError, match="inspect failed: mock-android-01"):
            await fleet.collect_inspections_for_audit(
                TARGET_URL, ["mock-android-01", "mock-ios-01"]
            )

        completion_events = [
            e
            for e in _drain_events(events)
            if e["type"] in {"qa_sync_completed", "visual_qa_completed"}
        ]
        assert completion_events == []
    finally:
        fleet.unsubscribe(events)


async def test_collect_inspections_for_audit_reraises_first_failure_across_stale_and_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    stale_serial = "mock-android-01"
    missing_serial = "mock-ios-01"

    await fleet.web_sync_and_inspect([stale_serial], TARGET_URL)
    await fleet.set_scroll(stale_serial, 25)

    async def fail_refresh(serial: str):
        raise RuntimeError(f"stale refresh failed: {serial}")

    async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(f"missing sync failed: {serial}")

    monkeypatch.setattr(fleet, "refresh_stale_inspect_screenshot", fail_refresh)
    monkeypatch.setattr(driver, "web_open_and_inspect", fail_inspect)

    with pytest.raises(RuntimeError, match="stale refresh failed: mock-android-01"):
        await fleet.collect_inspections_for_audit(TARGET_URL, [stale_serial, missing_serial])


async def test_empty_targets_preserve_existing_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    events = fleet.subscribe()

    async def no_devices():
        return []

    monkeypatch.setattr(driver, "list_devices", no_devices)

    try:
        assert await fleet.web_sync_and_inspect(None, TARGET_URL) == []
        assert await fleet.run_visual_qa(None, TARGET_URL) == {}
        assert await fleet.collect_inspections_for_audit(TARGET_URL, None) == ([], {})
    finally:
        fleet.unsubscribe(events)

    all_events = _drain_events(events)
    sync_events = [e for e in all_events if e["type"] == "qa_sync_completed"]
    qa_events = [e for e in all_events if e["type"] == "visual_qa_completed"]
    assert len(sync_events) == 1
    assert sync_events[0]["payload"] == {"url": TARGET_URL, "serials": [], "count": 0}
    assert len(qa_events) == 1
    assert qa_events[0]["payload"] == {"url": TARGET_URL, "issues_by_serial": {}}


async def test_cancelled_error_propagates_cleanly_in_all_parallel_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)

    # 1. web_sync_and_inspect cancellation (even when another serial raises RuntimeError)
    started_sync = asyncio.Event()

    async def slow_or_fail_inspect(serial: str, url: str, clear_cache: bool = False):
        if serial == "mock-android-01":
            raise RuntimeError("boom")
        started_sync.set()
        await asyncio.sleep(10)
        raise AssertionError("should be cancelled")

    monkeypatch.setattr(driver, "web_open_and_inspect", slow_or_fail_inspect)
    task = asyncio.create_task(
        fleet.web_sync_and_inspect(["mock-android-01", "mock-ios-01"], TARGET_URL)
    )
    await started_sync.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 2. run_visual_qa cancellation
    started_qa = asyncio.Event()

    async def slow_or_fail_qa(serial: str, url: str):
        if serial == "mock-android-01":
            raise RuntimeError("boom")
        started_qa.set()
        await asyncio.sleep(10)
        raise AssertionError("should be cancelled")

    monkeypatch.setattr(driver, "run_visual_qa", slow_or_fail_qa)
    task_qa = asyncio.create_task(
        fleet.run_visual_qa(["mock-android-01", "mock-ios-01"], TARGET_URL)
    )
    await started_qa.wait()
    task_qa.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_qa

    # 3. collect_inspections_for_audit cancellation during stale refresh
    driver2 = MockFleetDriver()
    fleet2 = Fleet(driver=driver2, power_driver=driver2)
    await fleet2.web_sync_and_inspect(["mock-android-01", "mock-ios-01"], TARGET_URL)
    await fleet2.set_scroll("mock-android-01", 20)
    await fleet2.set_scroll("mock-ios-01", 20)
    started_refresh = asyncio.Event()

    async def slow_or_fail_refresh(serial: str):
        if serial == "mock-android-01":
            raise RuntimeError("refresh boom")
        started_refresh.set()
        await asyncio.sleep(10)
        return None

    monkeypatch.setattr(fleet2, "refresh_stale_inspect_screenshot", slow_or_fail_refresh)
    task_audit_stale = asyncio.create_task(
        fleet2.collect_inspections_for_audit(TARGET_URL, ["mock-android-01", "mock-ios-01"])
    )
    await started_refresh.wait()
    task_audit_stale.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_audit_stale

    # 4. collect_inspections_for_audit cancellation during missing sync (with another cached)
    driver3 = MockFleetDriver()
    fleet3 = Fleet(driver=driver3, power_driver=driver3)
    await fleet3.web_sync_and_inspect(["mock-android-01"], TARGET_URL)
    started_missing = asyncio.Event()

    async def slow_missing_inspect(serial: str, url: str, clear_cache: bool = False):
        started_missing.set()
        await asyncio.sleep(10)
        raise AssertionError("should be cancelled")

    monkeypatch.setattr(driver3, "web_open_and_inspect", slow_missing_inspect)
    task_audit_missing = asyncio.create_task(
        fleet3.collect_inspections_for_audit(TARGET_URL, ["mock-android-01", "mock-ios-01"])
    )
    await started_missing.wait()
    task_audit_missing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_audit_missing
