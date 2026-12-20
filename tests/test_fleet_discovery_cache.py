"""Unit, API integration, and regression tests for Fleet discovery TTL cache and coalescing."""

from __future__ import annotations

import asyncio
import statistics
import time
from pathlib import Path

import httpx
import pytest

import backend.core.fleet as fleet_mod
from backend.api_server import create_app
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import DEFAULT_DISCOVERY_CACHE_TTL_SEC, Fleet
from backend.core.models import DeviceInfo, DeviceStatus
from tests.helpers import make_test_device

TOKEN = "test-discovery-cache-token"


class _ControlledDiscoveryDriver(MockFleetDriver):
    """MockFleetDriver subclass with controllable list_devices timing, counts, and failures."""

    def __init__(self) -> None:
        super().__init__()
        self.list_calls = 0
        self.started_event: asyncio.Event | None = None
        self.release_event: asyncio.Event | None = None
        self.fail_next: Exception | None = None
        self.delay_sec: float = 0.0
        self.custom_devices: list[DeviceInfo] | None = None

    async def list_devices(self) -> list[DeviceInfo]:
        self.list_calls += 1
        if self.started_event is not None:
            self.started_event.set()
        if self.release_event is not None:
            await self.release_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.fail_next is not None:
            exc = self.fail_next
            self.fail_next = None
            raise exc
        if self.custom_devices is not None:
            return [dev.model_copy(deep=True) for dev in self.custom_devices]
        return await super().list_devices()


@pytest.mark.asyncio
async def test_ttl_cache_hit_and_expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(fleet_mod.time, "monotonic", lambda: now)

    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Pixel 9",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=2.0)

    first = await fleet.list_devices()
    assert driver.list_calls == 1
    assert [d.serial for d in first] == ["mock-android-01"]

    # Within TTL: driver changes are not scanned yet and driver.list_devices is not called
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Pixel 9",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
        make_test_device(
            serial="mock-android-02",
            name="Galaxy S25",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
    ]
    now = 101.5
    second = await fleet.list_devices()
    assert driver.list_calls == 1
    assert [d.serial for d in second] == ["mock-android-01"]

    # After TTL expires: fresh driver scan runs and updates cache
    now = 102.0
    third = await fleet.list_devices()
    assert driver.list_calls == 2
    assert [d.serial for d in third] == ["mock-android-01", "mock-android-02"]


@pytest.mark.asyncio
async def test_force_refresh_bypasses_ttl_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 50.0
    monkeypatch.setattr(fleet_mod.time, "monotonic", lambda: now)

    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=DEFAULT_DISCOVERY_CACHE_TTL_SEC)

    initial = await fleet.list_devices()
    assert driver.list_calls == 1
    assert [d.serial for d in initial] == ["mock-android-01"]

    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
        make_test_device(
            serial="mock-ios-01",
            name="iPhone 16",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
    ]
    now = 50.5
    cached = await fleet.list_devices()
    assert driver.list_calls == 1
    assert len(cached) == 1

    refreshed = await fleet.list_devices(force_refresh=True)
    assert driver.list_calls == 2
    assert [d.serial for d in refreshed] == ["mock-android-01", "mock-ios-01"]

    # Subsequent call within TTL reuses the refreshed snapshot
    now = 51.0
    after_refresh = await fleet.list_devices()
    assert driver.list_calls == 2
    assert [d.serial for d in after_refresh] == ["mock-android-01", "mock-ios-01"]


@pytest.mark.asyncio
async def test_status_overrides_job_titles_and_copy_isolation() -> None:
    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=5.0)

    first = await fleet.list_devices()
    assert driver.list_calls == 1
    assert first[0].status == DeviceStatus.IDLE
    assert first[0].active_job is None

    # Mutating caller-owned copies must not corrupt the cached snapshot
    first[0].status = DeviceStatus.ERROR
    first[0].active_job = "tampered-job"
    first[0].name = "tampered-name"
    first[0].capabilities.append("tampered-cap")

    clean_hit = await fleet.list_devices()
    assert driver.list_calls == 1
    assert clean_hit[0].status == DeviceStatus.IDLE
    assert clean_hit[0].active_job is None
    assert clean_hit[0].name == "Test Device"
    assert "tampered-cap" not in clean_hit[0].capabilities

    # Live status overrides and active job titles reflect immediately on cache hits
    fleet.mark_status("mock-android-01", DeviceStatus.RUNNING)
    fleet.set_active_job("mock-android-01", "checkout-audit")
    updated_hit = await fleet.list_devices()
    assert driver.list_calls == 1
    assert updated_hit[0].status == DeviceStatus.RUNNING
    assert updated_hit[0].active_job == "checkout-audit"

    fleet.mark_status("mock-android-01", DeviceStatus.IDLE)
    fleet.set_active_job("mock-android-01", None)
    cleared_hit = await fleet.list_devices()
    assert driver.list_calls == 1
    assert cleared_hit[0].status == DeviceStatus.IDLE
    assert cleared_hit[0].active_job is None


@pytest.mark.asyncio
async def test_single_flight_coalesces_concurrent_callers() -> None:
    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
        make_test_device(
            serial="mock-ios-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
    ]
    driver.started_event = asyncio.Event()
    driver.release_event = asyncio.Event()
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=2.0)

    tasks = [
        asyncio.create_task(fleet.list_devices()),
        asyncio.create_task(fleet.list_devices()),
        asyncio.create_task(fleet.list_devices(force_refresh=True)),
        asyncio.create_task(fleet.list_devices()),
    ]
    await driver.started_event.wait()
    await asyncio.sleep(0)
    assert driver.list_calls == 1

    driver.release_event.set()
    results = await asyncio.gather(*tasks)

    assert driver.list_calls == 1
    assert fleet._discovery_inflight is None
    for res in results:
        assert [d.serial for d in res] == ["mock-android-01", "mock-ios-01"]
    # Every caller receives independent DeviceInfo instances
    assert results[0][0] is not results[1][0]


@pytest.mark.asyncio
async def test_caller_cancellation_does_not_abort_shared_discovery() -> None:
    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    driver.started_event = asyncio.Event()
    driver.release_event = asyncio.Event()
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=2.0)

    caller_a = asyncio.create_task(fleet.list_devices())
    caller_b = asyncio.create_task(fleet.list_devices())
    await driver.started_event.wait()
    await asyncio.sleep(0)

    # Cancel caller_a while discovery is in flight
    caller_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller_a

    # Shared discovery completes for caller_b and populates cache
    driver.release_event.set()
    devices_b = await caller_b
    assert [d.serial for d in devices_b] == ["mock-android-01"]
    assert driver.list_calls == 1
    assert fleet._discovery_inflight is None

    # Subsequent call hits the cache populated by the shielded task
    cached = await fleet.list_devices()
    assert [d.serial for d in cached] == ["mock-android-01"]
    assert driver.list_calls == 1


@pytest.mark.asyncio
async def test_driver_failure_raises_cleanly_and_leaves_no_poisoned_cache() -> None:
    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    driver.started_event = asyncio.Event()
    driver.release_event = asyncio.Event()
    driver.fail_next = RuntimeError("adb server unreachable")
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=5.0)

    t1 = asyncio.create_task(fleet.list_devices())
    t2 = asyncio.create_task(fleet.list_devices())
    await driver.started_event.wait()
    await asyncio.sleep(0)
    driver.release_event.set()

    results = await asyncio.gather(t1, t2, return_exceptions=True)
    assert driver.list_calls == 1
    assert all(isinstance(r, RuntimeError) and "adb server unreachable" in str(r) for r in results)
    assert fleet._discovery_inflight is None
    assert fleet._discovery_cache is None

    # Next call recovers immediately without waiting for TTL
    driver.started_event = None
    driver.release_event = None
    recovered = await fleet.list_devices()
    assert driver.list_calls == 2
    assert [d.serial for d in recovered] == ["mock-android-01"]


@pytest.mark.asyncio
async def test_cancelled_sole_caller_on_failed_discovery_recovers_cleanly() -> None:
    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    driver.started_event = asyncio.Event()
    driver.release_event = asyncio.Event()
    driver.fail_next = RuntimeError("transient usbmux error")
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=5.0)

    caller = asyncio.create_task(fleet.list_devices())
    await driver.started_event.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    # Let the shielded task finish and fail with no active waiters
    driver.release_event.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert fleet._discovery_inflight is None
    assert fleet._discovery_cache is None

    driver.started_event = None
    driver.release_event = None
    recovered = await fleet.list_devices()
    assert driver.list_calls == 2
    assert [d.serial for d in recovered] == ["mock-android-01"]


def test_invalid_discovery_cache_ttl_rejected() -> None:
    driver = MockFleetDriver()
    assert Fleet(driver=driver, discovery_cache_ttl_sec=0.0)._discovery_cache_ttl_sec == 0.0

    for bad_ttl in (-0.1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="discovery_cache_ttl_sec"):
            Fleet(driver=driver, discovery_cache_ttl_sec=bad_ttl)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_concurrent_health_and_devices_boot_runs_single_discovery(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=TOKEN)
    fleet = app.state.runtime.fleet
    original_list_devices = fleet.driver.list_devices

    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated_list_devices() -> list[DeviceInfo]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return await original_list_devices()

    fleet.driver.list_devices = gated_list_devices  # type: ignore[method-assign]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        health_task = asyncio.create_task(client.get("/api/health"))
        devices_task = asyncio.create_task(client.get("/api/devices"))

        await started.wait()
        await asyncio.sleep(0.01)
        release.set()

        health_res, devices_res = await asyncio.gather(health_task, devices_task)

    assert calls == 1
    assert health_res.status_code == 200
    assert devices_res.status_code == 200
    devices_payload = devices_res.json()
    health_payload = health_res.json()
    assert health_payload["status"] == "ok"
    assert health_payload["device_count"] == len(devices_payload)
    assert len(devices_payload) >= 1


@pytest.mark.asyncio
async def test_ten_sequential_cockpit_focus_calls_reuse_cache_and_reduce_subprocesses(
    tmp_path: Path,
) -> None:
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=TOKEN)
    fleet = app.state.runtime.fleet
    original_list_devices = fleet.driver.list_devices

    discovery_calls = 0
    simulated_subprocesses = 0
    subprocesses_per_scan = 0

    async def slow_counting_list_devices() -> list[DeviceInfo]:
        nonlocal discovery_calls, simulated_subprocesses, subprocesses_per_scan
        discovery_calls += 1
        await asyncio.sleep(0.04)
        devices = await original_list_devices()
        # Model 5 ADB subprocesses per Android device + 1 pymobiledevice3 for iOS
        android_count = sum(1 for d in devices if "android" in d.os.lower())
        subprocesses_per_scan = android_count * 5 + 1
        simulated_subprocesses += subprocesses_per_scan
        return devices

    fleet.driver.list_devices = slow_counting_list_devices  # type: ignore[method-assign]

    headers = {"Authorization": f"Bearer {TOKEN}"}
    latencies_ms: list[float] = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for i in range(10):
            slot = 1 if i % 2 == 0 else 2
            t0 = time.perf_counter()
            res = await client.post(
                "/api/cockpit/focus",
                json={"action": "live_touch", "slot": slot},
                headers=headers,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert res.status_code == 200
            body = res.json()
            assert body["ok"] is True
            assert body["slot"] == slot
            assert body["serial"] is not None
            latencies_ms.append(elapsed_ms)

    # At most 1 discovery scan across all 10 focus switches (90% subprocess reduction)
    assert discovery_calls == 1
    assert subprocesses_per_scan > 0
    assert simulated_subprocesses == subprocesses_per_scan
    p50_ms = statistics.median(latencies_ms)
    assert p50_ms < 10.0, f"Expected p50 focus latency < 10ms, got {p50_ms:.2f}ms"


@pytest.mark.asyncio
async def test_broadcast_devices_changed_invalidates_discovery_cache() -> None:
    driver = _ControlledDiscoveryDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
        make_test_device(
            serial="mock-ios-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
    ]
    fleet = Fleet(driver, discovery_cache_ttl_sec=60.0)

    first = await fleet.list_devices()
    assert [d.serial for d in first] == ["mock-android-01", "mock-ios-01"]
    assert driver.list_calls == 1

    # Unrelated broadcast events preserve the warm discovery cache
    await fleet.broadcast("cockpit_focus", {"slot": 1})
    second = await fleet.list_devices()
    assert [d.serial for d in second] == ["mock-android-01", "mock-ios-01"]
    assert driver.list_calls == 1

    # Mutate backing devices and broadcast devices_changed -> cache invalidated immediately
    driver.custom_devices = [
        make_test_device(
            serial="mock-ios-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    await fleet.broadcast("devices_changed", {})
    third = await fleet.list_devices()
    assert [d.serial for d in third] == ["mock-ios-01"]
    assert driver.list_calls == 2


@pytest.mark.asyncio
async def test_invalidate_discovery_cache_during_inflight_prevents_stale_repopulation() -> None:
    started = asyncio.Event()
    release_first = asyncio.Event()

    class GatedDriver(_ControlledDiscoveryDriver):
        async def list_devices(self) -> list[DeviceInfo]:
            self.list_calls += 1
            if self.list_calls == 1:
                started.set()
                await release_first.wait()
                # Return stale snapshot containing mock-android-01
                return [
                    make_test_device(
                        serial="mock-android-01",
                        name="Test Device",
                        os="Android 15",
                        browser="Chrome",
                        viewport="390x844",
                        width=390,
                        height=844,
                        capabilities=["screenshot", "ui_tree"],
                    ),
                    make_test_device(
                        serial="mock-ios-01",
                        name="Test Device",
                        os="Android 15",
                        browser="Chrome",
                        viewport="390x844",
                        width=390,
                        height=844,
                        capabilities=["screenshot", "ui_tree"],
                    ),
                ]
            return [dev.model_copy(deep=True) for dev in (self.custom_devices or [])]

    driver = GatedDriver()
    driver.custom_devices = [
        make_test_device(
            serial="mock-android-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
        make_test_device(
            serial="mock-ios-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        ),
    ]
    fleet = Fleet(driver, discovery_cache_ttl_sec=60.0)

    stale_task = asyncio.create_task(fleet.list_devices())
    await started.wait()

    # Disconnect device and broadcast devices_changed while first scan is still in flight
    driver.custom_devices = [
        make_test_device(
            serial="mock-ios-01",
            name="Test Device",
            os="Android 15",
            browser="Chrome",
            viewport="390x844",
            width=390,
            height=844,
            capabilities=["screenshot", "ui_tree"],
        )
    ]
    await fleet.broadcast("devices_changed", {})

    # New caller starts a fresh scan immediately and sees the updated device list
    fresh_result = await fleet.list_devices()
    assert [d.serial for d in fresh_result] == ["mock-ios-01"]
    assert driver.list_calls == 2

    # Release the stale scan; it must NOT overwrite the fresher cache
    release_first.set()
    stale_result = await stale_task
    assert len(stale_result) == 2

    after = await fleet.list_devices()
    assert [d.serial for d in after] == ["mock-ios-01"]
    assert driver.list_calls == 2

