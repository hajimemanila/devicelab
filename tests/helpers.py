"""Shared canonical helpers and behavioral layout assertions for DeviceLab tests."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from PIL import Image

from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceFormFactor, DeviceInfo, DeviceStatus
from backend.core.orchestrator import FleetOrchestrator
from backend.mcp_server import create_mcp_server
from tests.conftest import run_uvicorn_server


def make_solid_png(
    color: tuple[int, int, int],
    *,
    width: int = 240,
    height: int = 460,
) -> bytes:
    """Create a solid RGB PNG image as bytes."""
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def black_png_bytes(width: int = 64, height: int = 64) -> bytes:
    """Create a solid black RGB PNG image as bytes (simulating FLAG_SECURE)."""
    return make_solid_png((0, 0, 0), width=width, height=height)


TINY_PNG_BYTES: bytes = make_solid_png((0, 0, 0), width=1, height=1)


def dispatch_shortcut(page: Any, code: str, *, is_composing: bool = False) -> None:
    """Dispatch a Ctrl+Alt+Shift+<code/> Stream Deck keyboard shortcut on document."""
    page.evaluate(
        """({ code, isComposing }) => {
            const ev = new KeyboardEvent('keydown', {
                code,
                key: code,
                ctrlKey: true,
                altKey: true,
                shiftKey: true,
                metaKey: false,
                bubbles: true,
                cancelable: true,
                isComposing,
            });
            document.dispatchEvent(ev);
        }""",
        {"code": code, "isComposing": is_composing},
    )


def make_test_device(
    *,
    serial: str = "mock-android-02",
    name: str = "Xiaomi 15",
    os: str = "Android 17 (SDK 37)",
    browser: str = "Chrome 134",
    viewport: str = "393x873 · 3x",
    width: int = 393,
    height: int = 873,
    form_factor: DeviceFormFactor = DeviceFormFactor.PHONE,
    protocol: str = "CDP",
    capabilities: list[str] | None = None,
) -> DeviceInfo:
    """Create a DeviceInfo instance with sensible defaults for unit tests."""
    return DeviceInfo(
        serial=serial,
        name=name,
        os=os,
        browser=browser,
        viewport=viewport,
        width=width,
        height=height,
        form_factor=form_factor,
        protocol=protocol,
        capabilities=list(capabilities) if capabilities is not None else [],
    )


def make_mcp_stack(
    tmp_path: Path,
    *,
    include_tags: set[str] | None = None,
    host: str = "127.0.0.1",
    port: int = 8802,
) -> tuple[MockFleetDriver, Fleet, Any]:
    """Build a MockFleetDriver + Fleet + FleetOrchestrator + FastMCP stack."""
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(output_root=tmp_path)
    mcp = create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags=include_tags,
        host=host,
        port=port,
    )
    return driver, fleet, mcp


def set_mobile_chrome_expanded(
    page: Any,
    *,
    expanded: bool = True,
    timeout_ms: int = 5_000,
) -> None:
    """Expand or collapse #btnToggleMobileChrome if visible, waiting for aria-expanded sync."""
    toggle = page.locator("#btnToggleMobileChrome")
    if not toggle.is_visible():
        return
    is_expanded = toggle.get_attribute("aria-expanded") == "true"
    if is_expanded != expanded:
        toggle.click()
        expected = "true" if expanded else "false"
        page.wait_for_function(
            """(expected) => {
                const el = document.getElementById('btnToggleMobileChrome');
                return Boolean(el && el.getAttribute('aria-expanded') === expected);
            }""",
            arg=expected,
            timeout=timeout_ms,
        )


def pause_live_monitor(
    page: Any,
    *,
    expand_mobile_chrome: bool = False,
    timeout_ms: int = 5_000,
) -> None:
    """Pause Live Monitor polling if active, optionally expanding mobile chrome first."""
    btn = page.locator("#btnLiveMonitor")
    if expand_mobile_chrome and not btn.is_visible():
        set_mobile_chrome_expanded(page, expanded=True, timeout_ms=timeout_ms)
    if btn.is_visible() and btn.get_attribute("aria-pressed") == "true":
        btn.click()
        page.wait_for_function(
            """() => {
                const el = document.getElementById('btnLiveMonitor');
                return Boolean(el && el.getAttribute('aria-pressed') === 'false');
            }""",
            timeout=timeout_ms,
        )


_DEFAULT_MOCK_EMBED_HTML = "<!doctype html><html><body>mock scrcpy embed</body></html>"


def route_mock_embed(page: Any, html: str | None = None) -> None:
    """Intercept **/embed.html* requests with HTTP 200 text/html mock markup."""
    body = html if html is not None else _DEFAULT_MOCK_EMBED_HTML
    page.route(
        "**/embed.html*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/html",
            body=body,
        ),
    )


class WdaRouteStubs(NamedTuple):
    """Handle returned by route_ios_wda exposing recorded MJPEG URLs and input payloads."""

    mjpeg_urls: list[str]
    taps: list[dict[str, Any]]
    swipes: list[dict[str, Any]]


def route_ios_wda(
    page: Any,
    *,
    serial: str = "mock-ios-01",
    status_code: int = 200,
    status_detail: str = "WDA unreachable",
    window_size: tuple[int, int] | None = (393, 852),
    mjpeg_status: int | None = 200,
    mjpeg_body: bytes = TINY_PNG_BYTES,
    mjpeg_fail_count: int = 0,
    record_input: bool = False,
) -> WdaRouteStubs:
    """Stub iOS WDA status, MJPEG, and optional tap/swipe routes on a Playwright page."""
    mjpeg_urls: list[str] = []
    taps: list[dict[str, Any]] = []
    swipes: list[dict[str, Any]] = []

    if status_code == 200:
        status_payload: dict[str, Any] = {"serial": serial, "ready": True}
        if window_size is not None:
            status_payload["windowSize"] = {
                "width": window_size[0],
                "height": window_size[1],
            }
    else:
        status_payload = {"detail": status_detail}

    page.route(
        f"**/api/devices/{serial}/wda/status",
        lambda route: route.fulfill(
            status=status_code,
            content_type="application/json",
            body=json.dumps(status_payload),
        ),
    )

    if mjpeg_status is not None:

        def _handle_mjpeg(route: Any) -> None:
            mjpeg_urls.append(route.request.url)
            if mjpeg_status != 200:
                route.fulfill(
                    status=mjpeg_status,
                    content_type="application/json",
                    body=json.dumps({"detail": "WDA MJPEG unavailable"}),
                )
            elif len(mjpeg_urls) <= mjpeg_fail_count:
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps({"detail": "WDA MJPEG unavailable"}),
                )
            else:
                route.fulfill(
                    status=200,
                    content_type="image/png",
                    body=mjpeg_body,
                )

        page.route(f"**/api/devices/{serial}/wda/mjpeg*", _handle_mjpeg)

    if record_input:

        def _record_tap(route: Any) -> None:
            taps.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True}),
            )

        def _record_swipe(route: Any) -> None:
            swipes.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True}),
            )

        page.route(f"**/api/devices/{serial}/wda/tap", _record_tap)
        page.route(f"**/api/devices/{serial}/wda/swipe", _record_swipe)

    return WdaRouteStubs(mjpeg_urls=mjpeg_urls, taps=taps, swipes=swipes)


def open_ios_live_touch(page: Any, url: str) -> None:
    """Navigate to url, pause live polling, and open the iOS WDA Live Touch modal."""
    page.goto(url, wait_until="networkidle")
    page.wait_for_selector('.device-card[data-serial="mock-ios-01"]', timeout=10_000)
    pause_live_monitor(page)
    page.click('.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen')
    page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)


class MockServerHandle(NamedTuple):
    """Handle yielded by run_mock_server supporting both tuple unpacking and attributes."""

    url: str
    app: Any
    list_devices_calls: list[int]


def seed_extra_mock_devices(app: Any, target_count: int) -> None:
    """Seed extra mock Android devices onto an app's MockFleetDriver up to target_count."""
    if target_count <= 4:
        return
    driver = app.state.runtime.fleet.driver
    for idx in range(5, target_count + 1):
        serial = f"mock-android-{idx:02d}"
        driver._devices[serial] = DeviceInfo(
            serial=serial,
            name=f"Pixel Extra {idx:02d} (Mock)",
            os="Android 15",
            browser="Chrome 134",
            viewport="412x915 · 2.6x",
            width=412,
            height=915,
            dpr=2.6,
            form_factor=DeviceFormFactor.PHONE,
            protocol="Playwright CDP",
            usb_port=f"1-1.{idx}",
            battery_pct=82,
            charging_cutoff_80=True,
            thermal_headroom=0.95,
            shizuku_status="ShizukuPlus v2 active",
            adb_reverse="tcp:3000 -> tcp:3000",
            status=DeviceStatus.IDLE,
            latency_ms=42,
            lcp_sec=0.9,
            current_url="http://localhost:3000/checkout",
        )


@contextmanager
def run_mock_server(
    tmp_path: Path,
    *,
    device_count: int = 4,
    scrcpy_embed_base_url: str | None = None,
) -> Iterator[MockServerHandle]:
    """Start an isolated mock FastAPI server with optional extra devices and call counter."""
    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=tmp_path)
    runtime = app.state.runtime

    seed_extra_mock_devices(app, device_count)

    list_devices_calls: list[int] = [0]
    original_list_devices = runtime.fleet.list_devices

    async def _counted_list_devices() -> list[DeviceInfo]:
        list_devices_calls[0] += 1
        return await original_list_devices()

    runtime.fleet.list_devices = _counted_list_devices

    env_overrides: dict[str, str | None] = {"DEVICELAB_DRIVER": "mock"}
    if scrcpy_embed_base_url is not None:
        env_overrides["DEVICELAB_SCRCPY_EMBED_BASE_URL"] = scrcpy_embed_base_url

    with run_uvicorn_server(app, env_overrides=env_overrides) as url:
        yield MockServerHandle(url=url, app=app, list_devices_calls=list_devices_calls)


def assert_within_horizontal_viewport(
    rect: dict[str, float] | None,
    viewport_width: float,
    label: str,
    context: Any,
) -> None:
    """Assert that a DOM bounding rect is visible and stays within horizontal viewport bounds."""
    assert rect is not None, (label, context)
    assert rect["width"] > 0 and rect["height"] > 0, (label, rect, context)
    assert rect["left"] >= -0.5, (label, rect, context)
    assert rect["right"] <= viewport_width + 0.5, (label, rect, context)


def assert_same_vertical_band(
    rect_a: dict[str, float] | None,
    rect_b: dict[str, float] | None,
    label: str,
    context: Any,
) -> None:
    """Assert that two DOM rects overlap vertically (occupying the same horizontal row)."""
    assert rect_a is not None and rect_b is not None, (label, rect_a, rect_b, context)
    assert rect_a["height"] > 0 and rect_b["height"] > 0, (label, rect_a, rect_b, context)
    overlap = min(rect_a["bottom"], rect_b["bottom"]) - max(rect_a["top"], rect_b["top"])
    assert overlap > 0, (label, rect_a, rect_b, context)


def assert_first_card_above_fold(
    metrics: dict[str, Any],
    *,
    min_visible_height: float = 80.0,
    max_top_ratio: float | None = None,
) -> None:
    """Assert that the first device card is visible above the fold with ample vertical height."""
    rect = metrics["firstCardRect"]
    if "gridVisible" in metrics:
        assert metrics["gridVisible"] is True, metrics
    if "firstCardVisible" in metrics:
        assert metrics["firstCardVisible"] is True, metrics
    assert_within_horizontal_viewport(rect, metrics["viewportWidth"], "firstCard", metrics)
    assert rect["top"] >= 0, metrics
    assert rect["top"] < metrics["viewportHeight"], metrics
    if max_top_ratio is not None:
        assert rect["top"] <= metrics["viewportHeight"] * max_top_ratio, (
            max_top_ratio,
            metrics,
        )
    visible_height = min(rect["bottom"], metrics["viewportHeight"]) - rect["top"]
    assert visible_height >= min_visible_height, (visible_height, metrics)


class FakeMonotonicClock:
    """Controllable monotonic clock for deterministic TTL tests without mutating global time."""

    def __init__(self, initial: float = 1_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now

    @classmethod
    def install(
        cls,
        monkeypatch: Any,
        target_module: Any,
        *,
        initial: float = 1_000.0,
    ) -> FakeMonotonicClock:
        clock = cls(initial=initial)

        class _TimeProxy:
            monotonic = staticmethod(clock)

            def __getattr__(self, name: str) -> Any:
                return getattr(time, name)

        monkeypatch.setattr(target_module, "time", _TimeProxy())
        return clock


class AsyncGate:
    """Thread-safe asyncio.Event gate for holding async server handlers until released."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event: asyncio.Event | None = None
        self._released = False

    async def wait(self) -> None:
        with self._lock:
            if self._released:
                return
            loop = asyncio.get_running_loop()
            if self._event is None or self._loop is not loop:
                self._loop = loop
                self._event = asyncio.Event()
            event = self._event
        await event.wait()

    def release(self) -> None:
        with self._lock:
            self._released = True
            loop = self._loop
            event = self._event
        if loop is not None and event is not None and not loop.is_closed():
            loop.call_soon_threadsafe(event.set)

    def reset(self) -> None:
        with self._lock:
            self._released = False
            self._event = None
            self._loop = None


def wait_for_page_event_until(
    page: Any,
    event_name: str,
    condition: Callable[[], bool],
    *,
    timeout_ms: float = 5_000.0,
) -> None:
    """Wait on Playwright page events until condition() becomes true without fixed sleeps."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while not condition():
        remaining_ms = (deadline - time.monotonic()) * 1000.0
        if remaining_ms <= 0:
            break
        try:
            page.wait_for_event(event_name, timeout=remaining_ms)
        except Exception:
            break


def flush_animation_frames(page: Any, frames: int = 2) -> None:
    """Flush browser microtasks and animation frames deterministically without fixed sleeps."""
    page.evaluate(
        """(count) => new Promise((resolve) => {
            let remaining = Math.max(1, count);
            const step = () => {
                remaining -= 1;
                if (remaining <= 0) {
                    resolve();
                } else {
                    requestAnimationFrame(step);
                }
            };
            requestAnimationFrame(step);
        })""",
        frames,
    )

