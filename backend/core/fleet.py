"""Fleet device registry and per-serial asyncio.Lock exclusivity manager."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from backend.core.drivers.base import DeviceDriver, PowerDriver, is_black_screen
from backend.core.models import (
    ActionStep,
    DeviceInfo,
    DeviceStatus,
    QaIssue,
    UiNode,
    WebInspectResult,
)
from backend.core.security import (
    MAX_BATCH_STEPS,
    MAX_BATCH_WAIT_SEC,
    allow_write,
    validate_keycode,
    validate_serial,
    validate_serials,
    validate_url,
    validate_xpath,
)
from backend.modules.native_workflow import (
    OTP_REDACTED_VALUE,
    redact_otp_payload,
    redact_otp_text,
    render_otp_template,
    validate_native_workflow_steps,
)
from backend.modules.notifications import (
    compile_notification_regex,
)
from backend.modules.notifications import (
    triage_notifications as _triage_notifications,
)

logger = logging.getLogger(__name__)
MAX_BATCH_STEP_WAIT_SEC = 10.0
DEFAULT_DISCOVERY_CACHE_TTL_SEC = 2.0
_PACKAGE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")


def _consume_discovery_task_exception(task: asyncio.Task[list[DeviceInfo]]) -> None:
    """Mark exceptions on shielded discovery tasks as retrieved if all callers cancel."""
    if not task.cancelled():
        task.exception()


def _validate_package_or_bundle_id(value: str) -> str:
    if not isinstance(value, str) or not _PACKAGE_ID_RE.fullmatch(value):
        raise ValueError(
            f"Invalid package_or_bundle_id: {value!r} "
            "(must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$)"
        )
    return value


def _b64_encode_ascii(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _validate_percentage(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(
            f"Invalid {name}: {value!r} (must be a finite number between 0.0 and 100.0)"
        )
    val = float(value)
    if not math.isfinite(val) or val < 0.0 or val > 100.0:
        raise ValueError(f"Invalid {name}: {value!r} (must be between 0.0 and 100.0)")
    return val


def _validate_bounded_int(name: str, value: int, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"Invalid {name}: {value!r} (must be an integer between {minimum} and {maximum})"
        )
    if value < minimum or value > maximum:
        raise ValueError(
            f"Invalid {name}: {value!r} (must be between {minimum} and {maximum})"
        )
    return value


def _validate_bounded_float(
    name: str, value: float, *, minimum: float, maximum: float
) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(
            f"Invalid {name}: {value!r} (must be a finite number between {minimum} and {maximum})"
        )
    val = float(value)
    if not math.isfinite(val) or val < minimum or val > maximum:
        raise ValueError(
            f"Invalid {name}: {value!r} (must be between {minimum} and {maximum})"
        )
    return val


def _validate_optional_matcher(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid {name}: {value!r} (must be a string)")
    stripped = value.strip()
    return stripped or None


def _inspect_screenshot_png(png_bytes: bytes) -> tuple[int | None, int | None, bool]:
    flag_secure = is_black_screen(png_bytes)
    width: int | None = None
    height: int | None = None
    if png_bytes:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(png_bytes)) as img:
                w, h = img.size
                width, height = int(w), int(h)
        except Exception:
            width, height = None, None
    return width, height, flag_secure


def _matches_ui_node(
    node: UiNode,
    *,
    text: str | None,
    resource_id: str | None,
    desc: str | None,
) -> bool:
    if text is not None and text not in node.text:
        return False
    if resource_id is not None and node.resource_id != resource_id:
        return False
    return desc is None or desc in node.desc


@dataclass
class LockState:
    locked: bool = False
    holder_op: str | None = None
    acquired_at: str | None = None


@dataclass
class VisualQaState:
    url: str
    qa_issues: list[QaIssue]
    black_screen_detected: bool = False


class DeviceSession:
    """Active locked session bound to a single device serial."""

    def __init__(self, fleet: Fleet, serial: str) -> None:
        self.fleet = fleet
        self.serial = serial
        self.last_black_screen_detected: bool = False

    async def take_screenshot(self) -> bytes:
        png = await self.fleet.driver.take_screenshot(self.serial)
        black = await asyncio.to_thread(is_black_screen, png)
        self.last_black_screen_detected = black
        if black:
            self.fleet.mark_status(self.serial, DeviceStatus.HITL_REQUIRED)
        return png

    async def get_ui_tree(self, xpath: str | None = None) -> list[UiNode]:
        return await self.fleet.driver.get_ui_tree(self.serial, xpath=xpath)

    async def tap_element(
        self,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        return await self.fleet.driver.tap_element(
            self.serial, text=text, resource_id=resource_id, desc=desc
        )

    async def input_text_safe(
        self,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        return await self.fleet.driver.input_text_safe(
            self.serial, text, resource_id=resource_id, clear_first=clear_first
        )

    async def tap_coordinates(self, x_pct: float, y_pct: float) -> dict[str, Any]:
        return await self.fleet.driver.tap_coordinates(self.serial, x_pct, y_pct)

    async def swipe(
        self,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        swipe_fn = getattr(self.fleet.driver, "swipe", None)
        if not callable(swipe_fn):
            raise NotImplementedError("Driver does not support swipe gestures")
        return await swipe_fn(
            self.serial, x1_pct, y1_pct, x2_pct, y2_pct, duration_ms=duration_ms
        )

    async def set_soft_keyboard(self, visible: bool | None = None) -> dict[str, Any]:
        kbd_fn = getattr(self.fleet.driver, "set_soft_keyboard", None)
        if not callable(kbd_fn):
            raise NotImplementedError("Driver does not support soft-keyboard toggling")
        return await kbd_fn(self.serial, visible=visible)

    async def keyevent(self, keycode: str | int) -> dict[str, Any]:
        return await self.fleet.driver.keyevent(self.serial, keycode)

    async def perform_action(
        self, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        action_fn = getattr(self.fleet.driver, "perform_action", None)
        if not callable(action_fn):
            raise NotImplementedError("Driver does not support unified device actions")
        return await action_fn(self.serial, action, params=params)

    async def set_scroll(self, percent: int) -> dict[str, Any]:
        return await self.fleet.driver.set_scroll(self.serial, percent)

    async def list_apps(self, *, include_system: bool = False) -> dict[str, Any]:
        return await self.fleet.driver.list_apps(self.serial, include_system=include_system)

    async def open_app(self, package_or_bundle_id: str) -> dict[str, Any]:
        return await self.fleet.driver.open_app(self.serial, package_or_bundle_id)

    async def get_notifications(self, *, limit: int = 20) -> dict[str, Any]:
        return await self.fleet.driver.get_notifications(self.serial, limit=limit)

    async def web_open_and_inspect(
        self, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        res = await self.fleet.driver.web_open_and_inspect(
            self.serial, url, clear_cache=clear_cache
        )
        if res.scroll_percent == 0:
            tracked_scroll = self.fleet.get_scroll_percent(self.serial, current_url=res.url)
            if tracked_scroll:
                res.scroll_percent = tracked_scroll
        if not res.soft_keyboard_visible and self.fleet.get_soft_keyboard_visible(self.serial):
            res.soft_keyboard_visible = True
        if res.black_screen_detected:
            self.fleet.mark_status(self.serial, DeviceStatus.HITL_REQUIRED)
        else:
            has_err = any(c.level == "error" for c in res.console_logs)
            self.fleet.mark_status(
                self.serial, DeviceStatus.ERROR if has_err else DeviceStatus.IDLE
            )
        self.fleet.set_cached_inspect(self.serial, res)
        self.fleet._visual_qa_cache.pop(self.serial, None)
        return res

    def _mark_black_screen_hitl(
        self, clean_url: str, cached: WebInspectResult | None = None
    ) -> None:
        self.fleet.mark_status(self.serial, DeviceStatus.HITL_REQUIRED)
        self.fleet.set_visual_qa_state(
            self.serial, clean_url, [], black_screen_detected=True
        )
        if cached is not None:
            cached.black_screen_detected = True
            cached.qa_issues = []

    async def _detect_live_black_screen(
        self, clean_url: str, cached: WebInspectResult | None
    ) -> bool:
        png = await self.fleet.driver.take_screenshot(self.serial)
        if await asyncio.to_thread(is_black_screen, png):
            self._mark_black_screen_hitl(clean_url, cached)
            return True
        return False

    async def run_visual_qa(self, url: str, fresh: bool = False) -> list[QaIssue]:
        clean_url = validate_url(url)
        cached = self.fleet.get_cached_inspect(self.serial)
        if cached and cached.url != clean_url:
            self.fleet.evict_cached_inspect(self.serial)
            cached = None
        is_stale = self.fleet.is_inspect_screenshot_stale(self.serial)
        if (
            not fresh
            and not is_stale
            and cached
            and cached.url == clean_url
            and cached.black_screen_detected
        ):
            self._mark_black_screen_hitl(clean_url)
            return []

        has_cached_verdict = (
            not fresh
            and not is_stale
            and cached is not None
            and cached.url == clean_url
            and bool(cached.screenshot_b64)
        )
        if has_cached_verdict:
            issues = await self.fleet.driver.run_visual_qa(self.serial, clean_url)
        else:
            dev = await self.fleet.driver.get_device(self.serial)
            same_url = dev.current_url == clean_url
            if same_url and await self._detect_live_black_screen(clean_url, cached):
                return []

            issues = await self.fleet.driver.run_visual_qa(self.serial, clean_url)
            if not same_url and await self._detect_live_black_screen(clean_url, cached):
                return []

        if cached is None and self.fleet.get_status_override(self.serial) in {
            DeviceStatus.ERROR,
            DeviceStatus.HITL_REQUIRED,
        }:
            self.fleet.mark_status(self.serial, DeviceStatus.IDLE)

        self.fleet.set_visual_qa_state(
            self.serial, clean_url, issues, black_screen_detected=False
        )
        if cached and cached.url == clean_url:
            cached.black_screen_detected = False
            cached.qa_issues = issues
        return issues


class Fleet:
    """Coordinates device access with per-serial asyncio.Lock serialization."""

    def __init__(
        self,
        driver: DeviceDriver,
        power_driver: PowerDriver | None = None,
        discovery_cache_ttl_sec: float = DEFAULT_DISCOVERY_CACHE_TTL_SEC,
    ) -> None:
        if (
            isinstance(discovery_cache_ttl_sec, bool)
            or not isinstance(discovery_cache_ttl_sec, int | float)
            or not math.isfinite(discovery_cache_ttl_sec)
            or discovery_cache_ttl_sec < 0.0
        ):
            raise ValueError(
                f"Invalid discovery_cache_ttl_sec: {discovery_cache_ttl_sec!r} "
                "(must be a finite non-negative number)"
            )
        self.driver = driver
        self.power_driver = power_driver
        self._discovery_cache_ttl_sec: float = float(discovery_cache_ttl_sec)
        self._discovery_cache: list[DeviceInfo] | None = None
        self._discovery_cache_updated_at: float | None = None
        self._discovery_inflight: asyncio.Task[list[DeviceInfo]] | None = None
        self._discovery_generation: int = 0
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_states: dict[str, LockState] = {}
        self._lock_waiters: dict[str, int] = {}
        self._inspect_cache: dict[str, WebInspectResult] = {}
        self._stale_inspect_screenshots: set[str] = set()
        self._visual_qa_cache: dict[str, VisualQaState] = {}
        self._status_overrides: dict[str, DeviceStatus] = {}
        self._job_titles: dict[str, str | None] = {}
        self._scroll_positions: dict[str, int] = {}
        self._soft_keyboard_states: dict[str, bool] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def _lock_for(self, serial: str) -> asyncio.Lock:
        clean = validate_serial(serial)
        if clean not in self._locks:
            self._locks[clean] = asyncio.Lock()
            self._lock_states[clean] = LockState()
        return self._locks[clean]

    def get_lock_state(self, serial: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        state = self._lock_states.get(clean, LockState())
        return {
            "serial": clean,
            "locked": state.locked,
            "holder_op": state.holder_op,
            "acquired_at": state.acquired_at,
        }

    def mark_status(self, serial: str, status: DeviceStatus) -> None:
        self._status_overrides[validate_serial(serial)] = status

    def get_status_override(self, serial: str) -> DeviceStatus | None:
        return self._status_overrides.get(validate_serial(serial))

    def set_active_job(self, serial: str, title: str | None) -> None:
        self._job_titles[validate_serial(serial)] = title

    def _update_cached_device_url(self, serial: str, url: str) -> None:
        if self._discovery_cache is None:
            return
        for dev in self._discovery_cache:
            if dev.serial == serial:
                dev.current_url = url
                break

    def set_cached_inspect(self, serial: str, result: WebInspectResult) -> None:
        clean = validate_serial(serial)
        self._inspect_cache[clean] = result
        self._stale_inspect_screenshots.discard(clean)
        self._update_cached_device_url(clean, result.url)

    def get_cached_inspect(self, serial: str) -> WebInspectResult | None:
        return self._inspect_cache.get(validate_serial(serial))

    def evict_cached_inspect(self, serial: str) -> None:
        clean = validate_serial(serial)
        self._inspect_cache.pop(clean, None)
        self._stale_inspect_screenshots.discard(clean)

    def _clear_device_state(self, serial: str) -> None:
        clean = validate_serial(serial)
        self._inspect_cache.pop(clean, None)
        self._stale_inspect_screenshots.discard(clean)
        self._visual_qa_cache.pop(clean, None)
        self._status_overrides.pop(clean, None)
        self._job_titles.pop(clean, None)
        self._scroll_positions.pop(clean, None)
        self._soft_keyboard_states.pop(clean, None)
        if self._discovery_cache is not None:
            self._discovery_cache = [
                dev for dev in self._discovery_cache if dev.serial != clean
            ]

    def is_inspect_screenshot_stale(self, serial: str) -> bool:
        return validate_serial(serial) in self._stale_inspect_screenshots

    async def refresh_stale_inspect_screenshot(self, serial: str) -> WebInspectResult | None:
        clean = validate_serial(serial)
        cached = self._inspect_cache.get(clean)
        if cached is None:
            self._stale_inspect_screenshots.discard(clean)
            return None
        if clean not in self._stale_inspect_screenshots:
            return cached
        async with self.session(clean, "refresh_inspect_screenshot") as sess:
            cached = self._inspect_cache.get(clean)
            if cached is None:
                self._stale_inspect_screenshots.discard(clean)
                return None
            if clean not in self._stale_inspect_screenshots:
                return cached
            png = await sess.take_screenshot()
            cached.black_screen_detected = sess.last_black_screen_detected
            cached.screenshot_b64 = await asyncio.to_thread(_b64_encode_ascii, png)
            self._stale_inspect_screenshots.discard(clean)
            return cached

    def set_visual_qa_state(
        self,
        serial: str,
        url: str,
        qa_issues: list[QaIssue],
        *,
        black_screen_detected: bool = False,
    ) -> VisualQaState:
        state = VisualQaState(
            url=url,
            qa_issues=list(qa_issues),
            black_screen_detected=black_screen_detected,
        )
        clean = validate_serial(serial)
        self._visual_qa_cache[clean] = state
        self._update_cached_device_url(clean, url)
        return state

    def get_visual_qa_state(self, serial: str) -> VisualQaState | None:
        return self._visual_qa_cache.get(validate_serial(serial))

    def clear_visual_qa_state(self, serial: str | None = None) -> list[str]:
        """Clear persisted Visual QA issues for one serial or the entire fleet."""
        if serial is not None:
            clean = validate_serial(serial)
            had_visual_qa = self._visual_qa_cache.pop(clean, None) is not None
            cached = self._inspect_cache.get(clean)
            had_inspect_issues = bool(cached is not None and cached.qa_issues)
            if cached is not None:
                cached.qa_issues = []
            return [clean] if (had_visual_qa or had_inspect_issues) else []
        cleared: set[str] = set(self._visual_qa_cache)
        self._visual_qa_cache.clear()
        for key, cached in self._inspect_cache.items():
            if cached.qa_issues:
                cleared.add(key)
                cached.qa_issues = []
        return sorted(cleared)

    def get_scroll_percent(self, serial: str, *, current_url: str | None = None) -> int:
        clean = validate_serial(serial)
        if clean in self._scroll_positions:
            return self._scroll_positions[clean]
        cached = self._inspect_cache.get(clean)
        if cached and (current_url is None or cached.url == current_url):
            return cached.scroll_percent
        return 0

    def get_soft_keyboard_visible(self, serial: str) -> bool:
        return self._soft_keyboard_states.get(validate_serial(serial), False)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def invalidate_discovery_cache(self) -> None:
        self._discovery_generation += 1
        self._discovery_cache = None
        self._discovery_cache_updated_at = None
        self._discovery_inflight = None

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "devices_changed":
            self.invalidate_discovery_cache()
        msg = {
            "type": event_type,
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
        for q in list(self._subscribers):
            if q.full():
                with suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with suppress(asyncio.QueueFull):
                q.put_nowait(msg)

    @asynccontextmanager
    async def session(self, serial: str, operation: str = "op") -> AsyncIterator[DeviceSession]:
        """Acquire exclusive lock for `serial` and yield a DeviceSession."""
        clean = validate_serial(serial)
        await self.driver.get_device(clean)
        lock = self._lock_for(clean)
        self._lock_waiters[clean] = self._lock_waiters.get(clean, 0) + 1
        acquired = False
        released_state: dict[str, Any] | None = None
        try:
            await lock.acquire()
            acquired = True
            self._lock_states[clean] = LockState(
                locked=True,
                holder_op=operation,
                acquired_at=datetime.now(UTC).isoformat(),
            )
            await self.broadcast("lock_changed", self.get_lock_state(clean))
            yield DeviceSession(self, clean)
        except KeyError:
            self._clear_device_state(clean)
            raise
        finally:
            if acquired:
                self._lock_states[clean] = LockState(
                    locked=False, holder_op=None, acquired_at=None
                )
                released_state = self.get_lock_state(clean)
                lock.release()
            remaining = self._lock_waiters.get(clean, 1) - 1
            if remaining <= 0:
                self._lock_waiters.pop(clean, None)
            else:
                self._lock_waiters[clean] = remaining
            if (
                not lock.locked()
                and self._lock_waiters.get(clean, 0) == 0
                and self._locks.get(clean) is lock
            ):
                self._locks.pop(clean, None)
                self._lock_states.pop(clean, None)
            if released_state is not None:
                await self.broadcast("lock_changed", released_state)

    def _materialize_devices(self, devices: list[DeviceInfo]) -> list[DeviceInfo]:
        materialized: list[DeviceInfo] = []
        for dev in devices:
            copy = dev.model_copy(deep=True)
            if copy.serial in self._status_overrides:
                copy.status = self._status_overrides[copy.serial]
            if copy.serial in self._job_titles:
                copy.active_job = self._job_titles[copy.serial]
            materialized.append(copy)
        return materialized

    async def _run_discovery_scan(self, generation: int) -> list[DeviceInfo]:
        current_task = asyncio.current_task()
        try:
            devices = await self.driver.list_devices()
            snapshot = [dev.model_copy(deep=True) for dev in devices]
            if self._discovery_generation == generation:
                self._discovery_cache = snapshot
                self._discovery_cache_updated_at = time.monotonic()
            return snapshot
        finally:
            if self._discovery_inflight is current_task:
                self._discovery_inflight = None

    async def list_devices(self, *, force_refresh: bool = False) -> list[DeviceInfo]:
        if (
            not force_refresh
            and self._discovery_cache is not None
            and self._discovery_cache_updated_at is not None
            and (time.monotonic() - self._discovery_cache_updated_at)
            < self._discovery_cache_ttl_sec
        ):
            return self._materialize_devices(self._discovery_cache)

        task = self._discovery_inflight
        if task is None or task.done():
            generation = self._discovery_generation
            task = asyncio.create_task(self._run_discovery_scan(generation))
            task.add_done_callback(_consume_discovery_task_exception)
            self._discovery_inflight = task

        snapshot = await asyncio.shield(task)
        return self._materialize_devices(snapshot)

    async def get_device(self, serial: str) -> DeviceInfo:
        clean = validate_serial(serial)
        dev = await self.driver.get_device(clean)
        if clean in self._status_overrides:
            dev.status = self._status_overrides[clean]
        if clean in self._job_titles:
            dev.active_job = self._job_titles[clean]
        return dev

    async def resolve_serials(self, serials: list[str] | None) -> list[str]:
        if serials:
            return validate_serials(serials)
        return [d.serial for d in await self.list_devices()]

    async def take_screenshot(self, serial: str) -> bytes:
        async with self.session(serial, "take_screenshot") as sess:
            return await sess.take_screenshot()

    async def get_screenshot_info(
        self, serial: str, *, include_base64: bool = True
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not isinstance(include_base64, bool):
            raise ValueError(
                f"Invalid include_base64: {include_base64!r} (must be a boolean)"
            )
        png_bytes = await self.take_screenshot(clean)
        width, height, flag_secure_suspected = await asyncio.to_thread(
            _inspect_screenshot_png, png_bytes
        )
        image_base64 = (
            await asyncio.to_thread(_b64_encode_ascii, png_bytes)
            if include_base64
            else None
        )
        return {
            "serial": clean,
            "mime_type": "image/png",
            "byte_length": len(png_bytes),
            "width": width,
            "height": height,
            "flag_secure_suspected": flag_secure_suspected,
            "image_base64": image_base64,
        }

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        clean = validate_serial(serial)
        clean_xpath = validate_xpath(xpath)
        async with self.session(clean, "get_ui_tree") as sess:
            return await sess.get_ui_tree(xpath=clean_xpath)

    async def wait_for_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
        xpath: str | None = None,
        timeout_sec: float = 10.0,
        poll_interval_sec: float = 0.5,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_text = _validate_optional_matcher("text", text)
        clean_resource_id = _validate_optional_matcher("resource_id", resource_id)
        clean_desc = _validate_optional_matcher("desc", desc)
        raw_xpath = _validate_optional_matcher("xpath", xpath)
        clean_xpath = validate_xpath(raw_xpath) if raw_xpath is not None else None
        if not any((clean_text, clean_resource_id, clean_desc, clean_xpath)):
            raise ValueError(
                "wait_for_element requires at least one non-empty selector: "
                "text, resource_id, desc, or xpath"
            )
        clean_timeout = _validate_bounded_float(
            "timeout_sec", timeout_sec, minimum=0.1, maximum=30.0
        )
        clean_poll = _validate_bounded_float(
            "poll_interval_sec", poll_interval_sec, minimum=0.05, maximum=5.0
        )

        start = time.monotonic()
        deadline = start + clean_timeout
        attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if attempts > 0 and remaining <= 0:
                elapsed = time.monotonic() - start
                return {
                    "found": False,
                    "serial": clean,
                    "attempts": attempts,
                    "elapsed_sec": round(elapsed, 3),
                    "element": None,
                }
            attempts += 1
            try:
                nodes = await asyncio.wait_for(
                    self.get_ui_tree(clean, xpath=clean_xpath),
                    timeout=max(0.01, remaining),
                )
            except TimeoutError:
                elapsed = time.monotonic() - start
                return {
                    "found": False,
                    "serial": clean,
                    "attempts": attempts,
                    "elapsed_sec": round(elapsed, 3),
                    "element": None,
                }
            for node in nodes:
                if _matches_ui_node(
                    node,
                    text=clean_text,
                    resource_id=clean_resource_id,
                    desc=clean_desc,
                ):
                    elapsed = time.monotonic() - start
                    return {
                        "found": True,
                        "serial": clean,
                        "attempts": attempts,
                        "elapsed_sec": round(elapsed, 3),
                        "element": node.model_dump(by_alias=True),
                    }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                elapsed = time.monotonic() - start
                return {
                    "found": False,
                    "serial": clean,
                    "attempts": attempts,
                    "elapsed_sec": round(elapsed, 3),
                    "element": None,
                }
            await asyncio.sleep(min(clean_poll, remaining))

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        async with self.session(serial, "tap_element") as sess:
            return await sess.tap_element(text=text, resource_id=resource_id, desc=desc)

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        async with self.session(serial, "input_text_safe") as sess:
            return await sess.input_text_safe(
                text, resource_id=resource_id, clear_first=clear_first
            )

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_x = _validate_percentage("x_pct", x_pct)
        clean_y = _validate_percentage("y_pct", y_pct)
        async with self.session(clean, "tap_coordinates") as sess:
            res = await sess.tap_coordinates(clean_x, clean_y)
        self.clear_visual_qa_state(clean)
        return res

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_x1 = _validate_percentage("x1_pct", x1_pct)
        clean_y1 = _validate_percentage("y1_pct", y1_pct)
        clean_x2 = _validate_percentage("x2_pct", x2_pct)
        clean_y2 = _validate_percentage("y2_pct", y2_pct)
        clean_duration = _validate_bounded_int("duration_ms", duration_ms, minimum=50, maximum=3000)
        if not callable(getattr(self.driver, "swipe", None)):
            raise NotImplementedError("Driver does not support swipe gestures")
        async with self.session(clean, "swipe") as sess:
            res = await sess.swipe(
                clean_x1, clean_y1, clean_x2, clean_y2, duration_ms=clean_duration
            )
        self.clear_visual_qa_state(clean)
        return res

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not callable(getattr(self.driver, "set_soft_keyboard", None)):
            raise NotImplementedError("Driver does not support soft-keyboard toggling")
        async with self.session(clean, "set_soft_keyboard") as sess:
            res = await sess.set_soft_keyboard(visible=visible)
            visible_state = bool(res.get("soft_keyboard_visible", False))
            self._soft_keyboard_states[clean] = visible_state
            cached = self.get_cached_inspect(clean)
            if cached:
                cached.soft_keyboard_visible = visible_state
                self._stale_inspect_screenshots.add(clean)
        await self.broadcast("soft_keyboard_changed", res)
        return res

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        clean = validate_serial(serial)
        if isinstance(keycode, bool):
            raise ValueError(f"Invalid keycode: {keycode!r}")
        clean_keycode = validate_keycode(keycode)
        async with self.session(clean, "keyevent") as sess:
            res = await sess.keyevent(clean_keycode)
        self.clear_visual_qa_state(clean)
        return res

    async def perform_action(
        self, serial: str, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not isinstance(action, str) or not action.strip():
            raise ValueError(f"Invalid action: {action!r}")
        clean_action = action.strip()
        action_fn = getattr(self.driver, "perform_action", None)
        if not callable(action_fn):
            raise NotImplementedError("Driver does not support unified device actions")
        async with self.session(clean, f"action:{clean_action}") as sess:
            res = await sess.perform_action(clean_action, params=params)
        self.clear_visual_qa_state(clean)
        return res

    def _record_scroll_state(self, serial: str, res: dict[str, Any]) -> None:
        scroll_percent = int(res["scroll_percent"])
        self._scroll_positions[serial] = scroll_percent
        cached = self.get_cached_inspect(serial)
        if cached:
            cached.scroll_percent = scroll_percent
            self._stale_inspect_screenshots.add(serial)

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_percent = _validate_bounded_int("percent", percent, minimum=0, maximum=100)
        async with self.session(clean, "set_scroll") as sess:
            res = await sess.set_scroll(clean_percent)
            self._record_scroll_state(clean, res)
            self.clear_visual_qa_state(clean)
            return res

    async def list_apps(self, serial: str, *, include_system: bool = False) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not isinstance(include_system, bool):
            raise ValueError(
                f"Invalid include_system: {include_system!r} (must be a boolean)"
            )
        async with self.session(clean, "list_apps") as sess:
            return await sess.list_apps(include_system=include_system)

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_pkg = _validate_package_or_bundle_id(package_or_bundle_id)
        async with self.session(clean, "open_app") as sess:
            res = await sess.open_app(clean_pkg)
        if res.get("ok"):
            self.clear_visual_qa_state(clean)
        return res

    async def get_notifications(self, serial: str, *, limit: int = 20) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_limit = _validate_bounded_int("limit", limit, minimum=1, maximum=100)
        async with self.session(clean, "get_notifications") as sess:
            return await sess.get_notifications(limit=clean_limit)

    async def triage_notifications(
        self,
        serial: str,
        *,
        package: str | None = None,
        query: str | None = None,
        regex: str | None = None,
        otp_only: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        if package is not None and not isinstance(package, str):
            raise ValueError(f"Invalid package: {package!r} (must be a string)")
        if query is not None and not isinstance(query, str):
            raise ValueError(f"Invalid query: {query!r} (must be a string)")
        compile_notification_regex(regex)
        if not isinstance(otp_only, bool):
            raise ValueError(f"Invalid otp_only: {otp_only!r} (must be a boolean)")
        clean_limit = _validate_bounded_int("limit", limit, minimum=1, maximum=100)

        raw = await self.get_notifications(clean, limit=100)
        triaged = await asyncio.to_thread(
            _triage_notifications,
            raw.get("notifications", []),
            package=package,
            query=query,
            regex=regex,
            otp_only=otp_only,
            limit=clean_limit,
        )
        result: dict[str, Any] = {
            "serial": clean,
            "supported": raw.get("supported", True),
            **triaged,
        }
        if "reason" in raw:
            result["reason"] = raw["reason"]
        if "ok" in raw:
            result["ok"] = raw["ok"]
        if "error" in raw:
            result["error"] = raw["error"]
        return result

    async def wait_for_notification(
        self,
        serial: str,
        *,
        package: str | None = None,
        query: str | None = None,
        regex: str | None = None,
        otp_only: bool = False,
        timeout_s: float = 10.0,
        poll_interval_s: float = 0.5,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        if package is not None and not isinstance(package, str):
            raise ValueError(f"Invalid package: {package!r} (must be a string)")
        if query is not None and not isinstance(query, str):
            raise ValueError(f"Invalid query: {query!r} (must be a string)")
        compile_notification_regex(regex)
        if not isinstance(otp_only, bool):
            raise ValueError(f"Invalid otp_only: {otp_only!r} (must be a boolean)")
        clean_timeout = _validate_bounded_float(
            "timeout_s", timeout_s, minimum=0.1, maximum=60.0
        )
        clean_poll = _validate_bounded_float(
            "poll_interval_s", poll_interval_s, minimum=0.05, maximum=5.0
        )
        await self.driver.get_device(clean)

        start = time.monotonic()
        deadline = start + clean_timeout
        attempts = 0
        while True:
            remaining = deadline - time.monotonic()
            if attempts > 0 and remaining <= 0:
                return {
                    "found": False,
                    "timed_out": True,
                    "serial": clean,
                    "elapsed_s": round(time.monotonic() - start, 3),
                    "notification": None,
                    "otp_codes": [],
                }
            attempts += 1
            try:
                raw = await asyncio.wait_for(
                    self.get_notifications(clean, limit=100),
                    timeout=max(0.01, remaining),
                )
            except TimeoutError:
                return {
                    "found": False,
                    "timed_out": True,
                    "serial": clean,
                    "elapsed_s": round(time.monotonic() - start, 3),
                    "notification": None,
                    "otp_codes": [],
                }

            if raw.get("supported") is False:
                return {
                    "found": False,
                    "timed_out": False,
                    "supported": False,
                    "reason": raw.get("reason", "get_notifications is not supported"),
                    "serial": clean,
                    "elapsed_s": round(time.monotonic() - start, 3),
                    "notification": None,
                    "otp_codes": [],
                }

            triaged = await asyncio.to_thread(
                _triage_notifications,
                raw.get("notifications", []),
                package=package,
                query=query,
                regex=regex,
                otp_only=otp_only,
                limit=1,
            )
            if triaged["items"]:
                matched = triaged["items"][0]
                return {
                    "found": True,
                    "timed_out": False,
                    "serial": clean,
                    "elapsed_s": round(time.monotonic() - start, 3),
                    "notification": matched,
                    "otp_codes": list(matched.get("otp_codes", [])),
                }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "found": False,
                    "timed_out": True,
                    "serial": clean,
                    "elapsed_s": round(time.monotonic() - start, 3),
                    "notification": None,
                    "otp_codes": [],
                }
            await asyncio.sleep(min(clean_poll, remaining))

    async def run_native_workflow(
        self,
        serial: str,
        steps: list[dict[str, Any]],
        *,
        hitl_on_failure: bool = True,
        workflow_name: str | None = None,
    ) -> dict[str, Any]:
        """Run validated native steps sequentially without holding a monolithic lock."""
        clean = validate_serial(serial)
        if not isinstance(hitl_on_failure, bool):
            raise ValueError(
                f"Invalid hitl_on_failure: {hitl_on_failure!r} (must be a boolean)"
            )
        if workflow_name is not None and not isinstance(workflow_name, str):
            raise ValueError(
                f"Invalid workflow_name: {workflow_name!r} (must be a string)"
            )
        normalized_steps = validate_native_workflow_steps(steps)
        await self.driver.get_device(clean)

        captured_otp: str | None = None
        otp_secrets: set[str] = set()
        completed_steps = 0
        step_results: list[dict[str, Any]] = []

        async def _fail_workflow(idx: int, action: str, error: str) -> dict[str, Any]:
            safe_error = redact_otp_text(error, otp_secrets)
            step_results.append(
                {
                    "step_index": idx,
                    "action": action,
                    "status": "failed",
                    "error": safe_error,
                }
            )
            hitl_triggered = False
            if hitl_on_failure:
                self.mark_status(clean, DeviceStatus.HITL_REQUIRED)
                await self.broadcast(
                    "cockpit_focus",
                    {
                        "action": "live_touch",
                        "mode": "live_touch",
                        "serial": clean,
                        "source": "native_workflow",
                        "reason": safe_error,
                        "workflow_name": workflow_name,
                        "failed_step_index": idx,
                        "failed_action": action,
                    },
                )
                hitl_triggered = True
            return {
                "status": "hitl_required" if hitl_triggered else "failed",
                "serial": clean,
                "workflow_name": workflow_name,
                "completed_steps": completed_steps,
                "failed_step_index": idx,
                "failed_action": action,
                "error": safe_error,
                "hitl_triggered": hitl_triggered,
                "captured_otp": OTP_REDACTED_VALUE if captured_otp is not None else None,
                "otp_captured": captured_otp is not None,
                "step_results": redact_otp_payload(step_results, otp_secrets),
            }

        for idx, step in enumerate(normalized_steps):
            action = step["action"]
            try:
                if action == "open_app":
                    res = await self.open_app(clean, step["package"])
                    if res.get("ok") is False:
                        err = str(
                            res.get("reason")
                            or res.get("output")
                            or f"open_app failed for {step['package']}"
                        )
                        return await _fail_workflow(idx, action, err)
                elif action == "wait_for_element":
                    res = await self.wait_for_element(
                        clean,
                        text=step["text"],
                        resource_id=step["resource_id"],
                        desc=step["content_desc"],
                        timeout_sec=step["timeout_s"],
                        poll_interval_sec=step["poll_interval_s"],
                    )
                    if not res.get("found"):
                        return await _fail_workflow(
                            idx,
                            action,
                            f"Timed out waiting for element after {step['timeout_s']}s",
                        )
                elif action == "tap_element":
                    res = await self.tap_element(
                        clean,
                        text=step["text"],
                        resource_id=step["resource_id"],
                        desc=step["content_desc"],
                    )
                    if res.get("ok") is False or res.get("status") in {
                        "not_found",
                        "error",
                        "failed",
                    }:
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("reason") or "tap_element target not found"),
                        )
                elif action == "input_text":
                    rendered = render_otp_template(step["text"], captured_otp)
                    res = await self.input_text_safe(
                        clean,
                        rendered,
                        resource_id=step["resource_id"],
                        clear_first=step["clear_first"],
                    )
                    if res.get("ok") is False or res.get("status") in {
                        "not_found",
                        "error",
                        "failed",
                    }:
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("reason") or "input_text failed"),
                        )
                elif action == "wait_for_notification":
                    res = await self.wait_for_notification(
                        clean,
                        package=step["package"],
                        query=step["query"],
                        regex=step["regex"],
                        otp_only=step["otp_only"],
                        timeout_s=step["timeout_s"],
                        poll_interval_s=step["poll_interval_s"],
                    )
                    if not res.get("found"):
                        err = str(
                            res.get("reason")
                            or f"Timed out waiting for notification after {step['timeout_s']}s"
                        )
                        return await _fail_workflow(idx, action, err)
                    otp_codes = res.get("otp_codes") or []
                    for code in otp_codes:
                        if code:
                            otp_secrets.add(str(code))
                    if step["save_otp"] and otp_codes:
                        captured_otp = str(otp_codes[0])
                elif action == "keyevent":
                    res = await self.keyevent(clean, step["key"])
                    if res.get("ok") is False or res.get("status") in {"error", "failed"}:
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("reason") or f"keyevent {step['key']} failed"),
                        )
                else:  # pragma: no cover
                    raise ValueError(f"Unsupported action: {action}")
            except Exception as exc:
                return await _fail_workflow(idx, action, str(exc))

            completed_steps += 1
            sanitized_res = redact_otp_payload(res, otp_secrets)
            step_results.append(
                {"step_index": idx, "action": action, "status": "ok", "result": sanitized_res}
            )

        return {
            "status": "completed",
            "serial": clean,
            "workflow_name": workflow_name,
            "completed_steps": completed_steps,
            "failed_step_index": None,
            "failed_action": None,
            "error": None,
            "hitl_triggered": False,
            "captured_otp": OTP_REDACTED_VALUE if captured_otp is not None else None,
            "otp_captured": captured_otp is not None,
            "step_results": redact_otp_payload(step_results, otp_secrets),
        }

    async def batch_actions(
        self,
        serial: str,
        steps: list[ActionStep | dict[str, Any]],
        return_ui_tree: bool = True,
    ) -> dict[str, Any]:
        """Execute multiple deterministic steps under a single Fleet.session(serial) lock."""
        clean = validate_serial(serial)
        if len(steps) > MAX_BATCH_STEPS:
            raise ValueError(
                f"Too many batch steps: {len(steps)} exceeds maximum of {MAX_BATCH_STEPS}"
            )
        parsed_steps: list[ActionStep] = []
        for raw_step in steps:
            if isinstance(raw_step, dict):
                raw_action = raw_step.get("action")
                if raw_action == "scroll":
                    raw_percent = raw_step.get("percent", 0)
                    if isinstance(raw_percent, bool):
                        raise ValueError(
                            f"Invalid percent: {raw_percent!r} "
                            "(must be an integer between 0 and 100)"
                        )
                elif raw_action == "wait":
                    raw_seconds = raw_step.get("seconds", 0.2)
                    if isinstance(raw_seconds, bool):
                        raise ValueError(
                            f"Invalid wait duration: {raw_seconds!r} "
                            f"(must be between 0.0 and {MAX_BATCH_STEP_WAIT_SEC:.1f}s)"
                        )
            parsed_steps.append(
                raw_step
                if isinstance(raw_step, ActionStep)
                else ActionStep.model_validate(raw_step)
            )
        total_wait_sec = 0.0
        validated_urls: dict[int, str] = {}
        for idx, step in enumerate(parsed_steps):
            if step.action == "wait":
                if (
                    isinstance(step.seconds, bool)
                    or not math.isfinite(step.seconds)
                    or step.seconds < 0.0
                    or step.seconds > MAX_BATCH_STEP_WAIT_SEC
                ):
                    raise ValueError(
                        f"Invalid wait duration: {step.seconds!r} "
                        f"(must be between 0.0 and {MAX_BATCH_STEP_WAIT_SEC:.1f}s)"
                    )
                total_wait_sec += step.seconds
            elif step.action == "open_url":
                if not step.url:
                    raise ValueError("open_url step requires url")
                validated_urls[idx] = validate_url(step.url)
            elif step.action == "scroll":
                _validate_bounded_int("percent", step.percent, minimum=0, maximum=100)
        if total_wait_sec > MAX_BATCH_WAIT_SEC:
            raise ValueError(
                f"Total wait duration {total_wait_sec:.2f}s exceeds maximum of "
                f"{MAX_BATCH_WAIT_SEC:.2f}s"
            )
        results: list[dict[str, Any]] = []
        async with self.session(clean, "batch_actions") as sess:
            for idx, step in enumerate(parsed_steps):
                if step.action == "tap":
                    out = await sess.tap_element(
                        text=step.text, resource_id=step.resource_id, desc=step.desc
                    )
                elif step.action == "input_text":
                    out = await sess.input_text_safe(
                        step.text or "",
                        resource_id=step.resource_id,
                        clear_first=step.clear_first,
                    )
                elif step.action == "open_url":
                    inspect_res = await sess.web_open_and_inspect(validated_urls[idx])
                    out = {"status": "ok", "url": inspect_res.url, "lcp_sec": inspect_res.lcp_sec}
                elif step.action == "reload":
                    dev = await self.driver.get_device(clean)
                    inspect_res = await sess.web_open_and_inspect(dev.current_url, clear_cache=True)
                    out = {"status": "ok", "url": inspect_res.url}
                elif step.action == "scroll":
                    out = await sess.set_scroll(step.percent)
                    self._record_scroll_state(clean, out)
                elif step.action == "wait":
                    await asyncio.sleep(step.seconds)
                    out = {"status": "ok", "waited_sec": step.seconds}
                else:
                    raise ValueError(f"Unsupported action: {step.action}")

                results.append({"step": idx + 1, "action": step.action, "result": out})
                if out.get("status") == "not_found":
                    break

            ui_tree = (
                [node.model_dump(by_alias=True) for node in await sess.get_ui_tree()]
                if return_ui_tree
                else []
            )
        self.clear_visual_qa_state(clean)
        return {
            "status": "ok",
            "serial": clean,
            "executed": len(results),
            "results": results,
            "ui_tree": ui_tree,
        }

    async def _gather_per_serial[T](
        self,
        serials: list[str],
        operation: str,
        worker: Callable[[str], Coroutine[Any, Any, T]],
    ) -> tuple[list[tuple[str, T]], list[tuple[str, Exception]]]:
        if not serials:
            return [], []
        raw_results = await asyncio.gather(
            *(worker(serial) for serial in serials),
            return_exceptions=True,
        )
        for item in raw_results:
            if isinstance(item, BaseException) and not isinstance(item, Exception):
                raise item
        succeeded: list[tuple[str, T]] = []
        failed: list[tuple[str, Exception]] = []
        for serial, item in zip(serials, raw_results, strict=True):
            if isinstance(item, Exception):
                failed.append((serial, item))
                logger.warning("Fleet %s failed for serial %s: %s", operation, serial, item)
            else:
                succeeded.append((serial, item))
        return succeeded, failed

    async def web_sync_and_inspect(
        self,
        serials: list[str] | None,
        url: str,
        clear_cache: bool = False,
    ) -> list[WebInspectResult]:
        clean_url = validate_url(url)
        targets = await self.resolve_serials(serials)

        async def _inspect_one(serial: str) -> WebInspectResult:
            async with self.session(serial, "web_sync_and_inspect") as sess:
                return await sess.web_open_and_inspect(clean_url, clear_cache=clear_cache)

        succeeded, failed = await self._gather_per_serial(
            targets, "web_sync_and_inspect", _inspect_one
        )
        if targets and not succeeded:
            raise failed[0][1]
        succeeded_serials = [serial for serial, _ in succeeded]
        results = [res for _, res in succeeded]
        payload: dict[str, Any] = {
            "url": clean_url,
            "serials": succeeded_serials,
            "count": len(results),
        }
        if failed:
            payload["failed_serials"] = [serial for serial, _ in failed]
            payload["errors"] = {
                serial: str(exc) or type(exc).__name__ for serial, exc in failed
            }
        await self.broadcast("qa_sync_completed", payload)
        return results

    async def collect_inspections_for_audit(
        self,
        url: str,
        serials: list[str] | None = None,
    ) -> tuple[list[DeviceInfo], dict[str, WebInspectResult]]:
        clean_url = validate_url(url)
        clean_serials = validate_serials(serials) if serials is not None else None
        devices = await self.list_devices()
        if clean_serials is not None:
            allowed = set(clean_serials)
            devices = [d for d in devices if d.serial in allowed]

        inspections: dict[str, WebInspectResult] = {}
        missing: list[str] = []
        stale: list[str] = []
        for dev in devices:
            cached = self.get_cached_inspect(dev.serial)
            if cached and cached.url == clean_url:
                inspections[dev.serial] = cached
                if self.is_inspect_screenshot_stale(dev.serial):
                    stale.append(dev.serial)
            else:
                missing.append(dev.serial)

        async def _sync_initial_missing() -> tuple[list[WebInspectResult], Exception | None]:
            try:
                return await self.web_sync_and_inspect(missing, clean_url), None
            except Exception as exc:
                return [], exc

        refreshed_ok: list[tuple[str, WebInspectResult | None]] = []
        refreshed_failed: list[tuple[str, Exception]] = []
        initial_synced_results: list[WebInspectResult] = []
        initial_missing_error: Exception | None = None

        if stale and missing:
            (refreshed_ok, refreshed_failed), (
                initial_synced_results,
                initial_missing_error,
            ) = await asyncio.gather(
                self._gather_per_serial(
                    stale,
                    "collect_inspections_for_audit",
                    self.refresh_stale_inspect_screenshot,
                ),
                _sync_initial_missing(),
            )
        elif stale:
            refreshed_ok, refreshed_failed = await self._gather_per_serial(
                stale,
                "collect_inspections_for_audit",
                self.refresh_stale_inspect_screenshot,
            )
        elif missing:
            initial_synced_results, initial_missing_error = await _sync_initial_missing()

        first_error: Exception | None = None
        fallback_missing: list[str] = []
        if refreshed_failed and first_error is None:
            first_error = refreshed_failed[0][1]
        for serial, _ in refreshed_failed:
            inspections.pop(serial, None)
        for serial, refreshed in refreshed_ok:
            if refreshed and refreshed.url == clean_url:
                inspections[serial] = refreshed
            else:
                inspections.pop(serial, None)
                fallback_missing.append(serial)

        if initial_missing_error is not None:
            if first_error is None:
                first_error = initial_missing_error
        else:
            for res in initial_synced_results:
                inspections[res.serial] = res

        if fallback_missing:
            try:
                fallback_results = await self.web_sync_and_inspect(fallback_missing, clean_url)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
            else:
                for res in fallback_results:
                    inspections[res.serial] = res

        if devices and not inspections and first_error is not None:
            raise first_error
        return devices, inspections

    async def run_visual_qa(
        self, serials: list[str] | None, url: str, fresh: bool = False
    ) -> dict[str, list[QaIssue]]:
        clean_url = validate_url(url)
        targets = await self.resolve_serials(serials)

        async def _qa_one(serial: str) -> list[QaIssue]:
            async with self.session(serial, "run_visual_qa") as sess:
                return await sess.run_visual_qa(clean_url, fresh=fresh)

        succeeded, failed = await self._gather_per_serial(
            targets, "run_visual_qa", _qa_one
        )
        if targets and not succeeded:
            raise failed[0][1]
        mapping = dict(succeeded)
        payload: dict[str, Any] = {
            "url": clean_url,
            "issues_by_serial": {k: len(v) for k, v in mapping.items()},
        }
        if failed:
            payload["failed_serials"] = [serial for serial, _ in failed]
            payload["errors"] = {
                serial: str(exc) or type(exc).__name__ for serial, exc in failed
            }
        await self.broadcast("visual_qa_completed", payload)
        return mapping

    async def hardware_vbus_cycle(self, serial: str, delay_sec: int = 3) -> dict[str, Any]:
        if not allow_write():
            raise PermissionError("DEVICELAB_ALLOW_WRITE=1 is required for hardware VBUS cycle")
        if self.power_driver is None:
            raise RuntimeError("No PowerDriver configured")
        clean = validate_serial(serial)
        clean_delay = _validate_bounded_int("delay_sec", delay_sec, minimum=3, maximum=10)
        async with self.session(clean, "hardware_vbus_cycle"):
            res = await self.power_driver.vbus_cycle(clean, delay_sec=clean_delay)
            self._clear_device_state(clean)
        await self.broadcast("hardware_vbus_cycled", res)
        return res

    async def set_charge_limit(self, serial: str, enabled: bool) -> dict[str, Any]:
        if not allow_write():
            raise PermissionError("DEVICELAB_ALLOW_WRITE=1 is required for charge limit changes")
        if self.power_driver is None:
            raise RuntimeError("No PowerDriver configured")
        async with self.session(serial, "set_charge_limit"):
            res = await self.power_driver.set_charge_limit(validate_serial(serial), enabled)
        await self.broadcast("charge_limit_changed", res)
        return res
