"""Unit & API contract tests for Batch B-1 screenshot stability and cache hit optimization."""

from __future__ import annotations

import asyncio
import io
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.api_server import create_app
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.base import PNG_MAGIC
from backend.core.fleet import Fleet
from backend.core.models import DeviceFormFactor, DeviceInfo, DeviceStatus


def _make_png(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (8, 8), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_android_take_screenshot_rejects_errors_empty_non_png_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver()

    # Non-zero exit code
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=1, stdout=b"", stderr=b"device offline"
        ),
    )
    with pytest.raises(RuntimeError, match="screencap failed"):
        asyncio.run(driver.take_screenshot("mock-android-01"))

    # Empty stdout
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout=b"", stderr=b""
        ),
    )
    with pytest.raises(RuntimeError, match="empty output"):
        asyncio.run(driver.take_screenshot("mock-android-01"))

    # Non-PNG bytes
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout=b"not-a-png", stderr=b""
        ),
    )
    with pytest.raises(RuntimeError, match="invalid PNG"):
        asyncio.run(driver.take_screenshot("mock-android-01"))

    # Timeout
    def _raise_timeout(*a: object, **kw: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd=["adb"], timeout=15.0)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(TimeoutError, match="timed out"):
        asyncio.run(driver.take_screenshot("mock-android-01"))

    # Valid PNG passes through
    valid_png = _make_png((20, 120, 220))
    assert valid_png.startswith(PNG_MAGIC)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout=valid_png, stderr=b""
        ),
    )
    assert asyncio.run(driver.take_screenshot("mock-android-01")) == valid_png


def test_device_session_take_screenshot_never_poisons_hitl_on_failure_or_invalid_png() -> None:
    class _StubDriver:
        def __init__(self) -> None:
            self.mode = "empty"

        async def list_devices(self) -> list[DeviceInfo]:
            return [await self.get_device("mock-android-01")]

        async def get_device(self, serial: str) -> DeviceInfo:
            return DeviceInfo(
                serial=serial,
                name="Stub",
                os="Android SDK 37",
                browser="Chrome",
                viewport="1080x2400",
                width=1080,
                height=2400,
                form_factor=DeviceFormFactor.PHONE,
                protocol="Playwright CDP",
            )

        async def take_screenshot(self, serial: str) -> bytes:
            if self.mode == "empty":
                return b""
            if self.mode == "corrupt":
                return b"corrupt-data"
            if self.mode == "timeout":
                raise TimeoutError("screencap timed out")
            if self.mode == "black":
                return _make_png((0, 0, 0))
            return _make_png((200, 200, 200))

    driver = _StubDriver()
    fleet = Fleet(driver=driver)  # type: ignore[arg-type]

    async def _run() -> None:
        # Empty bytes -> no HITL poisoning
        driver.mode = "empty"
        await fleet.take_screenshot("mock-android-01")
        assert fleet.get_status_override("mock-android-01") is None

        # Non-PNG bytes -> no HITL poisoning
        driver.mode = "corrupt"
        await fleet.take_screenshot("mock-android-01")
        assert fleet.get_status_override("mock-android-01") is None

        # Timeout -> raises and does not poison HITL
        driver.mode = "timeout"
        with pytest.raises(TimeoutError):
            await fleet.take_screenshot("mock-android-01")
        assert fleet.get_status_override("mock-android-01") is None

        # Valid black PNG -> legitimately marks HITL_REQUIRED
        driver.mode = "black"
        await fleet.take_screenshot("mock-android-01")
        assert fleet.get_status_override("mock-android-01") == DeviceStatus.HITL_REQUIRED

    asyncio.run(_run())


def test_device_screenshot_error_status_codes_and_uses_list_devices_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(driver_mode="mock", api_token="tok-b1")
    runtime = app.state.runtime
    driver = runtime.fleet.driver

    with TestClient(app) as client:
        # Warm 2.0s discovery cache and track pre-check calls to fleet.get_device
        assert client.get("/api/devices").status_code == 200
        get_device_calls = 0
        orig_get_device = runtime.fleet.get_device

        async def _count_get_device(serial: str) -> DeviceInfo:
            nonlocal get_device_calls
            get_device_calls += 1
            return await orig_get_device(serial)

        monkeypatch.setattr(runtime.fleet, "get_device", _count_get_device)

        ok_resp = client.get("/api/devices/mock-android-01/screenshot?fresh=1")
        assert ok_resp.status_code == 200
        # device_screenshot resolved device existence from 2.0s list_devices cache
        # instead of calling runtime.fleet.get_device()
        assert get_device_calls == 0

        # Invalid/corrupt PNG -> HTTP 502 (not 200 broken image)
        async def _corrupt(serial: str) -> bytes:
            return b"not-a-png"

        monkeypatch.setattr(driver, "take_screenshot", _corrupt)
        bad_resp = client.get("/api/devices/mock-android-01/screenshot?fresh=1")
        assert bad_resp.status_code == 502

        # RuntimeError -> HTTP 502
        async def _fail(serial: str) -> bytes:
            raise RuntimeError("screencap failed")

        monkeypatch.setattr(driver, "take_screenshot", _fail)
        err_resp = client.get("/api/devices/mock-android-01/screenshot?fresh=1")
        assert err_resp.status_code == 502

        # Timeout -> HTTP 504
        async def _timeout(serial: str) -> bytes:
            raise TimeoutError("screencap timed out")

        monkeypatch.setattr(driver, "take_screenshot", _timeout)
        to_resp = client.get("/api/devices/mock-android-01/screenshot?fresh=1")
        assert to_resp.status_code == 504
        assert runtime.fleet.get_status_override("mock-android-01") is None
