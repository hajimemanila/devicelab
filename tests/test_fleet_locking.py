"""Tests for Fleet.session(serial) exclusivity, parallelism, batching, and FLAG_SECURE."""

from __future__ import annotations

import asyncio
import time

import pytest

from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import BBox, DeviceStatus, QaIssue
from backend.core.security import (
    MAX_BATCH_STEPS,
    MAX_BATCH_WAIT_SEC,
    MAX_SERIALS_PER_REQUEST,
)


async def test_same_serial_serialized() -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.05)
    fleet = Fleet(driver=driver, power_driver=driver)
    spans: list[tuple[float, float]] = []

    async def worker(op_name: str) -> None:
        async with fleet.session("mock-android-01", op_name):
            start = time.monotonic()
            await asyncio.sleep(0.08)
            end = time.monotonic()
            spans.append((start, end))

    await asyncio.gather(worker("op-a"), worker("op-b"))
    assert len(spans) == 2
    spans.sort(key=lambda s: s[0])
    assert spans[0][1] <= spans[1][0] + 0.001


async def test_distinct_serials_run_in_parallel() -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.15)
    fleet = Fleet(driver=driver, power_driver=driver)

    t0 = time.monotonic()
    results = await fleet.web_sync_and_inspect(
        ["mock-android-01", "mock-ios-01"],
        "http://localhost:3000/checkout",
    )
    elapsed = time.monotonic() - t0

    assert len(results) == 2
    assert elapsed < 0.25


async def test_batch_actions_single_lock() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)

    out = await fleet.batch_actions(
        "mock-android-01",
        [
            {"action": "open_url", "url": "http://localhost:3000/checkout"},
            {
                "action": "input_text",
                "text": "SAVE20",
                "resource_id": "com.devicelab.app:id/coupon_input",
            },
            {"action": "tap", "text": "Pay Now"},
        ],
        return_ui_tree=True,
    )
    assert out["status"] == "ok"
    assert out["executed"] == 3
    assert len(out["ui_tree"]) >= 4
    assert not fleet.get_lock_state("mock-android-01")["locked"]


async def test_flag_secure_black_screen_triggers_hitl_without_vlm() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)

    inspect_results = await fleet.web_sync_and_inspect(
        ["mock-ios-01"], "http://localhost:3000/secure-pay"
    )
    assert inspect_results[0].black_screen_detected is True
    dev = await fleet.get_device("mock-ios-01")
    assert dev.status == DeviceStatus.HITL_REQUIRED

    qa_map = await fleet.run_visual_qa(["mock-ios-01"], "http://localhost:3000/secure-pay")
    assert qa_map["mock-ios-01"] == []


async def test_unknown_serial_does_not_allocate_locks_or_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    events = fleet.subscribe()
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")

    try:
        with pytest.raises(KeyError):
            await fleet.get_ui_tree("unknown-serial-01")
        with pytest.raises(KeyError):
            await fleet.take_screenshot("unknown-serial-02")
        with pytest.raises(KeyError):
            await fleet.hardware_vbus_cycle("unknown-serial-03", delay_sec=3)
        with pytest.raises(KeyError):
            await fleet.set_charge_limit("unknown-serial-04", enabled=True)

        assert fleet._locks == {}
        assert fleet._lock_states == {}
        assert fleet._lock_waiters == {}
        assert events.empty()

        # Known devices continue to work for hardware power operations
        vbus = await fleet.hardware_vbus_cycle("mock-android-01", delay_sec=3)
        assert vbus["status"] == "ok"
        charge = await fleet.set_charge_limit("mock-android-01", enabled=False)
        assert charge["charging_cutoff_80"] is False
    finally:
        fleet.unsubscribe(events)


async def test_disconnect_mid_session_evicts_idle_lock_and_respects_waiters() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"
    holder_entered = asyncio.Event()
    waiter_queued = asyncio.Event()

    async def holder() -> None:
        async with fleet.session(serial, "op-holder") as sess:
            holder_entered.set()
            await waiter_queued.wait()
            # Simulate device disconnecting mid-session
            driver._devices.pop(serial, None)
            await sess.take_screenshot()

    async def waiter() -> None:
        await holder_entered.wait()
        task = asyncio.create_task(_run_waiter_session())
        # Wait until the waiter has passed get_device() and queued on the per-serial lock
        while fleet._lock_waiters.get(serial, 0) < 2:
            await asyncio.sleep(0.005)
        waiter_queued.set()
        await task

    async def _run_waiter_session() -> None:
        async with fleet.session(serial, "op-waiter") as sess:
            # Lock must still be registered while waiter holds it
            assert serial in fleet._locks
            await sess.take_screenshot()

    results = await asyncio.gather(holder(), waiter(), return_exceptions=True)
    assert isinstance(results[0], KeyError)
    assert isinstance(results[1], KeyError)
    assert serial not in fleet._locks
    assert serial not in fleet._lock_states
    assert serial not in fleet._lock_waiters


class _ScreenshotCountingDriver(MockFleetDriver):
    def __init__(self, simulated_delay_sec: float = 0.0) -> None:
        super().__init__(simulated_delay_sec=simulated_delay_sec)
        self.screenshot_calls = 0
        self.visual_qa_calls = 0

    async def take_screenshot(self, serial: str) -> bytes:
        self.screenshot_calls += 1
        return await super().take_screenshot(serial)

    async def run_visual_qa(self, serial: str, url: str):  # type: ignore[override]
        self.visual_qa_calls += 1
        return await super().run_visual_qa(serial, url)


async def test_visual_qa_reuses_cached_non_black_verdict_without_screenshot() -> None:
    driver = _ScreenshotCountingDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/checkout"

    await fleet.web_sync_and_inspect(["mock-ios-01"], url)
    driver.screenshot_calls = 0
    driver.visual_qa_calls = 0

    qa_map = await fleet.run_visual_qa(["mock-ios-01"], url)
    assert driver.screenshot_calls == 0
    assert driver.visual_qa_calls == 1
    assert len(qa_map["mock-ios-01"]) == 1
    cached = fleet.get_cached_inspect("mock-ios-01")
    assert cached is not None
    assert cached.qa_issues == qa_map["mock-ios-01"]


async def test_visual_qa_fallback_captures_on_miss_mismatch_empty_and_fresh() -> None:
    url_a = "http://localhost:3000/checkout"
    url_b = "http://localhost:3000/pricing"

    # 1. Cache miss (no prior web_sync_and_inspect)
    driver = _ScreenshotCountingDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    await fleet.run_visual_qa(["mock-ios-01"], url_a)
    assert driver.screenshot_calls == 1

    # 2. URL mismatch
    await fleet.web_sync_and_inspect(["mock-ios-01"], url_a)
    driver.screenshot_calls = 0
    await fleet.run_visual_qa(["mock-ios-01"], url_b)
    assert driver.screenshot_calls == 1

    # 3. Empty cached.screenshot_b64
    await fleet.web_sync_and_inspect(["mock-ios-01"], url_a)
    cached = fleet.get_cached_inspect("mock-ios-01")
    assert cached is not None
    cached.screenshot_b64 = ""
    driver.screenshot_calls = 0
    await fleet.run_visual_qa(["mock-ios-01"], url_a)
    assert driver.screenshot_calls == 1

    # 4. Explicit fresh=True via Fleet.run_visual_qa and DeviceSession.run_visual_qa
    await fleet.web_sync_and_inspect(["mock-ios-01"], url_a)
    driver.screenshot_calls = 0
    await fleet.run_visual_qa(["mock-ios-01"], url_a, fresh=True)
    assert driver.screenshot_calls == 1

    driver.screenshot_calls = 0
    async with fleet.session("mock-ios-01", "fresh_qa") as sess:
        await sess.run_visual_qa(url_a, fresh=True)
    assert driver.screenshot_calls == 1


async def test_visual_qa_fresh_true_still_triggers_hitl_on_black_screen() -> None:
    driver = _ScreenshotCountingDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    url = "http://localhost:3000/secure-pay"

    await fleet.web_sync_and_inspect(["mock-ios-01"], url)
    cached = fleet.get_cached_inspect("mock-ios-01")
    assert cached is not None
    cached.black_screen_detected = False
    cached.qa_issues = [
        QaIssue(
            id="stale-issue",
            label="QA-99",
            title="Stale cached issue",
            selector="#checkout",
            bbox=BBox(left=0.0, top=0.0, width=10.0, height=10.0),
        )
    ]
    driver.screenshot_calls = 0
    driver.visual_qa_calls = 0

    qa_map = await fleet.run_visual_qa(["mock-ios-01"], url, fresh=True)
    assert qa_map["mock-ios-01"] == []
    assert driver.screenshot_calls == 1
    assert driver.visual_qa_calls == 0
    assert cached.black_screen_detected is True
    assert cached.qa_issues == []
    dev = await fleet.get_device("mock-ios-01")
    assert dev.status == DeviceStatus.HITL_REQUIRED


async def test_resolve_serials_deduplicates_preserves_order_and_enforces_bound() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)

    # Order-preserving deduplication
    resolved = await fleet.resolve_serials(
        ["mock-ios-01", "mock-android-01", "mock-ios-01", "mock-android-02", "mock-android-01"]
    )
    assert resolved == ["mock-ios-01", "mock-android-01", "mock-android-02"]

    # None resolves all connected devices
    all_serials = await fleet.resolve_serials(None)
    assert len(all_serials) == 4

    # Raw length at exact cap succeeds (even with duplicates)
    at_limit = await fleet.resolve_serials(["mock-android-01"] * MAX_SERIALS_PER_REQUEST)
    assert at_limit == ["mock-android-01"]

    # Raw length exceeding cap fails before deduplication or lock acquisition
    with pytest.raises(ValueError, match="Too many serials"):
        await fleet.resolve_serials(["mock-android-01"] * (MAX_SERIALS_PER_REQUEST + 1))
    assert fleet._locks == {}

    # web_sync_and_inspect with duplicates executes once per unique device
    results = await fleet.web_sync_and_inspect(
        ["mock-android-01"] * 5, "http://localhost:3000/checkout"
    )
    assert [r.serial for r in results] == ["mock-android-01"]


async def test_batch_actions_enforces_step_and_wait_limits_before_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)

    session_entered = False
    original_session = fleet.session

    def _guarded_session(serial: str, operation: str = "op"):
        nonlocal session_entered
        session_entered = True
        return original_session(serial, operation)

    monkeypatch.setattr(fleet, "session", _guarded_session)

    # Exceeding MAX_BATCH_STEPS fails before acquiring session lock
    with pytest.raises(ValueError, match="Too many batch steps"):
        await fleet.batch_actions(
            "mock-android-01",
            [{"action": "wait", "seconds": 0.0}] * (MAX_BATCH_STEPS + 1),
            return_ui_tree=False,
        )
    assert session_entered is False
    assert fleet._locks == {}

    # Exceeding MAX_BATCH_WAIT_SEC cumulatively fails before acquiring session lock
    with pytest.raises(ValueError, match="Total wait duration"):
        await fleet.batch_actions(
            "mock-android-01",
            [{"action": "wait", "seconds": 10.0}] * 4,
            return_ui_tree=False,
        )
    assert session_entered is False
    assert fleet._locks == {}

    # Negative and non-finite wait durations fail before acquiring session lock
    for bad_sec in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="Invalid wait duration"):
            await fleet.batch_actions(
                "mock-android-01",
                [{"action": "wait", "seconds": bad_sec}],
                return_ui_tree=False,
            )
    assert session_entered is False
    assert fleet._locks == {}

    # Valid batch at exact MAX_BATCH_STEPS cap with 0s wait succeeds
    out = await fleet.batch_actions(
        "mock-android-01",
        [{"action": "wait", "seconds": 0.0}] * MAX_BATCH_STEPS,
        return_ui_tree=False,
    )
    assert session_entered is True
    assert out["status"] == "ok"
    assert out["executed"] == MAX_BATCH_STEPS
    assert MAX_BATCH_WAIT_SEC == 30.0
