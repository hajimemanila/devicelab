"""Fleet device registry and per-serial asyncio.Lock exclusivity manager."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import inspect
import io
import logging
import math
import os
import re
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from backend.automations.ocr_vision import OcrBox, ocr_boxes_from_image
from backend.automations.vision_assist import (
    analyze_frame_semantics,
    compute_dhash,
    compute_semantic_delta,
    decode_png_image,
    frame_diff_ratio,
    hamming_distance,
    match_ocr_pattern,
)
from backend.core.action_history_store import (
    ActionHistoryStore,
    should_enable_action_history_disk,
)
from backend.core.action_pulse_store import (
    ActionPulseStore,
    build_action_pulse_payload,
)
from backend.core.app_aliases import (
    IOS_KNOWN_SYSTEM_APPS,
    IOS_LIST_APPS_HINT,
    is_known_alias,
    resolve_app_alias,
)
from backend.core.drivers.base import PNG_MAGIC, DeviceDriver, PowerDriver, is_black_screen
from backend.core.errors import (
    DEFAULT_CANDIDATE_LIMIT,
    AmbiguousDeviceError,
    DeviceNotFoundError,
    ErrorCode,
    attach_recovery_metadata,
    ensure_recovery_fields,
    format_safe_exception,
    recovery_fields,
    recovery_from_exception,
    sanitize_error_message,
    summarize_device_candidates,
    summarize_ocr_candidates,
    summarize_ui_candidates,
)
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
    MAX_SERIALS_PER_REQUEST,
    allow_write,
    validate_deep_link,
    validate_keycode,
    validate_serial,
    validate_url,
    validate_xpath,
)
from backend.core.validation import (
    PACKAGE_ID_RE,
    validate_bounded_float,
    validate_optional_str,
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
from backend.wda_proxy import WDA_IOS_CAPABILITIES

logger = logging.getLogger(__name__)

_active_pulse_source: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_active_pulse_source", default=None
)
_pulse_emitted_in_scope: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_pulse_emitted_in_scope", default=False
)
_action_history_active: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_action_history_active", default=False
)
_ACTION_PULSE_MODES = frozenset({"direct", "ipc", "off"})
_BOUNDS_RECT_RE = re.compile(
    r"\[(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\]\[(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\]"
)
MAX_BATCH_STEP_WAIT_SEC = 10.0
DEFAULT_DISCOVERY_CACHE_TTL_SEC = 2.0


def _consume_discovery_task_exception(task: asyncio.Task[list[DeviceInfo]]) -> None:
    """Mark exceptions on shielded discovery tasks as retrieved if all callers cancel."""
    if not task.cancelled():
        task.exception()


def _validate_package_or_bundle_id(value: str) -> str:
    if not isinstance(value, str) or not PACKAGE_ID_RE.fullmatch(value):
        raise attach_recovery_metadata(
            ValueError(
                f"Invalid package_or_bundle_id: {value!r} "
                "(must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$)"
            ),
            error_code=ErrorCode.INVALID_ARGUMENT,
            retryable=False,
        )
    return value


def _normalize_platform(platform: str | None, os_label: str) -> str:
    cleaned = str(platform or "").strip().lower()
    if cleaned in {"android", "ios"}:
        return cleaned
    os_lower = str(os_label or "").strip().lower()
    if "ios" in os_lower or "ipados" in os_lower:
        return "ios"
    if "android" in os_lower:
        return "android"
    return cleaned or "unknown"


def _b64_encode_ascii(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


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


def _validate_notification_filter_args(
    *,
    package: str | None,
    query: str | None,
    regex: str | None,
    otp_only: bool,
) -> None:
    validate_optional_str("package", package)
    validate_optional_str("query", query)
    compile_notification_regex(regex)
    if not isinstance(otp_only, bool):
        raise ValueError(f"Invalid otp_only: {otp_only!r} (must be a boolean)")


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


def _require_driver_method(
    driver: DeviceDriver, method_name: str, error_message: str
) -> Callable[..., Any]:
    method = getattr(driver, method_name, None)
    if not callable(method):
        raise NotImplementedError(error_message)
    return method


async def _poll_until_deadline[T](
    *,
    timeout_sec: float,
    poll_interval_sec: float,
    attempt_fn: Callable[[], Coroutine[Any, Any, T]],
    evaluate_fn: Callable[
        [T, int, Callable[[], float]], Coroutine[Any, Any, dict[str, Any] | None]
    ],
    on_timeout: Callable[[int, float], dict[str, Any]],
) -> dict[str, Any]:
    start = time.monotonic()
    deadline = start + timeout_sec
    attempts = 0
    while True:
        remaining = deadline - time.monotonic()
        if attempts > 0 and remaining <= 0:
            return on_timeout(attempts, time.monotonic() - start)
        attempts += 1
        try:
            raw = await asyncio.wait_for(attempt_fn(), timeout=max(0.01, remaining))
        except TimeoutError:
            return on_timeout(attempts, time.monotonic() - start)
        result = await evaluate_fn(raw, attempts, lambda: time.monotonic() - start)
        if result is not None:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return on_timeout(attempts, time.monotonic() - start)
        await asyncio.sleep(min(poll_interval_sec, remaining))


def _compile_ocr_regex(pattern: str) -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("OCR pattern must be a non-empty string")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid OCR regex pattern: {exc}") from exc


def _attach_partial_failure_payload(
    payload: dict[str, Any], failed: list[tuple[str, Exception]]
) -> dict[str, Any]:
    if failed:
        for serial, exc in failed:
            logger.warning("Fleet partial failure for %s: %s", serial, exc)
        payload["failed_serials"] = [serial for serial, _ in failed]
        payload["errors"] = {
            serial: format_safe_exception(exc, allow_safe_message=True) for serial, exc in failed
        }
    return payload


_NODE_BOUNDS_RE = re.compile(
    r"^\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]"
    r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]\s*$"
)


def _parse_node_bounds(bounds_str: str) -> tuple[float, float, float, float] | None:
    """Parse '[x1,y1][x2,y2]' bounds (int or float) into a validated rectangle tuple."""
    match = _NODE_BOUNDS_RE.match(bounds_str or "")
    if not match:
        return None
    x1, y1, x2, y2 = (float(match.group(i)) for i in range(1, 5))
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _parse_and_validate_batch_steps(
    steps: list[ActionStep | dict[str, Any]],
) -> tuple[list[ActionStep], dict[int, str]]:
    if len(steps) > MAX_BATCH_STEPS:
        raise ValueError(
            f"Too many batch steps: {len(steps)} exceeds maximum of {MAX_BATCH_STEPS}"
        )
    parsed_steps: list[ActionStep] = []
    validated_urls: dict[int, str] = {}
    total_wait_sec = 0.0
    for idx, raw_step in enumerate(steps):
        if isinstance(raw_step, ActionStep):
            raw_action: Any = raw_step.action
            raw_percent: Any = raw_step.percent
            raw_seconds: Any = raw_step.seconds
            raw_wheel_index: Any = raw_step.wheel_index
            raw_max_steps: Any = raw_step.max_steps
            raw_min_conf: Any = raw_step.min_confidence
            raw_occurrence: Any = raw_step.occurrence
            raw_duration_ms: Any = raw_step.duration_ms
            raw_optional: Any = raw_step.optional
            step: ActionStep | None = raw_step
        elif isinstance(raw_step, dict):
            raw_action = raw_step.get("action")
            raw_percent = raw_step.get("percent", 0)
            raw_seconds = raw_step.get("seconds", 0.2)
            raw_wheel_index = raw_step.get("wheel_index", 0)
            raw_max_steps = raw_step.get("max_steps", 15)
            raw_min_conf = raw_step.get("min_confidence", 0.3)
            raw_occurrence = raw_step.get("occurrence", 0)
            raw_duration_ms = raw_step.get("duration_ms")
            raw_optional = raw_step.get("optional", True)
            step = None
        else:
            raw_action = None
            raw_percent = 0
            raw_seconds = 0.2
            raw_wheel_index = 0
            raw_max_steps = 15
            raw_min_conf = 0.3
            raw_occurrence = 0
            raw_duration_ms = None
            raw_optional = True
            step = None

        if raw_action == "scroll" and isinstance(raw_percent, bool):
            raise ValueError(
                f"Invalid percent: {raw_percent!r} "
                "(must be an integer between 0 and 100)"
            )
        if raw_action == "wait" and isinstance(raw_seconds, bool):
            raise ValueError(
                f"Invalid wait duration: {raw_seconds!r} "
                f"(must be between 0.0 and {MAX_BATCH_STEP_WAIT_SEC:.1f}s)"
            )
        if raw_action == "set_picker":
            if isinstance(raw_wheel_index, bool):
                raise ValueError(
                    f"Invalid wheel_index: {raw_wheel_index!r} "
                    "(must be an integer between 0 and 10)"
                )
            if isinstance(raw_max_steps, bool):
                raise ValueError(
                    f"Invalid max_steps: {raw_max_steps!r} "
                    "(must be an integer between 1 and 30)"
                )
        if raw_action == "tap_ocr":
            if isinstance(raw_min_conf, bool):
                raise ValueError(
                    f"Invalid min_confidence: {raw_min_conf!r} "
                    "(must be a float between 0.0 and 1.0)"
                )
            if isinstance(raw_occurrence, bool):
                raise ValueError(
                    f"Invalid occurrence: {raw_occurrence!r} "
                    "(must be an integer between -100 and 100)"
                )
        if raw_action == "swipe_row" and isinstance(raw_duration_ms, bool):
            raise ValueError(
                f"Invalid duration_ms: {raw_duration_ms!r} "
                "(must be an integer between 50 and 3000)"
            )
        if raw_action == "handle_alert" and not isinstance(raw_optional, bool):
            raise ValueError(f"Invalid optional flag: {raw_optional!r} (must be a boolean)")

        if step is None:
            step = ActionStep.model_validate(raw_step)
        parsed_steps.append(step)

        if step.action == "wait":
            if (
                not math.isfinite(step.seconds)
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
        elif step.action == "set_picker":
            raw_target = step.target_value if step.target_value is not None else step.text
            if not isinstance(raw_target, str) or not raw_target.strip():
                raise ValueError("set_picker step requires target_value (or text)")
            _validate_bounded_int("wheel_index", step.wheel_index, minimum=0, maximum=10)
            _validate_bounded_int("max_steps", step.max_steps, minimum=1, maximum=30)
            clean_order = str(step.order or "auto").strip().lower()
            if clean_order not in {"auto", "next", "previous"}:
                raise ValueError(
                    f"Invalid order: {step.order!r} (expected 'auto', 'next', or 'previous')"
                )
        elif step.action == "tap_ocr":
            _compile_ocr_regex(step.pattern or "")
            validate_bounded_float(
                "min_confidence", step.min_confidence, minimum=0.0, maximum=1.0
            )
            _validate_bounded_int("occurrence", step.occurrence, minimum=-100, maximum=100)
        elif step.action == "swipe_row":
            if not isinstance(step.anchor_text, str) or not step.anchor_text.strip():
                raise ValueError("swipe_row step requires non-empty anchor_text")
            raw_dir = step.direction if step.direction is not None else "left"
            clean_dir = str(raw_dir).strip().lower()
            if clean_dir not in {"left", "right"}:
                raise ValueError(
                    f"Invalid swipe_row direction: {step.direction!r} (expected 'left' or 'right')"
                )
            dur = step.duration_ms if step.duration_ms is not None else 350
            _validate_bounded_int("duration_ms", dur, minimum=50, maximum=3000)
        elif step.action == "handle_alert":
            clean_alert = str(step.alert_action or "accept").strip().lower()
            if clean_alert not in {"accept", "dismiss"}:
                raise ValueError(
                    f"Invalid alert_action: {step.alert_action!r} (expected 'accept' or 'dismiss')"
                )
            if not isinstance(step.optional, bool):
                raise ValueError(f"Invalid optional flag: {step.optional!r} (must be a boolean)")

    if total_wait_sec > MAX_BATCH_WAIT_SEC:
        raise ValueError(
            f"Total wait duration {total_wait_sec:.2f}s exceeds maximum of "
            f"{MAX_BATCH_WAIT_SEC:.2f}s"
        )
    return parsed_steps, validated_urls


def _compact_settle_summary(settle_res: dict[str, Any]) -> dict[str, Any]:
    """Extract compact settle telemetry for Vision tool responses."""
    diff_ratio = settle_res.get("diff_ratio")
    if diff_ratio is None and "last_diff_ratio" in settle_res:
        diff_ratio = settle_res.get("last_diff_ratio")
    return {
        "settled": bool(settle_res.get("settled", False)),
        "timed_out": bool(settle_res.get("timed_out", False)),
        "diff_ratio": diff_ratio,
        "attempts": settle_res.get("attempts"),
        "elapsed_sec": settle_res.get("elapsed_sec"),
    }


def _infer_post_hint_source(driver: Any) -> str:
    """Infer a canonical post_hint source tag from a resolved driver instance."""
    name = type(driver).__name__.lower()
    if "android" in name or "adb" in name:
        return "android_adb"
    if "ios" in name or "webkit" in name or "wda" in name:
        return "ios_webkit"
    return "driver"


def _normalize_post_hint(
    raw_hint: dict[str, Any] | None,
    *,
    source: str,
) -> dict[str, Any]:
    """Normalize driver or Fleet fallback post_hint with shared keys while preserving extras."""
    normalized: dict[str, Any] = dict(raw_hint) if isinstance(raw_hint, dict) else {}
    raw_app = normalized.get("active_app")
    if isinstance(raw_app, str):
        clean_app = raw_app.strip()
        normalized["active_app"] = clean_app or None
    elif "active_app" not in normalized:
        normalized["active_app"] = None
    raw_source = normalized.get("source")
    if not isinstance(raw_source, str) or not raw_source.strip():
        normalized["source"] = source
    return normalized


def _node_matches_tap_selector(
    node: UiNode,
    *,
    text: str | None = None,
    resource_id: str | None = None,
    desc: str | None = None,
) -> bool:
    if text and text.lower() not in str(node.text or "").lower():
        return False
    if resource_id and resource_id.lower() not in str(node.resource_id or "").lower():
        return False
    if desc and desc.lower() not in str(node.desc or "").lower():
        return False
    return bool(text or resource_id or desc)


def _build_fallback_post_hint(
    pre_nodes: list[UiNode] | None,
    post_nodes: list[UiNode] | None,
    *,
    text: str | None = None,
    resource_id: str | None = None,
    desc: str | None = None,
) -> dict[str, Any]:
    """Build a UI-tree fallback post_hint when a driver does not natively support it."""
    hint: dict[str, Any] = {}
    if post_nodes is not None:
        hint["element_count"] = len(post_nodes)
        if pre_nodes is not None:
            hint["element_count_delta"] = len(post_nodes) - len(pre_nodes)
        if text or resource_id or desc:
            hint["element_still_present"] = any(
                _node_matches_tap_selector(
                    node, text=text, resource_id=resource_id, desc=desc
                )
                for node in post_nodes
            )
        if post_nodes:
            root_text = str(post_nodes[0].text or "").strip()
            if root_text and post_nodes[0].cls == "XCUIElementTypeApplication":
                hint["active_app"] = root_text
        for node in post_nodes:
            if node.cls == "XCUIElementTypeNavigationBar" and node.text:
                nav = str(node.text).strip()
                if nav:
                    hint["nav_title"] = nav[:40]
                    break
    return _normalize_post_hint(hint, source="fleet_fallback")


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
        if not png or not png.startswith(PNG_MAGIC):
            self.last_black_screen_detected = False
            return png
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
        include_post_hint: bool = False,
    ) -> dict[str, Any]:
        if include_post_hint:
            target_drv: Any = self.fleet.driver
            resolver = getattr(target_drv, "_resolve_driver", None)
            if callable(resolver):
                target_drv = await resolver(self.serial)
            try:
                params = inspect.signature(target_drv.tap_element).parameters
            except (TypeError, ValueError):
                params = {}
            if "include_post_hint" in params:
                res = await target_drv.tap_element(
                    self.serial,
                    text=text,
                    resource_id=resource_id,
                    desc=desc,
                    include_post_hint=True,
                )
                if isinstance(res, dict):
                    failed, _ = _is_driver_action_failed(res)
                    if not failed and res.get("status") != "not_found":
                        raw_hint = res.get("post_hint")
                        source = _infer_post_hint_source(target_drv)
                        res = {
                            **res,
                            "post_hint": _normalize_post_hint(
                                raw_hint if isinstance(raw_hint, dict) else None,
                                source=source,
                            ),
                        }
                return res

            pre_nodes: list[UiNode] | None = None
            try:
                pre_nodes = await self.get_ui_tree()
            except Exception:
                pre_nodes = None
            res = await target_drv.tap_element(
                self.serial, text=text, resource_id=resource_id, desc=desc
            )
            if isinstance(res, dict):
                failed, _ = _is_driver_action_failed(res)
                if not failed and res.get("status") != "not_found":
                    post_nodes: list[UiNode] | None = None
                    try:
                        post_nodes = await self.get_ui_tree()
                    except Exception:
                        post_nodes = None
                    res = {
                        **res,
                        "post_hint": _build_fallback_post_hint(
                            pre_nodes,
                            post_nodes,
                            text=text,
                            resource_id=resource_id,
                            desc=desc,
                        ),
                    }
            return res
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
        swipe_fn = _require_driver_method(
            self.fleet.driver, "swipe", "Driver does not support swipe gestures"
        )
        return await swipe_fn(
            self.serial, x1_pct, y1_pct, x2_pct, y2_pct, duration_ms=duration_ms
        )

    async def set_soft_keyboard(self, visible: bool | None = None) -> dict[str, Any]:
        kbd_fn = _require_driver_method(
            self.fleet.driver,
            "set_soft_keyboard",
            "Driver does not support soft-keyboard toggling",
        )
        return await kbd_fn(self.serial, visible=visible)

    async def keyevent(self, keycode: str | int) -> dict[str, Any]:
        return await self.fleet.driver.keyevent(self.serial, keycode)

    async def perform_action(
        self, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        action_fn = _require_driver_method(
            self.fleet.driver,
            "perform_action",
            "Driver does not support unified device actions",
        )
        return await action_fn(self.serial, action, params=params)

    async def set_scroll(self, percent: int) -> dict[str, Any]:
        return await self.fleet.driver.set_scroll(self.serial, percent)

    async def list_apps(self, *, include_system: bool = False) -> dict[str, Any]:
        return await self.fleet.driver.list_apps(self.serial, include_system=include_system)

    async def open_app(self, package_or_bundle_id: str) -> dict[str, Any]:
        return await self.fleet.driver.open_app(self.serial, package_or_bundle_id)

    async def open_deep_link(self, uri: str) -> dict[str, Any]:
        return await self.fleet.driver.open_deep_link(self.serial, uri)

    async def set_picker_value(
        self,
        target_value: str,
        *,
        wheel_index: int = 0,
        max_steps: int = 15,
        order: str = "auto",
    ) -> dict[str, Any]:
        picker_fn = _require_driver_method(
            self.fleet.driver, "set_picker_value", "Driver does not support picker controls"
        )
        return await picker_fn(
            self.serial,
            target_value,
            wheel_index=wheel_index,
            max_steps=max_steps,
            order=order,
        )

    async def get_notifications(self, *, limit: int = 20) -> dict[str, Any]:
        return await self.fleet.driver.get_notifications(self.serial, limit=limit)

    async def handle_system_alert(self, *, action: str = "accept") -> dict[str, Any]:
        target_drv: Any = self.fleet.driver
        resolver = getattr(target_drv, "_resolve_driver", None)
        if callable(resolver):
            target_drv = await resolver(self.serial)
        alert_fn = getattr(target_drv, "handle_system_alert", None)
        if not callable(alert_fn):
            return {
                "ok": False,
                "supported": False,
                "status": "unsupported",
                "serial": self.serial,
                "action": action,
            }
        return await alert_fn(self.serial, action=action)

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


STALL_NO_CHANGE_LIMIT = 3


def _is_driver_action_failed(result: Any) -> tuple[bool, str]:
    """Return (failed, reason) when a driver action reports failure or unsupported stub."""
    if not isinstance(result, dict):
        return False, ""
    if result.get("ok") is False:
        reason = str(result.get("error") or result.get("reason") or result.get("status") or "")
        return True, reason or "driver action failed"
    status = str(result.get("status") or "")
    if status.startswith("unsupported_") or status in {"error", "failed"}:
        reason = str(result.get("reason") or result.get("error") or status)
        return True, reason
    return False, ""


def enrich_ios_wda_capabilities(
    item: dict[str, Any],
    *,
    enabled: bool,
) -> dict[str, Any]:
    """Merge WDA_IOS_CAPABILITIES into an iOS/iPadOS device dict when WDA routing is enabled."""
    if not enabled:
        return item
    os_name = str(item.get("os") or "").lower()
    if "ios" not in os_name and "ipados" not in os_name:
        return item
    item["capabilities"] = list(
        dict.fromkeys([*(item.get("capabilities") or []), *WDA_IOS_CAPABILITIES])
    )
    return item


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
        self._preverified_serial: contextvars.ContextVar[str | None] = contextvars.ContextVar(
            f"devicelab_preverified_serial_{id(self)}", default=None
        )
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
        self._stall_state: dict[str, dict[str, Any]] = {}
        self._vision_snapshots: dict[str, dict[str, Any]] = {}
        self._human_interaction_ts: dict[str, float] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        env_driver = os.environ.get("DEVICELAB_DRIVER", "mock").strip().lower()
        env_pulse_db = os.environ.get("DEVICELAB_ACTION_PULSE_DB_PATH", "").strip()
        self._action_pulse_mode: str = (
            "off" if (env_driver == "mock" and not env_pulse_db) else "ipc"
        )
        self._action_pulse_store: ActionPulseStore | None = None
        self._action_history_enabled: bool = should_enable_action_history_disk(
            driver_mode=env_driver
        )
        self._action_history_store: ActionHistoryStore | None = None

    def configure_action_history(
        self,
        *,
        enabled: bool | None = None,
        store: ActionHistoryStore | None = None,
    ) -> None:
        if enabled is not None:
            self._action_history_enabled = bool(enabled)
        if store is not None:
            self._action_history_store = store
            self._action_history_enabled = store.enabled

    def _get_action_history_store(self) -> ActionHistoryStore | None:
        if self._action_history_store is not None:
            return self._action_history_store if self._action_history_enabled else None
        if not should_enable_action_history_disk():
            return None
        if not self._action_history_enabled:
            return None
        self._action_history_store = ActionHistoryStore(enabled=True)
        return self._action_history_store

    async def _run_with_action_history(
        self,
        serial: str,
        action: str,
        details: dict[str, Any],
        coro_fn: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
    ) -> dict[str, Any]:
        if _action_history_active.get():
            return await coro_fn()
        tok = _action_history_active.set(True)
        t0 = time.monotonic()
        ok = True
        merged_details: dict[str, Any] = dict(details)
        summary = action
        try:
            res = await coro_fn()
            failed, reason = _is_driver_action_failed(res)
            ok = not failed
            if isinstance(res, dict):
                if res.get("matched_ref"):
                    merged_details["matched_ref"] = res["matched_ref"]
                if res.get("stage"):
                    merged_details["stage"] = res["stage"]
                if "swipes" in res:
                    merged_details["swipes"] = res["swipes"]
                if "found" in res:
                    merged_details["found"] = bool(res["found"])
                if "reached_end" in res:
                    merged_details["reached_end"] = bool(res["reached_end"])
                post_hint = res.get("post_hint")
                if isinstance(post_hint, dict):
                    if post_hint.get("active_app"):
                        merged_details["active_app"] = post_hint["active_app"]
                    if post_hint.get("nav_title"):
                        merged_details["nav_title"] = post_hint["nav_title"]
                if failed and reason:
                    merged_details["error"] = reason
            summary = self._build_action_history_summary(action, merged_details, ok=ok)
            return res
        except asyncio.CancelledError:
            ok = False
            merged_details["error"] = "cancelled"
            summary = self._build_action_history_summary(action, merged_details, ok=False)
            raise
        except Exception as exc:
            logger.warning("Action %s failed for %s: %s", action, serial, exc)
            ok = False
            merged_details["error"] = format_safe_exception(exc)
            summary = self._build_action_history_summary(action, merged_details, ok=False)
            raise
        finally:
            elapsed_ms = int(round((time.monotonic() - t0) * 1000.0))
            _action_history_active.reset(tok)
            store = self._get_action_history_store()
            if store is not None:
                await asyncio.to_thread(
                    store.record,
                    serial,
                    action,
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    summary=summary,
                    details=merged_details,
                )

    @staticmethod
    def _build_action_history_summary(
        action: str,
        details: dict[str, Any],
        *,
        ok: bool,
    ) -> str:
        parts = [action]
        if details.get("app_id"):
            parts.append(str(details["app_id"]))
        elif details.get("selector"):
            sel = details["selector"]
            if isinstance(sel, dict):
                sel_txt = " ".join(f"{k}={v}" for k, v in sel.items() if v)
                if sel_txt:
                    parts.append(sel_txt)
        elif details.get("pattern"):
            parts.append(f"pattern={details['pattern']}")
        elif details.get("coords"):
            parts.append(f"coords={details['coords']}")
        elif details.get("text_length") is not None:
            parts.append(f"len={details['text_length']}")
        if details.get("near_text"):
            parts.append(f"near={details['near_text']}")
        if not ok and details.get("error"):
            parts.append(f"err={details['error']}")
        return " ".join(parts)

    def configure_action_pulse(
        self,
        *,
        mode: str = "ipc",
        store: ActionPulseStore | None = None,
    ) -> None:
        clean_mode = str(mode or "").strip().lower()
        if clean_mode not in _ACTION_PULSE_MODES:
            raise ValueError(
                f"Invalid action pulse mode: {mode!r} (expected 'direct', 'ipc', or 'off')"
            )
        self._action_pulse_mode = clean_mode
        if store is not None:
            self._action_pulse_store = store

    def _get_action_pulse_store(self) -> ActionPulseStore:
        if self._action_pulse_store is None:
            self._action_pulse_store = ActionPulseStore()
        return self._action_pulse_store

    async def _emit_action_pulse(
        self,
        serial: str,
        *,
        kind: str,
        source: str,
        x_pct: float,
        y_pct: float,
        x2_pct: float | None = None,
        y2_pct: float | None = None,
        duration_ms: int = 0,
        ok: bool = True,
    ) -> None:
        mode = self._action_pulse_mode
        if mode == "off":
            return
        try:
            payload = build_action_pulse_payload(
                serial=serial,
                kind=kind,
                source=source,
                x_pct=x_pct,
                y_pct=y_pct,
                x2_pct=x2_pct,
                y2_pct=y2_pct,
                duration_ms=duration_ms,
                ok=ok,
            )
            if mode == "direct":
                await self.broadcast("action_pulse", payload)
            elif mode == "ipc":
                store = self._get_action_pulse_store()
                await asyncio.to_thread(store.append, payload)
        except Exception as exc:
            logger.debug("Action pulse emission skipped for %s: %s", serial, exc)

    async def _extract_tap_pct(
        self, serial: str, res: dict[str, Any]
    ) -> tuple[float, float] | None:
        if "x_pct" in res and "y_pct" in res:
            try:
                return (float(res["x_pct"]), float(res["y_pct"]))
            except (TypeError, ValueError):
                pass
        if "x_norm" in res and "y_norm" in res:
            try:
                return (float(res["x_norm"]) * 100.0, float(res["y_norm"]) * 100.0)
            except (TypeError, ValueError):
                pass
        raw_x = res.get("x")
        raw_y = res.get("y")
        bounds_str = res.get("matched_bounds") or res.get("bounds")
        cx: float | None = None
        cy: float | None = None
        if raw_x is not None and raw_y is not None:
            try:
                cx = float(raw_x)
                cy = float(raw_y)
            except (TypeError, ValueError):
                cx = cy = None
        elif isinstance(bounds_str, str):
            m = _BOUNDS_RECT_RE.search(bounds_str)
            if m is not None:
                cx = (float(m.group(1)) + float(m.group(3))) / 2.0
                cy = (float(m.group(2)) + float(m.group(4))) / 2.0
        if cx is None or cy is None:
            return None
        try:
            dev = await self.get_device(serial)
            w = float(dev.width or 0)
            h = float(dev.height or 0)
            if w > 0 and h > 0:
                return ((cx / w) * 100.0, (cy / h) * 100.0)
        except Exception:
            pass
        return None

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

    def record_human_interaction(self, serial: str, *, now: float | None = None) -> None:
        clean = validate_serial(serial)
        self._human_interaction_ts[clean] = time.monotonic() if now is None else float(now)

    def get_last_human_interaction(self, serial: str) -> float | None:
        return self._human_interaction_ts.get(validate_serial(serial))

    def is_human_active(
        self,
        serial: str,
        *,
        cooldown_sec: float = 30.0,
        now: float | None = None,
    ) -> bool:
        if cooldown_sec <= 0.0:
            return False
        last = self._human_interaction_ts.get(validate_serial(serial))
        if last is None:
            return False
        current = time.monotonic() if now is None else float(now)
        return (current - last) < cooldown_sec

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
        self._stall_state.pop(clean, None)
        self._soft_keyboard_states.pop(clean, None)
        self._vision_snapshots.pop(clean, None)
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

    def _has_fresh_discovery_cache(self) -> bool:
        return (
            self._discovery_cache is not None
            and self._discovery_cache_updated_at is not None
            and (time.monotonic() - self._discovery_cache_updated_at)
            < self._discovery_cache_ttl_sec
        )

    def is_device_in_discovery_cache(self, serial: str) -> bool:
        """Return True if `serial` is present in a fresh 2.0s discovery cache snapshot."""
        clean = validate_serial(serial)
        if not self._has_fresh_discovery_cache():
            return False
        assert self._discovery_cache is not None
        return any(dev.serial == clean for dev in self._discovery_cache)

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
    async def session(
        self,
        serial: str,
        operation: str = "op",
        *,
        allow_single_fallback: bool = False,
    ) -> AsyncIterator[DeviceSession]:
        """Acquire exclusive lock for `serial` and yield a DeviceSession."""
        if self._preverified_serial.get() == serial:
            clean = validate_serial(serial)
        else:
            clean, already_verified = await self._resolve_serial_with_device(
                serial, allow_single_fallback=allow_single_fallback
            )
            if already_verified is None:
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

    def _apply_runtime_metadata(self, dev: DeviceInfo) -> DeviceInfo:
        copy = dev.model_copy(deep=True)
        if copy.serial in self._status_overrides:
            copy.status = self._status_overrides[copy.serial]
        if copy.serial in self._job_titles:
            copy.active_job = self._job_titles[copy.serial]
        lock_state = self._lock_states.get(copy.serial)
        if lock_state is not None and lock_state.locked:
            copy.locked = True
            copy.lock_holder = lock_state.holder_op
        else:
            copy.locked = False
            copy.lock_holder = None
        copy.platform = _normalize_platform(copy.platform, copy.os)
        return copy

    def _materialize_devices(self, devices: list[DeviceInfo]) -> list[DeviceInfo]:
        return [self._apply_runtime_metadata(dev) for dev in devices]

    async def _resolve_device_platform(self, clean_serial: str) -> str:
        if (
            self._discovery_cache is not None
            and self._discovery_cache_updated_at is not None
            and (time.monotonic() - self._discovery_cache_updated_at)
            < self._discovery_cache_ttl_sec
        ):
            for cached in self._discovery_cache:
                if cached.serial == clean_serial:
                    return _normalize_platform(cached.platform, cached.os)
        dev = await self.get_device(clean_serial)
        return _normalize_platform(dev.platform, dev.os)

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

    async def _refresh_discovery_cache(self) -> list[DeviceInfo]:
        task = self._discovery_inflight
        if task is None or task.done():
            generation = self._discovery_generation
            task = asyncio.create_task(self._run_discovery_scan(generation))
            task.add_done_callback(_consume_discovery_task_exception)
            self._discovery_inflight = task

        snapshot = await asyncio.shield(task)
        return self._materialize_devices(snapshot)

    async def list_devices(self, *, force_refresh: bool = False) -> list[DeviceInfo]:
        if not force_refresh and self._has_fresh_discovery_cache():
            assert self._discovery_cache is not None
            return self._materialize_devices(self._discovery_cache)

        return await self._refresh_discovery_cache()

    @staticmethod
    def _validate_device_query(serial_or_query: Any) -> str:
        """Validate a device serial or alias query before lookup to reject injection/traversal."""
        if not isinstance(serial_or_query, str):
            raise ValueError("Invalid device serial")
        if len(serial_or_query) > 128:
            raise ValueError("Invalid device serial")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in serial_or_query):
            raise ValueError("Invalid device serial")
        if ".." in serial_or_query or any(ch in ";&|`$<>\\\"/" for ch in serial_or_query):
            raise ValueError("Invalid device serial")
        return serial_or_query.strip()

    @staticmethod
    def _match_device_query(query: str, devices: list[DeviceInfo]) -> DeviceInfo | None:
        """Match a device query deterministically against connected DeviceInfo records.

        Precedence:
        1. Exact ``serial`` match.
        2. Case-insensitive exact match on ``name``, ``aliases``, or ``product_type``.
        3. Unique case-insensitive ``serial`` prefix of at least 4 characters.
        """
        exact_serial = [d for d in devices if d.serial == query]
        if len(exact_serial) == 1:
            return exact_serial[0]
        if len(exact_serial) > 1:
            raise AmbiguousDeviceError(
                query,
                device_candidates=summarize_device_candidates(exact_serial),
            )

        q_lower = query.lower()
        exact_meta = [
            d
            for d in devices
            if (d.name or "").strip().lower() == q_lower
            or (d.product_type or "").strip().lower() == q_lower
            or any((a or "").strip().lower() == q_lower for a in d.aliases)
        ]
        if len(exact_meta) == 1:
            return exact_meta[0]
        if len(exact_meta) > 1:
            raise AmbiguousDeviceError(
                query,
                device_candidates=summarize_device_candidates(exact_meta),
            )

        if len(query) >= 4:
            prefix_matches = [d for d in devices if d.serial.lower().startswith(q_lower)]
            if len(prefix_matches) == 1:
                return prefix_matches[0]
            if len(prefix_matches) > 1:
                raise AmbiguousDeviceError(
                    query,
                    device_candidates=summarize_device_candidates(prefix_matches),
                )

        return None

    async def _resolve_serial_with_device(
        self,
        serial_or_query: str | None,
        *,
        allow_single_fallback: bool = False,
    ) -> tuple[str, DeviceInfo | None]:
        """Resolve a serial or alias query to (canonical_serial, verified_device_or_none)."""
        query = "" if serial_or_query is None else self._validate_device_query(serial_or_query)

        if not query:
            if not allow_single_fallback:
                raise ValueError("Invalid device serial")
            if self._has_fresh_discovery_cache():
                assert self._discovery_cache is not None
                devices = self._materialize_devices(self._discovery_cache)
                if not devices:
                    devices = await self._refresh_discovery_cache()
            else:
                devices = self._materialize_devices(await self.driver.list_devices())
            if len(devices) == 1:
                return validate_serial(devices[0].serial), None
            if len(devices) > 1:
                raise AmbiguousDeviceError(
                    "",
                    device_candidates=summarize_device_candidates(devices),
                )
            raise DeviceNotFoundError("", device_candidates=[])

        if self._has_fresh_discovery_cache():
            assert self._discovery_cache is not None
            devices = self._materialize_devices(self._discovery_cache)
            matched = self._match_device_query(query, devices)
            if matched is not None:
                return validate_serial(matched.serial), None
            devices = await self._refresh_discovery_cache()
            matched = self._match_device_query(query, devices)
            if matched is not None:
                return validate_serial(matched.serial), None
            raise DeviceNotFoundError(
                query,
                device_candidates=summarize_device_candidates(devices),
            )

        # Discovery cache is cold: fast-path exact canonical serials via driver.get_device()
        # without triggering a full driver.list_devices() scan or polluting the discovery cache.
        is_valid_serial = False
        try:
            validate_serial(query)
            is_valid_serial = True
        except ValueError:
            is_valid_serial = False

        if is_valid_serial:
            try:
                dev = await self.driver.get_device(query)
                return validate_serial(dev.serial), dev
            except KeyError:
                pass

        try:
            devices = self._materialize_devices(await self.driver.list_devices())
        except ImportError:
            if is_valid_serial:
                raise DeviceNotFoundError(query, device_candidates=[]) from None
            raise
        matched = self._match_device_query(query, devices)
        if matched is not None:
            return validate_serial(matched.serial), None

        raise DeviceNotFoundError(
            query,
            device_candidates=summarize_device_candidates(devices),
        )

    async def resolve_serial(
        self,
        serial_or_query: str | None,
        *,
        allow_single_fallback: bool = False,
    ) -> str:
        """Resolve a serial, friendly name, alias, or 4+ char prefix to a canonical serial."""
        clean, _ = await self._resolve_serial_with_device(
            serial_or_query, allow_single_fallback=allow_single_fallback
        )
        return clean

    async def get_device(
        self, serial: str, *, allow_single_fallback: bool = False
    ) -> DeviceInfo:
        clean, verified_dev = await self._resolve_serial_with_device(
            serial, allow_single_fallback=allow_single_fallback
        )
        dev = verified_dev if verified_dev is not None else await self.driver.get_device(clean)
        return self._apply_runtime_metadata(dev)

    async def resolve_serials(self, serials: list[str] | None) -> list[str]:
        if not serials:
            return [d.serial for d in await self.list_devices()]
        if len(serials) > MAX_SERIALS_PER_REQUEST:
            raise ValueError(
                f"Too many serials: {len(serials)} exceeds maximum of {MAX_SERIALS_PER_REQUEST}"
            )
        resolved: list[str] = []
        for raw in serials:
            try:
                resolved.append(await self.resolve_serial(raw))
            except DeviceNotFoundError:
                if len(serials) > 1:
                    try:
                        resolved.append(validate_serial(raw))
                        continue
                    except ValueError:
                        pass
                raise
        return list(dict.fromkeys(resolved))

    async def take_screenshot(self, serial: str) -> bytes:
        async with self.session(serial, "take_screenshot") as sess:
            return await sess.take_screenshot()

    async def get_screenshot_info(
        self, serial: str, *, include_base64: bool = True
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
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
        clean = await self.resolve_serial(serial)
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
        clean = await self.resolve_serial(serial)
        clean_text = validate_optional_str("text", text)
        clean_resource_id = validate_optional_str("resource_id", resource_id)
        clean_desc = validate_optional_str("desc", desc)
        raw_xpath = validate_optional_str("xpath", xpath)
        clean_xpath = validate_xpath(raw_xpath) if raw_xpath is not None else None
        if not any((clean_text, clean_resource_id, clean_desc, clean_xpath)):
            raise ValueError(
                "wait_for_element requires at least one non-empty selector: "
                "text, resource_id, desc, or xpath"
            )
        clean_timeout = validate_bounded_float(
            "timeout_sec", timeout_sec, minimum=0.1, maximum=30.0
        )
        clean_poll = validate_bounded_float(
            "poll_interval_sec", poll_interval_sec, minimum=0.05, maximum=5.0
        )

        last_nodes: list[UiNode] = []

        def _timeout_payload(attempts: int, elapsed: float) -> dict[str, Any]:
            visible_candidates, candidate_count = summarize_ui_candidates(last_nodes)
            return {
                "ok": False,
                "found": False,
                "timed_out": True,
                "serial": clean,
                "attempts": attempts,
                "elapsed_sec": round(elapsed, 3),
                "element": None,
                "error": f"Timed out waiting for element after {clean_timeout}s",
                **recovery_fields(ErrorCode.WAIT_TIMEOUT),
                "visible_candidates": visible_candidates,
                "candidate_count": candidate_count,
            }

        async def _evaluate_nodes(
            nodes: list[UiNode], attempts: int, elapsed_fn: Callable[[], float]
        ) -> dict[str, Any] | None:
            nonlocal last_nodes
            last_nodes = nodes
            for node in nodes:
                if _matches_ui_node(
                    node,
                    text=clean_text,
                    resource_id=clean_resource_id,
                    desc=clean_desc,
                ):
                    return {
                        "found": True,
                        "serial": clean,
                        "attempts": attempts,
                        "elapsed_sec": round(elapsed_fn(), 3),
                        "element": node.model_dump(by_alias=True),
                    }
            return None

        return await _poll_until_deadline(
            timeout_sec=clean_timeout,
            poll_interval_sec=clean_poll,
            attempt_fn=lambda: self.get_ui_tree(clean, xpath=clean_xpath),
            evaluate_fn=_evaluate_nodes,
            on_timeout=_timeout_payload,
        )

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
        include_post_hint: bool = False,
        near_text: str | None = None,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        self._validate_device_query(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        selector = {
            k: v
            for k, v in (("text", text), ("resource_id", resource_id), ("desc", desc))
            if isinstance(v, str) and v.strip()
        }
        if not selector:
            return {
                "ok": False,
                "status": "error",
                "error": "tap_element requires at least one of text, resource_id, or desc",
                **recovery_fields(ErrorCode.INVALID_ARGUMENT),
            }
        clean = await self.resolve_serial(serial)
        details: dict[str, Any] = {"selector": selector}
        if isinstance(near_text, str) and near_text.strip():
            details["near_text"] = near_text.strip()

        async def _exec() -> dict[str, Any]:
            if not selector:
                return {
                    "ok": False,
                    "status": "error",
                    "error": "tap_element requires at least one of text, resource_id, or desc",
                    **recovery_fields(ErrorCode.INVALID_ARGUMENT),
                }
            stalled = self._check_stall_guard(clean, "tap_element", reset_stall=reset_stall)
            if stalled is not None:
                return stalled
            clean_near = (
                near_text.strip() if isinstance(near_text, str) and near_text.strip() else None
            )
            if clean_near is not None:
                return await self._tap_element_near_text(
                    clean,
                    text=text,
                    resource_id=resource_id,
                    desc=desc,
                    near_text=clean_near,
                    include_post_hint=include_post_hint,
                )
            async with self.session(clean, "tap_element") as sess:
                return await self.sess_tap_element_resolved(
                    sess,
                    text=text,
                    resource_id=resource_id,
                    desc=desc,
                    include_post_hint=include_post_hint,
                )

        return await self._run_with_action_history(clean, "tap_element", details, _exec)

    async def sess_tap_element_resolved(
        self,
        sess: DeviceSession,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
        near_text: str | None = None,
        include_post_hint: bool = False,
    ) -> dict[str, Any]:
        """Resolve and tap an element on an already-locked DeviceSession (no lock acquire)."""
        serial = sess.serial
        selector = {
            k: v
            for k, v in (("text", text), ("resource_id", resource_id), ("desc", desc))
            if isinstance(v, str) and v.strip()
        }
        if not selector:
            return {
                "ok": False,
                "status": "error",
                "error": "tap_element requires at least one of text, resource_id, or desc",
                **recovery_fields(ErrorCode.INVALID_ARGUMENT),
            }
        clean_near = (
            near_text.strip() if isinstance(near_text, str) and near_text.strip() else None
        )
        if clean_near is not None:
            return await self._tap_element_near_text_with_session(
                sess,
                text=text,
                resource_id=resource_id,
                desc=desc,
                near_text=clean_near,
                include_post_hint=include_post_hint,
            )
        src_tok = _active_pulse_source.set("tap_element")
        em_tok = _pulse_emitted_in_scope.set(False)
        try:
            res = await sess.tap_element(
                text=text,
                resource_id=resource_id,
                desc=desc,
                include_post_hint=include_post_hint,
            )
            already_emitted = _pulse_emitted_in_scope.get()
        finally:
            _active_pulse_source.reset(src_tok)
            _pulse_emitted_in_scope.reset(em_tok)
        if isinstance(res, dict):
            failed, _ = _is_driver_action_failed(res)
            if not already_emitted:
                coords = await self._extract_tap_pct(serial, res)
                if coords is not None:
                    await self._emit_action_pulse(
                        serial,
                        kind="tap",
                        source="tap_element",
                        x_pct=coords[0],
                        y_pct=coords[1],
                        ok=not failed,
                    )
            if failed or res.get("status") == "not_found":
                return ensure_recovery_fields(res, tool_name="tap_element")
            if include_post_hint:
                raw_hint = res.get("post_hint")
                if not isinstance(raw_hint, dict) or "source" not in raw_hint:
                    res = {
                        **res,
                        "post_hint": self._normalize_post_hint(
                            raw_hint if isinstance(raw_hint, dict) else None,
                            source="fleet_fallback",
                        ),
                    }
        return res

    async def _tap_element_near_text(
        self,
        serial: str,
        *,
        text: str | None,
        resource_id: str | None,
        desc: str | None,
        near_text: str,
        include_post_hint: bool = False,
    ) -> dict[str, Any]:
        async with self.session(serial, "tap_element") as sess:
            return await self._tap_element_near_text_with_session(
                sess,
                text=text,
                resource_id=resource_id,
                desc=desc,
                near_text=near_text,
                include_post_hint=include_post_hint,
            )

    @staticmethod
    def _resolve_near_text_target(
        nodes: list[UiNode],
        *,
        text: str | None,
        resource_id: str | None,
        desc: str | None,
        near_text: str,
    ) -> tuple[tuple[float, float, dict[str, str], UiNode, UiNode] | None, dict[str, Any] | None]:
        selector: dict[str, str] = {"near_text": near_text}
        if text:
            selector["text"] = text
        if resource_id:
            selector["resource_id"] = resource_id
        if desc:
            selector["desc"] = desc

        def _matches_anchor(node: UiNode) -> bool:
            needle = near_text.lower()
            hay = " ".join(
                str(v or "") for v in (node.text, node.desc, node.resource_id)
            ).lower()
            return needle in hay

        def _matches_selector(node: UiNode) -> bool:
            if text and text.lower() not in (node.text or "").lower():
                return False
            if resource_id and resource_id.lower() not in (node.resource_id or "").lower():
                return False
            return not (desc and desc.lower() not in (node.desc or "").lower())

        anchor_items: list[tuple[UiNode, tuple[float, float, float, float]]] = []
        cand_items: list[tuple[UiNode, tuple[float, float, float, float]]] = []
        max_x = 0.0
        max_y = 0.0
        for node in nodes:
            b = _parse_node_bounds(node.bounds)
            if b is None:
                continue
            max_x = max(max_x, b[2])
            max_y = max(max_y, b[3])
            if _matches_anchor(node):
                anchor_items.append((node, b))
            if _matches_selector(node):
                cand_items.append((node, b))

        if not anchor_items:
            visible_candidates, candidate_count = summarize_ui_candidates(nodes)
            return None, {
                "ok": False,
                "status": "not_found",
                "error": f"near_text anchor not found: {near_text!r}",
                "selector": selector,
                **recovery_fields(ErrorCode.ANCHOR_NOT_FOUND),
                "visible_candidates": visible_candidates,
                "candidate_count": candidate_count,
            }
        if not cand_items:
            visible_candidates, candidate_count = summarize_ui_candidates(nodes)
            return None, {
                "ok": False,
                "status": "not_found",
                "error": "No element matched selector",
                "selector": selector,
                **recovery_fields(ErrorCode.ELEMENT_NOT_FOUND),
                "visible_candidates": visible_candidates,
                "candidate_count": candidate_count,
            }

        anchor_node, anchor_bbox = min(
            anchor_items,
            key=lambda item: (item[1][2] - item[1][0]) * (item[1][3] - item[1][1]),
        )
        ax = (anchor_bbox[0] + anchor_bbox[2]) / 2.0
        ay = (anchor_bbox[1] + anchor_bbox[3]) / 2.0

        def _cand_key(
            item: tuple[UiNode, tuple[float, float, float, float]],
        ) -> tuple[bool, float, float]:
            _, b = item
            y_ov = max(anchor_bbox[1], b[1]) < min(anchor_bbox[3], b[3])
            cx = (b[0] + b[2]) / 2.0
            cy = (b[1] + b[3]) / 2.0
            area = (b[2] - b[0]) * (b[3] - b[1])
            return (not y_ov, math.hypot(cx - ax, cy - ay), area)

        matched = min(cand_items, key=_cand_key)[0]
        mb = _parse_node_bounds(matched.bounds)
        if mb is None or max_x <= 0.0 or max_y <= 0.0:
            visible_candidates, candidate_count = summarize_ui_candidates(nodes)
            return None, {
                "ok": False,
                "status": "not_found",
                "error": "Matched element has invalid bounds",
                "selector": selector,
                **recovery_fields(ErrorCode.ELEMENT_NOT_FOUND),
                "visible_candidates": visible_candidates,
                "candidate_count": candidate_count,
            }
        x_pct = max(0.0, min(100.0, (((mb[0] + mb[2]) / 2.0) / max_x) * 100.0))
        y_pct = max(0.0, min(100.0, (((mb[1] + mb[3]) / 2.0) / max_y) * 100.0))
        return (x_pct, y_pct, selector, matched, anchor_node), None

    async def _tap_element_near_text_with_session(
        self,
        sess: DeviceSession,
        *,
        text: str | None,
        resource_id: str | None,
        desc: str | None,
        near_text: str,
        include_post_hint: bool = False,
    ) -> dict[str, Any]:
        serial = sess.serial
        nodes = await sess.get_ui_tree()
        resolved, err = self._resolve_near_text_target(
            nodes, text=text, resource_id=resource_id, desc=desc, near_text=near_text
        )
        if err is not None or resolved is None:
            return err or {
                "ok": False,
                "status": "not_found",
                "error": "Element not found",
                **recovery_fields(ErrorCode.ELEMENT_NOT_FOUND),
            }
        x_pct, y_pct, selector, matched, anchor_node = resolved
        src_tok = _active_pulse_source.set("tap_element")
        em_tok = _pulse_emitted_in_scope.set(False)
        try:
            tap_res = await sess.tap_coordinates(x_pct, y_pct)
            self.clear_visual_qa_state(serial)
            failed, _ = _is_driver_action_failed(tap_res)
            _pulse_emitted_in_scope.set(True)
            await self._emit_action_pulse(
                serial,
                kind="tap",
                source="tap_element",
                x_pct=x_pct,
                y_pct=y_pct,
                duration_ms=0,
                ok=not failed,
            )
        finally:
            _active_pulse_source.reset(src_tok)
            _pulse_emitted_in_scope.reset(em_tok)
        out: dict[str, Any] = {
            **tap_res,
            "selector": selector,
            "matched_ref": matched.ref,
            "matched_text": matched.text,
            "matched_bounds": matched.bounds,
            "anchor_ref": anchor_node.ref,
            "anchor_text": anchor_node.text,
        }
        if include_post_hint and not failed:
            post_hint = await self._build_near_text_post_hint_with_session(sess, len(nodes))
            if post_hint:
                out["post_hint"] = post_hint
        return out

    async def _build_near_text_post_hint(
        self,
        serial: str,
        pre_element_count: int,
    ) -> dict[str, Any]:
        async with self.session(serial, "tap_element") as sess:
            return await self._build_near_text_post_hint_with_session(sess, pre_element_count)

    @staticmethod
    def _normalize_post_hint(
        raw_hint: dict[str, Any] | None,
        *,
        source: str,
    ) -> dict[str, Any]:
        return _normalize_post_hint(raw_hint, source=source)

    async def _build_near_text_post_hint_with_session(
        self,
        sess: DeviceSession,
        pre_element_count: int,
    ) -> dict[str, Any]:
        serial = sess.serial
        target_driver = self.driver
        resolver = getattr(target_driver, "_resolve_driver", None)
        if callable(resolver):
            try:
                target_driver = await resolver(serial)
            except Exception:
                target_driver = self.driver
        ios_hint_fn = getattr(target_driver, "_build_ios_tap_post_hint", None)
        wda_fn = getattr(target_driver, "_resolve_wda_optional", None)
        if callable(ios_hint_fn) and callable(wda_fn):
            try:
                wda = wda_fn(serial)
                if wda is not None:
                    raw_hint = await ios_hint_fn(serial, wda, pre_element_count)
                    return self._normalize_post_hint(
                        raw_hint, source=_infer_post_hint_source(target_driver)
                    )
            except Exception:
                pass
        hint: dict[str, Any] = {}
        try:
            await asyncio.sleep(0.25)
            post_nodes = await sess.get_ui_tree()
            hint["element_count"] = len(post_nodes)
            hint["element_count_delta"] = len(post_nodes) - pre_element_count
            if post_nodes:
                root_text = str(post_nodes[0].text or "").strip()
                if root_text and post_nodes[0].cls == "XCUIElementTypeApplication":
                    hint["active_app"] = root_text
            for node in post_nodes:
                if node.cls == "XCUIElementTypeNavigationBar" and node.text:
                    nav = str(node.text).strip()
                    if nav:
                        hint["nav_title"] = nav[:40]
                        break
        except Exception:
            pass
        return self._normalize_post_hint(hint, source="fleet_fallback")

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean, verified_dev = await self._resolve_serial_with_device(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        details: dict[str, Any] = {
            "text_length": len(text) if isinstance(text, str) else 0,
            "clear_first": bool(clear_first),
        }
        if resource_id:
            details["selector"] = {"resource_id": resource_id}

        async def _exec() -> dict[str, Any]:
            stalled = self._check_stall_guard(clean, "input_text_safe", reset_stall=reset_stall)
            if stalled is not None:
                return stalled
            tok = (
                self._preverified_serial.set(clean)
                if verified_dev is not None
                else None
            )
            try:
                async with self.session(clean, "input_text_safe") as sess:
                    return await sess.input_text_safe(
                        text, resource_id=resource_id, clear_first=clear_first
                    )
            finally:
                if tok is not None:
                    self._preverified_serial.reset(tok)

        return await self._run_with_action_history(clean, "input_text_safe", details, _exec)

    async def tap_coordinates(
        self,
        serial: str,
        x_pct: float,
        y_pct: float,
        *,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        clean_x = validate_bounded_float("x_pct", x_pct, minimum=0.0, maximum=100.0)
        clean_y = validate_bounded_float("y_pct", y_pct, minimum=0.0, maximum=100.0)

        async def _exec() -> dict[str, Any]:
            stalled = self._check_stall_guard(clean, "tap_coordinates", reset_stall=reset_stall)
            if stalled is not None:
                return stalled
            async with self.session(clean, "tap_coordinates") as sess:
                res = await sess.tap_coordinates(clean_x, clean_y)
            self.clear_visual_qa_state(clean)
            failed, _ = _is_driver_action_failed(res)
            source = _active_pulse_source.get() or "tap_coordinates"
            _pulse_emitted_in_scope.set(True)
            await self._emit_action_pulse(
                clean,
                kind="tap",
                source=source,
                x_pct=clean_x,
                y_pct=clean_y,
                duration_ms=0,
                ok=not failed,
            )
            return res

        return await self._run_with_action_history(
            clean,
            "tap_coordinates",
            {"coords": [round(clean_x, 2), round(clean_y, 2)]},
            _exec,
        )

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
        *,
        safe_area: bool = True,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        self._validate_device_query(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        clean_x1 = validate_bounded_float("x1_pct", x1_pct, minimum=0.0, maximum=100.0)
        clean_y1 = validate_bounded_float("y1_pct", y1_pct, minimum=0.0, maximum=100.0)
        clean_x2 = validate_bounded_float("x2_pct", x2_pct, minimum=0.0, maximum=100.0)
        clean_y2 = validate_bounded_float("y2_pct", y2_pct, minimum=0.0, maximum=100.0)
        if safe_area:
            clean_x1 = max(8.0, min(92.0, clean_x1))
            clean_y1 = max(8.0, min(92.0, clean_y1))
            clean_x2 = max(8.0, min(92.0, clean_x2))
            clean_y2 = max(8.0, min(92.0, clean_y2))
        clean_duration = _validate_bounded_int("duration_ms", duration_ms, minimum=50, maximum=3000)
        _require_driver_method(self.driver, "swipe", "Driver does not support swipe gestures")
        clean = await self.resolve_serial(serial)
        async def _exec() -> dict[str, Any]:
            stalled = self._check_stall_guard(clean, "swipe", reset_stall=reset_stall)
            if stalled is not None:
                return stalled
            async with self.session(clean, "swipe") as sess:
                res = await sess.swipe(
                    clean_x1, clean_y1, clean_x2, clean_y2, duration_ms=clean_duration
                )
            self.clear_visual_qa_state(clean)
            failed, _ = _is_driver_action_failed(res)
            await self._emit_action_pulse(
                clean,
                kind="swipe",
                source="swipe",
                x_pct=clean_x1,
                y_pct=clean_y1,
                x2_pct=clean_x2,
                y2_pct=clean_y2,
                duration_ms=clean_duration,
                ok=not failed,
            )
            return res

        return await self._run_with_action_history(
            clean,
            "swipe",
            {
                "coords": [
                    round(clean_x1, 2),
                    round(clean_y1, 2),
                    round(clean_x2, 2),
                    round(clean_y2, 2),
                ],
                "safe_area": bool(safe_area),
            },
            _exec,
        )

    async def _resolve_anchor_row_y_pct(
        self,
        sess: DeviceSession,
        anchor_text: str,
    ) -> float | None:
        """Resolve normalized Y center (8..92%) for anchor_text via UI tree then OCR fallback."""
        anchor = str(anchor_text or "").strip()
        if not anchor:
            return None
        needle = anchor.lower()

        nodes = await sess.get_ui_tree()
        max_y = 0.0
        matches: list[tuple[float, float]] = []  # (area, y_center)
        for node in nodes:
            bbox = _parse_node_bounds(node.bounds)
            if bbox is None:
                continue
            max_y = max(max_y, bbox[3])
            hay = " ".join(str(v or "") for v in (node.text, node.desc, node.resource_id)).lower()
            if needle in hay:
                area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
                cy = (bbox[1] + bbox[3]) / 2.0
                matches.append((area, cy))

        if matches and max_y > 0.0:
            _, best_cy = min(matches, key=lambda item: item[0])
            raw_pct = (best_cy / max_y) * 100.0
            return round(max(8.0, min(92.0, raw_pct)), 2)

        png_bytes = await sess.take_screenshot()
        if await asyncio.to_thread(is_black_screen, png_bytes):
            self.mark_status(sess.serial, DeviceStatus.HITL_REQUIRED)
            return None

        semantics = await asyncio.to_thread(
            analyze_frame_semantics,
            png_bytes,
            min_confidence=0.3,
            include_som_image=False,
        )
        boxes_raw = semantics.get("boxes")
        boxes = list(boxes_raw) if isinstance(boxes_raw, list) else []
        for box in boxes:
            if not isinstance(box, dict):
                continue
            if needle in str(box.get("text", "")).lower():
                center = box.get("center_pct")
                if isinstance(center, (list, tuple)) and len(center) >= 2:
                    raw_pct = float(center[1])
                    return round(max(8.0, min(92.0, raw_pct)), 2)
        return None

    async def sess_swipe_row(
        self,
        sess: DeviceSession,
        *,
        anchor_text: str,
        direction: Literal["left", "right"] = "left",
        duration_ms: int = 350,
    ) -> dict[str, Any]:
        """Swipe horizontally across the row containing anchor_text without acquiring a lock."""
        serial = sess.serial
        clean_anchor = str(anchor_text or "").strip()
        if not clean_anchor:
            raise ValueError("swipe_row requires non-empty anchor_text")
        clean_dir = str(direction or "left").strip().lower()
        if clean_dir not in {"left", "right"}:
            raise ValueError(f"Invalid direction: {direction!r} (expected 'left' or 'right')")
        clean_duration = _validate_bounded_int("duration_ms", duration_ms, minimum=50, maximum=3000)
        _require_driver_method(self.driver, "swipe", "Driver does not support swipe gestures")

        row_y_pct = await self._resolve_anchor_row_y_pct(sess, clean_anchor)
        if row_y_pct is None:
            return {
                "ok": False,
                "status": "not_found",
                "anchor_text": clean_anchor,
                "direction": clean_dir,
            }

        # Corrected safe margins avoid iOS left-edge Back swipe interference.
        if clean_dir == "left":
            x1_pct, x2_pct = 82.0, 18.0
        else:
            x1_pct, x2_pct = 20.0, 82.0

        src_tok = _active_pulse_source.set("swipe_row")
        em_tok = _pulse_emitted_in_scope.set(False)
        try:
            res = await sess.swipe(
                x1_pct, row_y_pct, x2_pct, row_y_pct, duration_ms=clean_duration
            )
            self.clear_visual_qa_state(serial)
            failed, _ = _is_driver_action_failed(res)
            _pulse_emitted_in_scope.set(True)
            await self._emit_action_pulse(
                serial,
                kind="swipe",
                source="swipe_row",
                x_pct=x1_pct,
                y_pct=row_y_pct,
                x2_pct=x2_pct,
                y2_pct=row_y_pct,
                duration_ms=clean_duration,
                ok=not failed,
            )
        finally:
            _active_pulse_source.reset(src_tok)
            _pulse_emitted_in_scope.reset(em_tok)

        base_res = res if isinstance(res, dict) else {}
        return {
            **base_res,
            "ok": not failed,
            "status": "ok" if not failed else str(base_res.get("status") or "failed"),
            "anchor_text": clean_anchor,
            "direction": clean_dir,
            "row_y_pct": row_y_pct,
            "x1_pct": x1_pct,
            "x2_pct": x2_pct,
            "duration_ms": clean_duration,
        }

    async def sess_handle_system_alert(
        self,
        sess: DeviceSession,
        *,
        alert_action: Literal["accept", "dismiss"] = "accept",
        optional: bool = True,
    ) -> dict[str, Any]:
        """Handle an active system alert on an already-locked DeviceSession (no lock acquire)."""
        clean_action = str(alert_action or "accept").strip().lower()
        if clean_action not in {"accept", "dismiss"}:
            raise ValueError(
                f"Invalid alert_action: {alert_action!r} (expected 'accept' or 'dismiss')"
            )
        res = await sess.handle_system_alert(action=clean_action)
        base = dict(res) if isinstance(res, dict) else {}
        if base.get("status") == "no_alert":
            if optional:
                out = {
                    "ok": True,
                    "status": "no_alert",
                    "optional": True,
                    "serial": sess.serial,
                    "alert_action": clean_action,
                }
                self.reset_stall_tracker(sess.serial)
                return out
            return {
                **base,
                "ok": False,
                "status": "no_alert",
                "optional": False,
                "serial": sess.serial,
                "alert_action": clean_action,
            }
        base.setdefault("serial", sess.serial)
        base.setdefault("alert_action", clean_action)
        base["optional"] = bool(optional)
        failed, _ = _is_driver_action_failed(base)
        if not failed:
            self.reset_stall_tracker(sess.serial)
        return base

    async def handle_system_alert(
        self,
        serial: str,
        *,
        action: Literal["accept", "dismiss"] = "accept",
        optional: bool = True,
    ) -> dict[str, Any]:
        """Handle an active system alert (allowed while stall breaker is tripped)."""
        clean = await self.resolve_serial(serial)
        clean_action = str(action or "accept").strip().lower()
        if clean_action not in {"accept", "dismiss"}:
            raise ValueError(
                f"Invalid action: {action!r} (expected 'accept' or 'dismiss')"
            )

        async def _exec() -> dict[str, Any]:
            async with self.session(clean, "handle_system_alert") as sess:
                return await self.sess_handle_system_alert(
                    sess,
                    alert_action=clean_action,  # type: ignore[arg-type]
                    optional=optional,
                )

        return await self._run_with_action_history(
            clean,
            "handle_system_alert",
            {"action": clean_action, "optional": bool(optional)},
            _exec,
        )

    async def sess_dismiss_keyboard(self, sess: DeviceSession) -> dict[str, Any]:
        """Dismiss the soft keyboard on an already-locked DeviceSession (no broadcast/lock)."""
        _require_driver_method(
            self.driver,
            "set_soft_keyboard",
            "Driver does not support soft-keyboard toggling",
        )
        res = await sess.set_soft_keyboard(visible=False)
        visible_state = bool(res.get("soft_keyboard_visible", False))
        self._soft_keyboard_states[sess.serial] = visible_state
        cached = self.get_cached_inspect(sess.serial)
        if cached:
            cached.soft_keyboard_visible = visible_state
            self._stale_inspect_screenshots.add(sess.serial)
        return res

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]:
        self._validate_device_query(serial)
        _require_driver_method(
            self.driver,
            "set_soft_keyboard",
            "Driver does not support soft-keyboard toggling",
        )
        clean = await self.resolve_serial(serial)

        async def _exec() -> dict[str, Any]:
            async with self.session(clean, "set_soft_keyboard") as sess:
                if visible is False:
                    res = await self.sess_dismiss_keyboard(sess)
                else:
                    res = await sess.set_soft_keyboard(visible=visible)
                    visible_state = bool(res.get("soft_keyboard_visible", False))
                    self._soft_keyboard_states[clean] = visible_state
                    cached = self.get_cached_inspect(clean)
                    if cached:
                        cached.soft_keyboard_visible = visible_state
                        self._stale_inspect_screenshots.add(clean)
            failed, _ = _is_driver_action_failed(res)
            if not failed:
                self.reset_stall_tracker(clean)
            await self.broadcast("soft_keyboard_changed", res)
            return res

        return await self._run_with_action_history(
            clean,
            "set_soft_keyboard",
            {"visible": visible},
            _exec,
        )

    async def keyevent(
        self, serial: str, keycode: str | int, *, reset_stall: bool = False
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        if isinstance(keycode, bool):
            raise ValueError(f"Invalid keycode: {keycode!r}")
        clean_keycode = validate_keycode(keycode)
        stalled = self._check_stall_guard(clean, "keyevent", reset_stall=reset_stall)
        if stalled is not None:
            return stalled
        async with self.session(clean, "keyevent") as sess:
            res = await sess.keyevent(clean_keycode)
        self.clear_visual_qa_state(clean)
        return res

    async def perform_action(
        self,
        serial: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        self._validate_device_query(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        if not isinstance(action, str) or not action.strip():
            raise ValueError(f"Invalid action: {action!r}")
        clean_action = action.strip()
        _require_driver_method(
            self.driver,
            "perform_action",
            "Driver does not support unified device actions",
        )
        clean, verified_dev = await self._resolve_serial_with_device(serial)
        stalled = self._check_stall_guard(clean, "perform_action", reset_stall=reset_stall)
        if stalled is not None:
            return stalled
        tok = self._preverified_serial.set(clean) if verified_dev is not None else None
        try:
            async with self.session(clean, f"action:{clean_action}") as sess:
                res = await sess.perform_action(clean_action, params=params)
        finally:
            if tok is not None:
                self._preverified_serial.reset(tok)
        self.clear_visual_qa_state(clean)
        return res

    def _record_scroll_state(self, serial: str, res: dict[str, Any]) -> None:
        scroll_percent = int(res["scroll_percent"])
        self._scroll_positions[serial] = scroll_percent
        cached = self.get_cached_inspect(serial)
        if cached:
            cached.scroll_percent = scroll_percent
            self._stale_inspect_screenshots.add(serial)

    async def set_scroll(
        self, serial: str, percent: int, *, reset_stall: bool = False
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        clean_percent = _validate_bounded_int("percent", percent, minimum=0, maximum=100)
        stalled = self._check_stall_guard(clean, "set_scroll", reset_stall=reset_stall)
        if stalled is not None:
            return stalled
        async with self.session(clean, "set_scroll") as sess:
            res = await sess.set_scroll(clean_percent)
            self._record_scroll_state(clean, res)
            self.clear_visual_qa_state(clean)
            return res

    async def list_apps(self, serial: str, *, include_system: bool = False) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        if not isinstance(include_system, bool):
            raise ValueError(
                f"Invalid include_system: {include_system!r} (must be a boolean)"
            )
        async with self.session(clean, "list_apps") as sess:
            res = await sess.list_apps(include_system=include_system)
        if res.get("supported") is False:
            platform = "unknown"
            with suppress(KeyError):
                platform = await self._resolve_device_platform(clean)
            enriched = dict(res)
            if platform == "ios" or "ios" in str(res.get("reason", "")).lower():
                enriched["known_system_apps"] = dict(IOS_KNOWN_SYSTEM_APPS)
                enriched["hint"] = IOS_LIST_APPS_HINT
                enriched.update(
                    recovery_fields(
                        ErrorCode.UNSUPPORTED_OPERATION,
                        recovery_hint=IOS_LIST_APPS_HINT,
                    )
                )
            else:
                enriched.update(recovery_fields(ErrorCode.UNSUPPORTED_OPERATION))
            return enriched
        return res

    def reset_stall_tracker(self, serial: str) -> None:
        clean = validate_serial(serial)
        self._stall_state.pop(clean, None)

    def get_stall_state(self, serial: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        cur = self._stall_state.get(clean)
        if not cur:
            return {
                "consecutive_no_change": 0,
                "last_action_sig": None,
                "same_action_no_change": 0,
                "tripped": False,
                "last_reason": None,
            }
        return dict(cur)

    def _check_stall_guard(
        self,
        serial: str,
        action: str,
        *,
        reset_stall: bool = False,
    ) -> dict[str, Any] | None:
        clean = validate_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        if reset_stall:
            self.reset_stall_tracker(clean)
            return None
        stall_state = self.get_stall_state(clean)
        if stall_state.get("tripped"):
            return {
                "ok": False,
                "status": "stalled",
                "serial": clean,
                "action": action,
                "error": stall_state.get("last_reason") or "Stall circuit breaker tripped",
                "circuit_breaker_tripped": True,
                "stall_state": stall_state,
                "recommended_action": "escalate_hitl_or_change_strategy",
                **recovery_fields(ErrorCode.STALL_CIRCUIT_BREAKER),
            }
        return None

    async def record_action_outcome(
        self,
        serial: str,
        *,
        action_sig: str,
        screen_changed: bool | None,
        action_ok: bool = True,
        escalate_on_stall: bool = False,
        has_baseline: bool = True,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not has_baseline and action_ok:
            existing = self._stall_state.get(clean)
            if existing is None:
                return {
                    "circuit_breaker_tripped": False,
                    "consecutive_no_change": 0,
                    "same_action_no_change": 0,
                    "last_reason": None,
                }
            return {
                "circuit_breaker_tripped": bool(existing["tripped"]),
                "consecutive_no_change": int(existing["consecutive_no_change"]),
                "same_action_no_change": int(existing["same_action_no_change"]),
                "last_reason": existing["last_reason"],
            }
        if has_baseline and screen_changed is True:
            self.reset_stall_tracker(clean)
            return {
                "circuit_breaker_tripped": False,
                "consecutive_no_change": 0,
                "same_action_no_change": 0,
                "last_reason": None,
            }

        cur = self._stall_state.setdefault(
            clean,
            {
                "consecutive_no_change": 0,
                "last_action_sig": None,
                "same_action_no_change": 0,
                "tripped": False,
                "last_reason": None,
            },
        )
        if screen_changed is False or not action_ok:
            cur["consecutive_no_change"] = int(cur["consecutive_no_change"]) + 1
            if cur["last_action_sig"] == action_sig:
                cur["same_action_no_change"] = int(cur["same_action_no_change"]) + 1
            else:
                cur["same_action_no_change"] = 1
            cur["last_action_sig"] = action_sig

        was_tripped = bool(cur["tripped"])
        should_trip = (
            int(cur["consecutive_no_change"]) >= STALL_NO_CHANGE_LIMIT
            or int(cur["same_action_no_change"]) >= STALL_NO_CHANGE_LIMIT
        )
        if should_trip:
            reason = (
                f"Stall circuit breaker tripped on {action_sig} "
                f"(no_change={cur['consecutive_no_change']}, "
                f"same_action={cur['same_action_no_change']})"
            )
            cur["tripped"] = True
            cur["last_reason"] = reason
            if escalate_on_stall and not was_tripped:
                self.mark_status(clean, DeviceStatus.HITL_REQUIRED)
                await self.broadcast(
                    "cockpit_focus",
                    {
                        "action": "live_touch",
                        "mode": "live_touch",
                        "serial": clean,
                        "source": "circuit_breaker",
                        "reason": reason,
                    },
                )
        return {
            "circuit_breaker_tripped": bool(cur["tripped"]),
            "consecutive_no_change": int(cur["consecutive_no_change"]),
            "same_action_no_change": int(cur["same_action_no_change"]),
            "last_reason": cur["last_reason"],
        }

    @staticmethod
    def _extract_webapk_hosts(raw_meta: Any) -> dict[str, str]:
        hosts: dict[str, str] = {}
        if not isinstance(raw_meta, dict):
            return hosts
        for pkg, meta in raw_meta.items():
            if not isinstance(pkg, str) or not PACKAGE_ID_RE.fullmatch(pkg):
                continue
            if isinstance(meta, dict):
                host = str(meta.get("host") or "").strip().lower()
                if host:
                    hosts[pkg] = host
        return hosts

    @staticmethod
    def _format_app_candidates(
        packages: Sequence[str],
        webapk_hosts: Mapping[str, str],
        *,
        limit: int = DEFAULT_CANDIDATE_LIMIT,
    ) -> list[dict[str, str]]:
        candidates: list[dict[str, str]] = []
        seen: set[str] = set()
        for pkg in packages:
            if not isinstance(pkg, str) or pkg in seen or not PACKAGE_ID_RE.fullmatch(pkg):
                continue
            seen.add(pkg)
            item: dict[str, str] = {"package": pkg}
            host = webapk_hosts.get(pkg)
            if host:
                item["host"] = host
            candidates.append(item)
            if len(candidates) >= limit:
                break
        return candidates

    @staticmethod
    def _matches_package_segment(pkg: str, query_lower: str) -> bool:
        pkg_lower = pkg.lower()
        if pkg_lower == query_lower:
            return True
        if "." in query_lower:
            return pkg_lower.endswith(f".{query_lower}")
        return query_lower in pkg_lower.split(".")

    @staticmethod
    def _prioritize_fallback_candidates(
        query: str,
        installed_apps: Sequence[str],
        webapk_hosts: Mapping[str, str],
    ) -> list[str]:
        query_lower = query.strip().lower()
        if not query_lower:
            return list(installed_apps)
        partial: list[str] = []
        rest: list[str] = []
        for pkg in installed_apps:
            host = webapk_hosts.get(pkg, "")
            if query_lower in pkg.lower() or (host and query_lower in host):
                partial.append(pkg)
            else:
                rest.append(pkg)
        return partial + rest

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        resolved_from: str | None = None
        platform = "unknown"
        if isinstance(package_or_bundle_id, str) and is_known_alias(package_or_bundle_id):
            platform = await self._resolve_device_platform(clean)
            resolved = resolve_app_alias(package_or_bundle_id, platform)
            if resolved is None:
                raise attach_recovery_metadata(
                    ValueError(
                        f"Invalid package_or_bundle_id: {package_or_bundle_id!r} "
                        f"(alias not supported on platform {platform!r}; "
                        "must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$)"
                    ),
                    error_code=ErrorCode.INVALID_ARGUMENT,
                    retryable=False,
                )
            clean_pkg = _validate_package_or_bundle_id(resolved)
            resolved_from = package_or_bundle_id.strip()
        else:
            clean_pkg = _validate_package_or_bundle_id(package_or_bundle_id)
            with suppress(KeyError):
                platform = await self._resolve_device_platform(clean)

        async def _exec() -> dict[str, Any]:
            target_pkg = clean_pkg
            dyn_resolved_from = resolved_from
            resolution_source: str | None = None
            installed_apps: list[str] | None = None
            webapk_hosts: dict[str, str] = {}

            async with self.session(clean, "open_app") as sess:
                if dyn_resolved_from is None and platform == "android":
                    apps_res = await sess.list_apps(include_system=False)
                    if (
                        isinstance(apps_res, dict)
                        and apps_res.get("supported") is not False
                        and apps_res.get("ok") is not False
                    ):
                        raw_apps = apps_res.get("apps")
                        installed_apps = (
                            [
                                pkg
                                for pkg in raw_apps
                                if isinstance(pkg, str) and PACKAGE_ID_RE.fullmatch(pkg)
                            ]
                            if isinstance(raw_apps, list)
                            else []
                        )
                        webapk_hosts = self._extract_webapk_hosts(
                            apps_res.get("webapk_metadata")
                        )
                        if clean_pkg not in installed_apps:
                            query_lower = clean_pkg.lower()
                            host_matches = sorted(
                                pkg
                                for pkg, host in webapk_hosts.items()
                                if host == query_lower
                            )
                            if len(host_matches) == 1:
                                target_pkg = _validate_package_or_bundle_id(host_matches[0])
                                dyn_resolved_from = clean_pkg
                                resolution_source = "webapk_host"
                            elif len(host_matches) > 1:
                                return ensure_recovery_fields(
                                    {
                                        "serial": clean,
                                        "ok": False,
                                        "supported": True,
                                        "package_or_bundle_id": clean_pkg,
                                        "error": (
                                            f"Ambiguous Android WebAPK host {clean_pkg!r}: "
                                            f"matched {len(host_matches)} installed WebAPKs"
                                        ),
                                        "app_candidates": self._format_app_candidates(
                                            host_matches, webapk_hosts
                                        ),
                                    },
                                    default_error_code=ErrorCode.DRIVER_ACTION_FAILED,
                                    default_retryable_flag=True,
                                    default_recovery_hint_text=(
                                        "Specify an exact package ID from app_candidates "
                                        "and retry open_app."
                                    ),
                                    tool_name="open_app",
                                )
                            else:
                                seg_matches = sorted(
                                    pkg
                                    for pkg in installed_apps
                                    if self._matches_package_segment(pkg, query_lower)
                                )
                                if len(seg_matches) == 1:
                                    target_pkg = _validate_package_or_bundle_id(seg_matches[0])
                                    dyn_resolved_from = clean_pkg
                                    resolution_source = "package_segment"
                                elif len(seg_matches) > 1:
                                    return ensure_recovery_fields(
                                        {
                                            "serial": clean,
                                            "ok": False,
                                            "supported": True,
                                            "package_or_bundle_id": clean_pkg,
                                            "error": (
                                                f"Ambiguous Android app query {clean_pkg!r}: "
                                                f"matched {len(seg_matches)} installed packages"
                                            ),
                                            "app_candidates": self._format_app_candidates(
                                                seg_matches, webapk_hosts
                                            ),
                                        },
                                        default_error_code=ErrorCode.DRIVER_ACTION_FAILED,
                                        default_retryable_flag=True,
                                        default_recovery_hint_text=(
                                            "Specify an exact package ID from app_candidates "
                                            "and retry open_app."
                                        ),
                                        tool_name="open_app",
                                    )
                                elif "." not in clean_pkg:
                                    fallback_pkgs = self._prioritize_fallback_candidates(
                                        clean_pkg, installed_apps, webapk_hosts
                                    )
                                    return ensure_recovery_fields(
                                        {
                                            "serial": clean,
                                            "ok": False,
                                            "supported": True,
                                            "package_or_bundle_id": clean_pkg,
                                            "error": (
                                                f"No installed Android app matched {clean_pkg!r}"
                                            ),
                                            "app_candidates": self._format_app_candidates(
                                                fallback_pkgs, webapk_hosts
                                            ),
                                        },
                                        default_error_code=ErrorCode.DRIVER_ACTION_FAILED,
                                        default_retryable_flag=True,
                                        default_recovery_hint_text=(
                                            "Inspect app_candidates or call list_apps to choose "
                                            "an installed package ID and retry open_app."
                                        ),
                                        tool_name="open_app",
                                    )

                res = await sess.open_app(target_pkg)

                if (
                    platform == "android"
                    and res.get("ok") is False
                    and "app_candidates" not in res
                ):
                    if installed_apps is None:
                        apps_res = await sess.list_apps(include_system=False)
                        if (
                            isinstance(apps_res, dict)
                            and apps_res.get("supported") is not False
                            and apps_res.get("ok") is not False
                        ):
                            raw_apps = apps_res.get("apps")
                            installed_apps = (
                                [
                                    pkg
                                    for pkg in raw_apps
                                    if isinstance(pkg, str) and PACKAGE_ID_RE.fullmatch(pkg)
                                ]
                                if isinstance(raw_apps, list)
                                else []
                            )
                            webapk_hosts = self._extract_webapk_hosts(
                                apps_res.get("webapk_metadata")
                            )
                    if installed_apps is not None:
                        fallback_pkgs = self._prioritize_fallback_candidates(
                            dyn_resolved_from or clean_pkg, installed_apps, webapk_hosts
                        )
                        res = dict(res)
                        res["app_candidates"] = self._format_app_candidates(
                            fallback_pkgs, webapk_hosts
                        )

            if res.get("ok"):
                self.clear_visual_qa_state(clean)
                self.reset_stall_tracker(clean)
            elif res.get("ok") is False:
                res = ensure_recovery_fields(res, tool_name="open_app")
            if dyn_resolved_from is not None:
                enriched = dict(res)
                enriched["resolved_from"] = dyn_resolved_from
                if resolution_source is not None:
                    enriched["resolution_source"] = resolution_source
                return enriched
            return res

        return await self._run_with_action_history(
            clean, "open_app", {"app_id": clean_pkg}, _exec
        )

    async def open_deep_link(self, serial: str, uri: str) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        safe_uri = validate_deep_link(uri)

        async def _exec() -> dict[str, Any]:
            async with self.session(clean, "open_deep_link") as sess:
                res = await sess.open_deep_link(safe_uri)
            if res.get("ok"):
                self.clear_visual_qa_state(clean)
                self.reset_stall_tracker(clean)
            return res

        return await self._run_with_action_history(
            clean, "open_deep_link", {"uri": safe_uri}, _exec
        )

    async def sess_set_picker_value(
        self,
        sess: DeviceSession,
        *,
        target_value: str,
        wheel_index: int = 0,
        max_steps: int = 15,
        order: str = "auto",
    ) -> dict[str, Any]:
        """Set a picker wheel value on an already-locked DeviceSession (no lock acquire)."""
        serial = sess.serial
        target = str(target_value or "").strip()
        if not target:
            raise ValueError("target_value must be a non-empty string")
        clean_order = str(order or "auto").strip().lower()
        if clean_order not in {"auto", "next", "previous"}:
            raise ValueError(f"Invalid order: {order!r} (expected 'auto', 'next', or 'previous')")
        clean_wheel = _validate_bounded_int("wheel_index", wheel_index, minimum=0, maximum=10)
        clean_steps = _validate_bounded_int("max_steps", max_steps, minimum=1, maximum=30)
        res = await sess.set_picker_value(
            target,
            wheel_index=clean_wheel,
            max_steps=clean_steps,
            order=clean_order,
        )
        failed, _ = _is_driver_action_failed(res)
        if isinstance(res, dict) and "x_pct" in res and "y_pct" in res:
            with suppress(TypeError, ValueError):
                await self._emit_action_pulse(
                    serial,
                    kind="picker",
                    source="set_picker_value",
                    x_pct=float(res["x_pct"]),
                    y_pct=float(res["y_pct"]),
                    ok=not failed,
                )
        return res

    async def set_picker_value(
        self,
        serial: str,
        target_value: str,
        *,
        wheel_index: int = 0,
        max_steps: int = 15,
        order: str = "auto",
        observe_delta: bool = False,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        target = str(target_value or "").strip()
        if not target:
            raise ValueError("target_value must be a non-empty string")
        clean_order = str(order or "auto").strip().lower()
        if clean_order not in {"auto", "next", "previous"}:
            raise ValueError(f"Invalid order: {order!r} (expected 'auto', 'next', or 'previous')")
        clean_wheel = _validate_bounded_int("wheel_index", wheel_index, minimum=0, maximum=10)
        clean_steps = _validate_bounded_int("max_steps", max_steps, minimum=1, maximum=30)

        async def _exec() -> dict[str, Any]:
            stalled = self._check_stall_guard(clean, "set_picker_value", reset_stall=reset_stall)
            if stalled is not None:
                return stalled
            async with self.session(clean, "set_picker_value") as sess:
                res = await self.sess_set_picker_value(
                    sess,
                    target_value=target,
                    wheel_index=clean_wheel,
                    max_steps=clean_steps,
                    order=clean_order,
                )
            failed, _ = _is_driver_action_failed(res)
            if observe_delta:
                delta_res = await self.get_screen_delta(
                    clean,
                    settle_first=True,
                    settle_timeout_sec=1.5,
                    update_baseline=True,
                )
                res = dict(res)
                res["delta"] = delta_res
                has_baseline = delta_res.get("has_baseline", True) is not False
                raw_changed = delta_res.get("screen_changed") if delta_res.get("ok") else None
                changed = (
                    bool(raw_changed) if has_baseline and raw_changed is not None else None
                )
                if delta_res.get("ok"):
                    res["screen_changed"] = changed
                stall = await self.record_action_outcome(
                    clean,
                    action_sig=f"set_picker:{clean_wheel}:{target}",
                    screen_changed=changed,
                    action_ok=not failed,
                    has_baseline=has_baseline,
                )
                res["stall_state"] = stall
                if stall.get("circuit_breaker_tripped"):
                    res["circuit_breaker_tripped"] = True
            return res

        return await self._run_with_action_history(
            clean,
            "set_picker_value",
            {"wheel_index": clean_wheel, "direction": clean_order},
            _exec,
        )

    async def get_notifications(self, serial: str, *, limit: int = 20) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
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
        clean = await self.resolve_serial(serial)
        _validate_notification_filter_args(
            package=package,
            query=query,
            regex=regex,
            otp_only=otp_only,
        )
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
        clean = await self.resolve_serial(serial)
        _validate_notification_filter_args(
            package=package,
            query=query,
            regex=regex,
            otp_only=otp_only,
        )
        clean_timeout = validate_bounded_float(
            "timeout_s", timeout_s, minimum=0.1, maximum=60.0
        )
        clean_poll = validate_bounded_float(
            "poll_interval_s", poll_interval_s, minimum=0.05, maximum=5.0
        )
        await self.driver.get_device(clean)

        def _timeout_payload(_attempts: int, elapsed: float) -> dict[str, Any]:
            return {
                "found": False,
                "timed_out": True,
                "serial": clean,
                "elapsed_s": round(elapsed, 3),
                "notification": None,
                "otp_codes": [],
            }

        async def _evaluate_notifications(
            raw: dict[str, Any], _attempts: int, elapsed_fn: Callable[[], float]
        ) -> dict[str, Any] | None:
            if raw.get("supported") is False:
                return {
                    "found": False,
                    "timed_out": False,
                    "supported": False,
                    "reason": raw.get("reason", "get_notifications is not supported"),
                    "serial": clean,
                    "elapsed_s": round(elapsed_fn(), 3),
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
                    "elapsed_s": round(elapsed_fn(), 3),
                    "notification": matched,
                    "otp_codes": list(matched.get("otp_codes", [])),
                }
            return None

        return await _poll_until_deadline(
            timeout_sec=clean_timeout,
            poll_interval_sec=clean_poll,
            attempt_fn=lambda: self.get_notifications(clean, limit=100),
            evaluate_fn=_evaluate_notifications,
            on_timeout=_timeout_payload,
        )

    async def run_native_workflow(
        self,
        serial: str,
        steps: list[dict[str, Any]],
        *,
        hitl_on_failure: bool = True,
        workflow_name: str | None = None,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        """Run validated native steps sequentially without holding a monolithic lock."""
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        details: dict[str, Any] = {"steps_count": len(steps) if isinstance(steps, list) else 0}
        return await self._run_with_action_history(
            clean,
            "run_native_workflow",
            details,
            lambda: self._run_native_workflow_impl(
                clean,
                steps,
                hitl_on_failure=hitl_on_failure,
                workflow_name=workflow_name,
                reset_stall=reset_stall,
            ),
        )

    async def _run_native_workflow_impl(
        self,
        serial: str,
        steps: list[dict[str, Any]],
        *,
        hitl_on_failure: bool = True,
        workflow_name: str | None = None,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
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
        recovery_actions = {"handle_alert", "dismiss_keyboard", "open_app"}
        is_recovery_only = bool(normalized_steps) and all(
            step["action"] in recovery_actions for step in normalized_steps
        )
        if reset_stall or not is_recovery_only:
            stalled = self._check_stall_guard(
                clean, "run_native_workflow", reset_stall=reset_stall
            )
            if stalled is not None:
                return {
                    **stalled,
                    "workflow_name": workflow_name,
                    "completed_steps": 0,
                    "failed_step_index": 0,
                    "failed_step_number": 1,
                    "remaining_steps": len(normalized_steps),
                    "failed_action": normalized_steps[0]["action"],
                    "hitl_triggered": False,
                    "step_results": [],
                }
        await self.driver.get_device(clean)

        captured_otp: str | None = None
        otp_secrets: set[str] = set()
        completed_steps = 0
        step_results: list[dict[str, Any]] = []

        async def _fail_workflow(
            idx: int,
            action: str,
            error: str,
            *,
            step_res: dict[str, Any] | None = None,
            exc: BaseException | None = None,
        ) -> dict[str, Any]:
            sanitized_error = (
                format_safe_exception(exc, allow_safe_message=True)
                if exc is not None
                else sanitize_error_message(error)
            )
            safe_error = redact_otp_text(sanitized_error, otp_secrets)
            remaining_steps = max(0, len(normalized_steps) - (idx + 1))
            if exc is not None:
                rec = recovery_from_exception(
                    exc, default_error_code=ErrorCode.WORKFLOW_STEP_FAILED
                )
            elif isinstance(step_res, dict):
                enriched_step = ensure_recovery_fields(
                    step_res,
                    default_error_code=ErrorCode.WORKFLOW_STEP_FAILED,
                    tool_name=action,
                )
                rec = recovery_fields(
                    enriched_step["error_code"],
                    retryable=enriched_step["retryable"],
                    recovery_hint=enriched_step["recovery_hint"],
                )
            else:
                rec = recovery_fields(ErrorCode.WORKFLOW_STEP_FAILED)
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
            fail_payload: dict[str, Any] = {
                "ok": False,
                "status": "hitl_required" if hitl_triggered else "failed",
                "serial": clean,
                "workflow_name": workflow_name,
                "completed_steps": completed_steps,
                "failed_step_index": idx,
                "failed_step_number": idx + 1,
                "remaining_steps": remaining_steps,
                "failed_action": action,
                "error": safe_error,
                **rec,
                "hitl_triggered": hitl_triggered,
                "captured_otp": OTP_REDACTED_VALUE if captured_otp is not None else None,
                "otp_captured": captured_otp is not None,
                "step_results": redact_otp_payload(step_results, otp_secrets),
            }
            if isinstance(step_res, dict):
                if "visible_candidates" in step_res:
                    fail_payload["visible_candidates"] = step_res["visible_candidates"]
                if "candidate_count" in step_res:
                    fail_payload["candidate_count"] = step_res["candidate_count"]
                if "app_candidates" in step_res:
                    fail_payload["app_candidates"] = step_res["app_candidates"]
            return fail_payload

        for idx, step in enumerate(normalized_steps):
            action = step["action"]
            try:
                if action == "open_app":
                    res = await self.open_app(clean, step["package"])
                    if res.get("ok") is False:
                        err = str(
                            res.get("error")
                            or res.get("reason")
                            or res.get("output")
                            or f"open_app failed for {step['package']}"
                        )
                        return await _fail_workflow(idx, action, err, step_res=res)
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
                            step_res=res,
                        )
                elif action == "tap_element":
                    res = await self.tap_element(
                        clean,
                        text=step["text"],
                        resource_id=step["resource_id"],
                        desc=step["content_desc"],
                        near_text=step.get("near_text"),
                    )
                    if res.get("ok") is False or res.get("status") in {
                        "not_found",
                        "error",
                        "failed",
                    }:
                        return await _fail_workflow(
                            idx,
                            action,
                            str(
                                res.get("reason")
                                or res.get("error")
                                or "tap_element target not found"
                            ),
                            step_res=res,
                        )
                elif action == "dismiss_keyboard":
                    res = await self.set_soft_keyboard(clean, visible=False)
                    if res.get("ok") is False or res.get("status") in {"error", "failed"}:
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("reason") or res.get("error") or "dismiss_keyboard failed"),
                            step_res=res,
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
                            step_res=res,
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
                        return await _fail_workflow(idx, action, err, step_res=res)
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
                            step_res=res,
                        )
                elif action == "wait_for_settled":
                    res = await self.wait_for_screen_settled(
                        clean,
                        timeout_sec=step["timeout_s"],
                        poll_interval_sec=step["poll_interval_s"],
                        diff_threshold=step["diff_threshold"],
                    )
                    if res.get("flag_secure"):
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("error") or "FLAG_SECURE or black screen detected"),
                            step_res=res,
                        )
                    if step["fail_on_timeout"] and not res.get("settled"):
                        return await _fail_workflow(
                            idx,
                            action,
                            f"Screen did not settle within {step['timeout_s']}s",
                            step_res=res,
                        )
                elif action == "tap_ocr":
                    res = await self.tap_ocr_text(
                        clean,
                        step["pattern"],
                        min_confidence=step["min_confidence"],
                        occurrence=step["occurrence"],
                        settle_first=step["settle_first"],
                        hitl_on_not_found=False,
                        observe_delta=step.get("observe_delta", True),
                    )
                    if not res.get("ok") and not res.get("circuit_breaker_tripped"):
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("error") or "OCR target not found"),
                            step_res=res,
                        )
                elif action == "scroll_to_ocr":
                    res = await self.scroll_to_ocr_anchor(
                        clean,
                        step["pattern"],
                        direction=step["direction"],
                        max_swipes=step["max_swipes"],
                        min_confidence=step["min_confidence"],
                        occurrence=step["occurrence"],
                        tap_on_match=step["tap_on_match"],
                        hitl_on_not_found=False,
                    )
                    if (
                        not res.get("found") or res.get("ok") is False
                    ) and not res.get("circuit_breaker_tripped"):
                        if res.get("flag_secure"):
                            reason = str(
                                res.get("error") or "FLAG_SECURE or black screen detected"
                            )
                        elif res.get("reached_end"):
                            reason = str(
                                res.get("error")
                                or f"Reached scroll end before finding {step['pattern']!r}"
                            )
                        else:
                            reason = str(
                                res.get("error")
                                or f"OCR pattern not found after {step['max_swipes']} swipes"
                            )
                        return await _fail_workflow(idx, action, reason, step_res=res)
                elif action == "set_picker":
                    res = await self.set_picker_value(
                        clean,
                        step["target_value"],
                        wheel_index=step["wheel_index"],
                        max_steps=step["max_steps"],
                        order=step["order"],
                        observe_delta=step.get("observe_delta", True),
                    )
                    if not res.get("ok") and not res.get("circuit_breaker_tripped"):
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("error") or "set_picker failed"),
                            step_res=res,
                        )
                elif action == "swipe_row":
                    async with self.session(clean, "swipe_row") as sess:
                        res = await self.sess_swipe_row(
                            sess,
                            anchor_text=step["anchor_text"],
                            direction=step["direction"],
                            duration_ms=step["duration_ms"],
                        )
                    if not res.get("ok"):
                        return await _fail_workflow(
                            idx,
                            action,
                            str(
                                res.get("error")
                                or res.get("reason")
                                or f"swipe_row anchor not found: {step['anchor_text']!r}"
                            ),
                            step_res=res,
                        )
                elif action == "handle_alert":
                    async with self.session(clean, "handle_alert") as sess:
                        res = await self.sess_handle_system_alert(
                            sess,
                            alert_action=step["alert_action"],
                            optional=step["optional"],
                        )
                    if res.get("ok") is False or res.get("status") in {"error", "failed"}:
                        return await _fail_workflow(
                            idx,
                            action,
                            str(res.get("error") or res.get("reason") or "handle_alert failed"),
                            step_res=res,
                        )
                else:  # pragma: no cover
                    raise ValueError(f"Unsupported action: {action}")
            except Exception as exc:
                logger.warning(
                    "Native workflow step %d (%s) failed for %s: %s",
                    idx,
                    action,
                    clean,
                    redact_otp_text(str(exc), otp_secrets),
                )
                return await _fail_workflow(
                    idx,
                    action,
                    format_safe_exception(exc, allow_safe_message=True),
                    exc=exc,
                )

            step_changed = res.get("screen_changed") if isinstance(res, dict) else None
            if isinstance(res, dict) and res.get("circuit_breaker_tripped"):
                stall_state = res.get("stall_state") or self.get_stall_state(clean)
                return {
                    "status": "stalled",
                    "ok": False,
                    "serial": clean,
                    "workflow_name": workflow_name,
                    "completed_steps": completed_steps,
                    "failed_step_index": idx,
                    "failed_step_number": idx + 1,
                    "remaining_steps": max(0, len(normalized_steps) - (idx + 1)),
                    "failed_action": action,
                    "error": stall_state.get("last_reason") or "Stall circuit breaker tripped",
                    **recovery_fields(ErrorCode.STALL_CIRCUIT_BREAKER),
                    "circuit_breaker_tripped": True,
                    "stall_state": stall_state,
                    "recommended_action": "escalate_hitl_or_change_strategy",
                    "hitl_triggered": False,
                    "step_results": redact_otp_payload(step_results, otp_secrets),
                }
            if step_changed is False and not (isinstance(res, dict) and "stall_state" in res):
                stall_state = await self.record_action_outcome(
                    clean,
                    action_sig=f"workflow:{action}",
                    screen_changed=False,
                    action_ok=True,
                )
                if stall_state.get("circuit_breaker_tripped"):
                    return {
                        "status": "stalled",
                        "ok": False,
                        "serial": clean,
                        "workflow_name": workflow_name,
                        "completed_steps": completed_steps,
                        "failed_step_index": idx,
                        "failed_step_number": idx + 1,
                        "remaining_steps": max(0, len(normalized_steps) - (idx + 1)),
                        "failed_action": action,
                        "error": stall_state.get("last_reason") or "Stall circuit breaker tripped",
                        **recovery_fields(ErrorCode.STALL_CIRCUIT_BREAKER),
                        "circuit_breaker_tripped": True,
                        "stall_state": stall_state,
                        "recommended_action": "escalate_hitl_or_change_strategy",
                        "hitl_triggered": False,
                        "step_results": redact_otp_payload(step_results, otp_secrets),
                    }
            elif step_changed is True:
                self.reset_stall_tracker(clean)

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
        *,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        """Execute multiple deterministic steps under a single Fleet.session(serial) lock."""
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        details: dict[str, Any] = {"steps_count": len(steps) if isinstance(steps, list) else 0}
        return await self._run_with_action_history(
            clean,
            "batch_actions",
            details,
            lambda: self._batch_actions_impl(
                clean, steps, return_ui_tree=return_ui_tree, reset_stall=reset_stall
            ),
        )

    async def _batch_actions_impl(
        self,
        serial: str,
        steps: list[ActionStep | dict[str, Any]],
        return_ui_tree: bool = True,
        *,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        parsed_steps, validated_urls = _parse_and_validate_batch_steps(steps)
        recovery_actions = {"handle_alert", "dismiss_keyboard", "open_app"}
        is_recovery_only = bool(parsed_steps) and all(
            step.action in recovery_actions for step in parsed_steps
        )
        if reset_stall or not is_recovery_only:
            stalled = self._check_stall_guard(clean, "batch_actions", reset_stall=reset_stall)
            if stalled is not None:
                return {
                    **stalled,
                    "executed": 0,
                    "results": [],
                    "ui_tree": [],
                }
        results: list[dict[str, Any]] = []
        pending_kbd_broadcasts: list[dict[str, Any]] = []
        failed_step: int | None = None
        failed_step_index: int | None = None
        failed_out: dict[str, Any] | None = None
        async with self.session(clean, "batch_actions") as sess:
            for idx, step in enumerate(parsed_steps):
                if step.action == "tap":
                    out = await self.sess_tap_element_resolved(
                        sess,
                        text=step.text,
                        resource_id=step.resource_id,
                        desc=step.desc,
                        near_text=step.near_text,
                        include_post_hint=step.include_post_hint,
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
                elif step.action == "dismiss_keyboard":
                    out = await self.sess_dismiss_keyboard(sess)
                    kbd_failed, _ = _is_driver_action_failed(out)
                    if not kbd_failed and not (
                        isinstance(out, dict) and out.get("status") == "not_found"
                    ):
                        self.reset_stall_tracker(clean)
                        pending_kbd_broadcasts.append(out)
                elif step.action == "set_picker":
                    target_val = (
                        step.target_value if step.target_value is not None else (step.text or "")
                    )
                    out = await self.sess_set_picker_value(
                        sess,
                        target_value=target_val,
                        wheel_index=step.wheel_index,
                        max_steps=step.max_steps,
                        order=step.order,
                    )
                elif step.action == "tap_ocr":
                    out = await self.sess_tap_ocr_text(
                        sess,
                        pattern=step.pattern or "",
                        min_confidence=step.min_confidence,
                        occurrence=step.occurrence,
                    )
                elif step.action == "swipe_row":
                    row_dir = step.direction if step.direction in {"left", "right"} else "left"
                    row_dur = step.duration_ms if step.duration_ms is not None else 350
                    out = await self.sess_swipe_row(
                        sess,
                        anchor_text=step.anchor_text or "",
                        direction=row_dir,
                        duration_ms=row_dur,
                    )
                elif step.action == "handle_alert":
                    out = await self.sess_handle_system_alert(
                        sess,
                        alert_action=step.alert_action,
                        optional=step.optional,
                    )
                else:
                    raise ValueError(f"Unsupported action: {step.action}")

                results.append({"step": idx + 1, "action": step.action, "result": out})
                step_failed, _ = _is_driver_action_failed(out)
                if step_failed or (isinstance(out, dict) and out.get("status") == "not_found"):
                    failed_step_index = idx
                    failed_step = idx + 1
                    failed_out = out
                    break

            ui_tree = (
                [node.model_dump(by_alias=True) for node in await sess.get_ui_tree()]
                if return_ui_tree
                else []
            )
        for kbd_payload in pending_kbd_broadcasts:
            await self.broadcast("soft_keyboard_changed", kbd_payload)
        self.clear_visual_qa_state(clean)
        payload: dict[str, Any] = {
            "status": "ok" if failed_step is None else "failed",
            "serial": clean,
            "executed": len(results),
            "results": results,
            "ui_tree": ui_tree,
        }
        if failed_step is not None and failed_step_index is not None:
            enriched_step = ensure_recovery_fields(
                failed_out or {},
                default_error_code=ErrorCode.BATCH_STEP_FAILED,
                tool_name="batch_actions",
            )
            payload["ok"] = False
            payload["failed_step"] = failed_step
            payload["failed_step_index"] = failed_step_index
            payload["failed_step_number"] = failed_step
            payload["remaining_steps"] = max(0, len(parsed_steps) - failed_step)
            payload["error"] = str(
                (failed_out or {}).get("error")
                or (failed_out or {}).get("reason")
                or f"Batch step {failed_step} failed"
            )
            payload.update(
                recovery_fields(
                    enriched_step["error_code"],
                    retryable=enriched_step["retryable"],
                    recovery_hint=enriched_step["recovery_hint"],
                )
            )
            if isinstance(failed_out, dict):
                if "visible_candidates" in failed_out:
                    payload["visible_candidates"] = failed_out["visible_candidates"]
                if "candidate_count" in failed_out:
                    payload["candidate_count"] = failed_out["candidate_count"]
        return payload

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
        _attach_partial_failure_payload(payload, failed)
        await self.broadcast("qa_sync_completed", payload)
        return results

    async def collect_inspections_for_audit(
        self,
        url: str,
        serials: list[str] | None = None,
    ) -> tuple[list[DeviceInfo], dict[str, WebInspectResult]]:
        clean_url = validate_url(url)
        clean_serials: list[str] | None
        if serials:
            clean_serials = await self.resolve_serials(serials)
        elif serials is not None:
            clean_serials = []
        else:
            clean_serials = None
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
        _attach_partial_failure_payload(payload, failed)
        await self.broadcast("visual_qa_completed", payload)
        return mapping

    async def hardware_vbus_cycle(self, serial: str, delay_sec: int = 3) -> dict[str, Any]:
        if not allow_write():
            raise attach_recovery_metadata(
                PermissionError("DEVICELAB_ALLOW_WRITE=1 is required for hardware VBUS cycle"),
                error_code=ErrorCode.PERMISSION_DENIED,
                retryable=False,
            )
        if self.power_driver is None:
            raise RuntimeError("No PowerDriver configured")
        clean = await self.resolve_serial(serial)
        clean_delay = _validate_bounded_int("delay_sec", delay_sec, minimum=3, maximum=10)
        async with self.session(clean, "hardware_vbus_cycle"):
            res = await self.power_driver.vbus_cycle(clean, delay_sec=clean_delay)
            self._clear_device_state(clean)
        await self.broadcast("hardware_vbus_cycled", res)
        return res

    async def set_charge_limit(self, serial: str, enabled: bool) -> dict[str, Any]:
        if not allow_write():
            raise attach_recovery_metadata(
                PermissionError("DEVICELAB_ALLOW_WRITE=1 is required for charge limit changes"),
                error_code=ErrorCode.PERMISSION_DENIED,
                retryable=False,
            )
        if self.power_driver is None:
            raise RuntimeError("No PowerDriver configured")
        clean = await self.resolve_serial(serial)
        async with self.session(clean, "set_charge_limit"):
            res = await self.power_driver.set_charge_limit(clean, enabled)
        await self.broadcast("charge_limit_changed", res)
        return res

    async def _trigger_vision_hitl(
        self,
        serial: str,
        *,
        source: str,
        reason: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.mark_status(serial, DeviceStatus.HITL_REQUIRED)
        payload: dict[str, Any] = {
            "action": "live_touch",
            "mode": "live_touch",
            "serial": serial,
            "source": source,
            "reason": reason,
        }
        if extra:
            payload.update(extra)
        await self.broadcast("cockpit_focus", payload)
        return payload

    async def wait_for_screen_settled(
        self,
        serial: str,
        *,
        timeout_sec: float = 6.0,
        poll_interval_sec: float = 0.45,
        diff_threshold: float = 0.012,
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        clean_timeout = validate_bounded_float(
            "timeout_sec", timeout_sec, minimum=0.05, maximum=60.0
        )
        clean_interval = validate_bounded_float(
            "poll_interval_sec", poll_interval_sec, minimum=0.05, maximum=10.0
        )
        clean_threshold = validate_bounded_float(
            "diff_threshold", diff_threshold, minimum=0.0, maximum=1.0
        )

        prev_img: Any = None
        last_diff: float | None = None
        stable_frames = 0

        async def _attempt() -> bytes:
            return await self.take_screenshot(clean)

        async def _evaluate(
            png_bytes: bytes,
            attempts: int,
            elapsed_fn: Callable[[], float],
        ) -> dict[str, Any] | None:
            nonlocal prev_img, last_diff, stable_frames
            if await asyncio.to_thread(is_black_screen, png_bytes):
                self.mark_status(clean, DeviceStatus.HITL_REQUIRED)
                rounded_diff = round(last_diff, 6) if last_diff is not None else None
                return {
                    "ok": False,
                    "serial": clean,
                    "settled": False,
                    "timed_out": False,
                    "flag_secure": True,
                    "diff_ratio": rounded_diff,
                    "last_diff_ratio": rounded_diff,
                    "stable_frames": stable_frames,
                    "attempts": attempts,
                    "elapsed_sec": round(elapsed_fn(), 3),
                    "error": "FLAG_SECURE or black screen detected",
                    **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
                }
            curr_img = await asyncio.to_thread(decode_png_image, png_bytes)
            if prev_img is None:
                prev_img = curr_img
                return None
            diff = await asyncio.to_thread(frame_diff_ratio, prev_img, curr_img)
            prev_img = curr_img
            last_diff = diff
            if diff <= clean_threshold:
                stable_frames += 1
                rounded_diff = round(diff, 6)
                return {
                    "ok": True,
                    "serial": clean,
                    "settled": True,
                    "timed_out": False,
                    "flag_secure": False,
                    "diff_ratio": rounded_diff,
                    "last_diff_ratio": rounded_diff,
                    "stable_frames": stable_frames,
                    "attempts": attempts,
                    "elapsed_sec": round(elapsed_fn(), 3),
                }
            stable_frames = 0
            return None

        def _on_timeout(attempts: int, elapsed: float) -> dict[str, Any]:
            rounded_diff = round(last_diff, 6) if last_diff is not None else None
            return {
                "ok": False,
                "serial": clean,
                "settled": False,
                "timed_out": True,
                "flag_secure": False,
                "diff_ratio": rounded_diff,
                "last_diff_ratio": rounded_diff,
                "stable_frames": stable_frames,
                "attempts": attempts,
                "elapsed_sec": round(elapsed, 3),
                **recovery_fields(ErrorCode.SCREEN_SETTLE_TIMEOUT),
            }

        return await _poll_until_deadline(
            timeout_sec=clean_timeout,
            poll_interval_sec=clean_interval,
            attempt_fn=_attempt,
            evaluate_fn=_evaluate,
            on_timeout=_on_timeout,
        )

    def _record_vision_snapshot(self, serial: str, analysis: dict[str, Any]) -> dict[str, Any]:
        clean = validate_serial(serial)
        snapshot: dict[str, Any] = {
            "dhash": analysis.get("dhash"),
            "width": analysis.get("width"),
            "height": analysis.get("height"),
            "orientation": analysis.get("orientation"),
            "boxes": [dict(box) for box in (analysis.get("boxes") or [])],
        }
        self._vision_snapshots[clean] = snapshot
        return snapshot

    async def get_semantic_view(
        self,
        serial: str,
        *,
        min_confidence: float = 0.3,
        settle_first: bool = False,
        settle_timeout_sec: float = 3.0,
        include_som_image: bool = False,
        som_max_edge: int = 960,
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        clean_conf = validate_bounded_float(
            "min_confidence", min_confidence, minimum=0.0, maximum=1.0
        )
        clean_settle = validate_bounded_float(
            "settle_timeout_sec", settle_timeout_sec, minimum=0.05, maximum=60.0
        )
        clean_max_edge = _validate_bounded_int(
            "som_max_edge", som_max_edge, minimum=128, maximum=2048
        )

        settle_summary: dict[str, Any] | None = None
        if settle_first:
            settle_res = await self.wait_for_screen_settled(
                clean, timeout_sec=clean_settle
            )
            if settle_res.get("flag_secure"):
                err = str(settle_res.get("error") or "FLAG_SECURE or black screen detected")
                await self._trigger_vision_hitl(
                    clean, source="get_semantic_view", reason=err
                )
                return {
                    "ok": False,
                    "serial": clean,
                    "flag_secure": True,
                    "hitl_triggered": True,
                    "error": err,
                    **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
                }
            settle_summary = _compact_settle_summary(settle_res)

        png_bytes = await self.take_screenshot(clean)
        if await asyncio.to_thread(is_black_screen, png_bytes):
            err = "FLAG_SECURE or black screen detected"
            await self._trigger_vision_hitl(clean, source="get_semantic_view", reason=err)
            return {
                "ok": False,
                "serial": clean,
                "flag_secure": True,
                "hitl_triggered": True,
                "error": err,
                **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
            }

        semantics = await asyncio.to_thread(
            analyze_frame_semantics,
            png_bytes,
            min_confidence=clean_conf,
            include_som_image=include_som_image,
            som_max_edge=clean_max_edge,
        )
        self._record_vision_snapshot(clean, semantics)
        payload: dict[str, Any] = {"ok": True, "serial": clean, **semantics}
        if settle_summary is not None:
            payload["settle"] = settle_summary
        return payload

    async def get_screen_delta(
        self,
        serial: str,
        *,
        min_confidence: float = 0.3,
        settle_first: bool = False,
        settle_timeout_sec: float = 3.0,
        update_baseline: bool = True,
        dhash_threshold: int = 2,
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        clean_conf = validate_bounded_float(
            "min_confidence", min_confidence, minimum=0.0, maximum=1.0
        )
        clean_settle = validate_bounded_float(
            "settle_timeout_sec", settle_timeout_sec, minimum=0.05, maximum=60.0
        )
        clean_dhash_threshold = _validate_bounded_int(
            "dhash_threshold", dhash_threshold, minimum=0, maximum=64
        )

        settle_summary: dict[str, Any] | None = None
        if settle_first:
            settle_res = await self.wait_for_screen_settled(clean, timeout_sec=clean_settle)
            if settle_res.get("flag_secure"):
                err = str(settle_res.get("error") or "FLAG_SECURE or black screen detected")
                await self._trigger_vision_hitl(clean, source="get_screen_delta", reason=err)
                return {
                    "ok": False,
                    "serial": clean,
                    "flag_secure": True,
                    "hitl_triggered": True,
                    "error": err,
                    **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
                }
            settle_summary = _compact_settle_summary(settle_res)

        png_bytes = await self.take_screenshot(clean)
        if await asyncio.to_thread(is_black_screen, png_bytes):
            err = "FLAG_SECURE or black screen detected"
            await self._trigger_vision_hitl(clean, source="get_screen_delta", reason=err)
            return {
                "ok": False,
                "serial": clean,
                "flag_secure": True,
                "hitl_triggered": True,
                "error": err,
                **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
            }

        semantics = await asyncio.to_thread(
            analyze_frame_semantics,
            png_bytes,
            min_confidence=clean_conf,
            include_som_image=False,
        )
        prev = self._vision_snapshots.get(clean)
        delta = await asyncio.to_thread(
            compute_semantic_delta,
            prev,
            semantics,
            dhash_threshold=clean_dhash_threshold,
        )
        if update_baseline:
            self._record_vision_snapshot(clean, semantics)
        payload: dict[str, Any] = {
            "ok": True,
            "serial": clean,
            "width": semantics.get("width"),
            "height": semantics.get("height"),
            "orientation": semantics.get("orientation"),
            "element_count": semantics.get("element_count"),
            **delta,
        }
        if settle_summary is not None:
            payload["settle"] = settle_summary
        return payload

    async def _capture_ocr_frame(
        self,
        serial: str,
        *,
        min_confidence: float,
        source: str,
        settle_first: bool = False,
        settle_timeout_sec: float = 3.0,
        trigger_hitl: bool = True,
        sess: DeviceSession | None = None,
    ) -> tuple[bool, list[OcrBox], str, int, dict[str, Any] | None]:
        settle_summary: dict[str, Any] | None = None
        if settle_first and sess is None:
            settle_res = await self.wait_for_screen_settled(
                serial, timeout_sec=settle_timeout_sec
            )
            if settle_res.get("flag_secure"):
                err = str(settle_res.get("error") or "FLAG_SECURE or black screen detected")
                if trigger_hitl:
                    await self._trigger_vision_hitl(serial, source=source, reason=err)
                else:
                    self.mark_status(serial, DeviceStatus.HITL_REQUIRED)
                return (
                    False,
                    [],
                    "portrait",
                    0,
                    {
                        "ok": False,
                        "serial": serial,
                        "flag_secure": True,
                        "hitl_triggered": bool(trigger_hitl),
                        "error": err,
                        **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
                    },
                )
            settle_summary = _compact_settle_summary(settle_res)

        png_bytes = (
            await sess.take_screenshot()
            if sess is not None
            else await self.take_screenshot(serial)
        )
        if await asyncio.to_thread(is_black_screen, png_bytes):
            err = "FLAG_SECURE or black screen detected"
            if trigger_hitl:
                await self._trigger_vision_hitl(serial, source=source, reason=err)
            else:
                self.mark_status(serial, DeviceStatus.HITL_REQUIRED)
            return (
                False,
                [],
                "portrait",
                0,
                {
                    "ok": False,
                    "serial": serial,
                    "flag_secure": True,
                    "hitl_triggered": bool(trigger_hitl),
                    "error": err,
                    **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
                },
            )

        def _extract() -> tuple[list[OcrBox], str, int]:
            img = decode_png_image(png_bytes)
            w, h = img.size
            orient = "landscape" if w > h else "portrait"
            dhash_val = compute_dhash(img)
            boxes = ocr_boxes_from_image(img, min_confidence=min_confidence)
            return boxes, orient, dhash_val

        boxes, orientation, dhash_val = await asyncio.to_thread(_extract)
        meta_payload = {"settle": settle_summary} if settle_summary is not None else None
        return True, boxes, orientation, dhash_val, meta_payload

    async def sess_tap_ocr_text(
        self,
        sess: DeviceSession,
        *,
        pattern: str,
        min_confidence: float = 0.3,
        occurrence: int = 0,
    ) -> dict[str, Any]:
        """Match an OCR regex and tap its center on an already-locked DeviceSession."""
        serial = sess.serial
        compiled = _compile_ocr_regex(pattern)
        clean_conf = validate_bounded_float(
            "min_confidence", min_confidence, minimum=0.0, maximum=1.0
        )
        png_bytes = await sess.take_screenshot()
        if await asyncio.to_thread(is_black_screen, png_bytes):
            self.mark_status(serial, DeviceStatus.HITL_REQUIRED)
            return {
                "ok": False,
                "status": "error",
                "serial": serial,
                "flag_secure": True,
                "hitl_triggered": False,
                "error": "FLAG_SECURE or black screen detected",
                **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
            }
        semantics = await asyncio.to_thread(
            analyze_frame_semantics,
            png_bytes,
            min_confidence=clean_conf,
            include_som_image=False,
        )
        boxes_raw = semantics.get("boxes")
        boxes = list(boxes_raw) if isinstance(boxes_raw, list) else []
        matches = [
            b for b in boxes if isinstance(b, dict) and compiled.search(str(b.get("text", "")))
        ]
        matched = matches[occurrence] if -len(matches) <= occurrence < len(matches) else None
        if matched is None:
            visible_candidates, candidate_count = summarize_ocr_candidates(boxes)
            return {
                "ok": False,
                "status": "not_found",
                "serial": serial,
                "error": f"OCR pattern not found: {pattern!r} (occurrence={occurrence})",
                "hitl_triggered": False,
                **recovery_fields(ErrorCode.OCR_TARGET_NOT_FOUND),
                "visible_candidates": visible_candidates,
                "candidate_count": candidate_count,
            }
        center = matched.get("center_pct")
        if not isinstance(center, (list, tuple)) or len(center) < 2:
            return {
                "ok": False,
                "status": "error",
                "serial": serial,
                "error": "Matched OCR box missing center_pct coordinates",
                "matched": matched,
                **recovery_fields(ErrorCode.DRIVER_ACTION_FAILED),
            }
        cx = max(0.0, min(100.0, float(center[0])))
        cy = max(0.0, min(100.0, float(center[1])))
        src_tok = _active_pulse_source.set("tap_ocr_text")
        em_tok = _pulse_emitted_in_scope.set(False)
        try:
            tap_res = await sess.tap_coordinates(cx, cy)
            self.clear_visual_qa_state(serial)
            failed, reason = _is_driver_action_failed(tap_res)
            _pulse_emitted_in_scope.set(True)
            await self._emit_action_pulse(
                serial,
                kind="tap",
                source="tap_ocr_text",
                x_pct=cx,
                y_pct=cy,
                duration_ms=0,
                ok=not failed,
            )
        finally:
            _active_pulse_source.reset(src_tok)
            _pulse_emitted_in_scope.reset(em_tok)
        if failed:
            tap_status = str((tap_res or {}).get("status") or "").lower()
            err_code = (
                ErrorCode.UNSUPPORTED_OPERATION
                if tap_status.startswith("unsupported")
                else ErrorCode.DRIVER_ACTION_FAILED
            )
            return {
                "ok": False,
                "status": "error",
                "serial": serial,
                "error": reason,
                "matched": matched,
                "tap": tap_res,
                **recovery_fields(err_code),
            }
        return {
            "ok": True,
            "status": "ok",
            "serial": serial,
            "matched": matched,
            "tap": tap_res,
        }

    async def tap_ocr_text(
        self,
        serial: str,
        pattern: str,
        *,
        min_confidence: float = 0.3,
        occurrence: int = 0,
        settle_first: bool = False,
        hitl_on_not_found: bool = True,
        observe_delta: bool = False,
        delta_settle_timeout_sec: float = 2.0,
        dismiss_keyboard_on_stall: bool = False,
        near_text: str | None = None,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        details: dict[str, Any] = {"pattern": pattern}
        if isinstance(near_text, str) and near_text.strip():
            details["near_text"] = near_text.strip()
        return await self._run_with_action_history(
            clean,
            "tap_ocr_text",
            details,
            lambda: self._tap_ocr_text_impl(
                clean,
                pattern,
                min_confidence=min_confidence,
                occurrence=occurrence,
                settle_first=settle_first,
                hitl_on_not_found=hitl_on_not_found,
                observe_delta=observe_delta,
                delta_settle_timeout_sec=delta_settle_timeout_sec,
                dismiss_keyboard_on_stall=dismiss_keyboard_on_stall,
                near_text=near_text,
                reset_stall=reset_stall,
            ),
        )

    async def _tap_ocr_text_impl(
        self,
        serial: str,
        pattern: str,
        *,
        min_confidence: float = 0.3,
        occurrence: int = 0,
        settle_first: bool = False,
        hitl_on_not_found: bool = True,
        observe_delta: bool = False,
        delta_settle_timeout_sec: float = 2.0,
        dismiss_keyboard_on_stall: bool = False,
        near_text: str | None = None,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        compiled = _compile_ocr_regex(pattern)
        clean_conf = validate_bounded_float(
            "min_confidence", min_confidence, minimum=0.0, maximum=1.0
        )
        clean_delta_timeout = validate_bounded_float(
            "delta_settle_timeout_sec",
            delta_settle_timeout_sec,
            minimum=0.05,
            maximum=60.0,
        )
        stalled = self._check_stall_guard(clean, "tap_ocr_text", reset_stall=reset_stall)
        if stalled is not None:
            return stalled

        should_check_delta = bool(observe_delta or dismiss_keyboard_on_stall)

        async def _capture_and_tap(*, run_settle: bool) -> dict[str, Any]:
            settle_summary: dict[str, Any] | None = None
            if run_settle:
                settle_res = await self.wait_for_screen_settled(clean, timeout_sec=3.0)
                if settle_res.get("flag_secure"):
                    err = str(settle_res.get("error") or "FLAG_SECURE or black screen detected")
                    if hitl_on_not_found:
                        await self._trigger_vision_hitl(clean, source="tap_ocr_text", reason=err)
                    else:
                        self.mark_status(clean, DeviceStatus.HITL_REQUIRED)
                    return {
                        "ok": False,
                        "serial": clean,
                        "flag_secure": True,
                        "hitl_triggered": bool(hitl_on_not_found),
                        "error": err,
                        **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
                    }
                settle_summary = _compact_settle_summary(settle_res)

            not_found_boxes: list[OcrBox] | None = None
            async with self.session(clean, "tap_ocr_text") as sess:
                ok, boxes, orient, dhash_val, err_payload = await self._capture_ocr_frame(
                    clean,
                    min_confidence=clean_conf,
                    source="tap_ocr_text",
                    settle_first=False,
                    trigger_hitl=hitl_on_not_found,
                    sess=sess,
                )
                if not ok and err_payload is not None:
                    return err_payload
                if (
                    settle_summary is None
                    and isinstance(err_payload, dict)
                    and isinstance(err_payload.get("settle"), dict)
                ):
                    settle_summary = err_payload["settle"]

                matched = match_ocr_pattern(
                    boxes, compiled, occurrence=occurrence, near_text=near_text
                )
                if matched is None:
                    not_found_boxes = boxes
                else:
                    if should_check_delta:
                        self._record_vision_snapshot(
                            clean,
                            {
                                "dhash": f"{dhash_val:016x}",
                                "width": None,
                                "height": None,
                                "orientation": orient,
                                "boxes": [box.to_dict() for box in boxes],
                            },
                        )

                    cx, cy = matched.center_pct
                    src_tok = _active_pulse_source.set("tap_ocr_text")
                    em_tok = _pulse_emitted_in_scope.set(False)
                    try:
                        tap_res = await sess.tap_coordinates(cx, cy)
                        self.clear_visual_qa_state(clean)
                        failed, reason = _is_driver_action_failed(tap_res)
                        _pulse_emitted_in_scope.set(True)
                        await self._emit_action_pulse(
                            clean,
                            kind="tap",
                            source="tap_ocr_text",
                            x_pct=cx,
                            y_pct=cy,
                            duration_ms=0,
                            ok=not failed,
                        )
                    finally:
                        _active_pulse_source.reset(src_tok)
                        _pulse_emitted_in_scope.reset(em_tok)

            if not_found_boxes is not None:
                err = f"OCR pattern not found: {pattern!r} (occurrence={occurrence})"
                if hitl_on_not_found:
                    await self._trigger_vision_hitl(
                        clean,
                        source="tap_ocr_text",
                        reason=err,
                        extra={"pattern": pattern},
                    )
                visible_candidates, candidate_count = summarize_ocr_candidates(not_found_boxes)
                not_found_payload: dict[str, Any] = {
                    "ok": False,
                    "serial": clean,
                    "error": err,
                    "hitl_triggered": bool(hitl_on_not_found),
                    **recovery_fields(ErrorCode.OCR_TARGET_NOT_FOUND),
                    "visible_candidates": visible_candidates,
                    "candidate_count": candidate_count,
                }
                if settle_summary is not None:
                    not_found_payload["settle"] = settle_summary
                return not_found_payload

            assert matched is not None
            if failed:
                tap_status = str((tap_res or {}).get("status") or "").lower()
                err_code = (
                    ErrorCode.UNSUPPORTED_OPERATION
                    if tap_status.startswith("unsupported")
                    else ErrorCode.DRIVER_ACTION_FAILED
                )
                fail_payload: dict[str, Any] = {
                    "ok": False,
                    "serial": clean,
                    "error": reason,
                    "matched": matched.to_dict(),
                    "tap": tap_res,
                    **recovery_fields(err_code),
                }
                if settle_summary is not None:
                    fail_payload["settle"] = settle_summary
                return fail_payload
            ok_payload: dict[str, Any] = {
                "ok": True,
                "serial": clean,
                "matched": matched.to_dict(),
                "tap": tap_res,
            }
            if settle_summary is not None:
                ok_payload["settle"] = settle_summary
            return ok_payload

        result = await _capture_and_tap(run_settle=settle_first)
        if not result.get("ok"):
            if not result.get("flag_secure"):
                stall = await self.record_action_outcome(
                    clean,
                    action_sig=f"tap_ocr:{pattern}",
                    screen_changed=False,
                    action_ok=False,
                    has_baseline=False,
                )
                result["stall_state"] = stall
                if stall.get("circuit_breaker_tripped"):
                    result["circuit_breaker_tripped"] = True
            return result

        keyboard_dismissed = False
        if should_check_delta:
            delta_res = await self.get_screen_delta(
                clean,
                min_confidence=clean_conf,
                settle_first=True,
                settle_timeout_sec=clean_delta_timeout,
                update_baseline=True,
            )
            if (
                dismiss_keyboard_on_stall
                and delta_res.get("ok")
                and delta_res.get("has_baseline", True) is not False
                and delta_res.get("screen_changed") is False
            ):
                keyboard_dismissed = True
                prev_stall = self._stall_state.get(clean)
                prev_stall_copy = dict(prev_stall) if prev_stall is not None else None
                try:
                    await self.set_soft_keyboard(clean, visible=False)
                except Exception as exc:
                    logger.debug("tap_ocr_text dismiss_keyboard_on_stall failed: %s", exc)
                finally:
                    if prev_stall_copy is not None:
                        self._stall_state[clean] = prev_stall_copy

                initial_settle = result.get("settle")
                retry_res = await _capture_and_tap(run_settle=False)
                if initial_settle is not None and "settle" not in retry_res:
                    retry_res["settle"] = initial_settle
                retry_res["keyboard_dismissed"] = True
                if not retry_res.get("ok"):
                    if not retry_res.get("flag_secure"):
                        stall = await self.record_action_outcome(
                            clean,
                            action_sig=f"tap_ocr:{pattern}",
                            screen_changed=False,
                            action_ok=False,
                            has_baseline=False,
                        )
                        retry_res["stall_state"] = stall
                        if stall.get("circuit_breaker_tripped"):
                            retry_res["circuit_breaker_tripped"] = True
                    return retry_res
                result = retry_res
                delta_res = await self.get_screen_delta(
                    clean,
                    min_confidence=clean_conf,
                    settle_first=True,
                    settle_timeout_sec=clean_delta_timeout,
                    update_baseline=True,
                )

            if keyboard_dismissed:
                result["keyboard_dismissed"] = True
            if observe_delta or keyboard_dismissed:
                result["delta"] = delta_res
                if delta_res.get("ok"):
                    has_baseline = delta_res.get("has_baseline", True) is not False
                    raw_changed = delta_res.get("screen_changed")
                    changed: bool | None = (
                        bool(raw_changed) if has_baseline and raw_changed is not None else None
                    )
                    result["screen_changed"] = changed
                    if has_baseline:
                        stall = await self.record_action_outcome(
                            clean,
                            action_sig=f"tap_ocr:{pattern}",
                            screen_changed=changed,
                            action_ok=True,
                            has_baseline=True,
                        )
                        result["stall_state"] = stall
                        if stall.get("circuit_breaker_tripped"):
                            result["circuit_breaker_tripped"] = True
        return result

    async def scroll_to_ocr_anchor(
        self,
        serial: str,
        pattern: str,
        *,
        direction: str = "down",
        max_swipes: int = 8,
        min_confidence: float = 0.3,
        occurrence: int = 0,
        tap_on_match: bool = False,
        hitl_on_not_found: bool = True,
        observe_delta: bool = False,
        delta_settle_timeout_sec: float = 2.0,
        dismiss_keyboard_on_stall: bool = False,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean = await self.resolve_serial(serial)
        if not isinstance(reset_stall, bool):
            raise ValueError(f"Invalid reset_stall: {reset_stall!r} (must be a boolean)")
        return await self._run_with_action_history(
            clean,
            "scroll_to_ocr_anchor",
            {"pattern": pattern, "direction": direction},
            lambda: self._scroll_to_ocr_anchor_impl(
                clean,
                pattern,
                direction=direction,
                max_swipes=max_swipes,
                min_confidence=min_confidence,
                occurrence=occurrence,
                tap_on_match=tap_on_match,
                hitl_on_not_found=hitl_on_not_found,
                observe_delta=observe_delta,
                delta_settle_timeout_sec=delta_settle_timeout_sec,
                dismiss_keyboard_on_stall=dismiss_keyboard_on_stall,
                reset_stall=reset_stall,
            ),
        )

    async def _scroll_to_ocr_anchor_impl(
        self,
        serial: str,
        pattern: str,
        *,
        direction: str = "down",
        max_swipes: int = 8,
        min_confidence: float = 0.3,
        occurrence: int = 0,
        tap_on_match: bool = False,
        hitl_on_not_found: bool = True,
        observe_delta: bool = False,
        delta_settle_timeout_sec: float = 2.0,
        dismiss_keyboard_on_stall: bool = False,
        reset_stall: bool = False,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        compiled = _compile_ocr_regex(pattern)
        clean_direction = direction.strip().lower()
        if clean_direction not in {"down", "up"}:
            raise ValueError("direction must be 'down' or 'up'")
        clean_max_swipes = _validate_bounded_int("max_swipes", max_swipes, minimum=1, maximum=30)
        clean_conf = validate_bounded_float(
            "min_confidence", min_confidence, minimum=0.0, maximum=1.0
        )
        clean_delta_timeout = validate_bounded_float(
            "delta_settle_timeout_sec",
            delta_settle_timeout_sec,
            minimum=0.05,
            maximum=60.0,
        )
        stalled = self._check_stall_guard(clean, "scroll_to_ocr_anchor", reset_stall=reset_stall)
        if stalled is not None:
            return {**stalled, "found": False, "swipes": 0}

        prev_dhash: int | None = None
        prev_texts: set[str] | None = None
        last_boxes: list[OcrBox] = []
        initial_snapshot: dict[str, Any] | None = None
        last_settle_summary: dict[str, Any] | None = None
        swipes_done = 0
        keyboard_dismissed = False

        for step in range(clean_max_swipes + 1):
            ok, boxes, orientation, curr_dhash, err_payload = await self._capture_ocr_frame(
                clean,
                min_confidence=clean_conf,
                source="scroll_to_ocr_anchor",
                trigger_hitl=hitl_on_not_found,
            )
            if not ok and err_payload is not None:
                return err_payload
            if isinstance(err_payload, dict) and isinstance(err_payload.get("settle"), dict):
                last_settle_summary = err_payload["settle"]
            last_boxes = boxes

            if observe_delta and initial_snapshot is None:
                initial_snapshot = {
                    "dhash": f"{curr_dhash:016x}",
                    "width": None,
                    "height": None,
                    "orientation": orientation,
                    "boxes": [box.to_dict() for box in boxes],
                }

            matched = match_ocr_pattern(boxes, compiled, occurrence=occurrence)
            if matched is not None:
                result: dict[str, Any] = {
                    "ok": True,
                    "found": True,
                    "serial": clean,
                    "swipes": swipes_done,
                    "matched": matched.to_dict(),
                }
                if observe_delta:
                    baseline = (
                        {
                            "dhash": f"{curr_dhash:016x}",
                            "width": None,
                            "height": None,
                            "orientation": orientation,
                            "boxes": [box.to_dict() for box in boxes],
                        }
                        if tap_on_match or initial_snapshot is None
                        else initial_snapshot
                    )
                    self._record_vision_snapshot(clean, baseline)
                if tap_on_match:
                    cx, cy = matched.center_pct
                    tap_res = await self.tap_coordinates(clean, cx, cy)
                    result["tap"] = tap_res
                    tap_failed, tap_reason = _is_driver_action_failed(tap_res)
                    if tap_failed:
                        tap_status = str((tap_res or {}).get("status") or "").lower()
                        err_code = (
                            ErrorCode.UNSUPPORTED_OPERATION
                            if tap_status.startswith("unsupported")
                            else ErrorCode.DRIVER_ACTION_FAILED
                        )
                        fail_payload: dict[str, Any] = {
                            "ok": False,
                            "found": True,
                            "serial": clean,
                            "swipes": swipes_done,
                            "matched": matched.to_dict(),
                            "tap": tap_res,
                            "error": tap_reason,
                            **recovery_fields(err_code),
                        }
                        if keyboard_dismissed:
                            fail_payload["keyboard_dismissed"] = True
                        if last_settle_summary is not None:
                            fail_payload["settle"] = last_settle_summary
                        if observe_delta:
                            stall = await self.record_action_outcome(
                                clean,
                                action_sig=f"scroll_to_ocr:{pattern}",
                                screen_changed=False,
                                action_ok=False,
                                has_baseline=False,
                            )
                            fail_payload["stall_state"] = stall
                            if stall.get("circuit_breaker_tripped"):
                                fail_payload["circuit_breaker_tripped"] = True
                        return fail_payload
                if observe_delta:
                    delta_res = await self.get_screen_delta(
                        clean,
                        min_confidence=clean_conf,
                        settle_first=True,
                        settle_timeout_sec=clean_delta_timeout,
                        update_baseline=True,
                    )
                    result["delta"] = delta_res
                    if delta_res.get("ok"):
                        has_baseline = delta_res.get("has_baseline", True) is not False
                        raw_changed = delta_res.get("screen_changed")
                        changed: bool | None = (
                            bool(raw_changed)
                            if has_baseline and raw_changed is not None
                            else None
                        )
                        result["screen_changed"] = changed
                        if has_baseline:
                            stall = await self.record_action_outcome(
                                clean,
                                action_sig=f"scroll_to_ocr:{pattern}",
                                screen_changed=changed,
                                action_ok=True,
                                has_baseline=True,
                            )
                            result["stall_state"] = stall
                            if stall.get("circuit_breaker_tripped"):
                                result["circuit_breaker_tripped"] = True
                    if isinstance(delta_res.get("settle"), dict):
                        last_settle_summary = delta_res["settle"]
                if keyboard_dismissed:
                    result["keyboard_dismissed"] = True
                if last_settle_summary is not None:
                    result["settle"] = last_settle_summary
                return result

            curr_texts = {b.text for b in boxes}
            if (
                prev_dhash is not None
                and prev_texts is not None
                and hamming_distance(prev_dhash, curr_dhash) <= 2
                and curr_texts == prev_texts
            ):
                if (
                    dismiss_keyboard_on_stall
                    and not keyboard_dismissed
                    and step < clean_max_swipes
                ):
                    keyboard_dismissed = True
                    prev_stall = self._stall_state.get(clean)
                    prev_stall_copy = dict(prev_stall) if prev_stall is not None else None
                    try:
                        await self.set_soft_keyboard(clean, visible=False)
                    except Exception as exc:
                        logger.debug("scroll_to_ocr_anchor dismiss_keyboard failed: %s", exc)
                    finally:
                        if prev_stall_copy is not None:
                            self._stall_state[clean] = prev_stall_copy
                else:
                    err = f"Reached scroll end before finding OCR pattern: {pattern!r}"
                    if hitl_on_not_found:
                        await self._trigger_vision_hitl(
                            clean,
                            source="scroll_to_ocr_anchor",
                            reason=err,
                            extra={"pattern": pattern, "reached_end": True},
                        )
                    visible_candidates, candidate_count = summarize_ocr_candidates(boxes)
                    payload: dict[str, Any] = {
                        "ok": False,
                        "found": False,
                        "reached_end": True,
                        "serial": clean,
                        "swipes": swipes_done,
                        "error": err,
                        "hitl_triggered": bool(hitl_on_not_found),
                        **recovery_fields(ErrorCode.SCROLL_END_REACHED),
                        "visible_candidates": visible_candidates,
                        "candidate_count": candidate_count,
                    }
                    if keyboard_dismissed:
                        payload["keyboard_dismissed"] = True
                    if last_settle_summary is not None:
                        payload["settle"] = last_settle_summary
                    return payload

            if step >= clean_max_swipes:
                break

            prev_dhash = curr_dhash
            prev_texts = curr_texts
            y_start, y_end = (48.0, 20.0) if orientation == "landscape" else (52.0, 20.0)
            if clean_direction == "up":
                y_start, y_end = y_end, y_start
            swipe_res = await self.swipe(clean, 50.0, y_start, 50.0, y_end, duration_ms=650)
            failed, reason = _is_driver_action_failed(swipe_res)
            if failed:
                swipe_status = str((swipe_res or {}).get("status") or "").lower()
                err_code = (
                    ErrorCode.UNSUPPORTED_OPERATION
                    if swipe_status.startswith("unsupported")
                    else ErrorCode.DRIVER_ACTION_FAILED
                )
                return {
                    "ok": False,
                    "found": False,
                    "reached_end": False,
                    "serial": clean,
                    "swipes": swipes_done,
                    "error": reason,
                    "swipe": swipe_res,
                    **recovery_fields(err_code),
                }
            swipes_done += 1

            settle_res = await self.wait_for_screen_settled(
                clean, timeout_sec=2.5, poll_interval_sec=0.35
            )
            if settle_res.get("flag_secure"):
                err = str(settle_res.get("error") or "FLAG_SECURE or black screen detected")
                if hitl_on_not_found:
                    await self._trigger_vision_hitl(
                        clean, source="scroll_to_ocr_anchor", reason=err
                    )
                else:
                    self.mark_status(clean, DeviceStatus.HITL_REQUIRED)
                return {
                    "ok": False,
                    "found": False,
                    "flag_secure": True,
                    "serial": clean,
                    "swipes": swipes_done,
                    "hitl_triggered": bool(hitl_on_not_found),
                    "error": err,
                    **recovery_fields(ErrorCode.FLAG_SECURE_BLOCKED),
                }
            last_settle_summary = _compact_settle_summary(settle_res)

        err = f"OCR pattern not found after {clean_max_swipes} swipes: {pattern!r}"
        if hitl_on_not_found:
            await self._trigger_vision_hitl(
                clean,
                source="scroll_to_ocr_anchor",
                reason=err,
                extra={"pattern": pattern, "reached_end": False},
            )
        visible_candidates, candidate_count = summarize_ocr_candidates(last_boxes)
        exhausted_payload: dict[str, Any] = {
            "ok": False,
            "found": False,
            "reached_end": False,
            "serial": clean,
            "swipes": swipes_done,
            "error": err,
            "hitl_triggered": bool(hitl_on_not_found),
            **recovery_fields(ErrorCode.OCR_TARGET_NOT_FOUND),
            "visible_candidates": visible_candidates,
            "candidate_count": candidate_count,
        }
        if last_settle_summary is not None:
            exhausted_payload["settle"] = last_settle_summary
        return exhausted_payload
