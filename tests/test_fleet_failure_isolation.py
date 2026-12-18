"""Unit tests for per-serial failure isolation in Fleet parallel operations."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceStatus
from backend.core.orchestrator import FleetOrchestrator

TARGET_URL = "http://localhost:3000/checkout"
ANDROID_SERIALS = ("mock-android-01", "mock-android-02")
IOS_SERIALS = ("mock-ios-01", "mock-ipad-01")
COMPOSITE_API_TOKEN = "composite-isolation-test-token"
COMPOSITE_AUTH_HEADERS = {"Authorization": f"Bearer {COMPOSITE_API_TOKEN}"}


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


async def test_collect_inspections_for_audit_overlaps_stale_refresh_and_missing_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    stale_serial = "mock-android-01"
    missing_serial = "mock-ios-01"

    await fleet.web_sync_and_inspect([stale_serial], TARGET_URL)
    await fleet.set_scroll(stale_serial, 40)
    assert fleet.is_inspect_screenshot_stale(stale_serial)

    stale_entered = asyncio.Event()
    missing_entered = asyncio.Event()
    original_refresh = fleet.refresh_stale_inspect_screenshot
    original_inspect = driver.web_open_and_inspect

    async def barrier_refresh(serial: str):
        stale_entered.set()
        await asyncio.wait_for(missing_entered.wait(), timeout=0.5)
        return await original_refresh(serial)

    async def barrier_inspect(serial: str, url: str, clear_cache: bool = False):
        missing_entered.set()
        await asyncio.wait_for(stale_entered.wait(), timeout=0.5)
        return await original_inspect(serial, url, clear_cache=clear_cache)

    monkeypatch.setattr(fleet, "refresh_stale_inspect_screenshot", barrier_refresh)
    monkeypatch.setattr(driver, "web_open_and_inspect", barrier_inspect)

    events = fleet.subscribe()
    try:
        devices, inspections = await fleet.collect_inspections_for_audit(
            TARGET_URL, [stale_serial, missing_serial]
        )
    finally:
        fleet.unsubscribe(events)

    assert stale_entered.is_set()
    assert missing_entered.is_set()
    assert [d.serial for d in devices] == [stale_serial, missing_serial]
    assert set(inspections) == {stale_serial, missing_serial}
    assert not fleet.is_inspect_screenshot_stale(stale_serial)
    sync_events = [e for e in _drain_events(events) if e["type"] == "qa_sync_completed"]
    assert len(sync_events) == 1
    assert sync_events[0]["payload"] == {
        "url": TARGET_URL,
        "serials": [missing_serial],
        "count": 1,
    }
    _assert_fleet_locks_empty(fleet)


async def test_collect_inspections_for_audit_prioritizes_stale_error_when_missing_fails_earlier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    stale_serial = "mock-android-01"
    missing_serial = "mock-ios-01"

    await fleet.web_sync_and_inspect([stale_serial], TARGET_URL)
    await fleet.set_scroll(stale_serial, 30)

    missing_failed = asyncio.Event()

    async def fast_fail_inspect(serial: str, url: str, clear_cache: bool = False):
        missing_failed.set()
        raise RuntimeError(f"missing sync failed earlier: {serial}")

    async def slower_fail_refresh(serial: str):
        await asyncio.wait_for(missing_failed.wait(), timeout=0.5)
        raise RuntimeError(f"stale refresh failed later: {serial}")

    monkeypatch.setattr(driver, "web_open_and_inspect", fast_fail_inspect)
    monkeypatch.setattr(fleet, "refresh_stale_inspect_screenshot", slower_fail_refresh)

    with pytest.raises(RuntimeError, match="stale refresh failed later: mock-android-01"):
        await fleet.collect_inspections_for_audit(TARGET_URL, [stale_serial, missing_serial])

    assert missing_failed.is_set()
    _assert_fleet_locks_empty(fleet)


async def test_collect_inspections_for_audit_demotes_stale_fallbacks_alongside_initial_missing_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    fresh_serial = "mock-android-01"
    none_refresh_serial = "mock-android-02"
    url_mismatch_serial = "mock-ios-01"
    missing_serial = "mock-ipad-01"
    selected = [fresh_serial, none_refresh_serial, url_mismatch_serial, missing_serial]

    await fleet.web_sync_and_inspect(
        [fresh_serial, none_refresh_serial, url_mismatch_serial], TARGET_URL
    )
    await fleet.set_scroll(none_refresh_serial, 40)
    await fleet.set_scroll(url_mismatch_serial, 60)

    async def fake_refresh(serial: str):
        if serial == none_refresh_serial:
            return None
        if serial == url_mismatch_serial:
            cached = fleet.get_cached_inspect(serial)
            assert cached is not None
            return cached.model_copy(update={"url": "http://localhost:3000/other"})
        raise AssertionError(f"Unexpected refresh for {serial}")

    sync_calls: list[tuple[list[str] | None, str]] = []
    original_sync = fleet.web_sync_and_inspect

    async def spy_sync(serials: list[str] | None, url: str, clear_cache: bool = False):
        sync_calls.append((list(serials) if serials is not None else None, url))
        return await original_sync(serials, url, clear_cache=clear_cache)

    monkeypatch.setattr(fleet, "refresh_stale_inspect_screenshot", fake_refresh)
    monkeypatch.setattr(fleet, "web_sync_and_inspect", spy_sync)

    events = fleet.subscribe()
    try:
        devices, inspections = await fleet.collect_inspections_for_audit(TARGET_URL, selected)
    finally:
        fleet.unsubscribe(events)

    assert [d.serial for d in devices] == selected
    assert set(inspections) == set(selected)
    assert all(res.url == TARGET_URL for res in inspections.values())
    assert sync_calls == [
        ([missing_serial], TARGET_URL),
        ([none_refresh_serial, url_mismatch_serial], TARGET_URL),
    ]
    sync_events = [e for e in _drain_events(events) if e["type"] == "qa_sync_completed"]
    assert [e["payload"]["serials"] for e in sync_events] == [
        [missing_serial],
        [none_refresh_serial, url_mismatch_serial],
    ]
    _assert_fleet_locks_empty(fleet)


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


def _make_os_mock_driver(serials: tuple[str, ...]) -> MockFleetDriver:
    """Create a MockFleetDriver scoped exclusively to one OS family's serials."""
    driver = MockFleetDriver()
    allowed = set(serials)
    driver._devices = {s: d for s, d in driver._devices.items() if s in allowed}
    driver._scroll_positions = {s: v for s, v in driver._scroll_positions.items() if s in allowed}
    driver._inputs = {s: v for s, v in driver._inputs.items() if s in allowed}
    driver._tap_history = {s: v for s, v in driver._tap_history.items() if s in allowed}
    driver._swipe_history = {s: v for s, v in driver._swipe_history.items() if s in allowed}
    driver._soft_keyboard_visible = {
        s: v for s, v in driver._soft_keyboard_visible.items() if s in allowed
    }
    return driver


def _make_composite_fleet() -> (
    tuple[MockFleetDriver, MockFleetDriver, CompositeDeviceDriver, Fleet]
):
    """Wrap separate Android and iOS child drivers inside CompositeDeviceDriver and Fleet."""
    android_driver = _make_os_mock_driver(ANDROID_SERIALS)
    ios_driver = _make_os_mock_driver(IOS_SERIALS)
    composite = CompositeDeviceDriver([android_driver, ios_driver])
    fleet = Fleet(driver=composite, power_driver=None)
    return android_driver, ios_driver, composite, fleet


def _make_composite_app(
    tmp_path: Path,
) -> tuple[MockFleetDriver, MockFleetDriver, Fleet, FleetOrchestrator, FastAPI, TestClient]:
    """Create a FastAPI TestClient wired to a composite-backed app.state.runtime."""
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()
    orchestrator = FleetOrchestrator(fleet=fleet)
    app = create_app(
        driver_mode="mock",
        api_token=COMPOSITE_API_TOKEN,
        output_dir=tmp_path,
    )
    app.state.runtime.fleet = fleet
    app.state.runtime.orchestrator = orchestrator
    return android_driver, ios_driver, fleet, orchestrator, app, TestClient(app)


def _assert_fleet_locks_empty(fleet: Fleet) -> None:
    assert fleet._locks == {}
    assert fleet._lock_states == {}
    assert fleet._lock_waiters == {}


def _assert_orchestrator_locks_empty(orchestrator: FleetOrchestrator) -> None:
    _assert_fleet_locks_empty(orchestrator.fleet)
    assert orchestrator._serial_locks == {}
    assert orchestrator._serial_lock_waiters == {}


def _select_os_pair(
    failing_os: str,
    android_driver: MockFleetDriver,
    ios_driver: MockFleetDriver,
) -> tuple[MockFleetDriver, str, str, str]:
    """Return (failing_driver, failing_serial, healthy_serial, error_msg) for an OS outage."""
    if failing_os == "ios":
        return ios_driver, "mock-ios-01", "mock-android-01", "ios webkit bridge offline"
    return android_driver, "mock-android-01", "mock-ios-01", "adb transport offline"


@pytest.mark.parametrize("failing_os", ["ios", "android"])
async def test_composite_web_sync_and_inspect_isolates_single_os_failure(
    failing_os: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )

    async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "web_open_and_inspect", fail_inspect)

    events = fleet.subscribe()
    try:
        with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
            results = await fleet.web_sync_and_inspect(
                ["mock-android-01", "mock-ios-01"], TARGET_URL
            )
    finally:
        fleet.unsubscribe(events)

    assert [r.serial for r in results] == [healthy_serial]
    assert any(
        failing_serial in rec.getMessage() and err_msg in rec.getMessage()
        for rec in caplog.records
    )

    sync_events = [e for e in _drain_events(events) if e["type"] == "qa_sync_completed"]
    assert len(sync_events) == 1
    assert sync_events[0]["payload"] == {
        "url": TARGET_URL,
        "serials": [healthy_serial],
        "count": 1,
        "failed_serials": [failing_serial],
        "errors": {failing_serial: err_msg},
    }
    _assert_fleet_locks_empty(fleet)


@pytest.mark.parametrize("failing_os", ["ios", "android"])
async def test_composite_run_visual_qa_isolates_single_os_failure(
    failing_os: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )

    async def fail_qa(serial: str, url: str):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "run_visual_qa", fail_qa)

    events = fleet.subscribe()
    try:
        with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
            mapping = await fleet.run_visual_qa(["mock-android-01", "mock-ios-01"], TARGET_URL)
    finally:
        fleet.unsubscribe(events)

    assert list(mapping.keys()) == [healthy_serial]
    assert any(
        failing_serial in rec.getMessage() and err_msg in rec.getMessage()
        for rec in caplog.records
    )

    qa_events = [e for e in _drain_events(events) if e["type"] == "visual_qa_completed"]
    assert len(qa_events) == 1
    assert qa_events[0]["payload"] == {
        "url": TARGET_URL,
        "issues_by_serial": {healthy_serial: len(mapping[healthy_serial])},
        "failed_serials": [failing_serial],
        "errors": {failing_serial: err_msg},
    }
    _assert_fleet_locks_empty(fleet)


async def test_composite_total_os_failure_reraises_and_releases_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()

    async def fail_android_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(f"android inspect down: {serial}")

    async def fail_ios_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(f"ios inspect down: {serial}")

    async def fail_android_qa(serial: str, url: str):
        raise RuntimeError(f"android qa down: {serial}")

    async def fail_ios_qa(serial: str, url: str):
        raise RuntimeError(f"ios qa down: {serial}")

    monkeypatch.setattr(android_driver, "web_open_and_inspect", fail_android_inspect)
    monkeypatch.setattr(ios_driver, "web_open_and_inspect", fail_ios_inspect)
    monkeypatch.setattr(android_driver, "run_visual_qa", fail_android_qa)
    monkeypatch.setattr(ios_driver, "run_visual_qa", fail_ios_qa)

    events = fleet.subscribe()
    try:
        with pytest.raises(RuntimeError, match="android inspect down: mock-android-01"):
            await fleet.web_sync_and_inspect(["mock-android-01", "mock-ios-01"], TARGET_URL)
        _assert_fleet_locks_empty(fleet)

        with pytest.raises(RuntimeError, match="android qa down: mock-android-01"):
            await fleet.run_visual_qa(["mock-android-01", "mock-ios-01"], TARGET_URL)
        _assert_fleet_locks_empty(fleet)

        with pytest.raises(RuntimeError, match="android inspect down: mock-android-01"):
            await fleet.collect_inspections_for_audit(
                TARGET_URL, ["mock-android-01", "mock-ios-01"]
            )
        _assert_fleet_locks_empty(fleet)
    finally:
        fleet.unsubscribe(events)

    completion_events = [
        e
        for e in _drain_events(events)
        if e["type"] in {"qa_sync_completed", "visual_qa_completed"}
    ]
    assert completion_events == []


@pytest.mark.parametrize("failing_os", ["ios", "android"])
async def test_composite_collect_inspections_for_audit_isolates_stale_refresh_failure(
    failing_os: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )
    selected = ["mock-android-01", "mock-ios-01"]

    await fleet.web_sync_and_inspect(selected, TARGET_URL)
    await fleet.set_scroll("mock-android-01", 30)
    await fleet.set_scroll("mock-ios-01", 45)
    assert fleet.is_inspect_screenshot_stale("mock-android-01")
    assert fleet.is_inspect_screenshot_stale("mock-ios-01")

    async def fail_screenshot(serial: str) -> bytes:
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "take_screenshot", fail_screenshot)

    with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
        devices, inspections = await fleet.collect_inspections_for_audit(TARGET_URL, selected)

    assert [d.serial for d in devices] == selected
    assert list(inspections.keys()) == [healthy_serial]
    assert failing_serial not in inspections
    assert not fleet.is_inspect_screenshot_stale(healthy_serial)
    assert any(
        failing_serial in rec.getMessage() and err_msg in rec.getMessage()
        for rec in caplog.records
    )
    _assert_fleet_locks_empty(fleet)


@pytest.mark.parametrize("failing_os", ["ios", "android"])
async def test_composite_collect_inspections_for_audit_isolates_missing_sync_failure(
    failing_os: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )
    selected = ["mock-android-01", "mock-ios-01"]

    async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "web_open_and_inspect", fail_inspect)

    # Case 1: Both OS devices missing from cache; healthy OS syncs, failing OS isolated
    devices, inspections = await fleet.collect_inspections_for_audit(TARGET_URL, selected)
    assert [d.serial for d in devices] == selected
    assert list(inspections.keys()) == [healthy_serial]
    _assert_fleet_locks_empty(fleet)

    # Case 2: Healthy OS already cached while failing OS is still missing
    events = fleet.subscribe()
    try:
        devices2, inspections2 = await fleet.collect_inspections_for_audit(TARGET_URL, selected)
    finally:
        fleet.unsubscribe(events)

    assert [d.serial for d in devices2] == selected
    assert list(inspections2.keys()) == [healthy_serial]
    sync_events = [e for e in _drain_events(events) if e["type"] == "qa_sync_completed"]
    assert sync_events == []
    _assert_fleet_locks_empty(fleet)


async def test_composite_fleet_session_lock_cleanup_on_runtime_key_and_list_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()

    # 1. Per-device RuntimeError inside Fleet.session() on Android and iOS child drivers
    async def fail_android_shot(serial: str) -> bytes:
        raise RuntimeError("adb screencap error")

    async def fail_ios_shot(serial: str) -> bytes:
        raise RuntimeError("webkit screenshot error")

    monkeypatch.setattr(android_driver, "take_screenshot", fail_android_shot)
    monkeypatch.setattr(ios_driver, "take_screenshot", fail_ios_shot)

    with pytest.raises(RuntimeError, match="adb screencap error"):
        async with fleet.session("mock-android-01", "test_android_err") as sess:
            await sess.take_screenshot()
    _assert_fleet_locks_empty(fleet)

    with pytest.raises(RuntimeError, match="webkit screenshot error"):
        async with fleet.session("mock-ios-01", "test_ios_err") as sess:
            await sess.take_screenshot()
    _assert_fleet_locks_empty(fleet)

    # 2. KeyError before lock allocation (unknown serial) and mid-session (device dropped)
    with pytest.raises(KeyError, match="Device not found: unknown-composite-99"):
        async with fleet.session("unknown-composite-99", "test_unknown"):
            pass
    _assert_fleet_locks_empty(fleet)

    async def drop_mid_session(serial: str) -> bytes:
        raise KeyError(f"device vanished: {serial}")

    monkeypatch.setattr(ios_driver, "take_screenshot", drop_mid_session)
    with pytest.raises(KeyError, match="device vanished: mock-ios-01"):
        async with fleet.session("mock-ios-01", "test_mid_drop") as sess:
            await sess.take_screenshot()
    _assert_fleet_locks_empty(fleet)

    # 3. Child list_devices() failure on cold composite drivers (iOS, Android, or both fail)
    for failing_os in ("ios", "android"):
        cold_android, cold_ios, _cold_comp, cold_fleet = _make_composite_fleet()
        failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
            failing_os, cold_android, cold_ios
        )

        async def fail_list(msg: str = err_msg):
            raise RuntimeError(msg)

        monkeypatch.setattr(failing_driver, "list_devices", fail_list)

        with pytest.raises(KeyError, match=f"Device not found: {failing_serial}"):
            async with cold_fleet.session(failing_serial, "cold_fail_os"):
                pass
        _assert_fleet_locks_empty(cold_fleet)

        async with cold_fleet.session(healthy_serial, "cold_healthy_os") as sess:
            shot = await sess.take_screenshot()
            assert shot.startswith(b"\x89PNG")
        _assert_fleet_locks_empty(cold_fleet)

    # Both child drivers fail list_devices()
    dead_android, dead_ios, _dead_comp, dead_fleet = _make_composite_fleet()

    async def fail_list_both():
        raise RuntimeError("all bridges offline")

    monkeypatch.setattr(dead_android, "list_devices", fail_list_both)
    monkeypatch.setattr(dead_ios, "list_devices", fail_list_both)

    with pytest.raises(KeyError, match="Device not found: mock-android-01"):
        async with dead_fleet.session("mock-android-01", "all_down"):
            pass
    _assert_fleet_locks_empty(dead_fleet)


@pytest.mark.parametrize("failing_os", ["ios", "android"])
async def test_composite_orchestrator_dispatch_isolates_single_os_failure(
    failing_os: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()
    orchestrator = FleetOrchestrator(fleet=fleet)
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )

    async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "web_open_and_inspect", fail_inspect)

    jobs = await orchestrator.dispatch(
        instruction="Verify mixed-OS checkout",
        assignments={
            "mock-android-01": "Verify Android checkout",
            "mock-ios-01": "Verify iOS checkout",
        },
        target_url=TARGET_URL,
        wait=True,
    )
    jobs_by_serial = {job.serial: job for job in jobs}
    assert set(jobs_by_serial.keys()) == {"mock-android-01", "mock-ios-01"}

    failed_job = jobs_by_serial[failing_serial]
    healthy_job = jobs_by_serial[healthy_serial]

    assert failed_job.status == "failed"
    assert any(err_msg in line for line in failed_job.logs)
    assert healthy_job.status == "completed"
    assert healthy_job.progress == 100

    failing_dev = await fleet.get_device(failing_serial)
    healthy_dev = await fleet.get_device(healthy_serial)
    assert failing_dev.status == DeviceStatus.ERROR
    assert healthy_dev.status == DeviceStatus.IDLE
    assert failing_dev.active_job is None
    assert healthy_dev.active_job is None
    _assert_orchestrator_locks_empty(orchestrator)


async def test_composite_orchestrator_dispatch_total_os_failure_cleans_up_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    android_driver, ios_driver, _composite, fleet = _make_composite_fleet()
    orchestrator = FleetOrchestrator(fleet=fleet)

    async def fail_android(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError("adb bridge lost")

    async def fail_ios(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError("ios webkit lost")

    monkeypatch.setattr(android_driver, "web_open_and_inspect", fail_android)
    monkeypatch.setattr(ios_driver, "web_open_and_inspect", fail_ios)

    jobs = await orchestrator.dispatch(
        instruction="Verify total outage",
        assignments={
            "mock-android-01": "Verify Android checkout",
            "mock-ios-01": "Verify iOS checkout",
        },
        target_url=TARGET_URL,
        wait=True,
    )
    jobs_by_serial = {job.serial: job for job in jobs}
    assert jobs_by_serial["mock-android-01"].status == "failed"
    assert jobs_by_serial["mock-ios-01"].status == "failed"
    assert fleet.get_status_override("mock-android-01") == DeviceStatus.ERROR
    assert fleet.get_status_override("mock-ios-01") == DeviceStatus.ERROR
    _assert_orchestrator_locks_empty(orchestrator)


@pytest.mark.parametrize("failing_os", ["ios", "android"])
def test_composite_api_qa_sync_partial_success(
    failing_os: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    android_driver, ios_driver, fleet, _orchestrator, _app, client = _make_composite_app(tmp_path)
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )

    async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "web_open_and_inspect", fail_inspect)

    with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
        resp = client.post(
            "/api/qa/sync",
            json={"url": TARGET_URL, "serials": ["mock-android-01", "mock-ios-01"]},
            headers=COMPOSITE_AUTH_HEADERS,
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert [item["serial"] for item in payload] == [healthy_serial]
    assert fleet.get_cached_inspect(healthy_serial) is not None
    assert fleet.get_cached_inspect(failing_serial) is None
    assert any(
        failing_serial in rec.getMessage() and err_msg in rec.getMessage()
        for rec in caplog.records
    )
    _assert_fleet_locks_empty(fleet)


@pytest.mark.parametrize("failing_os", ["ios", "android"])
def test_composite_api_qa_visual_partial_success(
    failing_os: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    android_driver, ios_driver, fleet, _orchestrator, _app, client = _make_composite_app(tmp_path)
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )

    async def fail_qa(serial: str, url: str):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "run_visual_qa", fail_qa)

    with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
        resp = client.post(
            "/api/qa/visual",
            json={"url": TARGET_URL, "serials": ["mock-android-01", "mock-ios-01"]},
            headers=COMPOSITE_AUTH_HEADERS,
        )

    assert resp.status_code == 200
    payload = resp.json()
    assert list(payload.keys()) == [healthy_serial]
    assert failing_serial not in payload
    assert any(
        failing_serial in rec.getMessage() and err_msg in rec.getMessage()
        for rec in caplog.records
    )
    _assert_fleet_locks_empty(fleet)


@pytest.mark.parametrize("failing_os", ["ios", "android"])
def test_composite_api_audit_bundle_partial_success(
    failing_os: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    android_driver, ios_driver, fleet, _orchestrator, _app, client = _make_composite_app(tmp_path)
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )

    async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "web_open_and_inspect", fail_inspect)

    with caplog.at_level(logging.WARNING, logger="backend.core.fleet"):
        resp = client.post(
            "/api/audit-bundle",
            json={
                "url": TARGET_URL,
                "scope": "all",
                "sheet_mode": "single",
                "serials": ["mock-android-01", "mock-ios-01"],
            },
            headers=COMPOSITE_AUTH_HEADERS,
        )

    assert resp.status_code == 200
    body = resp.json()
    bundled_serials = [d["serial"] for d in body["audit_json"]["devices"]]
    assert bundled_serials == [healthy_serial]
    assert failing_serial not in bundled_serials
    assert any(
        failing_serial in rec.getMessage() and err_msg in rec.getMessage()
        for rec in caplog.records
    )
    _assert_fleet_locks_empty(fleet)


@pytest.mark.parametrize("failing_os", ["ios", "android"])
def test_composite_api_fleet_dispatch_partial_failure(
    failing_os: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    android_driver, ios_driver, _fleet, orchestrator, _app, client = _make_composite_app(tmp_path)
    failing_driver, failing_serial, healthy_serial, err_msg = _select_os_pair(
        failing_os, android_driver, ios_driver
    )

    async def fail_inspect(serial: str, url: str, clear_cache: bool = False):
        raise RuntimeError(err_msg)

    monkeypatch.setattr(failing_driver, "web_open_and_inspect", fail_inspect)

    resp = client.post(
        "/api/fleet/dispatch",
        json={
            "instruction": "Verify mixed-OS checkout via API",
            "assignments": {
                "mock-android-01": "Verify Android checkout",
                "mock-ios-01": "Verify iOS checkout",
            },
            "target_url": TARGET_URL,
            "wait": True,
        },
        headers=COMPOSITE_AUTH_HEADERS,
    )

    assert resp.status_code == 200
    jobs_by_serial = {job["serial"]: job for job in resp.json()}
    assert set(jobs_by_serial.keys()) == {"mock-android-01", "mock-ios-01"}
    assert jobs_by_serial[healthy_serial]["status"] == "completed"
    assert jobs_by_serial[failing_serial]["status"] == "failed"
    assert any(err_msg in line for line in jobs_by_serial[failing_serial]["logs"])

    devices_resp = client.get("/api/devices")
    assert devices_resp.status_code == 200
    devices_by_serial = {dev["serial"]: dev for dev in devices_resp.json()}
    assert devices_by_serial[healthy_serial]["status"] == "idle"
    assert devices_by_serial[failing_serial]["status"] == "error"
    _assert_orchestrator_locks_empty(orchestrator)
