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
    driver.screenshot_calls = 0
    driver.visual_qa_calls = 0

    qa_map = await fleet.run_visual_qa(["mock-ios-01"], url, fresh=True)
    assert qa_map["mock-ios-01"] == []
    assert driver.screenshot_calls == 1
    assert driver.visual_qa_calls == 0
    dev = await fleet.get_device("mock-ios-01")
    assert dev.status == DeviceStatus.HITL_REQUIRED
