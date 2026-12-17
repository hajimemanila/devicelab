"""Tests for Fleet.session(serial) exclusivity, parallelism, batching, and FLAG_SECURE."""

from __future__ import annotations

import asyncio
import time

import pytest

from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import MAX_BATCH_STEP_WAIT_SEC, Fleet
from backend.core.models import ActionStep, BBox, DeviceStatus, QaIssue
from backend.core.orchestrator import FleetOrchestrator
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


async def test_distinct_serials_run_in_parallel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=driver, power_driver=driver)
    overlap_barrier = asyncio.Barrier(2)
    entered_serials: list[str] = []
    original_web_open = driver.web_open_and_inspect

    async def _barrier_web_open(serial: str, url: str, clear_cache: bool = False):
        entered_serials.append(serial)
        # Both serials must enter concurrently before either can proceed.
        await asyncio.wait_for(overlap_barrier.wait(), timeout=2.0)
        return await original_web_open(serial, url, clear_cache=clear_cache)

    monkeypatch.setattr(driver, "web_open_and_inspect", _barrier_web_open)

    results = await fleet.web_sync_and_inspect(
        ["mock-android-01", "mock-ios-01"],
        "http://localhost:3000/checkout",
    )

    assert len(results) == 2
    assert set(entered_serials) == {"mock-android-01", "mock-ios-01"}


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


async def test_session_exit_evicts_idle_lock_on_normal_and_runtime_error_exit() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    async with fleet.session(serial, "op-normal"):
        assert serial in fleet._locks
        assert serial in fleet._lock_states
        assert fleet.get_lock_state(serial)["locked"] is True

    assert serial not in fleet._locks
    assert serial not in fleet._lock_states
    assert serial not in fleet._lock_waiters
    assert fleet.get_lock_state(serial) == {
        "serial": serial,
        "locked": False,
        "holder_op": None,
        "acquired_at": None,
    }

    with pytest.raises(RuntimeError, match="boom"):
        async with fleet.session(serial, "op-runtime-error"):
            assert serial in fleet._locks
            raise RuntimeError("boom")

    assert serial not in fleet._locks
    assert serial not in fleet._lock_states
    assert serial not in fleet._lock_waiters


async def test_holder_keyerror_with_cancelled_waiter_evicts_idle_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"
    holder_entered = asyncio.Event()
    waiter_queued = asyncio.Event()
    waiter_task: asyncio.Task[None] | None = None
    original_broadcast = fleet.broadcast

    async def _cancel_waiter_on_release(event_type: str, payload: dict[str, object]) -> None:
        if (
            event_type == "lock_changed"
            and payload.get("locked") is False
            and waiter_task is not None
        ):
            # Holder saw remaining waiter > 0 so lock stayed registered; now cancel waiter.
            assert serial in fleet._locks
            waiter_task.cancel()
        await original_broadcast(event_type, payload)

    monkeypatch.setattr(fleet, "broadcast", _cancel_waiter_on_release)

    async def holder() -> None:
        async with fleet.session(serial, "op-holder") as sess:
            holder_entered.set()
            await waiter_queued.wait()
            driver._devices.pop(serial, None)
            await sess.take_screenshot()

    async def _run_waiter_session() -> None:
        async with fleet.session(serial, "op-waiter"):
            pytest.fail("cancelled waiter should not enter session body")

    async def waiter() -> None:
        nonlocal waiter_task
        await holder_entered.wait()
        waiter_task = asyncio.create_task(_run_waiter_session())
        while fleet._lock_waiters.get(serial, 0) < 2:
            await asyncio.sleep(0.005)
        waiter_queued.set()
        await waiter_task

    results = await asyncio.gather(holder(), waiter(), return_exceptions=True)
    assert isinstance(results[0], KeyError)
    assert isinstance(results[1], asyncio.CancelledError)
    assert fleet._locks == {}
    assert fleet._lock_states == {}
    assert fleet._lock_waiters == {}


async def test_multi_device_session_churn_evicts_all_idle_locks() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serials = await fleet.resolve_serials(None)
    assert len(serials) == 4

    async def churn(serial: str, rounds: int) -> None:
        for idx in range(rounds):
            async with fleet.session(serial, f"op-{idx}") as sess:
                await sess.get_ui_tree()

    await asyncio.gather(*(churn(serial, 3) for serial in serials))
    await fleet.web_sync_and_inspect(serials, "http://localhost:3000/checkout")

    assert fleet._locks == {}
    assert fleet._lock_states == {}
    assert fleet._lock_waiters == {}


async def test_session_handoff_broadcasts_unlocked_snapshot_and_evicts_on_broadcast_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"
    events = fleet.subscribe()
    holder_entered = asyncio.Event()
    waiter_queued = asyncio.Event()
    original_broadcast = fleet.broadcast

    async def _yielding_broadcast(event_type: str, payload: dict[str, object]) -> None:
        if event_type == "lock_changed" and payload.get("locked") is False:
            # Yield so the queued waiter acquires the lock and mutates _lock_states first.
            await asyncio.sleep(0)
        await original_broadcast(event_type, payload)

    monkeypatch.setattr(fleet, "broadcast", _yielding_broadcast)

    try:
        async def holder() -> None:
            async with fleet.session(serial, "op-holder"):
                holder_entered.set()
                await waiter_queued.wait()

        async def _run_waiter_session() -> None:
            async with fleet.session(serial, "op-waiter"):
                assert fleet.get_lock_state(serial)["holder_op"] == "op-waiter"

        async def waiter() -> None:
            await holder_entered.wait()
            task = asyncio.create_task(_run_waiter_session())
            while fleet._lock_waiters.get(serial, 0) < 2:
                await asyncio.sleep(0.005)
            waiter_queued.set()
            await task

        await asyncio.gather(holder(), waiter())

        lock_events: list[dict[str, object]] = []
        while not events.empty():
            msg = events.get_nowait()
            if msg["type"] == "lock_changed":
                lock_events.append(msg["payload"])

        locked_events = [p for p in lock_events if p["locked"] is True]
        unlocked_events = [p for p in lock_events if p["locked"] is False]
        assert {p["holder_op"] for p in locked_events} == {"op-holder", "op-waiter"}
        assert len(unlocked_events) == 2
        for payload in unlocked_events:
            assert payload == {
                "serial": serial,
                "locked": False,
                "holder_op": None,
                "acquired_at": None,
            }
        assert fleet._locks == {}
        assert fleet._lock_states == {}
        assert fleet._lock_waiters == {}

        async def _failing_release_broadcast(
            event_type: str, payload: dict[str, object]
        ) -> None:
            if event_type == "lock_changed" and payload.get("locked") is False:
                raise RuntimeError("broadcast failed")
            await original_broadcast(event_type, payload)

        monkeypatch.setattr(fleet, "broadcast", _failing_release_broadcast)
        with pytest.raises(RuntimeError, match="broadcast failed"):
            async with fleet.session(serial, "op-broadcast-fail"):
                pass

        assert fleet._locks == {}
        assert fleet._lock_states == {}
        assert fleet._lock_waiters == {}
    finally:
        fleet.unsubscribe(events)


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


async def test_single_device_methods_validate_inputs_before_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    session_entered = False
    original_session = fleet.session

    def _guarded_session(target_serial: str, operation: str = "op"):
        nonlocal session_entered
        session_entered = True
        return original_session(target_serial, operation)

    monkeypatch.setattr(fleet, "session", _guarded_session)

    # get_ui_tree: invalid serial and invalid XPaths
    with pytest.raises(ValueError):
        await fleet.get_ui_tree("../bad")
    for bad_xpath in ("/hierarchy/node", "..//node", "a//b//c//d", "node\n"):
        with pytest.raises(ValueError):
            await fleet.get_ui_tree(serial, xpath=bad_xpath)

    # tap_coordinates: out-of-bounds, NaN/inf, bool, invalid serial
    with pytest.raises(ValueError):
        await fleet.tap_coordinates("../bad", 50.0, 50.0)
    for bad_coord in (-0.1, 100.1, float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            await fleet.tap_coordinates(serial, bad_coord, 50.0)
        with pytest.raises(ValueError):
            await fleet.tap_coordinates(serial, 50.0, bad_coord)

    # swipe: out-of-bounds coordinates, non-finite, bool, and duration_ms bounds
    with pytest.raises(ValueError):
        await fleet.swipe("../bad", 10.0, 20.0, 30.0, 40.0)
    for bad_coord in (-1.0, 100.5, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            await fleet.swipe(serial, bad_coord, 20.0, 30.0, 40.0)
        with pytest.raises(ValueError):
            await fleet.swipe(serial, 10.0, 20.0, 30.0, bad_coord)
    for bad_duration in (49, 3001, True, False, 250.5):
        with pytest.raises(ValueError):
            await fleet.swipe(serial, 10.0, 20.0, 30.0, 40.0, duration_ms=bad_duration)  # type: ignore[arg-type]

    # keyevent: invalid serial, invalid keycode, bool
    with pytest.raises(ValueError):
        await fleet.keyevent("../bad", "KEYCODE_HOME")
    for bad_key in ("", "KEYCODE_HOME; id", "bad key", True, False):
        with pytest.raises(ValueError):
            await fleet.keyevent(serial, bad_key)  # type: ignore[arg-type]

    # perform_action: invalid serial, empty/whitespace action
    with pytest.raises(ValueError):
        await fleet.perform_action("../bad", "back")
    for bad_action in ("", "   ", "\t\n"):
        with pytest.raises(ValueError):
            await fleet.perform_action(serial, bad_action)

    # set_scroll: invalid serial, out-of-bounds, bool, float
    with pytest.raises(ValueError):
        await fleet.set_scroll("../bad", 50)
    for bad_pct in (-1, 101, True, False, 50.5):
        with pytest.raises(ValueError):
            await fleet.set_scroll(serial, bad_pct)  # type: ignore[arg-type]

    # hardware_vbus_cycle: write gate and missing power_driver checks stay ahead of session
    monkeypatch.delenv("DEVICELAB_ALLOW_WRITE", raising=False)
    with pytest.raises(PermissionError):
        await fleet.hardware_vbus_cycle(serial, delay_sec=99)

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    fleet_no_power = Fleet(driver=driver, power_driver=None)
    with pytest.raises(RuntimeError):
        await fleet_no_power.hardware_vbus_cycle(serial, delay_sec=99)

    with pytest.raises(ValueError):
        await fleet.hardware_vbus_cycle("../bad", delay_sec=3)
    for bad_delay in (2, 11, True, False, 3.5):
        with pytest.raises(ValueError):
            await fleet.hardware_vbus_cycle(serial, delay_sec=bad_delay)  # type: ignore[arg-type]

    assert session_entered is False
    assert fleet._locks == {}

    # Valid boundary values succeed
    nodes = await fleet.get_ui_tree(serial, xpath=".//node")
    assert len(nodes) >= 1
    assert session_entered is True

    tap_res = await fleet.tap_coordinates(serial, 0.0, 100.0)
    assert tap_res["status"] == "ok"

    swipe_min = await fleet.swipe(serial, 0.0, 100.0, 100.0, 0.0, duration_ms=50)
    assert swipe_min["duration_ms"] == 50
    swipe_max = await fleet.swipe(serial, 0.0, 0.0, 100.0, 100.0, duration_ms=3000)
    assert swipe_max["duration_ms"] == 3000

    key_str = await fleet.keyevent(serial, "KEYCODE_HOME")
    assert key_str["status"] == "ok"
    key_int = await fleet.keyevent(serial, 4)
    assert key_int["status"] == "ok"

    action_res = await fleet.perform_action(serial, "  swipe_prev  ")
    assert action_res["status"] == "ok"

    scroll_min = await fleet.set_scroll(serial, 0)
    assert scroll_min["scroll_percent"] == 0
    scroll_max = await fleet.set_scroll(serial, 100)
    assert scroll_max["scroll_percent"] == 100

    vbus_min = await fleet.hardware_vbus_cycle(serial, delay_sec=3)
    assert vbus_min["status"] == "ok"
    vbus_max = await fleet.hardware_vbus_cycle(serial, delay_sec=10)
    assert vbus_max["status"] == "ok"


async def test_batch_actions_validates_serial_open_url_and_scroll_before_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    session_entered = False
    original_session = fleet.session

    def _guarded_session(target_serial: str, operation: str = "op"):
        nonlocal session_entered
        session_entered = True
        return original_session(target_serial, operation)

    monkeypatch.setattr(fleet, "session", _guarded_session)

    # Invalid serial rejected before session
    with pytest.raises(ValueError):
        await fleet.batch_actions("../bad", [{"action": "wait", "seconds": 0.0}])

    # Invalid open_url in a later step fails before running earlier steps or acquiring session
    for bad_url_step in (
        {"action": "open_url"},
        {"action": "open_url", "url": ""},
        {"action": "open_url", "url": "javascript:alert(1)"},
        {"action": "open_url", "url": "file:///etc/passwd"},
    ):
        with pytest.raises(ValueError):
            await fleet.batch_actions(
                serial,
                [
                    {"action": "tap", "text": "Pay Now"},
                    bad_url_step,
                ],
                return_ui_tree=False,
            )

    # Invalid scroll percent in a later step fails before running earlier steps or acquiring session
    for bad_pct in (-1, 101, True, False):
        with pytest.raises(ValueError):
            await fleet.batch_actions(
                serial,
                [
                    {"action": "tap", "text": "Pay Now"},
                    {"action": "scroll", "percent": bad_pct},
                ],
                return_ui_tree=False,
            )

    assert session_entered is False
    assert fleet._locks == {}
    assert driver._tap_history[serial] == []

    # Valid boundary steps succeed
    out = await fleet.batch_actions(
        serial,
        [
            {"action": "open_url", "url": "http://localhost:3000/checkout"},
            {"action": "scroll", "percent": 0},
            {"action": "scroll", "percent": 100},
        ],
        return_ui_tree=False,
    )
    assert session_entered is True
    assert out["status"] == "ok"
    assert out["executed"] == 3


async def test_orchestrator_dispatch_and_cancel_validate_before_mutating_state() -> None:
    driver = MockFleetDriver(simulated_delay_sec=0.3)
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)

    jobs = await orchestrator.dispatch(
        "checkout",
        assignments={"mock-android-01": "Check checkout flow"},
        target_url="http://localhost:3000/checkout",
        wait=False,
    )
    assert len(jobs) == 1
    active_job_id = jobs[0].job_id
    active_task = orchestrator._tasks["mock-android-01"]
    await asyncio.sleep(0.02)
    assert not active_task.done()

    try:
        # Invalid target_url must fail before cancelling active tasks or mutating _jobs
        for bad_url in ("file:///etc/passwd", "javascript:alert(1)", "not-a-url"):
            with pytest.raises(ValueError):
                await orchestrator.dispatch(
                    "checkout",
                    assignments={"mock-android-01": "Replace job"},
                    target_url=bad_url,
                    wait=False,
                )
            assert not active_task.done()
            assert orchestrator._jobs["mock-android-01"].job_id == active_job_id

        # Invalid assignment serials or too many serials must fail before cancelling active tasks
        with pytest.raises(ValueError):
            await orchestrator.dispatch(
                "checkout",
                assignments={"mock-android-01": "Valid", "../bad": "Invalid"},
                target_url="http://localhost:3000/checkout",
                wait=False,
            )
        assert not active_task.done()
        assert orchestrator._jobs["mock-android-01"].job_id == active_job_id

        too_many_assignments = {
            f"mock-dev-{idx}": "Check" for idx in range(MAX_SERIALS_PER_REQUEST + 1)
        }
        with pytest.raises(ValueError, match="Too many serials"):
            await orchestrator.dispatch(
                "checkout",
                assignments=too_many_assignments,
                target_url="http://localhost:3000/checkout",
                wait=False,
            )
        assert not active_task.done()
        assert orchestrator._jobs["mock-android-01"].job_id == active_job_id

        # cancel rejects invalid serials without touching active tasks
        with pytest.raises(ValueError):
            await orchestrator.cancel("../bad")
        assert not active_task.done()
    finally:
        cancelled = await orchestrator.cancel("mock-android-01")
        assert cancelled is not None
        assert cancelled.status == "cancelled"

    # Empty instruction is allowed when explicit valid assignments are passed
    fast_orchestrator = FleetOrchestrator(Fleet(driver=MockFleetDriver(), power_driver=driver))
    explicit_jobs = await fast_orchestrator.dispatch(
        "",
        assignments={"mock-android-01": "Verify checkout"},
        target_url="http://localhost:3000/checkout",
        wait=True,
    )
    assert len(explicit_jobs) == 1
    assert explicit_jobs[0].serial == "mock-android-01"
    assert explicit_jobs[0].status == "completed"


async def test_batch_scroll_syncs_state_and_refreshes_stale_audit_screenshot() -> None:
    driver = _ScreenshotCountingDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"
    url = "http://localhost:3000/checkout"

    # Scrolling without a cached inspection updates _scroll_positions without marking stale
    out_uncached = await fleet.batch_actions(
        serial,
        [{"action": "scroll", "percent": 35}],
        return_ui_tree=False,
    )
    assert out_uncached["status"] == "ok"
    assert fleet.get_scroll_percent(serial) == 35
    assert fleet.get_cached_inspect(serial) is None
    assert fleet.is_inspect_screenshot_stale(serial) is False

    # Populate cached inspection, then scroll via batch_actions
    await fleet.web_sync_and_inspect([serial], url)
    cached = fleet.get_cached_inspect(serial)
    assert cached is not None
    assert fleet.is_inspect_screenshot_stale(serial) is False
    driver.screenshot_calls = 0

    out_scrolled = await fleet.batch_actions(
        serial,
        [{"action": "scroll", "percent": 70}],
        return_ui_tree=False,
    )
    assert out_scrolled["results"][0]["result"]["scroll_percent"] == 70
    assert fleet.get_scroll_percent(serial) == 70
    assert cached.scroll_percent == 70
    assert fleet.is_inspect_screenshot_stale(serial) is True

    # collect_inspections_for_audit refreshes the stale screenshot and clears the stale flag
    _, inspections = await fleet.collect_inspections_for_audit(url, [serial])
    assert driver.screenshot_calls == 1
    assert inspections[serial].scroll_percent == 70
    assert fleet.is_inspect_screenshot_stale(serial) is False

    # scroll followed by open_url or reload clears the stale flag via set_cached_inspect
    await fleet.batch_actions(
        serial,
        [
            {"action": "scroll", "percent": 40},
            {"action": "open_url", "url": url},
        ],
        return_ui_tree=False,
    )
    assert fleet.get_scroll_percent(serial) == 40
    assert fleet.is_inspect_screenshot_stale(serial) is False

    await fleet.batch_actions(
        serial,
        [
            {"action": "scroll", "percent": 80},
            {"action": "reload"},
        ],
        return_ui_tree=False,
    )
    assert fleet.get_scroll_percent(serial) == 80
    assert fleet.is_inspect_screenshot_stale(serial) is False


async def test_batch_actions_rejects_invalid_waits_before_session_and_reports_exact_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    session_entered = False
    original_session = fleet.session

    def _guarded_session(target_serial: str, operation: str = "op"):
        nonlocal session_entered
        session_entered = True
        return original_session(target_serial, operation)

    monkeypatch.setattr(fleet, "session", _guarded_session)

    # Boolean, negative, non-finite, and > MAX_BATCH_STEP_WAIT_SEC waits fail before locking
    invalid_waits: list[ActionStep | dict[str, object]] = [
        {"action": "wait", "seconds": True},
        {"action": "wait", "seconds": False},
        ActionStep.model_construct(action="wait", seconds=True),
        {"action": "wait", "seconds": -0.1},
        {"action": "wait", "seconds": float("nan")},
        {"action": "wait", "seconds": float("inf")},
        {"action": "wait", "seconds": float("-inf")},
        {"action": "wait", "seconds": MAX_BATCH_STEP_WAIT_SEC + 0.01},
        {"action": "wait", "seconds": 15.0},
    ]
    for bad_wait in invalid_waits:
        with pytest.raises(ValueError, match="Invalid wait duration"):
            await fleet.batch_actions(
                serial,
                [{"action": "tap", "text": "Pay Now"}, bad_wait],
                return_ui_tree=False,
            )

    # Four 10.0s steps pass per-step bounds and still fail cumulative wait check before locking
    with pytest.raises(ValueError, match="Total wait duration"):
        await fleet.batch_actions(
            serial,
            [{"action": "wait", "seconds": MAX_BATCH_STEP_WAIT_SEC}] * 4,
            return_ui_tree=False,
        )

    assert session_entered is False
    assert fleet._locks == {}
    assert driver._tap_history[serial] == []

    # Valid boundary wait values sleep for the exact reported duration
    slept: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("backend.core.fleet.asyncio.sleep", _fake_sleep)

    out = await fleet.batch_actions(
        serial,
        [
            {"action": "wait", "seconds": 0.0},
            {"action": "wait", "seconds": 0.25},
            {"action": "wait", "seconds": MAX_BATCH_STEP_WAIT_SEC},
        ],
        return_ui_tree=False,
    )
    assert session_entered is True
    assert slept == [0.0, 0.25, MAX_BATCH_STEP_WAIT_SEC]
    assert [step["result"]["waited_sec"] for step in out["results"]] == slept


class _InspectCountingDriver(_ScreenshotCountingDriver):
    def __init__(self, simulated_delay_sec: float = 0.0) -> None:
        super().__init__(simulated_delay_sec=simulated_delay_sec)
        self.inspect_calls = 0

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ):  # type: ignore[override]
        self.inspect_calls += 1
        return await super().web_open_and_inspect(serial, url, clear_cache=clear_cache)


async def _populate_all_device_state(fleet: Fleet, serial: str, url: str) -> None:
    await fleet.web_sync_and_inspect([serial], url)
    await fleet.set_scroll(serial, 45)
    await fleet.set_soft_keyboard(serial, True)
    fleet.set_visual_qa_state(
        serial,
        url,
        [
            QaIssue(
                id="stale-qa-1",
                label="QA-01",
                title="Stale issue",
                selector="#cta",
                bbox=BBox(left=1.0, top=2.0, width=30.0, height=10.0),
            )
        ],
    )
    fleet.mark_status(serial, DeviceStatus.HITL_REQUIRED)
    fleet.set_active_job(serial, "checkout audit")
    assert serial in fleet._inspect_cache
    assert serial in fleet._stale_inspect_screenshots
    assert serial in fleet._visual_qa_cache
    assert serial in fleet._status_overrides
    assert serial in fleet._job_titles
    assert serial in fleet._scroll_positions
    assert serial in fleet._soft_keyboard_states


def _assert_all_device_state_cleared(fleet: Fleet, serial: str) -> None:
    assert serial not in fleet._inspect_cache
    assert serial not in fleet._stale_inspect_screenshots
    assert serial not in fleet._visual_qa_cache
    assert serial not in fleet._status_overrides
    assert serial not in fleet._job_titles
    assert serial not in fleet._scroll_positions
    assert serial not in fleet._soft_keyboard_states


def _assert_all_device_state_present(fleet: Fleet, serial: str) -> None:
    assert serial in fleet._inspect_cache
    assert serial in fleet._stale_inspect_screenshots
    assert serial in fleet._visual_qa_cache
    assert serial in fleet._status_overrides
    assert serial in fleet._job_titles
    assert serial in fleet._scroll_positions
    assert serial in fleet._soft_keyboard_states


async def test_clear_device_state_empty_is_noop() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"

    fleet._clear_device_state(serial)
    _assert_all_device_state_cleared(fleet, serial)


async def test_mid_session_disconnect_clears_all_state_and_forces_fresh_results() -> None:
    driver = _InspectCountingDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-ios-01"
    other_serial = "mock-android-01"
    url = "http://localhost:3000/checkout"

    await _populate_all_device_state(fleet, serial, url)
    await _populate_all_device_state(fleet, other_serial, url)

    saved_device = driver._devices[serial]
    with pytest.raises(KeyError):
        async with fleet.session(serial, "op-disconnect") as sess:
            driver._devices.pop(serial)
            await sess.take_screenshot()

    _assert_all_device_state_cleared(fleet, serial)
    _assert_all_device_state_present(fleet, other_serial)
    assert serial not in fleet._locks
    assert serial not in fleet._lock_states
    assert serial not in fleet._lock_waiters

    # Simulate device reconnecting with clean device-side state
    saved_device.status = DeviceStatus.IDLE
    driver._devices[serial] = saved_device
    driver._scroll_positions[serial] = 0
    driver._soft_keyboard_visible[serial] = False
    driver.screenshot_calls = 0
    driver.visual_qa_calls = 0
    driver.inspect_calls = 0

    dev = await fleet.get_device(serial)
    assert dev.status == DeviceStatus.IDLE
    assert dev.active_job is None

    qa_map = await fleet.run_visual_qa([serial], url)
    assert driver.screenshot_calls == 1
    assert driver.visual_qa_calls == 1
    assert len(qa_map[serial]) == 1

    _, inspections = await fleet.collect_inspections_for_audit(url, [serial])
    assert driver.inspect_calls == 1
    assert inspections[serial].scroll_percent == 0
    assert inspections[serial].soft_keyboard_visible is False


async def test_queued_waiter_disconnect_sees_cleared_state_before_lock_drain() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-android-01"
    url = "http://localhost:3000/checkout"
    await _populate_all_device_state(fleet, serial, url)

    holder_entered = asyncio.Event()
    waiter_queued = asyncio.Event()
    waiter_observed_clean_state = False

    async def holder() -> None:
        async with fleet.session(serial, "op-holder") as sess:
            holder_entered.set()
            await waiter_queued.wait()
            driver._devices.pop(serial, None)
            await sess.take_screenshot()

    async def _run_waiter_session() -> None:
        nonlocal waiter_observed_clean_state
        async with fleet.session(serial, "op-waiter") as sess:
            assert serial in fleet._locks
            _assert_all_device_state_cleared(fleet, serial)
            waiter_observed_clean_state = True
            await sess.take_screenshot()

    async def waiter() -> None:
        await holder_entered.wait()
        task = asyncio.create_task(_run_waiter_session())
        while fleet._lock_waiters.get(serial, 0) < 2:
            await asyncio.sleep(0.005)
        waiter_queued.set()
        await task

    results = await asyncio.gather(holder(), waiter(), return_exceptions=True)
    assert isinstance(results[0], KeyError)
    assert isinstance(results[1], KeyError)
    assert waiter_observed_clean_state is True
    _assert_all_device_state_cleared(fleet, serial)
    assert serial not in fleet._locks
    assert serial not in fleet._lock_states
    assert serial not in fleet._lock_waiters


async def test_ephemeral_serial_disconnect_does_not_leak_cached_state() -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    ephemeral_serial = "ephemeral-android-99"
    url = "http://localhost:3000/checkout"

    ephemeral_device = driver._devices["mock-android-01"].model_copy(
        update={"serial": ephemeral_serial, "name": "Ephemeral Pixel (Mock)"}
    )
    driver._devices[ephemeral_serial] = ephemeral_device
    driver._scroll_positions[ephemeral_serial] = 0
    driver._inputs[ephemeral_serial] = {}
    driver._tap_history[ephemeral_serial] = []
    driver._swipe_history[ephemeral_serial] = []
    driver._soft_keyboard_visible[ephemeral_serial] = False

    await _populate_all_device_state(fleet, ephemeral_serial, url)
    assert bool(fleet._inspect_cache[ephemeral_serial].screenshot_b64)

    with pytest.raises(KeyError):
        async with fleet.session(ephemeral_serial, "op-ephemeral-disconnect") as sess:
            driver._devices.pop(ephemeral_serial)
            await sess.take_screenshot()

    _assert_all_device_state_cleared(fleet, ephemeral_serial)
    assert ephemeral_serial not in fleet._locks
    assert ephemeral_serial not in fleet._lock_states
    assert ephemeral_serial not in fleet._lock_waiters


async def test_hardware_vbus_cycle_clears_state_under_lock_and_forces_fresh_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = _InspectCountingDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    serial = "mock-ios-01"
    other_serial = "mock-android-01"
    url = "http://localhost:3000/checkout"
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")

    await _populate_all_device_state(fleet, serial, url)
    await _populate_all_device_state(fleet, other_serial, url)

    # Non-KeyError vbus_cycle failure preserves existing cached state
    original_vbus = driver.vbus_cycle

    async def _failing_vbus(target_serial: str, delay_sec: int = 3):
        raise RuntimeError("USB hub busy")

    monkeypatch.setattr(driver, "vbus_cycle", _failing_vbus)
    with pytest.raises(RuntimeError, match="USB hub busy"):
        await fleet.hardware_vbus_cycle(serial, delay_sec=3)
    _assert_all_device_state_present(fleet, serial)
    _assert_all_device_state_present(fleet, other_serial)

    # Successful vbus_cycle clears all 7 containers before releasing the session lock
    vbus_entered = asyncio.Event()
    waiter_queued = asyncio.Event()
    waiter_observed_clean_state = False

    async def _coordinated_vbus(target_serial: str, delay_sec: int = 3):
        vbus_entered.set()
        await waiter_queued.wait()
        res = await original_vbus(target_serial, delay_sec=delay_sec)
        driver._scroll_positions[target_serial] = 0
        driver._soft_keyboard_visible[target_serial] = False
        return res

    monkeypatch.setattr(driver, "vbus_cycle", _coordinated_vbus)

    async def _run_waiter_after_vbus() -> None:
        nonlocal waiter_observed_clean_state
        async with fleet.session(serial, "op-post-vbus-waiter"):
            _assert_all_device_state_cleared(fleet, serial)
            waiter_observed_clean_state = True

    async def waiter() -> None:
        await vbus_entered.wait()
        task = asyncio.create_task(_run_waiter_after_vbus())
        while fleet._lock_waiters.get(serial, 0) < 2:
            await asyncio.sleep(0.005)
        waiter_queued.set()
        await task

    vbus_res, _ = await asyncio.gather(
        fleet.hardware_vbus_cycle(serial, delay_sec=3),
        waiter(),
    )
    assert vbus_res["status"] == "ok"
    assert waiter_observed_clean_state is True
    _assert_all_device_state_cleared(fleet, serial)
    _assert_all_device_state_present(fleet, other_serial)

    driver.screenshot_calls = 0
    driver.visual_qa_calls = 0
    driver.inspect_calls = 0

    dev = await fleet.get_device(serial)
    assert dev.status == DeviceStatus.IDLE
    assert dev.active_job is None

    qa_map = await fleet.run_visual_qa([serial], url)
    assert driver.screenshot_calls == 1
    assert driver.visual_qa_calls == 1
    assert len(qa_map[serial]) == 1

    _, inspections = await fleet.collect_inspections_for_audit(url, [serial])
    assert driver.inspect_calls == 1
    assert inspections[serial].scroll_percent == 0
    assert inspections[serial].soft_keyboard_visible is False


