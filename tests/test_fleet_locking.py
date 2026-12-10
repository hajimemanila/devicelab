"""Tests for Fleet.session(serial) exclusivity, parallelism, batching, and FLAG_SECURE."""

from __future__ import annotations

import asyncio
import time

from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceStatus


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
