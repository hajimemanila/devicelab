"""Declarative step validation and OTP template expansion for Phase 4 native workflows."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from backend.core.app_aliases import is_known_alias
from backend.core.security import validate_keycode
from backend.core.validation import (
    PACKAGE_ID_RE,
    validate_bounded_float,
    validate_optional_str,
)
from backend.modules.notifications import compile_notification_regex

MAX_WORKFLOW_STEPS = 20
OTP_REDACTED_VALUE = "[REDACTED]"
SUPPORTED_WORKFLOW_ACTIONS: frozenset[str] = frozenset(
    {
        "open_app",
        "wait_for_element",
        "tap_element",
        "input_text",
        "wait_for_notification",
        "keyevent",
        "wait_for_settled",
        "tap_ocr",
        "scroll_to_ocr",
        "set_picker",
        "dismiss_keyboard",
        "swipe_row",
        "handle_alert",
    }
)


def _validate_ocr_pattern(idx: int, action: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Step {idx} ({action}): pattern must be a non-empty string")
    try:
        re.compile(value, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Step {idx} ({action}): invalid regex pattern: {exc}") from exc
    return value


def _validate_int_field(name: str, value: Any, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Invalid {name}: {value!r} (must be an integer)")
    if value < minimum or value > maximum:
        raise ValueError(f"Invalid {name}: {value!r} (must be between {minimum} and {maximum})")
    return value


def _validate_bool_field(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Invalid {name}: {value!r} (must be a boolean)")
    return value


def _validate_element_selector(
    idx: int, action: str, raw: dict[str, Any]
) -> tuple[str | None, str | None, str | None]:
    text = validate_optional_str(f"steps[{idx}].text", raw.get("text"))
    resource_id = validate_optional_str(f"steps[{idx}].resource_id", raw.get("resource_id"))
    content_desc = validate_optional_str(f"steps[{idx}].content_desc", raw.get("content_desc"))
    if not any((text, resource_id, content_desc)):
        raise ValueError(
            f"Step {idx} ({action}): requires at least one of "
            "text, resource_id, or content_desc"
        )
    return text, resource_id, content_desc


def validate_native_workflow_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and normalize declarative native workflow steps before execution/locking."""
    if not isinstance(steps, list):
        raise ValueError("steps must be a list of step dictionaries")
    if not steps or len(steps) > MAX_WORKFLOW_STEPS:
        raise ValueError(
            f"Workflow must contain between 1 and {MAX_WORKFLOW_STEPS} steps (got {len(steps)})"
        )

    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise ValueError(f"Step {idx}: must be a dictionary")
        action = raw.get("action")
        if not isinstance(action, str) or action not in SUPPORTED_WORKFLOW_ACTIONS:
            raise ValueError(
                f"Step {idx}: unsupported action {action!r} "
                f"(allowed: {sorted(SUPPORTED_WORKFLOW_ACTIONS)})"
            )

        if action == "open_app":
            package = raw.get("package")
            if not isinstance(package, str) or not (
                PACKAGE_ID_RE.fullmatch(package) or is_known_alias(package)
            ):
                raise ValueError(
                    f"Step {idx} (open_app): invalid package {package!r}"
                )
            normalized.append({"action": "open_app", "package": package.strip()})
        elif action == "wait_for_element":
            text, resource_id, content_desc = _validate_element_selector(idx, action, raw)
            timeout_s = validate_bounded_float(
                f"steps[{idx}].timeout_s",
                raw.get("timeout_s", 10.0),
                minimum=0.1,
                maximum=30.0,
            )
            poll_interval_s = validate_bounded_float(
                f"steps[{idx}].poll_interval_s",
                raw.get("poll_interval_s", 0.5),
                minimum=0.05,
                maximum=5.0,
            )
            normalized.append(
                {
                    "action": "wait_for_element",
                    "text": text,
                    "resource_id": resource_id,
                    "content_desc": content_desc,
                    "timeout_s": timeout_s,
                    "poll_interval_s": poll_interval_s,
                }
            )
        elif action == "tap_element":
            text, resource_id, content_desc = _validate_element_selector(idx, action, raw)
            near_text = validate_optional_str(f"steps[{idx}].near_text", raw.get("near_text"))
            normalized.append(
                {
                    "action": "tap_element",
                    "text": text,
                    "resource_id": resource_id,
                    "content_desc": content_desc,
                    "near_text": near_text,
                }
            )
        elif action == "dismiss_keyboard":
            normalized.append({"action": "dismiss_keyboard"})
        elif action == "input_text":
            raw_text = raw.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise ValueError(f"Step {idx} (input_text): text must be a non-empty string")
            resource_id = validate_optional_str(
                f"steps[{idx}].resource_id", raw.get("resource_id")
            )
            clear_first = _validate_bool_field(
                f"steps[{idx}].clear_first", raw.get("clear_first", True)
            )
            normalized.append(
                {
                    "action": "input_text",
                    "text": raw_text,
                    "resource_id": resource_id,
                    "clear_first": clear_first,
                }
            )
        elif action == "wait_for_notification":
            package = validate_optional_str(f"steps[{idx}].package", raw.get("package"))
            query = validate_optional_str(f"steps[{idx}].query", raw.get("query"))
            raw_regex = raw.get("regex")
            compile_notification_regex(raw_regex)
            otp_only = _validate_bool_field(f"steps[{idx}].otp_only", raw.get("otp_only", True))
            save_otp = _validate_bool_field(f"steps[{idx}].save_otp", raw.get("save_otp", True))
            timeout_s = validate_bounded_float(
                f"steps[{idx}].timeout_s",
                raw.get("timeout_s", 10.0),
                minimum=0.1,
                maximum=60.0,
            )
            poll_interval_s = validate_bounded_float(
                f"steps[{idx}].poll_interval_s",
                raw.get("poll_interval_s", 0.5),
                minimum=0.05,
                maximum=5.0,
            )
            normalized.append(
                {
                    "action": "wait_for_notification",
                    "package": package,
                    "query": query,
                    "regex": raw_regex if raw_regex else None,
                    "otp_only": otp_only,
                    "save_otp": save_otp,
                    "timeout_s": timeout_s,
                    "poll_interval_s": poll_interval_s,
                }
            )
        elif action == "keyevent":
            raw_key = raw.get("key")
            if isinstance(raw_key, bool) or not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError(f"Step {idx} (keyevent): key must be a non-empty string")
            clean_key = validate_keycode(raw_key)
            normalized.append({"action": "keyevent", "key": clean_key})
        elif action == "wait_for_settled":
            timeout_s = validate_bounded_float(
                f"steps[{idx}].timeout_s",
                raw.get("timeout_s", 6.0),
                minimum=0.2,
                maximum=20.0,
            )
            poll_interval_s = validate_bounded_float(
                f"steps[{idx}].poll_interval_s",
                raw.get("poll_interval_s", 0.45),
                minimum=0.1,
                maximum=3.0,
            )
            diff_threshold = validate_bounded_float(
                f"steps[{idx}].diff_threshold",
                raw.get("diff_threshold", 0.012),
                minimum=0.001,
                maximum=0.25,
            )
            fail_on_timeout = _validate_bool_field(
                f"steps[{idx}].fail_on_timeout", raw.get("fail_on_timeout", False)
            )
            normalized.append(
                {
                    "action": "wait_for_settled",
                    "timeout_s": timeout_s,
                    "poll_interval_s": poll_interval_s,
                    "diff_threshold": diff_threshold,
                    "fail_on_timeout": fail_on_timeout,
                }
            )
        elif action == "tap_ocr":
            pattern = _validate_ocr_pattern(idx, action, raw.get("pattern"))
            min_confidence = validate_bounded_float(
                f"steps[{idx}].min_confidence",
                raw.get("min_confidence", 0.3),
                minimum=0.0,
                maximum=1.0,
            )
            occurrence = _validate_int_field(
                f"steps[{idx}].occurrence",
                raw.get("occurrence", 0),
                minimum=-100,
                maximum=100,
            )
            settle_first = _validate_bool_field(
                f"steps[{idx}].settle_first", raw.get("settle_first", False)
            )
            step_out: dict[str, Any] = {
                "action": "tap_ocr",
                "pattern": pattern,
                "min_confidence": min_confidence,
                "occurrence": occurrence,
                "settle_first": settle_first,
            }
            if "observe_delta" in raw:
                step_out["observe_delta"] = _validate_bool_field(
                    f"steps[{idx}].observe_delta", raw["observe_delta"]
                )
            normalized.append(step_out)
        elif action == "scroll_to_ocr":
            pattern = _validate_ocr_pattern(idx, action, raw.get("pattern"))
            direction = raw.get("direction", "down")
            if not isinstance(direction, str) or direction.strip().lower() not in {"down", "up"}:
                raise ValueError(
                    f"Step {idx} (scroll_to_ocr): direction must be 'down' or 'up'"
                )
            max_swipes = _validate_int_field(
                f"steps[{idx}].max_swipes",
                raw.get("max_swipes", 8),
                minimum=1,
                maximum=20,
            )
            min_confidence = validate_bounded_float(
                f"steps[{idx}].min_confidence",
                raw.get("min_confidence", 0.3),
                minimum=0.0,
                maximum=1.0,
            )
            occurrence = _validate_int_field(
                f"steps[{idx}].occurrence",
                raw.get("occurrence", 0),
                minimum=-100,
                maximum=100,
            )
            tap_on_match = _validate_bool_field(
                f"steps[{idx}].tap_on_match", raw.get("tap_on_match", False)
            )
            normalized.append(
                {
                    "action": "scroll_to_ocr",
                    "pattern": pattern,
                    "direction": direction.strip().lower(),
                    "max_swipes": max_swipes,
                    "min_confidence": min_confidence,
                    "occurrence": occurrence,
                    "tap_on_match": tap_on_match,
                }
            )
        elif action == "set_picker":
            target_value = raw.get("target_value")
            if not isinstance(target_value, str) or not target_value.strip():
                raise ValueError(
                    f"Step {idx} (set_picker): target_value must be a non-empty string"
                )
            wheel_index = _validate_int_field(
                f"steps[{idx}].wheel_index",
                raw.get("wheel_index", 0),
                minimum=0,
                maximum=10,
            )
            max_steps = _validate_int_field(
                f"steps[{idx}].max_steps",
                raw.get("max_steps", 15),
                minimum=1,
                maximum=30,
            )
            order = raw.get("order", "auto")
            if not isinstance(order, str) or order.strip().lower() not in {
                "auto",
                "next",
                "previous",
            }:
                raise ValueError(
                    f"Step {idx} (set_picker): order must be 'auto', 'next', or 'previous'"
                )
            picker_step_out: dict[str, Any] = {
                "action": "set_picker",
                "target_value": target_value.strip(),
                "wheel_index": wheel_index,
                "max_steps": max_steps,
                "order": order.strip().lower(),
            }
            if "observe_delta" in raw:
                picker_step_out["observe_delta"] = _validate_bool_field(
                    f"steps[{idx}].observe_delta", raw["observe_delta"]
                )
            normalized.append(picker_step_out)
        elif action == "swipe_row":
            raw_anchor = raw.get("anchor_text")
            if not isinstance(raw_anchor, str) or not raw_anchor.strip():
                raise ValueError(
                    f"Step {idx} (swipe_row): anchor_text must be a non-empty string"
                )
            raw_dir = raw.get("direction", "left")
            if not isinstance(raw_dir, str) or raw_dir.strip().lower() not in {"left", "right"}:
                raise ValueError(f"Step {idx} (swipe_row): direction must be 'left' or 'right'")
            duration_ms = _validate_int_field(
                f"steps[{idx}].duration_ms",
                raw.get("duration_ms", 350),
                minimum=50,
                maximum=3000,
            )
            normalized.append(
                {
                    "action": "swipe_row",
                    "anchor_text": raw_anchor.strip(),
                    "direction": raw_dir.strip().lower(),
                    "duration_ms": duration_ms,
                }
            )
        elif action == "handle_alert":
            raw_alert_action = raw.get("alert_action", "accept")
            if not isinstance(raw_alert_action, str) or raw_alert_action.strip().lower() not in {
                "accept",
                "dismiss",
            }:
                raise ValueError(
                    f"Step {idx} (handle_alert): alert_action must be 'accept' or 'dismiss'"
                )
            optional = _validate_bool_field(
                f"steps[{idx}].optional", raw.get("optional", True)
            )
            normalized.append(
                {
                    "action": "handle_alert",
                    "alert_action": raw_alert_action.strip().lower(),
                    "optional": optional,
                }
            )

    return normalized


def render_otp_template(text: str, captured_otp: str | None) -> str:
    """Expand `{{otp}}` template in workflow `input_text` values when captured."""
    if "{{otp}}" not in text:
        return text
    if not captured_otp:
        raise ValueError("input_text step uses {{otp}}, but no OTP has been captured yet")
    return text.replace("{{otp}}", captured_otp)


def _expand_otp_secrets(secrets: Iterable[str]) -> list[str]:
    """Return deduplicated OTP secret variants (plain and hyphenated), longest first."""
    variants: set[str] = set()
    for raw in secrets:
        if not isinstance(raw, str) or not raw:
            continue
        variants.add(raw)
        if len(raw) == 6 and raw.isdigit():
            variants.add(f"{raw[:3]}-{raw[3:]}")
        if "-" in raw:
            dehyphenated = raw.replace("-", "")
            if dehyphenated:
                variants.add(dehyphenated)
    return sorted(variants, key=len, reverse=True)


def redact_otp_text(text: str, secrets: Iterable[str]) -> str:
    """Replace any captured OTP variants in `text` with `OTP_REDACTED_VALUE`."""
    if not text:
        return text
    patterns = _expand_otp_secrets(secrets)
    if not patterns:
        return text
    redacted = text
    for secret in patterns:
        if secret in redacted:
            redacted = redacted.replace(secret, OTP_REDACTED_VALUE)
    return redacted


def redact_otp_payload(obj: Any, secrets: Iterable[str]) -> Any:
    """Recursively redact captured OTP variants across strings, dicts, lists, and tuples."""
    patterns = _expand_otp_secrets(secrets)
    if not patterns:
        return obj

    def _redact_str(value: str) -> str:
        redacted = value
        for secret in patterns:
            if secret in redacted:
                redacted = redacted.replace(secret, OTP_REDACTED_VALUE)
        return redacted

    def _walk(value: Any) -> Any:
        if isinstance(value, str):
            return _redact_str(value)
        if isinstance(value, dict):
            return {
                (_redact_str(k) if isinstance(k, str) else k): _walk(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [_walk(item) for item in value]
        if isinstance(value, tuple):
            return tuple(_walk(item) for item in value)
        return value

    return _walk(obj)

