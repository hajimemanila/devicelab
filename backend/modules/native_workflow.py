"""Declarative step validation and OTP template expansion for Phase 4 native workflows."""

from __future__ import annotations

import math
import re
from typing import Any

from backend.core.security import validate_keycode
from backend.modules.notifications import compile_notification_regex

MAX_WORKFLOW_STEPS = 20
SUPPORTED_WORKFLOW_ACTIONS: frozenset[str] = frozenset(
    {
        "open_app",
        "wait_for_element",
        "tap_element",
        "input_text",
        "wait_for_notification",
        "keyevent",
    }
)
_PACKAGE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")


def _validate_optional_nonempty_str(name: str, value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid {name}: {value!r} (must be a string)")
    cleaned = value.strip()
    return cleaned or None


def _validate_required_str(name: str, value: Any) -> str:
    cleaned = _validate_optional_nonempty_str(name, value)
    if not cleaned:
        raise ValueError(f"Missing or empty required string field {name!r}")
    return cleaned


def _validate_bool_field(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Invalid {name}: {value!r} (must be a boolean)")
    return value


def _validate_float_range(
    name: str, value: Any, *, minimum: float, maximum: float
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
            if not isinstance(package, str) or not _PACKAGE_ID_RE.fullmatch(package):
                raise ValueError(
                    f"Step {idx} (open_app): invalid package {package!r}"
                )
            normalized.append({"action": "open_app", "package": package})
        elif action == "wait_for_element":
            text = _validate_optional_nonempty_str(f"steps[{idx}].text", raw.get("text"))
            resource_id = _validate_optional_nonempty_str(
                f"steps[{idx}].resource_id", raw.get("resource_id")
            )
            content_desc = _validate_optional_nonempty_str(
                f"steps[{idx}].content_desc", raw.get("content_desc")
            )
            if not any((text, resource_id, content_desc)):
                raise ValueError(
                    f"Step {idx} (wait_for_element): requires at least one of "
                    "text, resource_id, or content_desc"
                )
            timeout_s = _validate_float_range(
                f"steps[{idx}].timeout_s",
                raw.get("timeout_s", 10.0),
                minimum=0.1,
                maximum=30.0,
            )
            poll_interval_s = _validate_float_range(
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
            text = _validate_optional_nonempty_str(f"steps[{idx}].text", raw.get("text"))
            resource_id = _validate_optional_nonempty_str(
                f"steps[{idx}].resource_id", raw.get("resource_id")
            )
            content_desc = _validate_optional_nonempty_str(
                f"steps[{idx}].content_desc", raw.get("content_desc")
            )
            if not any((text, resource_id, content_desc)):
                raise ValueError(
                    f"Step {idx} (tap_element): requires at least one of "
                    "text, resource_id, or content_desc"
                )
            normalized.append(
                {
                    "action": "tap_element",
                    "text": text,
                    "resource_id": resource_id,
                    "content_desc": content_desc,
                }
            )
        elif action == "input_text":
            raw_text = raw.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise ValueError(f"Step {idx} (input_text): text must be a non-empty string")
            resource_id = _validate_optional_nonempty_str(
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
            package = _validate_optional_nonempty_str(f"steps[{idx}].package", raw.get("package"))
            query = _validate_optional_nonempty_str(f"steps[{idx}].query", raw.get("query"))
            raw_regex = raw.get("regex")
            compile_notification_regex(raw_regex)
            otp_only = _validate_bool_field(f"steps[{idx}].otp_only", raw.get("otp_only", True))
            save_otp = _validate_bool_field(f"steps[{idx}].save_otp", raw.get("save_otp", True))
            timeout_s = _validate_float_range(
                f"steps[{idx}].timeout_s",
                raw.get("timeout_s", 10.0),
                minimum=0.1,
                maximum=60.0,
            )
            poll_interval_s = _validate_float_range(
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

    return normalized


def render_otp_template(text: str, captured_otp: str | None) -> str:
    """Expand `{{otp}}` template in workflow `input_text` values when captured."""
    if "{{otp}}" not in text:
        return text
    if not captured_otp:
        raise ValueError("input_text step uses {{otp}}, but no OTP has been captured yet")
    return text.replace("{{otp}}", captured_otp)
