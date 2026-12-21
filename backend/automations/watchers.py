"""Declarative dynamic watcher engine with ReDoS safety and accessibility-first evaluation."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from backend.automations.event_store import sanitize_event_details, sanitize_event_text
from backend.automations.ocr_vision import OcrBox, ocr_boxes_from_image
from backend.automations.vision_assist import compute_dhash, hamming_distance
from backend.core.models import DeviceStatus, UiNode
from backend.core.security import validate_keycode, validate_serials
from backend.core.validation import validate_bounded_float

MAX_WATCHERS_PER_DEVICE = 8
MAX_WATCHERS_TOTAL = 32
MAX_REGEX_LEN = 160
MAX_CONTAINS_ITEMS = 16
MAX_MATCH_TEXT_LEN = 4096

DEFAULT_INTERVAL_SEC = 5.0
DEFAULT_TTL_SEC = 1800.0
DEFAULT_COOLDOWN_SEC = 10.0

_WATCHER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_BOUNDS_RE = re.compile(r"\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]\s*\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]")
_BACKREF_RE = re.compile(r"(?<!\\)(?:\\\\)*\\[1-9]")
_LOOKAROUND_RE = re.compile(r"(?<!\\)(?:\\\\)*\(\?(?:=|!|<=|<!)")
_SUPPORTED_TRIGGERS: frozenset[str] = frozenset(
    {"ui_element", "ocr_match", "ocr_absent", "stagnant", "notification"}
)
_SUPPORTED_ACTIONS: frozenset[str] = frozenset(
    {"emit_only", "tap_matched", "tap_matched_ocr", "tap_norm", "keyevent", "escalate_hitl"}
)
_TEXT_TRIGGERS: frozenset[str] = frozenset(
    {"ui_element", "ocr_match", "ocr_absent", "notification"}
)
_TAP_MATCHED_TRIGGERS: frozenset[str] = frozenset({"ui_element", "ocr_match"})


def _validate_int_range(name: str, value: Any, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Invalid {name}: {value!r} (must be an integer)")
    if value < minimum or value > maximum:
        raise ValueError(f"Invalid {name}: {value!r} (must be between {minimum} and {maximum})")
    return value


def _validate_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Invalid {name}: {value!r} (must be a boolean)")
    return value


def _validate_roi_norm(raw_roi: Any) -> list[float] | None:
    if raw_roi is None:
        return None
    if not isinstance(raw_roi, list | tuple) or len(raw_roi) != 4:
        raise ValueError(f"Invalid roi_norm: {raw_roi!r} (expected [x1, y1, x2, y2])")
    vals: list[float] = []
    for i, item in enumerate(raw_roi):
        vals.append(validate_bounded_float(f"roi_norm[{i}]", item, minimum=0.0, maximum=1.0))
    x1, y1, x2, y2 = vals
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        raise ValueError(f"Invalid roi_norm bounds: {vals!r} (must satisfy x1<x2 and y1<y2)")
    return vals


def _has_nested_quantifier(pattern: str) -> bool:
    """Detect groups containing quantifiers followed by an outer quantifier."""
    stack: list[bool] = []
    in_char_class = False
    i = 0
    n = len(pattern)

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            stack.append(False)
            i += 1
            continue
        if ch == ")":
            inner_has_quant = stack.pop() if stack else False
            j = i + 1
            outer_is_quant = False
            if j < n and pattern[j] in {"+", "*"}:
                outer_is_quant = True
            elif j < n and pattern[j] == "{":
                close_brace = pattern.find("}", j + 1)
                if close_brace != -1 and re.fullmatch(
                    r"\d+(?:,\d*)?", pattern[j + 1 : close_brace]
                ):
                    outer_is_quant = True
            if inner_has_quant and outer_is_quant:
                return True
            if stack and (inner_has_quant or outer_is_quant):
                stack[-1] = True
            i += 1
            continue
        if ch in {"+", "*"}:
            if stack:
                stack[-1] = True
            if i + 1 < n and pattern[i + 1] in {"+", "*"}:
                return True
            i += 1
            continue
        if ch == "{":
            close_brace = pattern.find("}", i + 1)
            if close_brace != -1 and re.fullmatch(r"\d+(?:,\d*)?", pattern[i + 1 : close_brace]):
                if stack:
                    stack[-1] = True
                i = close_brace + 1
                continue
        i += 1
    return False


def validate_safe_regex(pattern: str, *, case_sensitive: bool = False) -> re.Pattern[str]:
    """Validate and compile a ReDoS-safe regular expression without google-re2."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("Regex pattern must be a non-empty string")
    if len(pattern) > MAX_REGEX_LEN:
        raise ValueError(f"Regex pattern exceeds maximum length of {MAX_REGEX_LEN}")
    if _BACKREF_RE.search(pattern):
        raise ValueError("Regex backreferences are not allowed")
    if _LOOKAROUND_RE.search(pattern):
        raise ValueError("Regex lookaround assertions are not allowed")
    if _has_nested_quantifier(pattern):
        raise ValueError("Regex nested quantifiers are not allowed")
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern: {exc}") from exc


def parse_ui_bounds(bounds: str) -> tuple[int, int, int, int] | None:
    """Parse Android UIAutomator bounds string '[x1,y1][x2,y2]'."""
    if not isinstance(bounds, str):
        return None
    match = _BOUNDS_RE.fullmatch(bounds.strip())
    if match is None:
        return None
    x1, y1, x2, y2 = (int(match.group(i)) for i in range(1, 5))
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def crop_roi_image(
    image: Image.Image,
    roi_norm: list[float] | tuple[float, float, float, float],
) -> Image.Image:
    """Crop normalized ROI [x1, y1, x2, y2] from image, ensuring >=1x1 dimensions."""
    w, h = image.size
    x1 = max(0, min(w - 1, int(round(roi_norm[0] * w))))
    y1 = max(0, min(h - 1, int(round(roi_norm[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(roi_norm[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(roi_norm[3] * h))))
    return image.crop((x1, y1, x2, y2))


def map_roi_point_to_full(
    cx_roi: float,
    cy_roi: float,
    roi_norm: list[float] | tuple[float, float, float, float] | None,
) -> tuple[float, float]:
    """Inverse-map a normalized (0..1) ROI coordinate back to full-screen normalized space."""
    if roi_norm is None:
        return (max(0.0, min(1.0, cx_roi)), max(0.0, min(1.0, cy_roi)))
    x1, y1, x2, y2 = roi_norm
    fx = x1 + cx_roi * (x2 - x1)
    fy = y1 + cy_roi * (y2 - y1)
    return (max(0.0, min(1.0, fx)), max(0.0, min(1.0, fy)))


@dataclass
class WatcherSpec:
    """Validated declarative watcher specification."""

    watcher_id: str
    name: str
    serials: list[str]
    trigger: dict[str, Any]
    action: dict[str, Any]
    interval_sec: float = DEFAULT_INTERVAL_SEC
    ttl_sec: float = DEFAULT_TTL_SEC
    one_shot: bool = True
    max_fires: int = 1
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC
    created_at: float = 0.0
    expires_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "watcher_id": self.watcher_id,
            "name": self.name,
            "serials": list(self.serials),
            "trigger": dict(self.trigger),
            "action": dict(self.action),
            "interval_sec": self.interval_sec,
            "ttl_sec": self.ttl_sec,
            "one_shot": self.one_shot,
            "max_fires": self.max_fires,
            "cooldown_sec": self.cooldown_sec,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


@dataclass
class WatcherRuntimeState:
    """In-memory per-(watcher_id, serial) evaluation state."""

    last_eval_ts: float = 0.0
    last_fire_ts: float = 0.0
    fire_count: int = 0
    consecutive_hits: int = 0
    last_dhash: int | None = None
    stagnant_since_ts: float | None = None
    last_ocr_ts: float = 0.0
    last_ocr_boxes: list[OcrBox] | None = None
    last_seen_notification_keys: deque[str] = field(default_factory=lambda: deque(maxlen=100))


def _validate_trigger(trigger: Any) -> dict[str, Any]:
    if not isinstance(trigger, dict):
        raise ValueError("trigger must be a dictionary")
    t_type = str(trigger.get("type") or "").strip().lower()
    if t_type not in _SUPPORTED_TRIGGERS:
        raise ValueError(
            f"Unsupported trigger type: {t_type!r} (allowed: {sorted(_SUPPORTED_TRIGGERS)})"
        )
    debounce_hits = _validate_int_range(
        "trigger.debounce_hits", trigger.get("debounce_hits", 1), minimum=1, maximum=10
    )
    normalized: dict[str, Any] = {"type": t_type, "debounce_hits": debounce_hits}

    if t_type in _TEXT_TRIGGERS:
        case_sensitive = _validate_bool(
            "trigger.case_sensitive", trigger.get("case_sensitive", False)
        )
        normalized["case_sensitive"] = case_sensitive
        raw_contains = trigger.get("contains_any")
        contains_clean: list[str] = []
        if raw_contains is not None:
            if not isinstance(raw_contains, list) or len(raw_contains) > MAX_CONTAINS_ITEMS:
                raise ValueError(
                    f"trigger.contains_any must be a list of at most {MAX_CONTAINS_ITEMS} strings"
                )
            for item in raw_contains:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("trigger.contains_any items must be non-empty strings")
                if len(item) > MAX_REGEX_LEN:
                    raise ValueError(f"trigger.contains_any item exceeds {MAX_REGEX_LEN} chars")
                contains_clean.append(item)
        raw_regex = trigger.get("regex")
        clean_regex: str | None = None
        if raw_regex is not None:
            validate_safe_regex(raw_regex, case_sensitive=case_sensitive)
            clean_regex = raw_regex
        if not contains_clean and clean_regex is None:
            raise ValueError(
                f"trigger ({t_type}) requires at least one of 'contains_any' or 'regex'"
            )
        if contains_clean:
            normalized["contains_any"] = contains_clean
        if clean_regex is not None:
            normalized["regex"] = clean_regex

    if t_type == "ui_element":
        normalized["clickable_only"] = _validate_bool(
            "trigger.clickable_only", trigger.get("clickable_only", False)
        )
    elif t_type in {"ocr_match", "ocr_absent"}:
        normalized["roi_norm"] = _validate_roi_norm(trigger.get("roi_norm"))
        normalized["dhash_min_delta"] = _validate_int_range(
            "trigger.dhash_min_delta", trigger.get("dhash_min_delta", 3), minimum=0, maximum=64
        )
        normalized["min_ocr_interval_sec"] = validate_bounded_float(
            "trigger.min_ocr_interval_sec",
            trigger.get("min_ocr_interval_sec", 2.0),
            minimum=0.0,
            maximum=300.0,
        )
    elif t_type == "stagnant":
        if "stagnant_sec" not in trigger:
            raise ValueError("trigger (stagnant) requires 'stagnant_sec'")
        normalized["stagnant_sec"] = validate_bounded_float(
            "trigger.stagnant_sec",
            trigger.get("stagnant_sec"),
            minimum=5.0,
            maximum=86400.0,
        )
        normalized["dhash_max_delta"] = _validate_int_range(
            "trigger.dhash_max_delta", trigger.get("dhash_max_delta", 2), minimum=0, maximum=64
        )
        normalized["roi_norm"] = _validate_roi_norm(trigger.get("roi_norm"))
    elif t_type == "notification":
        pkg = trigger.get("package")
        if pkg is not None:
            if not isinstance(pkg, str) or not pkg.strip():
                raise ValueError("trigger.package must be a non-empty string or None")
            normalized["package"] = pkg.strip()[:128]
        else:
            normalized["package"] = None

    return normalized


def _validate_action(action: Any, trigger_type: str) -> dict[str, Any]:
    if action is None:
        return {"type": "emit_only"}
    if not isinstance(action, dict):
        raise ValueError("action must be a dictionary")
    raw_type = str(action.get("type") or "").strip().lower()
    if raw_type not in _SUPPORTED_ACTIONS:
        raise ValueError(
            f"Unsupported action type: {raw_type!r} (allowed: {sorted(_SUPPORTED_ACTIONS)})"
        )
    a_type = "tap_matched" if raw_type == "tap_matched_ocr" else raw_type
    if a_type == "tap_matched" and trigger_type not in _TAP_MATCHED_TRIGGERS:
        raise ValueError(
            f"action 'tap_matched' is only supported for triggers {sorted(_TAP_MATCHED_TRIGGERS)}"
        )
    if a_type == "tap_norm":
        x = validate_bounded_float("action.x", action.get("x"), minimum=0.0, maximum=1.0)
        y = validate_bounded_float("action.y", action.get("y"), minimum=0.0, maximum=1.0)
        return {"type": "tap_norm", "x": x, "y": y}
    if a_type == "keyevent":
        raw_key = action.get("key")
        if isinstance(raw_key, bool) or raw_key is None:
            raise ValueError("action (keyevent) requires 'key'")
        return {"type": "keyevent", "key": validate_keycode(raw_key)}
    return {"type": a_type}


def validate_and_build_watcher(
    *,
    serials: list[str],
    trigger: dict[str, Any],
    action: dict[str, Any] | None = None,
    name: str | None = None,
    watcher_id: str | None = None,
    interval_sec: float = DEFAULT_INTERVAL_SEC,
    ttl_sec: float = DEFAULT_TTL_SEC,
    one_shot: bool = True,
    max_fires: int = 1,
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
    created_at: float | None = None,
    expires_at: float | None = None,
) -> WatcherSpec:
    """Validate inputs and construct a WatcherSpec."""
    clean_serials = validate_serials(serials)
    if not clean_serials:
        raise ValueError("At least one target serial is required")

    if watcher_id is None or not str(watcher_id).strip():
        clean_id = f"w_{uuid.uuid4().hex[:8]}"
    else:
        clean_id = str(watcher_id).strip()
        if not _WATCHER_ID_RE.fullmatch(clean_id):
            raise ValueError(f"Invalid watcher_id: {watcher_id!r}")

    clean_name = (str(name).strip() if name is not None else "")[:80] or clean_id
    clean_trigger = _validate_trigger(trigger)
    clean_action = _validate_action(action, clean_trigger["type"])
    clean_interval = validate_bounded_float(
        "interval_sec", interval_sec, minimum=1.0, maximum=3600.0
    )
    clean_ttl = validate_bounded_float("ttl_sec", ttl_sec, minimum=5.0, maximum=86400.0)
    clean_cooldown = validate_bounded_float(
        "cooldown_sec", cooldown_sec, minimum=0.0, maximum=3600.0
    )
    clean_one_shot = _validate_bool("one_shot", one_shot)
    clean_max_fires = (
        1
        if clean_one_shot
        else _validate_int_range("max_fires", max_fires, minimum=1, maximum=1000)
    )
    ts_created = time.time() if created_at is None else float(created_at)
    ts_expires = ts_created + clean_ttl if expires_at is None else float(expires_at)

    return WatcherSpec(
        watcher_id=clean_id,
        name=clean_name,
        serials=clean_serials,
        trigger=clean_trigger,
        action=clean_action,
        interval_sec=clean_interval,
        ttl_sec=clean_ttl,
        one_shot=clean_one_shot,
        max_fires=clean_max_fires,
        cooldown_sec=clean_cooldown,
        created_at=ts_created,
        expires_at=ts_expires,
    )


def watcher_from_dict(raw: dict[str, Any]) -> WatcherSpec:
    """Rehydrate and validate a persisted WatcherSpec dictionary."""
    if not isinstance(raw, dict):
        raise ValueError("Watcher record must be a dict")
    return validate_and_build_watcher(
        serials=list(raw.get("serials") or []),
        trigger=raw.get("trigger") or {},
        action=raw.get("action"),
        name=raw.get("name"),
        watcher_id=raw.get("watcher_id"),
        interval_sec=raw.get("interval_sec", DEFAULT_INTERVAL_SEC),
        ttl_sec=raw.get("ttl_sec", DEFAULT_TTL_SEC),
        one_shot=raw.get("one_shot", True),
        max_fires=raw.get("max_fires", 1),
        cooldown_sec=raw.get("cooldown_sec", DEFAULT_COOLDOWN_SEC),
        created_at=raw.get("created_at"),
        expires_at=raw.get("expires_at"),
    )


def _match_text(text: str, trigger: dict[str, Any]) -> bool:
    sample = str(text or "")[:MAX_MATCH_TEXT_LEN]
    case_sensitive = bool(trigger.get("case_sensitive", False))
    haystack = sample if case_sensitive else sample.lower()
    contains_any: list[str] = trigger.get("contains_any") or []
    for needle in contains_any:
        cmp_needle = needle if case_sensitive else needle.lower()
        if cmp_needle in haystack:
            return True
    regex_pat = trigger.get("regex")
    if regex_pat:
        compiled = validate_safe_regex(regex_pat, case_sensitive=case_sensitive)
        if compiled.search(sample):
            return True
    return False


def _node_norm_center(
    node: UiNode, nodes: list[UiNode], dev_w: int, dev_h: int, *, dpr: float = 1.0
) -> tuple[float, float] | None:
    parsed = parse_ui_bounds(node.bounds)
    if parsed is None:
        return None
    x1, y1, x2, y2 = parsed
    width = max(1, dev_w)
    height = max(1, dev_h)
    max_x2 = x2
    max_y2 = y2
    for item in nodes:
        b = parse_ui_bounds(item.bounds)
        if b is not None:
            max_x2 = max(max_x2, b[2])
            max_y2 = max(max_y2, b[3])
    # Real Android reports physical pixels directly (max_x2 <= dev_w).
    # Mock/CSS-pixel DeviceInfo reports logical px while bounds are physical px.
    if (max_x2 > width or max_y2 > height) and dpr > 1.0:
        scaled_w = round(width * dpr)
        scaled_h = round(height * dpr)
        if scaled_w >= max_x2 and scaled_h >= max_y2:
            width = scaled_w
            height = scaled_h
    width = max(width, max_x2)
    height = max(height, max_y2)
    cx = max(0.0, min(1.0, ((x1 + x2) / 2.0) / float(width)))
    cy = max(0.0, min(1.0, ((y1 + y2) / 2.0) / float(height)))
    return (cx, cy)


async def evaluate_watcher_for_serial(
    spec: WatcherSpec,
    state: WatcherRuntimeState,
    *,
    serial: str,
    fleet: Any,
    load_image_fn: Callable[[str], Awaitable[Image.Image]],
    tap_norm_fn: Callable[[str, float, float], Awaitable[dict[str, Any]]],
    is_interfered_fn: Callable[[str], str | None],
    now: float,
) -> dict[str, Any]:
    """Evaluate a single watcher against one device serial and optionally run its action."""
    state.last_eval_ts = now
    t_type = spec.trigger["type"]
    matched = False
    summary = ""
    details: dict[str, Any] = {"trigger_type": t_type}
    matched_point_norm: tuple[float, float] | None = None
    ocr_called = False

    if t_type == "ui_element":
        async with fleet.session(serial, "watcher_ui_tree") as sess:
            nodes: list[UiNode] = await sess.get_ui_tree()
        clickable_only = bool(spec.trigger.get("clickable_only", False))
        hit_node: UiNode | None = None
        for node in nodes:
            if clickable_only and not node.clickable:
                continue
            combined = f"{node.text}\n{node.desc}\n{node.resource_id}"
            if _match_text(combined, spec.trigger):
                hit_node = node
                break
        if hit_node is not None:
            matched = True
            label = (hit_node.text or hit_node.desc or hit_node.resource_id or hit_node.ref)[:80]
            summary = f"ui_element matched: {label}"
            details["matched_text"] = sanitize_event_text(label, max_len=120)
            details["resource_id"] = hit_node.resource_id
            dev_w, dev_h, dev_dpr = 1080, 2400, 1.0
            try:
                dev = await fleet.get_device(serial)
                dev_w = max(1, int(getattr(dev, "width", 1080) or 1080))
                dev_h = max(1, int(getattr(dev, "height", 2400) or 2400))
                dev_dpr = float(getattr(dev, "dpr", 1.0) or 1.0)
            except Exception:
                pass
            matched_point_norm = _node_norm_center(hit_node, nodes, dev_w, dev_h, dpr=dev_dpr)

    elif t_type in {"ocr_match", "ocr_absent"}:
        image = await load_image_fn(serial)
        roi_norm = spec.trigger.get("roi_norm")
        target_img = crop_roi_image(image, roi_norm) if roi_norm else image
        crop_v = (0.0, 1.0) if roi_norm else (0.15, 0.85)
        curr_dhash = await asyncio.to_thread(compute_dhash, target_img, crop_vertical=crop_v)

        min_delta = int(spec.trigger.get("dhash_min_delta", 3))
        min_ocr_interval = float(spec.trigger.get("min_ocr_interval_sec", 2.0))
        use_cache = False
        if state.last_ocr_boxes is not None and state.last_dhash is not None:
            dist = hamming_distance(state.last_dhash, curr_dhash)
            if dist < min_delta or (now - state.last_ocr_ts) < min_ocr_interval:
                use_cache = True
                details["ocr_cached"] = True
                details["dhash_distance"] = dist

        if use_cache:
            boxes = state.last_ocr_boxes or []
        else:
            boxes = await asyncio.to_thread(ocr_boxes_from_image, target_img)
            ocr_called = True
            state.last_ocr_boxes = boxes
            state.last_ocr_ts = now
            state.last_dhash = curr_dhash

        hit_box: OcrBox | None = None
        for box in boxes:
            if _match_text(box.text, spec.trigger):
                hit_box = box
                break

        if t_type == "ocr_match" and hit_box is not None:
            matched = True
            summary = f"ocr_match: {sanitize_event_text(hit_box.text, max_len=80)}"
            details["matched_text"] = sanitize_event_text(hit_box.text, max_len=120)
            bx1, by1, bx2, by2 = hit_box.bbox_norm
            cx_roi = (bx1 + bx2) / 2.0
            cy_roi = (by1 + by2) / 2.0
            matched_point_norm = map_roi_point_to_full(cx_roi, cy_roi, roi_norm)
            details["tap_point_norm"] = [
                round(matched_point_norm[0], 4),
                round(matched_point_norm[1], 4),
            ]
        elif t_type == "ocr_absent" and hit_box is None:
            matched = True
            summary = f"ocr_absent satisfied for {spec.name}"

    elif t_type == "stagnant":
        image = await load_image_fn(serial)
        roi_norm = spec.trigger.get("roi_norm")
        target_img = crop_roi_image(image, roi_norm) if roi_norm else image
        crop_v = (0.0, 1.0) if roi_norm else (0.15, 0.85)
        curr_dhash = await asyncio.to_thread(compute_dhash, target_img, crop_vertical=crop_v)
        max_delta = int(spec.trigger.get("dhash_max_delta", 2))
        stagnant_sec = float(spec.trigger["stagnant_sec"])

        if state.last_dhash is None or hamming_distance(state.last_dhash, curr_dhash) > max_delta:
            state.last_dhash = curr_dhash
            state.stagnant_since_ts = now
            matched = False
        else:
            since = state.stagnant_since_ts if state.stagnant_since_ts is not None else now
            elapsed = now - since
            details["stagnant_elapsed_sec"] = round(elapsed, 2)
            if elapsed >= stagnant_sec:
                matched = True
                summary = f"screen stagnant for {elapsed:.1f}s"

    elif t_type == "notification":
        res = await fleet.triage_notifications(
            serial,
            package=spec.trigger.get("package"),
            limit=50,
        )
        items = res.get("items") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            pkg = str(item.get("pkg") or "")
            title = str(item.get("title") or "")
            text = str(item.get("text") or "")
            dedup_key = f"{pkg}|{title}|{text}"
            if dedup_key in state.last_seen_notification_keys:
                continue
            if _match_text(f"{title}\n{text}", spec.trigger):
                state.last_seen_notification_keys.append(dedup_key)
                matched = True
                safe_title = sanitize_event_text(
                    title, max_len=80, redact_numeric_codes=True
                )
                safe_body = sanitize_event_text(
                    text, max_len=160, redact_numeric_codes=True
                )
                summary = sanitize_event_text(
                    f"notification [{pkg}] {safe_title} {safe_body}",
                    max_len=160,
                    redact_numeric_codes=True,
                )
                details = sanitize_event_details(
                    {"trigger_type": t_type, "pkg": pkg, "title": safe_title, "text": safe_body},
                    redact_numeric_codes=True,
                )
                break

    if matched:
        state.consecutive_hits += 1
    else:
        state.consecutive_hits = 0
        return {"matched": False, "fired": False, "ocr_called": ocr_called}

    debounce_hits = int(spec.trigger.get("debounce_hits", 1))
    if state.consecutive_hits < debounce_hits:
        return {
            "matched": True,
            "fired": False,
            "consecutive_hits": state.consecutive_hits,
            "ocr_called": ocr_called,
        }

    if state.last_fire_ts > 0.0 and (now - state.last_fire_ts) < spec.cooldown_sec:
        return {
            "matched": True,
            "fired": False,
            "skipped_reason": "cooldown",
            "ocr_called": ocr_called,
        }

    a_type = spec.action["type"]
    if a_type in {"tap_matched", "tap_norm", "keyevent"}:
        interfere = is_interfered_fn(serial)
        if interfere is not None:
            return {
                "matched": True,
                "fired": False,
                "skipped_reason": interfere,
                "ocr_called": ocr_called,
            }

    state.consecutive_hits = 0
    state.last_fire_ts = now
    state.fire_count += 1
    event_type = "triggered"
    action_result: dict[str, Any] | None = None

    if a_type == "tap_matched":
        if matched_point_norm is not None:
            action_result = await tap_norm_fn(
                serial, matched_point_norm[0], matched_point_norm[1]
            )
            event_type = "action_executed"
    elif a_type == "tap_norm":
        action_result = await tap_norm_fn(serial, spec.action["x"], spec.action["y"])
        event_type = "action_executed"
    elif a_type == "keyevent":
        action_result = await fleet.keyevent(serial, spec.action["key"])
        event_type = "action_executed"
    elif a_type == "escalate_hitl":
        fleet.mark_status(serial, DeviceStatus.HITL_REQUIRED)
        await fleet.broadcast(
            "cockpit_focus",
            {
                "action": "live_touch",
                "mode": "live_touch",
                "serial": serial,
                "source": f"watcher:{spec.watcher_id}",
                "reason": summary,
            },
        )
        event_type = "hitl_escalated"

    return {
        "matched": True,
        "fired": True,
        "event_type": event_type,
        "summary": summary or f"{spec.name} triggered",
        "details": details,
        "action_result": action_result,
        "ocr_called": ocr_called,
    }
