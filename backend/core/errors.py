"""Shared structured recovery contract for Fleet, drivers, and MCP tools."""

from __future__ import annotations

import re
import sqlite3
import subprocess
from collections.abc import Sequence
from enum import StrEnum
from typing import Any

DEFAULT_CANDIDATE_LIMIT = 12
REDACTED_PATH_PLACEHOLDER = "[redacted-path]"
REDACTED_SECRET_PLACEHOLDER = "[redacted-secret]"
REDACTED_SERIAL_PLACEHOLDER = "[redacted-serial]"

_WINDOWS_PATH_RE = re.compile(
    r"(?i)(?:\b[a-z]:[\\/][^\s'\"`,;)}\]]+|\\\\[^\s\\'\"`,;)}\]]+\\[^\s'\"`,;)}\]]+)"
)
_FILE_URI_RE = re.compile(r"(?i)\bfile://[^\s'\"`,;)}\]]+")
_POSIX_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:Users|home|private|var|tmp|etc|opt|usr|System|Library|"
    r"Applications|Volumes|root|proc|sys|dev|run|mnt|media|srv|app|nix|data|bin|sbin|lib|lib64)"
    r"(?:/[^\s'\"`,;)}\]]*)+"
)
_URL_CREDENTIALS_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^\s/@'\"`,;)}\]]+)@")
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|(?:access_|refresh_|auth_)?token|(?:client_)?secret|password)=)"
    r"([^&#\s'\"`,;)}\]]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]+)")
_BARE_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_IOS_UDID_RE = re.compile(r"\b(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f]{40})\b")
_ANDROID_MDNS_SERIAL_RE = re.compile(
    r"\badb-[A-Za-z0-9._-]+\._adb-tls-(?:connect|pairing)\._tcp\b"
)
_ANDROID_HARDWARE_SERIAL_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"(?:"
    r"(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{8,24}"
    r"|"
    r"(?=[0-9A-Fa-f]*\d)(?=[0-9A-Fa-f]*[A-Fa-f])[0-9A-Fa-f]{8,24}"
    r")"
    r"(?![A-Za-z0-9_-])(?!(?:\.[A-Za-z0-9_-]))"
)


class ErrorCode(StrEnum):
    """Canonical error codes emitted across Fleet, drivers, and MCP failure paths."""

    INVALID_ARGUMENT = "invalid_argument"
    PERMISSION_DENIED = "permission_denied"
    AUTOMATION_NOT_CONFIGURED = "automation_not_configured"
    UNSUPPORTED_OPERATION = "unsupported_operation"
    ELEMENT_NOT_FOUND = "element_not_found"
    ANCHOR_NOT_FOUND = "anchor_not_found"
    OCR_TARGET_NOT_FOUND = "ocr_target_not_found"
    SCROLL_END_REACHED = "scroll_end_reached"
    WAIT_TIMEOUT = "wait_timeout"
    SCREEN_SETTLE_TIMEOUT = "screen_settle_timeout"
    FLAG_SECURE_BLOCKED = "flag_secure_blocked"
    STALL_CIRCUIT_BREAKER = "stall_circuit_breaker"
    WORKFLOW_STEP_FAILED = "workflow_step_failed"
    BATCH_STEP_FAILED = "batch_step_failed"
    DRIVER_SCREENSHOT_FAILED = "driver_screenshot_failed"
    DRIVER_WDA_UNAVAILABLE = "driver_wda_unavailable"
    DRIVER_ACTION_FAILED = "driver_action_failed"
    DEVICE_NOT_FOUND = "device_not_found"
    AMBIGUOUS_DEVICE = "ambiguous_device"
    INTERNAL_ERROR = "internal_error"


_DEFAULT_RETRYABLE: dict[str, bool] = {
    ErrorCode.INVALID_ARGUMENT: False,
    ErrorCode.PERMISSION_DENIED: False,
    ErrorCode.AUTOMATION_NOT_CONFIGURED: False,
    ErrorCode.UNSUPPORTED_OPERATION: False,
    ErrorCode.ELEMENT_NOT_FOUND: True,
    ErrorCode.ANCHOR_NOT_FOUND: True,
    ErrorCode.OCR_TARGET_NOT_FOUND: True,
    ErrorCode.SCROLL_END_REACHED: False,
    ErrorCode.WAIT_TIMEOUT: True,
    ErrorCode.SCREEN_SETTLE_TIMEOUT: True,
    ErrorCode.FLAG_SECURE_BLOCKED: False,
    ErrorCode.STALL_CIRCUIT_BREAKER: False,
    ErrorCode.WORKFLOW_STEP_FAILED: True,
    ErrorCode.BATCH_STEP_FAILED: True,
    ErrorCode.DRIVER_SCREENSHOT_FAILED: True,
    ErrorCode.DRIVER_WDA_UNAVAILABLE: True,
    ErrorCode.DRIVER_ACTION_FAILED: True,
    ErrorCode.DEVICE_NOT_FOUND: True,
    ErrorCode.AMBIGUOUS_DEVICE: True,
    ErrorCode.INTERNAL_ERROR: False,
}

_DEFAULT_HINTS: dict[str, str] = {
    ErrorCode.INVALID_ARGUMENT: (
        "Fix the invalid or missing tool argument according to the schema and retry."
    ),
    ErrorCode.PERMISSION_DENIED: (
        "Set DEVICELAB_ALLOW_WRITE=1 on the server before invoking write or hardware power tools."
    ),
    ErrorCode.AUTOMATION_NOT_CONFIGURED: (
        "Start the server with an AutomationRunner configured before calling automation tools."
    ),
    ErrorCode.UNSUPPORTED_OPERATION: (
        "Use a supported platform alternative (such as OCR tap, deep link, or known bundle ID)."
    ),
    ErrorCode.ELEMENT_NOT_FOUND: (
        "Inspect visible_candidates, scroll to reveal the target, or refine the selector and retry."
    ),
    ErrorCode.ANCHOR_NOT_FOUND: (
        "Inspect visible_candidates for a visible anchor label or scroll before retrying near_text."
    ),
    ErrorCode.OCR_TARGET_NOT_FOUND: (
        "Inspect visible_candidates, relax the OCR regex or min_confidence, or scroll and retry."
    ),
    ErrorCode.SCROLL_END_REACHED: (
        "Target was not found before reaching the scroll boundary; verify the screen or reverse "
        "direction."
    ),
    ErrorCode.WAIT_TIMEOUT: (
        "Inspect visible_candidates or take a screenshot to verify screen state, then retry with "
        "a longer timeout or updated selector."
    ),
    ErrorCode.SCREEN_SETTLE_TIMEOUT: (
        "The screen kept animating past timeout; proceed best-effort or retry with a higher "
        "timeout_sec or diff_threshold."
    ),
    ErrorCode.FLAG_SECURE_BLOCKED: (
        "The app is showing a FLAG_SECURE protected screen; hand off to a human via HITL live "
        "touch."
    ),
    ErrorCode.STALL_CIRCUIT_BREAKER: (
        "Repeated actions produced no screen change; recover via open_app, open_deep_link, "
        "dismiss_keyboard, or handle_alert steps, pass reset_stall=True to retry with a new "
        "strategy, or escalate to HITL."
    ),
    ErrorCode.WORKFLOW_STEP_FAILED: (
        "Inspect failed_step_index, failed_step_number, and remaining_steps to fix or resume the "
        "workflow."
    ),
    ErrorCode.BATCH_STEP_FAILED: (
        "Inspect failed_step_index, failed_step_number, and remaining_steps to fix or resume the "
        "remaining batch actions."
    ),
    ErrorCode.DRIVER_SCREENSHOT_FAILED: (
        "Check USB/device connectivity and screenshot tooling, then retry screenshot capture."
    ),
    ErrorCode.DRIVER_WDA_UNAVAILABLE: (
        "Check that WebDriverAgent is running and reachable for this iOS device, then retry."
    ),
    ErrorCode.DRIVER_ACTION_FAILED: (
        "Verify device connectivity and screen state, then retry the action or fall back to OCR."
    ),
    ErrorCode.DEVICE_NOT_FOUND: (
        "Inspect device_candidates or call list_devices to confirm connected serials and retry "
        "with an active device serial."
    ),
    ErrorCode.AMBIGUOUS_DEVICE: (
        "Multiple connected devices matched; pick a canonical serial from device_candidates and "
        "retry."
    ),
    ErrorCode.INTERNAL_ERROR: (
        "Inspect the error message and server logs, correct the underlying issue, and retry."
    ),
}


def default_retryable(error_code: str) -> bool:
    """Return the canonical default retryable flag for an error code."""
    return _DEFAULT_RETRYABLE.get(str(error_code), False)


def default_recovery_hint(error_code: str) -> str:
    """Return the canonical recovery hint for an error code."""
    return _DEFAULT_HINTS.get(str(error_code), _DEFAULT_HINTS[ErrorCode.INTERNAL_ERROR])


def recovery_fields(
    error_code: str,
    *,
    retryable: bool | None = None,
    recovery_hint: str | None = None,
) -> dict[str, Any]:
    """Build the canonical recovery contract fields."""
    code = str(error_code)
    resolved_retryable = default_retryable(code) if retryable is None else bool(retryable)
    resolved_hint = (
        recovery_hint.strip()
        if isinstance(recovery_hint, str) and recovery_hint.strip()
        else default_recovery_hint(code)
    )
    return {
        "error_code": code,
        "retryable": resolved_retryable,
        "recovery_hint": resolved_hint,
    }


def build_error_payload(
    error: str,
    error_code: str,
    *,
    retryable: bool | None = None,
    recovery_hint: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured failure dictionary with canonical recovery fields."""
    payload: dict[str, Any] = {
        "ok": False,
        "error": error,
        **recovery_fields(error_code, retryable=retryable, recovery_hint=recovery_hint),
    }
    if extra:
        for key, value in extra.items():
            if key not in payload:
                payload[key] = value
    return payload


def attach_recovery_metadata[ExcT: BaseException](
    exc: ExcT,
    *,
    error_code: str,
    retryable: bool | None = None,
    recovery_hint: str | None = None,
) -> ExcT:
    """Attach canonical recovery metadata attributes to an exception instance."""
    fields = recovery_fields(error_code, retryable=retryable, recovery_hint=recovery_hint)
    exc.error_code = fields["error_code"]  # type: ignore[attr-defined]
    exc.retryable = fields["retryable"]  # type: ignore[attr-defined]
    exc.recovery_hint = fields["recovery_hint"]  # type: ignore[attr-defined]
    return exc


class DeviceLabDriverError(RuntimeError):
    """RuntimeError subclass carrying structured driver recovery metadata."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = ErrorCode.DRIVER_ACTION_FAILED,
        retryable: bool | None = None,
        recovery_hint: str | None = None,
    ) -> None:
        super().__init__(message)
        attach_recovery_metadata(
            self,
            error_code=error_code,
            retryable=retryable,
            recovery_hint=recovery_hint,
        )


class DeviceLabDriverTimeoutError(TimeoutError):
    """TimeoutError subclass carrying structured driver recovery metadata."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = ErrorCode.DRIVER_SCREENSHOT_FAILED,
        retryable: bool | None = None,
        recovery_hint: str | None = None,
    ) -> None:
        super().__init__(message)
        attach_recovery_metadata(
            self,
            error_code=error_code,
            retryable=retryable,
            recovery_hint=recovery_hint,
        )


def summarize_device_candidates(
    devices: Sequence[Any],
    *,
    limit: int = DEFAULT_CANDIDATE_LIMIT,
) -> list[dict[str, Any]]:
    """Return bounded device candidate summaries for device resolution errors."""
    candidates: list[dict[str, Any]] = []
    for dev in devices:
        if len(candidates) >= limit:
            break
        if isinstance(dev, dict):
            serial = str(dev.get("serial") or "").strip()
            name = str(dev.get("name") or "").strip()
            platform = str(dev.get("platform") or "").strip()
            connection_type = dev.get("connection_type")
            raw_aliases = dev.get("aliases") or []
            locked = bool(dev.get("locked", False))
        else:
            serial = str(getattr(dev, "serial", "") or "").strip()
            name = str(getattr(dev, "name", "") or "").strip()
            platform = str(getattr(dev, "platform", "") or "").strip()
            connection_type = getattr(dev, "connection_type", None)
            raw_aliases = getattr(dev, "aliases", None) or []
            locked = bool(getattr(dev, "locked", False))
        if not serial:
            continue
        aliases = [str(a).strip() for a in raw_aliases if str(a or "").strip()]
        candidates.append(
            {
                "serial": serial,
                "name": name,
                "platform": platform,
                "connection_type": connection_type,
                "aliases": aliases,
                "locked": locked,
            }
        )
    return candidates


class DeviceNotFoundError(KeyError):
    """KeyError subclass carrying structured recovery metadata and connected device candidates."""

    def __init__(
        self,
        query: str = "",
        *,
        device_candidates: Sequence[Any] = (),
        message: str | None = None,
        retryable: bool | None = None,
        recovery_hint: str | None = None,
    ) -> None:
        self.query = str(query or "")
        self.device_candidates = summarize_device_candidates(device_candidates)
        if message is not None:
            resolved_message = _redact_sensitive_text(message)
        elif self.query:
            resolved_message = "Device not found"
        else:
            resolved_message = "Device not found: no connected devices"
        self.message = resolved_message
        super().__init__(resolved_message)
        attach_recovery_metadata(
            self,
            error_code=ErrorCode.DEVICE_NOT_FOUND,
            retryable=retryable,
            recovery_hint=recovery_hint,
        )

    def __str__(self) -> str:
        return self.message


class AmbiguousDeviceError(ValueError):
    """ValueError subclass raised when a device query matches multiple connected devices."""

    def __init__(
        self,
        query: str = "",
        *,
        device_candidates: Sequence[Any] = (),
        message: str | None = None,
        retryable: bool | None = None,
        recovery_hint: str | None = None,
    ) -> None:
        self.query = str(query or "")
        self.device_candidates = summarize_device_candidates(device_candidates)
        count = len(self.device_candidates)
        if message is not None:
            resolved_message = message
        elif self.query:
            resolved_message = (
                f"Ambiguous device query {self.query!r}: matched {count} connected devices"
            )
        else:
            resolved_message = (
                f"Ambiguous device target: {count} connected devices; specify a device serial"
            )
        self.message = resolved_message
        super().__init__(resolved_message)
        attach_recovery_metadata(
            self,
            error_code=ErrorCode.AMBIGUOUS_DEVICE,
            retryable=retryable,
            recovery_hint=recovery_hint,
        )


def _redact_host_paths(text: str) -> str:
    """Replace POSIX, file://, and Windows absolute filesystem paths in text."""
    redacted = _FILE_URI_RE.sub(REDACTED_PATH_PLACEHOLDER, text)
    redacted = _WINDOWS_PATH_RE.sub(REDACTED_PATH_PLACEHOLDER, redacted)
    redacted = _POSIX_HOST_PATH_RE.sub(REDACTED_PATH_PLACEHOLDER, redacted)
    return redacted


def _redact_sensitive_text(text: str) -> str:
    """Strip host paths, tokens, credentials, and raw device hardware serials from text."""
    redacted = _redact_host_paths(text)
    redacted = _URL_CREDENTIALS_RE.sub(rf"\1{REDACTED_SECRET_PLACEHOLDER}@", redacted)
    redacted = _SENSITIVE_QUERY_PARAM_RE.sub(rf"\1{REDACTED_SECRET_PLACEHOLDER}", redacted)
    redacted = _BEARER_TOKEN_RE.sub(rf"\1{REDACTED_SECRET_PLACEHOLDER}", redacted)
    redacted = _BARE_JWT_RE.sub(REDACTED_SECRET_PLACEHOLDER, redacted)
    redacted = _IOS_UDID_RE.sub(REDACTED_SERIAL_PLACEHOLDER, redacted)
    redacted = _ANDROID_MDNS_SERIAL_RE.sub(REDACTED_SERIAL_PLACEHOLDER, redacted)
    redacted = _ANDROID_HARDWARE_SERIAL_RE.sub(REDACTED_SERIAL_PLACEHOLDER, redacted)
    return redacted


def format_subprocess_error(exc: OSError | subprocess.SubprocessError) -> str:
    """Format a subprocess/OS exception without leaking command arrays, host paths, or tokens."""
    if isinstance(exc, subprocess.TimeoutExpired) and exc.timeout is not None:
        return f"TimeoutExpired ({exc.timeout}s)"
    errno = getattr(exc, "errno", None)
    if isinstance(errno, int) and not isinstance(errno, bool):
        return f"{type(exc).__name__} (errno={errno})"
    return type(exc).__name__


def format_returncode_error(operation: str, returncode: int) -> str:
    """Format a non-zero subprocess exit without leaking raw stdout, stderr, paths, or serials."""
    op = str(operation).strip() or "command"
    return f"{op} failed (rc={int(returncode)})"


def format_safe_exception(
    exc: BaseException,
    *,
    allow_safe_message: bool = False,
) -> str:
    """Format an exception without leaking raw subprocess output, host paths, or internals.

    - Subprocess errors and generic OS errors (excluding ``PermissionError``) collapse to
      ``format_subprocess_error(exc)``.
    - ``sqlite3.Error`` collapses to its exception class name.
    - Known validation/permission/key errors (``ValueError``, ``PermissionError``, ``KeyError``)
      and exceptions with attached ``error_code`` metadata preserve their client-safe message
      with host paths redacted (falling back to the class name when empty).
    - Other unexpected exceptions collapse to their class name unless ``allow_safe_message`` is
      True (in which case ``sanitize_error_message(exc)`` is used).
    """
    if isinstance(exc, subprocess.SubprocessError):
        return format_subprocess_error(exc)
    if isinstance(exc, sqlite3.Error):
        return type(exc).__name__
    if isinstance(exc, PermissionError) and getattr(exc, "errno", None) is None:
        raw = str(exc).strip()
        return _redact_sensitive_text(raw) if raw else type(exc).__name__
    if isinstance(exc, (ValueError, KeyError)):
        raw = str(exc).strip()
        return _redact_sensitive_text(raw) if raw else type(exc).__name__
    has_attached_code = isinstance(getattr(exc, "error_code", None), str) and bool(
        str(getattr(exc, "error_code", "")).strip()
    )
    if has_attached_code:
        raw = str(exc).strip()
        return _redact_sensitive_text(raw) if raw else type(exc).__name__
    if isinstance(exc, OSError):
        return format_subprocess_error(exc)
    if allow_safe_message:
        return sanitize_error_message(exc)
    return type(exc).__name__


def sanitize_error_message(
    error_or_exc: BaseException | str,
    *,
    redact_internal: bool = False,
) -> str:
    """Return a client-safe error message with host filesystem paths redacted.

    - Always redacts ``sqlite3.Error`` and generic ``OSError`` (excluding
      ``PermissionError``, ``FileNotFoundError``, and ``TimeoutError``) to the
      exception class name.
    - When ``redact_internal`` is True (MCP boundary), untyped internal exceptions
      without attached ``error_code`` metadata are also collapsed to their class
      name while safe validation/permission/not-found/timeout/driver messages are
      preserved with host paths stripped.
    """
    if isinstance(error_or_exc, BaseException):
        exc = error_or_exc
        if isinstance(exc, sqlite3.Error):
            return type(exc).__name__
        if isinstance(exc, OSError) and not isinstance(
            exc, (PermissionError, FileNotFoundError, TimeoutError)
        ):
            return type(exc).__name__
        has_attached_code = isinstance(getattr(exc, "error_code", None), str) and bool(
            str(getattr(exc, "error_code", "")).strip()
        )
        is_client_safe = isinstance(
            exc, (KeyError, ValueError, PermissionError, FileNotFoundError, TimeoutError)
        )
        if redact_internal and not (is_client_safe or has_attached_code):
            return type(exc).__name__
        raw = str(exc).strip()
        if not raw:
            return type(exc).__name__
        return _redact_sensitive_text(raw)
    return _redact_sensitive_text(str(error_or_exc))


def _is_wda_unavailable_error(exc: BaseException) -> bool:
    """Return True if exc is WdaUnavailableError or a subclass without importing wda_proxy."""
    return any(cls.__name__ == "WdaUnavailableError" for cls in type(exc).__mro__)


def recovery_from_exception(
    exc: BaseException,
    *,
    default_error_code: str = ErrorCode.INTERNAL_ERROR,
    default_retryable_flag: bool | None = None,
    default_hint: str | None = None,
) -> dict[str, Any]:
    """Extract or infer structured recovery fields from an exception."""
    existing_code = getattr(exc, "error_code", None)
    existing_retryable = getattr(exc, "retryable", None)
    existing_hint = getattr(exc, "recovery_hint", None)
    if isinstance(existing_code, str) and existing_code.strip():
        return recovery_fields(
            existing_code.strip(),
            retryable=existing_retryable if isinstance(existing_retryable, bool) else None,
            recovery_hint=existing_hint if isinstance(existing_hint, str) else None,
        )
    if _is_wda_unavailable_error(exc):
        return recovery_fields(
            ErrorCode.DRIVER_WDA_UNAVAILABLE,
            retryable=True,
            recovery_hint=default_hint,
        )
    if isinstance(exc, PermissionError):
        return recovery_fields(
            ErrorCode.PERMISSION_DENIED,
            retryable=False,
            recovery_hint=default_hint,
        )
    if isinstance(exc, FileNotFoundError):
        return recovery_fields(
            ErrorCode.INVALID_ARGUMENT,
            retryable=False,
            recovery_hint=default_hint,
        )
    if isinstance(exc, ValueError):
        return recovery_fields(
            ErrorCode.INVALID_ARGUMENT,
            retryable=False,
            recovery_hint=default_hint,
        )
    if isinstance(exc, KeyError):
        return recovery_fields(
            ErrorCode.DEVICE_NOT_FOUND
            if "device" in str(exc).lower() or "serial" in str(exc).lower()
            else ErrorCode.INVALID_ARGUMENT,
            retryable=default_retryable_flag,
            recovery_hint=default_hint,
        )
    if isinstance(exc, TimeoutError):
        return recovery_fields(
            ErrorCode.WAIT_TIMEOUT,
            retryable=True,
            recovery_hint=default_hint,
        )
    if isinstance(exc, OSError):
        return recovery_fields(
            default_error_code,
            retryable=default_retryable_flag,
            recovery_hint=default_hint,
        )
    return recovery_fields(
        default_error_code,
        retryable=default_retryable_flag,
        recovery_hint=default_hint,
    )


def infer_error_code(payload: dict[str, Any], *, tool_name: str = "") -> str:
    """Infer a canonical error code from a legacy failure dictionary."""
    status = str(payload.get("status") or "").strip().lower()
    err_text = str(payload.get("error") or payload.get("reason") or "").strip().lower()

    if payload.get("flag_secure") is True or "flag_secure" in err_text:
        return ErrorCode.FLAG_SECURE_BLOCKED
    if payload.get("circuit_breaker_tripped") is True or status == "stalled":
        return ErrorCode.STALL_CIRCUIT_BREAKER
    if payload.get("supported") is False or status.startswith("unsupported"):
        return ErrorCode.UNSUPPORTED_OPERATION
    if payload.get("reached_end") is True:
        return ErrorCode.SCROLL_END_REACHED
    if payload.get("timed_out") is True or "timed out" in err_text:
        if tool_name == "wait_for_screen_settled" or "settled" in payload:
            return ErrorCode.SCREEN_SETTLE_TIMEOUT
        return ErrorCode.WAIT_TIMEOUT
    if "automation runner is not configured" in err_text:
        return ErrorCode.AUTOMATION_NOT_CONFIGURED
    if "near_text anchor not found" in err_text:
        return ErrorCode.ANCHOR_NOT_FOUND
    if "ocr" in err_text and "not found" in err_text:
        return ErrorCode.OCR_TARGET_NOT_FOUND
    if status == "not_found" or payload.get("found") is False:
        if tool_name in {"tap_ocr_text", "scroll_to_ocr_anchor"}:
            return ErrorCode.OCR_TARGET_NOT_FOUND
        if tool_name == "wait_for_element":
            return ErrorCode.WAIT_TIMEOUT
        return ErrorCode.ELEMENT_NOT_FOUND
    if "requires at least one" in err_text or "invalid" in err_text:
        return ErrorCode.INVALID_ARGUMENT
    if "failed_step" in payload or "failed_step_index" in payload:
        if tool_name == "batch_actions" or "failed_step" in payload:
            return ErrorCode.BATCH_STEP_FAILED
        return ErrorCode.WORKFLOW_STEP_FAILED
    return ErrorCode.DRIVER_ACTION_FAILED


def is_failure_payload(payload: dict[str, Any]) -> bool:
    """Return True if a response dictionary represents a failure or non-success outcome."""
    if payload.get("ok") is False:
        return True
    if payload.get("supported") is False:
        return True
    if payload.get("flag_secure") is True:
        return True
    if payload.get("timed_out") is True:
        return True
    if payload.get("found") is False:
        return True
    status = str(payload.get("status") or "").strip().lower()
    if status in {"error", "failed", "not_found", "hitl_required", "stalled"}:
        return True
    return status.startswith("unsupported")


def ensure_recovery_fields(
    payload: dict[str, Any],
    *,
    default_error_code: str | None = None,
    default_retryable_flag: bool | None = None,
    default_recovery_hint_text: str | None = None,
    tool_name: str = "",
) -> dict[str, Any]:
    """Return a copy of payload with canonical recovery fields filled in if missing."""
    has_code = isinstance(payload.get("error_code"), str) and bool(payload["error_code"].strip())
    has_retryable = isinstance(payload.get("retryable"), bool)
    has_hint = (
        isinstance(payload.get("recovery_hint"), str) and bool(payload["recovery_hint"].strip())
    )
    if has_code and has_retryable and has_hint:
        return payload

    out = dict(payload)
    code = (
        str(out["error_code"]).strip()
        if has_code
        else (default_error_code or infer_error_code(out, tool_name=tool_name))
    )
    fields = recovery_fields(
        code,
        retryable=out["retryable"] if has_retryable else default_retryable_flag,
        recovery_hint=(
            out["recovery_hint"]
            if has_hint
            else (
                default_recovery_hint_text
                or (
                    str(out["hint"]).strip()
                    if isinstance(out.get("hint"), str) and out["hint"].strip()
                    else None
                )
            )
        ),
    )
    out.setdefault("error_code", fields["error_code"])
    if not isinstance(out.get("retryable"), bool):
        out["retryable"] = fields["retryable"]
    if not (isinstance(out.get("recovery_hint"), str) and out["recovery_hint"].strip()):
        out["recovery_hint"] = fields["recovery_hint"]
    return out


def _sanitize_failure_strings(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of payload with top-level error/reason strings sanitized."""
    out = dict(payload)
    for key in ("error", "reason"):
        value = out.get(key)
        if isinstance(value, str):
            out[key] = sanitize_error_message(value)
    return out


def normalize_mcp_result(result: Any, *, tool_name: str = "") -> Any:
    """Light fallback normalizer for MCP tool results."""
    if not isinstance(result, dict):
        return result
    if not is_failure_payload(result):
        return result
    out = _sanitize_failure_strings(ensure_recovery_fields(result, tool_name=tool_name))
    raw_results = out.get("results")
    if isinstance(raw_results, list):
        sanitized_results: list[Any] = []
        for item in raw_results:
            if not isinstance(item, dict):
                sanitized_results.append(item)
                continue
            item_copy = _sanitize_failure_strings(item)
            nested = item_copy.get("result")
            if isinstance(nested, dict) and (
                is_failure_payload(nested)
                or any(isinstance(nested.get(k), str) for k in ("error", "reason"))
            ):
                item_copy["result"] = _sanitize_failure_strings(nested)
            sanitized_results.append(item_copy)
        out["results"] = sanitized_results
    return out


def summarize_ui_candidates(
    nodes: Sequence[Any],
    *,
    limit: int = DEFAULT_CANDIDATE_LIMIT,
) -> tuple[list[dict[str, Any]], int]:
    """Return bounded visible UI candidate summaries and total candidate count."""
    candidates: list[dict[str, Any]] = []
    total = 0
    for node in nodes:
        text = str(getattr(node, "text", "") or "").strip()
        desc = str(getattr(node, "desc", "") or "").strip()
        resource_id = str(getattr(node, "resource_id", "") or "").strip()
        if not (text or desc or resource_id):
            continue
        total += 1
        if len(candidates) >= limit:
            continue
        item: dict[str, Any] = {}
        ref = str(getattr(node, "ref", "") or "").strip()
        if ref:
            item["ref"] = ref
        if text:
            item["text"] = text[:80]
        if desc:
            item["desc"] = desc[:80]
        if resource_id:
            item["resource_id"] = resource_id[:80]
        bounds = str(getattr(node, "bounds", "") or "").strip()
        if bounds:
            item["bounds"] = bounds
        clickable = getattr(node, "clickable", None)
        if isinstance(clickable, bool):
            item["clickable"] = clickable
        candidates.append(item)
    return candidates, total


def summarize_ocr_candidates(
    boxes: Sequence[Any],
    *,
    limit: int = DEFAULT_CANDIDATE_LIMIT,
) -> tuple[list[dict[str, Any]], int]:
    """Return bounded visible OCR candidate summaries and total candidate count."""
    candidates: list[dict[str, Any]] = []
    total = 0
    for box in boxes:
        if isinstance(box, dict):
            text = str(box.get("text") or "").strip()
            confidence = box.get("confidence")
            center = box.get("center_pct")
        else:
            text = str(getattr(box, "text", "") or "").strip()
            confidence = getattr(box, "confidence", None)
            center = getattr(box, "center_pct", None)
        if not text:
            continue
        total += 1
        if len(candidates) >= limit:
            continue
        item: dict[str, Any] = {"text": text[:80]}
        if isinstance(confidence, (int, float)):
            item["confidence"] = round(float(confidence), 3)
        if isinstance(center, (list, tuple)) and len(center) >= 2:
            item["center_pct"] = [round(float(center[0]), 2), round(float(center[1]), 2)]
        candidates.append(item)
    return candidates, total
