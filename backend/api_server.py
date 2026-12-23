"""FastAPI + WebSocket API & Dashboard server (default port 8801+)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field, field_validator
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.automations import AutomationRunner
from backend.core.action_history_store import (
    ActionHistoryStore,
    action_caller_scope,
    resolve_action_history_db_path,
    should_enable_action_history_disk,
)
from backend.core.action_pulse_store import (
    ActionPulseStore,
    resolve_action_pulse_db_path,
)
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.base import PNG_MAGIC
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.fleet import enrich_ios_wda_capabilities
from backend.core.runtime import autoconnect_wifi_adb_targets, create_fleet_runtime
from backend.core.security import (
    MAX_SERIALS_PER_REQUEST,
    generate_api_token,
    validate_keycode,
    validate_safe_filename,
    validate_serial,
    validate_serials,
    validate_url,
    validate_xpath,
    verify_bearer_token,
)
from backend.wda_proxy import (
    WdaProxyClient,
    WdaProxyRegistry,
    WdaUnavailableError,
    create_wda_router,
)

logger = logging.getLogger("devicelab.api")

_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
_API_HANDLER_ATTR = "_devicelab_api_handler"
_POLLING_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/api/automations",
        "/api/automations/events",
        "/api/devices",
        "/api/jobs",
        "/api/health",
        "/api/action-history",
        "/api/dogfood/status",
    }
)
_POLLING_REGEX_PATHS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/api/devices/[^/]+/screenshot$"),
    re.compile(r"^/api/devices/[^/]+/inspect$"),
    re.compile(r"^/api/devices/[^/]+/wda/status$"),
)


class PollingAccessLogFilter(logging.Filter):
    """Suppress routine 2xx/3xx polling GET access logs unless opted out."""

    def filter(self, record: logging.LogRecord) -> bool:
        opt_out = os.environ.get("DEVICELAB_ACCESS_LOG_POLLING", "").strip().lower()
        if opt_out in {"1", "true", "yes", "on"}:
            return True

        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True

        _, method, full_path, _, status_code = args
        if not isinstance(method, str) or method.upper() != "GET":
            return True
        if not isinstance(full_path, str):
            return True
        if isinstance(status_code, bool):
            return True
        try:
            code = int(status_code)
        except (TypeError, ValueError):
            return True

        if not (200 <= code <= 399):
            return True

        path = urlsplit(full_path).path
        if path in _POLLING_EXACT_PATHS:
            return False
        return not any(pattern.fullmatch(path) for pattern in _POLLING_REGEX_PATHS)


def _ensure_timestamped_formatter(handler: logging.Handler) -> None:
    """Idempotently prepend %(asctime)s with an ISO-like datefmt to a handler formatter."""
    formatter = handler.formatter
    if formatter is None:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s: %(message)s", datefmt=_LOG_DATEFMT)
        )
        return
    if formatter.usesTime():
        return
    style = getattr(formatter, "_style", None)
    current_fmt = getattr(formatter, "_fmt", None) or getattr(style, "_fmt", None)
    if (
        isinstance(style, logging.PercentStyle)
        and isinstance(current_fmt, str)
        and "%(asctime)" not in current_fmt
    ):
        new_fmt = f"%(asctime)s {current_fmt}"
        formatter._fmt = new_fmt
        style._fmt = new_fmt
        if not formatter.datefmt:
            formatter.datefmt = _LOG_DATEFMT


def configure_api_logging() -> None:
    """Idempotently configure uvicorn access filtering, log timestamps, and devicelab.api output."""
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, PollingAccessLogFilter) for f in access_logger.filters):
        access_logger.addFilter(PollingAccessLogFilter())

    for logger_name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        for handler in logging.getLogger(logger_name).handlers:
            _ensure_timestamped_formatter(handler)

    api_logger = logging.getLogger("devicelab.api")
    if api_logger.level == logging.NOTSET or api_logger.level > logging.INFO:
        api_logger.setLevel(logging.INFO)
    api_logger.propagate = True
    if not any(getattr(h, _API_HANDLER_ATTR, False) for h in api_logger.handlers):
        api_handler = logging.StreamHandler()
        api_handler.setLevel(logging.INFO)
        api_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s [%(name)s] %(message)s",
                datefmt=_LOG_DATEFMT,
            )
        )
        setattr(api_handler, _API_HANDLER_ATTR, True)
        api_logger.addHandler(api_handler)
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
PREVIEW_CACHE_TTL_SEC = 0.8
DEFAULT_SCREENSHOT_CONCURRENCY = 4
MIN_SCREENSHOT_CONCURRENCY = 1
MAX_SCREENSHOT_CONCURRENCY = 12
_SCREENSHOT_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


def get_screenshot_concurrency() -> int:
    """Return cross-device max concurrent screenshot captures (default 4, clamped 1..12)."""
    raw = os.environ.get("DEVICELAB_SCREENSHOT_CONCURRENCY", "").strip()
    if not raw:
        return DEFAULT_SCREENSHOT_CONCURRENCY
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_SCREENSHOT_CONCURRENCY
    return max(MIN_SCREENSHOT_CONCURRENCY, min(MAX_SCREENSHOT_CONCURRENCY, parsed))


def get_screenshot_semaphore() -> asyncio.Semaphore:
    """Return the loop-bound global Semaphore guarding cross-device screenshot captures."""
    loop = asyncio.get_running_loop()
    limit = get_screenshot_concurrency()
    cached = _SCREENSHOT_SEMAPHORES.get(loop)
    if cached is None or cached[0] != limit:
        sem = asyncio.Semaphore(limit)
        _SCREENSHOT_SEMAPHORES[loop] = (limit, sem)
        return sem
    return cached[1]


class NoCacheStaticFiles(StaticFiles):
    """StaticFiles subclass that enforces Cache-Control: no-cache while preserving ETag."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response
PREVIEW_CACHE_MAX_ENTRIES = 64
PREVIEW_CACHE_MAX_BYTES = 16 * 1024 * 1024
PLATFORM_CACHE_TTL_SEC = 30.0
PLATFORM_CACHE_MAX_ENTRIES = 64


_DEFAULT_CSP_BASE_DIRECTIVES = (
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' blob: data:",
    "connect-src 'self' ws: wss:",
)
_DEFAULT_CSP_TRAILING_DIRECTIVES = (
    "object-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
)


def _extract_embed_frame_origin(raw_url: str) -> str | None:
    """Extract a normalized http(s) origin from DEVICELAB_SCRCPY_EMBED_BASE_URL."""
    raw = raw_url.strip()
    if (
        not raw
        or any(ch in raw for ch in (";", ",", "\r", "\n"))
        or any(ch.isspace() for ch in raw)
    ):
        return None
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if scheme not in {"http", "https"} or not host:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host_part = f"[{host}]" if ":" in host else host
    if port is not None:
        return f"{scheme}://{host_part}:{port}"
    return f"{scheme}://{host_part}"


def build_default_csp(scrcpy_embed_base_url: str | None = None) -> str:
    """Build the hardened default Content-Security-Policy header value."""
    raw_embed = (
        os.environ.get("DEVICELAB_SCRCPY_EMBED_BASE_URL", "")
        if scrcpy_embed_base_url is None
        else scrcpy_embed_base_url
    )
    embed_origin = _extract_embed_frame_origin(raw_embed)
    frame_source = embed_origin if embed_origin is not None else "https:"
    return "; ".join(
        (
            *_DEFAULT_CSP_BASE_DIRECTIVES,
            f"frame-src 'self' {frame_source}",
            *_DEFAULT_CSP_TRAILING_DIRECTIVES,
        )
    )


_WDA_HUMAN_ACTION_RE = re.compile(r"^/api/devices/([^/]+)/wda/(tap|swipe|home|keys)$")


class ActionCallerMiddleware:
    """Pure ASGI middleware tagging REST API requests with caller='api'."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith("/api/"):
            with action_caller_scope("api"):
                await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


class WdaHumanInteractionMiddleware:
    """Pure ASGI middleware recording human activity on WDA Live Touch routes."""

    def __init__(self, app: ASGIApp, fleet: Any) -> None:
        self.app = app
        self._fleet = fleet

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("method") == "POST":
            match = _WDA_HUMAN_ACTION_RE.match(scope.get("path", ""))
            if match is not None:
                with suppress(ValueError):
                    self._fleet.record_human_interaction(validate_serial(match.group(1)))
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware attaching defensive HTTP security headers to all HTTP responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Content-Security-Policy", build_default_csp())
                headers.setdefault("X-Content-Type-Options", "nosniff")
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


def encode_preview_image(
    raw_png: bytes,
    *,
    max_edge: int = 480,
    fmt: Literal["webp", "jpeg", "png"] = "webp",
    quality: int = 75,
) -> tuple[bytes, str]:
    """Resize and encode a raw device PNG into a lightweight WebP/JPEG/PNG preview."""
    if fmt == "png" and max_edge == 0:
        return raw_png, "image/png"

    with Image.open(io.BytesIO(raw_png)) as img:
        if max_edge > 0 and max(img.width, img.height) > max_edge:
            scale = max_edge / float(max(img.width, img.height))
            new_size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
            img = img.resize(new_size, Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        if fmt == "webp":
            img.convert("RGB").save(buf, format="WEBP", quality=quality, method=4)
            return buf.getvalue(), "image/webp"
        if fmt == "jpeg":
            img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), "image/jpeg"
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), "image/png"


def compute_preview_etag(encoded: bytes) -> str:
    """Compute a fast quoted ETag for encoded preview image bytes."""
    digest = hashlib.blake2b(encoded, digest_size=16).hexdigest()
    return f'"{digest}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Return True if an If-None-Match header matches the given quoted ETag."""
    if not if_none_match:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    for candidate in raw.split(","):
        token = candidate.strip()
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == etag:
            return True
    return False


def _encode_preview_with_etag(
    raw_png: bytes,
    *,
    max_edge: int = 480,
    fmt: Literal["webp", "jpeg", "png"] = "webp",
    quality: int = 75,
) -> tuple[bytes, str, str]:
    encoded, media_type = encode_preview_image(
        raw_png, max_edge=max_edge, fmt=fmt, quality=quality
    )
    return encoded, media_type, compute_preview_etag(encoded)


def _decode_and_encode_preview_b64(
    screenshot_b64: str,
    *,
    max_edge: int = 480,
    fmt: Literal["webp", "jpeg", "png"] = "webp",
) -> tuple[bytes, str, str]:
    raw_png = base64.b64decode(screenshot_b64)
    return _encode_preview_with_etag(raw_png, max_edge=max_edge, fmt=fmt)


def _read_index_html(index_path: Path) -> str | None:
    if not index_path.exists():
        return None
    return index_path.read_text(encoding="utf-8")


_AUDIT_BUNDLE_SERVER_PATH_KEYS: frozenset[str] = frozenset(
    {"bundle_dir", "json_path", "markdown_path", "archive_path"}
)


def _sanitize_bundle_for_http(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of an audit bundle dict with server filesystem paths removed."""
    return {
        key: value
        for key, value in bundle.items()
        if key not in _AUDIT_BUNDLE_SERVER_PATH_KEYS
    }


def _resolve_existing_bundle_path(output_root: Path, *parts: str) -> Path | None:
    try:
        root = output_root.resolve()
        target = root.joinpath(*parts).resolve()
    except (OSError, RuntimeError):
        return None
    if root not in target.parents or not target.is_file():
        return None
    return target


_DOGFOOD_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DOGFOOD_ALLOWED_FILES = frozenset({"recording.mp4", "meta.json", "action_history.json"})
_DOGFOOD_JSON_FILES = frozenset({"meta.json", "action_history.json"})
_DOGFOOD_MAX_JSON_BYTES = 16 * 1024 * 1024
_MAX_SANITIZE_DEPTH = 32
_DOGFOOD_MEDIA_TYPES: dict[str, str] = {
    "recording.mp4": "video/mp4",
    "meta.json": "application/json",
    "action_history.json": "application/json",
}
_DOGFOOD_STRIP_KEYS = frozenset(
    {
        "serial",
        "pid",
        "output_dir",
        "recording_path",
        "action_history_path",
        "meta_path",
        "base_url",
    }
)
_USER_HOME_ABS_RE = re.compile(r"/Users/[^/\s\"']+")


def _mask_dogfood_serial(value: Any) -> str:
    clean = str(value or "").strip()
    if len(clean) >= 4:
        return f"...{clean[-4:]}"
    return "..."


def _sanitize_dogfood_value(value: Any, _depth: int = 0) -> Any:
    if isinstance(value, str):
        return _USER_HOME_ABS_RE.sub("~", value)
    if isinstance(value, list):
        if _depth >= _MAX_SANITIZE_DEPTH:
            return "<max_depth>"
        return [_sanitize_dogfood_value(item, _depth + 1) for item in value]
    if isinstance(value, dict):
        if _depth >= _MAX_SANITIZE_DEPTH:
            return "<max_depth>"
        has_masked = "serial_masked" in value
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in _DOGFOOD_STRIP_KEYS:
                if k == "serial" and not has_masked:
                    out["serial_masked"] = _mask_dogfood_serial(v)
                continue
            out[k] = _sanitize_dogfood_value(v, _depth + 1)
        return out
    return value


def _is_pid_alive_safe(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_json_file_safe(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        if path.stat().st_size > _DOGFOOD_MAX_JSON_BYTES:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return raw if isinstance(raw, dict) else None


def _read_dogfood_json_for_download(path: Path) -> tuple[dict[str, Any] | None, int | None]:
    """Read and sanitize a dogfood JSON file for HTTP download, never falling back to raw bytes."""
    try:
        if not path.is_file():
            return None, 404
        if path.stat().st_size > _DOGFOOD_MAX_JSON_BYTES:
            return None, 413
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, RuntimeError):
        return None, 404
    except (ValueError, RecursionError):
        return None, 422
    if not isinstance(raw, dict):
        return None, 422
    sanitized = _sanitize_dogfood_value(raw)
    return (sanitized if isinstance(sanitized, dict) else None), None


def _build_dogfood_status_sync(
    dogfood_root: Path,
    *,
    limit: int,
    action_history_store: ActionHistoryStore,
) -> dict[str, Any]:
    capture_state = "idle"
    active_info: dict[str, Any] | None = None
    progress_info: dict[str, Any] | None = None

    state_file = _resolve_existing_bundle_path(dogfood_root, ".active_capture.json")
    raw_state = _read_json_file_safe(state_file)
    if raw_state is not None:
        capture_state = "recording" if _is_pid_alive_safe(raw_state.get("pid")) else "stale"
        raw_serial = str(raw_state.get("serial") or "").strip()
        serial_masked = str(
            raw_state.get("serial_masked") or _mask_dogfood_serial(raw_serial)
        )
        raw_before_seq = raw_state.get("before_seq")
        before_seq = (
            int(raw_before_seq)
            if isinstance(raw_before_seq, int) and not isinstance(raw_before_seq, bool)
            else None
        )
        active_info = {
            "task": _sanitize_dogfood_value(str(raw_state.get("task") or "")),
            "platform": str(raw_state.get("platform") or ""),
            "device_name": _sanitize_dogfood_value(str(raw_state.get("device_name") or "")),
            "serial_masked": serial_masked,
            "started_at": raw_state.get("started_at"),
            "max_seconds": raw_state.get("max_seconds"),
            "before_seq": before_seq,
        }
        if before_seq is not None and action_history_store.enabled:
            try:
                hist = action_history_store.list_actions(
                    serial=raw_serial or None,
                    since_seq=max(0, before_seq),
                    limit=200,
                    order="asc",
                )
                raw_items = hist.get("items") if isinstance(hist, dict) else []
                items_list = [it for it in raw_items if isinstance(it, dict)]
                failed_count = sum(1 for it in items_list if it.get("ok") is False)
                latest_items = [
                    _sanitize_dogfood_value(it) for it in reversed(items_list[-5:])
                ]
                progress_info = {
                    "count": len(items_list),
                    "failed_count": failed_count,
                    "latest_items": latest_items,
                }
            except Exception:
                progress_info = None

    recent_bundles: list[dict[str, Any]] = []
    if dogfood_root.exists() and dogfood_root.is_dir():
        candidates: list[Path] = []
        with suppress(OSError, RuntimeError):
            root_resolved = dogfood_root.resolve()
            for entry in dogfood_root.iterdir():
                if entry.name.startswith(".") or not _DOGFOOD_BUNDLE_ID_RE.fullmatch(entry.name):
                    continue
                try:
                    resolved = entry.resolve()
                except (OSError, RuntimeError):
                    continue
                if root_resolved not in resolved.parents or not resolved.is_dir():
                    continue
                candidates.append(entry)
        candidates.sort(key=lambda p: p.name, reverse=True)
        for entry in candidates[:limit]:
            b_id = entry.name
            meta_path = _resolve_existing_bundle_path(dogfood_root, b_id, "meta.json")
            hist_path = _resolve_existing_bundle_path(dogfood_root, b_id, "action_history.json")
            mp4_path = _resolve_existing_bundle_path(dogfood_root, b_id, "recording.mp4")
            meta_raw = _read_json_file_safe(meta_path)
            meta = _sanitize_dogfood_value(meta_raw) if meta_raw is not None else {}
            video_bytes = meta.get("video_bytes")
            if video_bytes is None and mp4_path is not None:
                with suppress(OSError):
                    video_bytes = mp4_path.stat().st_size
            recent_bundles.append(
                {
                    "bundle_id": b_id,
                    "task": meta.get("task") or b_id,
                    "platform": meta.get("platform"),
                    "device_name": meta.get("device_name"),
                    "serial_masked": meta.get("serial_masked"),
                    "started_at": meta.get("started_at"),
                    "ended_at": meta.get("ended_at"),
                    "video_bytes": video_bytes,
                    "video_duration_sec": meta.get("video_duration_sec"),
                    "action_history_count": meta.get("action_history_count"),
                    "action_history_failed_count": meta.get("action_history_failed_count"),
                    "recording_started_at_epoch": meta.get("recording_started_at_epoch"),
                    "recording_started_at_source": meta.get("recording_started_at_source"),
                    "has_mp4": mp4_path is not None,
                    "has_meta": meta_raw is not None,
                    "has_action_history": hist_path is not None,
                }
            )

    return {
        "state": capture_state,
        "active": active_info,
        "progress": progress_info,
        "recent_bundles": recent_bundles,
    }


class QaSyncRequest(BaseModel):
    url: str = "http://localhost:3000/checkout"
    serials: list[str] | None = Field(default=None, max_length=MAX_SERIALS_PER_REQUEST)
    clear_cache: bool = False
    include_screenshot: bool = False


class VisualQaRequest(BaseModel):
    url: str = "http://localhost:3000/checkout"
    serials: list[str] | None = Field(default=None, max_length=MAX_SERIALS_PER_REQUEST)


class AuditBundleRequest(BaseModel):
    url: str = "http://localhost:3000/checkout"
    scope: Literal["issues", "all"] = "issues"
    sheet_mode: Literal["single", "per_device"] = "single"
    serials: list[str] | None = Field(default=None, max_length=MAX_SERIALS_PER_REQUEST)


class FleetDispatchRequest(BaseModel):
    instruction: str = Field(min_length=1)
    assignments: dict[str, str] | None = None
    target_url: str = "http://localhost:3000/checkout"
    wait: bool = False


class TouchRequest(BaseModel):
    x_pct: float = Field(ge=0.0, le=100.0)
    y_pct: float = Field(ge=0.0, le=100.0)


class SwipeRequest(BaseModel):
    x1_pct: float = Field(ge=0.0, le=100.0)
    y1_pct: float = Field(ge=0.0, le=100.0)
    x2_pct: float = Field(ge=0.0, le=100.0)
    y2_pct: float = Field(ge=0.0, le=100.0)
    duration_ms: int = Field(default=250, ge=50, le=3000)


class KeyeventRequest(BaseModel):
    keycode: str | int


class InputTextRequest(BaseModel):
    text: str
    clear_first: bool = False


class ScrollRequest(BaseModel):
    percent: int = Field(ge=0, le=100)


class SoftKeyboardRequest(BaseModel):
    visible: bool | None = None


class EnableWifiAdbRequest(BaseModel):
    host: str | None = None
    port: int = Field(default=5555, ge=1, le=65535)


class DeviceActionRequest(BaseModel):
    action: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class VbusCycleRequest(BaseModel):
    delay_sec: int = Field(default=3, ge=3, le=10)


class ChargeLimitRequest(BaseModel):
    enabled: bool


class CockpitFocusRequest(BaseModel):
    action: Literal["live_touch", "close_live_touch", "select", "mode", "layout"] = "live_touch"
    serial: str | None = None
    slot: int | None = Field(default=None, ge=1, le=9)
    mode: Literal["overview", "qa", "fleet"] | None = None
    layout: Literal["fit-all", "grid-2x2", "row-scroll"] | None = None

    @field_validator("slot", mode="before")
    @classmethod
    def _reject_bool_slot(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("slot must be an integer between 1 and 9, not a boolean")
        return value


class NotificationWaitRequest(BaseModel):
    package: str | None = None
    query: str | None = None
    regex: str | None = None
    otp_only: bool = False
    timeout_s: float = Field(default=10.0, ge=0.1, le=60.0)
    poll_interval_s: float = Field(default=0.5, ge=0.05, le=5.0)

    @field_validator("otp_only", mode="before")
    @classmethod
    def _validate_otp_only(cls, value: Any) -> Any:
        if not isinstance(value, bool):
            raise ValueError("otp_only must be a boolean")
        return value

    @field_validator("timeout_s", "poll_interval_s", mode="before")
    @classmethod
    def _reject_bool_floats(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("timing parameter must be a number, not a boolean")
        return value


class NativeWorkflowRequest(BaseModel):
    steps: list[dict[str, Any]]
    hitl_on_failure: bool = True
    workflow_name: str | None = None

    @field_validator("hitl_on_failure", mode="before")
    @classmethod
    def _validate_hitl_on_failure(cls, value: Any) -> Any:
        if not isinstance(value, bool):
            raise ValueError("hitl_on_failure must be a boolean")
        return value


class AutomationToggleRequest(BaseModel):
    enabled: bool


async def _execute_device_route(
    serial: str,
    operation: Callable[[str], Awaitable[dict[str, Any]]],
    *,
    error_status_map: Mapping[type[Exception], int],
    invalidate_cache: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Validate serial, run a device/hardware operation, and map configured errors."""
    try:
        clean = validate_serial(serial)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    handled_errors = tuple(error_status_map)
    try:
        res = await operation(clean)
    except handled_errors as exc:
        for exc_type, status_code in error_status_map.items():
            if isinstance(exc, exc_type):
                raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        raise  # pragma: no cover

    if invalidate_cache is not None:
        invalidate_cache(clean)
    return res


def _is_ios_device(dev: Any) -> bool:
    platform = str(getattr(dev, "platform", "") or "").lower()
    if platform == "ios":
        return True
    os_name = str(getattr(dev, "os", "") or "").lower()
    if "ios" in os_name or "ipados" in os_name:
        return True
    return str(getattr(dev, "protocol", "") or "").lower() == "webkit inspector"


def create_app(
    *,
    driver_mode: str | None = None,
    api_token: str | None = None,
    output_dir: Path | str = "audit_output",
    wda_client: WdaProxyClient | None = None,
    wda_registry: WdaProxyRegistry | None = None,
) -> FastAPI:
    """Create configured DeviceLab FastAPI application."""
    runtime = create_fleet_runtime(
        driver_mode=driver_mode,
        output_dir=output_dir,
        wda_registry=wda_registry,
    )
    wda_ios_routing = runtime.driver_mode in {"ios", "hybrid"} or (
        runtime.driver_mode == "mock"
        and (wda_client is not None or wda_registry is not None)
    )
    reg = runtime.wda_registry

    def _resolve_wda(serial: str) -> WdaProxyClient:
        if wda_client is not None:
            return wda_client
        return reg.resolve(serial)
    token_status = (
        "configured"
        if api_token or os.environ.get("DEVICELAB_API_TOKEN", "").strip()
        else "ephemeral"
    )
    token = api_token or generate_api_token()
    configure_api_logging()
    logger.info("DeviceLab API ready (driver=%s, token=%s)", runtime.driver_mode, token_status)

    runtime.fleet.configure_action_pulse(mode="direct")
    env_pulse_db = os.environ.get("DEVICELAB_ACTION_PULSE_DB_PATH", "").strip()
    env_state_path = os.environ.get("DEVICELAB_AUTOMATION_STATE_PATH", "").strip()
    if env_state_path:
        automation_state_path = Path(env_state_path)
    else:
        output_root = getattr(runtime.bundle_gen, "output_root", output_dir)
        automation_state_path = Path(output_root) / "automations_state.json"

    action_pulse_store: ActionPulseStore | None = None
    if env_pulse_db or runtime.driver_mode != "mock":
        action_pulse_store = ActionPulseStore(
            resolve_action_pulse_db_path(default_dir=automation_state_path.parent)
        )
    history_enabled = should_enable_action_history_disk(driver_mode=runtime.driver_mode)
    action_history_store = ActionHistoryStore(
        resolve_action_history_db_path(default_dir=automation_state_path.parent),
        enabled=history_enabled,
    )
    runtime.fleet.configure_action_history(enabled=history_enabled, store=action_history_store)

    async def _action_pulse_relay_loop(store: ActionPulseStore) -> None:
        last_seq = await asyncio.to_thread(store.latest_seq)
        while True:
            await asyncio.sleep(0.15)
            try:
                pulses, last_seq = await asyncio.to_thread(
                    store.fetch_since, last_seq, limit=50, max_age_sec=5.0
                )
                for ev in pulses:
                    await runtime.fleet.broadcast("action_pulse", ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Action pulse relay iteration skipped: %s", exc)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        configure_api_logging()
        wifi_task: asyncio.Task[list[str]] | None = None
        pulse_task: asyncio.Task[None] | None = None
        if runtime.driver_mode in {"android", "hybrid"}:
            wifi_task = asyncio.create_task(autoconnect_wifi_adb_targets(runtime))
        automation_runner.start()
        if action_pulse_store is not None:
            pulse_task = asyncio.create_task(_action_pulse_relay_loop(action_pulse_store))
        try:
            yield
        finally:
            if pulse_task is not None and not pulse_task.done():
                pulse_task.cancel()
                with suppress(asyncio.CancelledError):
                    await pulse_task
            await automation_runner.stop()
            if wifi_task is not None and not wifi_task.done():
                wifi_task.cancel()
                with suppress(asyncio.CancelledError):
                    await wifi_task
            await reg.aclose()

    app = FastAPI(title="DeviceLab API", version="0.1.0", lifespan=_lifespan)
    app.add_middleware(WdaHumanInteractionMiddleware, fleet=runtime.fleet)
    app.add_middleware(ActionCallerMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.state.runtime = runtime
    app.state.api_token = token
    app.state.wda_client = wda_client
    app.state.wda_registry = reg
    app.state.action_pulse_store = action_pulse_store
    app.state.action_history_store = action_history_store
    preview_cache: OrderedDict[tuple[str, int, str], tuple[float, bytes, str, str]] = OrderedDict()
    preview_cache_bytes = 0
    preview_locks: dict[str, asyncio.Lock] = {}
    preview_lock_waiters: dict[str, int] = {}
    platform_cache: OrderedDict[str, tuple[float, bool]] = OrderedDict()
    app.state.preview_cache = preview_cache
    app.state.preview_locks = preview_locks
    app.state.platform_cache = platform_cache
    automation_runner = AutomationRunner(
        runtime=runtime,
        preview_cache=preview_cache,
        preview_cache_ttl_fn=lambda: PREVIEW_CACHE_TTL_SEC,
        is_ios_fn=_is_ios_device,
        wda_resolver=_resolve_wda,
        state_path=automation_state_path,
    )
    app.state.automation_runner = automation_runner

    def _prune_expired_platform_cache(now: float) -> None:
        ttl = PLATFORM_CACHE_TTL_SEC
        expired_serials = [s for s, (ts, _) in platform_cache.items() if now - ts >= ttl]
        for s in expired_serials:
            platform_cache.pop(s, None)

    def _get_cached_is_ios(serial: str) -> bool | None:
        entry = platform_cache.get(serial)
        if entry is None:
            return None
        ts, is_ios = entry
        if time.monotonic() - ts < PLATFORM_CACHE_TTL_SEC:
            platform_cache.move_to_end(serial)
            return is_ios
        platform_cache.pop(serial, None)
        return None

    def _put_platform_cache(serial: str, is_ios: bool) -> None:
        now = time.monotonic()
        _prune_expired_platform_cache(now)
        platform_cache.pop(serial, None)
        if PLATFORM_CACHE_TTL_SEC <= 0 or PLATFORM_CACHE_MAX_ENTRIES <= 0:
            return
        while platform_cache and len(platform_cache) >= PLATFORM_CACHE_MAX_ENTRIES:
            platform_cache.popitem(last=False)
        platform_cache[serial] = (now, is_ios)

    def _evict_platform_cache(serial: str) -> None:
        platform_cache.pop(serial, None)

    async def _is_ios_for_wda_routing(clean: str) -> bool:
        cached = _get_cached_is_ios(clean)
        if cached is not None:
            return cached
        dev = await runtime.fleet.get_device(clean)
        is_ios = _is_ios_device(dev)
        _put_platform_cache(clean, is_ios)
        return is_ios

    async def _run_wda_or_fleet(
        clean: str,
        *,
        wda_call: Callable[[WdaProxyClient], Awaitable[dict[str, Any]]],
        fleet_call: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        if wda_ios_routing and await _is_ios_for_wda_routing(clean):
            try:
                res = await wda_call(_resolve_wda(clean))
            except WdaUnavailableError:
                _evict_platform_cache(clean)
                raise
            return {"serial": clean, **res}
        try:
            return await fleet_call(clean)
        except KeyError:
            _evict_platform_cache(clean)
            raise

    def _evict_preview_key(key: tuple[str, int, str]) -> None:
        nonlocal preview_cache_bytes
        entry = preview_cache.pop(key, None)
        if entry is not None:
            preview_cache_bytes = max(0, preview_cache_bytes - len(entry[1]))

    def _build_preview_response(
        content: bytes,
        media_type: str,
        etag: str,
        *,
        if_none_match: str | None,
        allow_not_modified: bool,
    ) -> Response:
        headers = {"Cache-Control": "no-store", "ETag": etag}
        if allow_not_modified and _etag_matches(if_none_match, etag):
            return Response(status_code=304, headers=headers)
        return Response(content=content, media_type=media_type, headers=headers)

    def _get_cached_preview_response(
        cache_key: tuple[str, int, str],
        *,
        fresh: bool,
        if_none_match: str | None,
    ) -> Response | None:
        if fresh or cache_key not in preview_cache:
            return None
        ts, cached_bytes, cached_mime, cached_etag = preview_cache[cache_key]
        if time.monotonic() - ts < PREVIEW_CACHE_TTL_SEC:
            preview_cache.move_to_end(cache_key)
            return _build_preview_response(
                cached_bytes,
                cached_mime,
                cached_etag,
                if_none_match=if_none_match,
                allow_not_modified=True,
            )
        _evict_preview_key(cache_key)
        return None

    def _prune_expired_preview_cache(now: float) -> None:
        ttl = PREVIEW_CACHE_TTL_SEC
        expired_keys = [k for k, v in preview_cache.items() if now - v[0] >= ttl]
        for key in expired_keys:
            _evict_preview_key(key)

    def _put_preview_cache(
        cache_key: tuple[str, int, str],
        encoded: bytes,
        media_type: str,
        etag: str,
    ) -> None:
        nonlocal preview_cache_bytes
        ts = time.monotonic()
        _prune_expired_preview_cache(ts)
        _evict_preview_key(cache_key)
        max_entries = PREVIEW_CACHE_MAX_ENTRIES
        max_bytes = PREVIEW_CACHE_MAX_BYTES
        entry_bytes = len(encoded)
        if (
            PREVIEW_CACHE_TTL_SEC <= 0
            or max_entries <= 0
            or max_bytes <= 0
            or entry_bytes > max_bytes
        ):
            return
        while preview_cache and (
            len(preview_cache) >= max_entries
            or preview_cache_bytes + entry_bytes > max_bytes
        ):
            _, evicted = preview_cache.popitem(last=False)
            preview_cache_bytes = max(0, preview_cache_bytes - len(evicted[1]))
        preview_cache[cache_key] = (ts, encoded, media_type, etag)
        preview_cache_bytes += entry_bytes

    def _invalidate_preview_cache(serial: str) -> None:
        for key in [k for k in preview_cache if k[0] == serial]:
            _evict_preview_key(key)

    def _evict_disconnected_preview_state(serial: str) -> None:
        _invalidate_preview_cache(serial)
        lock = preview_locks.get(serial)
        if (
            lock is not None
            and not lock.locked()
            and preview_lock_waiters.get(serial, 0) == 0
        ):
            preview_locks.pop(serial, None)

    @asynccontextmanager
    async def _preview_lock(serial: str) -> AsyncIterator[None]:
        lock = preview_locks.setdefault(serial, asyncio.Lock())
        preview_lock_waiters[serial] = preview_lock_waiters.get(serial, 0) + 1
        disconnected = False
        try:
            async with lock:
                try:
                    yield
                except KeyError:
                    disconnected = True
                    _invalidate_preview_cache(serial)
                    raise
        finally:
            remaining = preview_lock_waiters.get(serial, 1) - 1
            if remaining <= 0:
                preview_lock_waiters.pop(serial, None)
            else:
                preview_lock_waiters[serial] = remaining
            if (
                disconnected
                and not lock.locked()
                and preview_lock_waiters.get(serial, 0) == 0
                and preview_locks.get(serial) is lock
            ):
                preview_locks.pop(serial, None)

    if FRONTEND_DIR.exists():
        app.mount("/static", NoCacheStaticFiles(directory=str(FRONTEND_DIR)), name="static")
        icons_dir = FRONTEND_DIR / "icons"
        if icons_dir.is_dir():
            app.mount("/icons", StaticFiles(directory=str(icons_dir)), name="icons")

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        if not verify_bearer_token(authorization, token):
            raise HTTPException(status_code=401, detail="Invalid or missing Bearer token")

    def _safe_serial(serial: str) -> str:
        try:
            return validate_serial(serial)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _safe_url(url: str) -> str:
        try:
            return validate_url(url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _resolve_cockpit_focus_serial(
        serial: str | None, slot: int | None
    ) -> str | None:
        if serial is None and slot is None:
            return None
        clean_serial = _safe_serial(serial) if serial is not None else None
        devices = await runtime.fleet.list_devices()
        if clean_serial is not None and not any(d.serial == clean_serial for d in devices):
            raise HTTPException(status_code=404, detail=f"Unknown device: {clean_serial}")
        if slot is not None:
            if slot > len(devices):
                raise HTTPException(
                    status_code=404,
                    detail=f"Device slot {slot} not available (connected: {len(devices)})",
                )
            slot_serial = devices[slot - 1].serial
            if clean_serial is not None and slot_serial != clean_serial:
                raise HTTPException(
                    status_code=422,
                    detail="'serial' and 'slot' refer to different devices",
                )
            return slot_serial
        return clean_serial

    @app.get("/manifest.webmanifest")
    async def pwa_manifest() -> FileResponse:
        manifest_path = FRONTEND_DIR / "manifest.webmanifest"
        if not manifest_path.is_file():
            raise HTTPException(status_code=404, detail="Manifest not found")
        return FileResponse(manifest_path, media_type="application/manifest+json")

    @app.get("/sw.js")
    async def pwa_service_worker() -> FileResponse:
        sw_path = FRONTEND_DIR / "sw.js"
        if not sw_path.is_file():
            raise HTTPException(status_code=404, detail="Service worker not found")
        return FileResponse(
            sw_path,
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        index_path = FRONTEND_DIR / "index.html"
        html = await asyncio.to_thread(_read_index_html, index_path)
        if html is None:
            return HTMLResponse("<h1>DeviceLab</h1><p>Frontend not found.</p>")
        meta_tag = f'<meta name="devicelab-token" content="{token}">'
        if "</head>" in html:
            html = html.replace("</head>", f"  {meta_tag}\n</head>", 1)
        else:
            html = meta_tag + html
        return HTMLResponse(html)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        devices = await runtime.fleet.list_devices()
        return {
            "status": "ok",
            "driver": runtime.driver_mode,
            "device_count": len(devices),
            "port": 8801,
            "mcp_port": 8802,
            "scrcpy_embed_base_url": os.environ.get(
                "DEVICELAB_SCRCPY_EMBED_BASE_URL", ""
            ).strip(),
        }

    @app.get("/api/devices")
    async def list_devices() -> list[dict[str, Any]]:
        devices = await runtime.fleet.list_devices()
        active_serials = {dev.serial for dev in devices}
        stale_serials = (
            set(preview_locks)
            | {cache_key[0] for cache_key in preview_cache}
            | set(platform_cache)
        ) - active_serials
        for serial in stale_serials:
            _evict_disconnected_preview_state(serial)
            _evict_platform_cache(serial)
        out = []
        for dev in devices:
            is_ios = _is_ios_device(dev)
            _put_platform_cache(dev.serial, is_ios)
            item = dev.model_dump()
            enrich_ios_wda_capabilities(item, enabled=wda_ios_routing and is_ios)
            item["lock_state"] = runtime.fleet.get_lock_state(dev.serial)
            cached = runtime.fleet.get_cached_inspect(dev.serial)
            cached_matches = cached is not None and cached.url == dev.current_url
            visual_qa = runtime.fleet.get_visual_qa_state(dev.serial)
            if visual_qa is not None and visual_qa.url == dev.current_url:
                item["qa_issues"] = [i.model_dump() for i in visual_qa.qa_issues]
            elif cached_matches:
                item["qa_issues"] = [i.model_dump() for i in cached.qa_issues]
            else:
                item["qa_issues"] = []
            if cached_matches:
                item["console_errors"] = sum(
                    1 for c in cached.console_logs if c.level == "error"
                )
                item["network_errors"] = sum(
                    1 for n in cached.network_logs if n.status >= 400
                )
            else:
                item["console_errors"] = 0
                item["network_errors"] = 0
            item["scroll_percent"] = runtime.fleet.get_scroll_percent(
                dev.serial, current_url=dev.current_url
            )
            item["soft_keyboard_visible"] = runtime.fleet.get_soft_keyboard_visible(dev.serial)
            out.append(item)
        return out

    @app.get("/api/devices/{serial}/screenshot")
    async def device_screenshot(
        serial: str,
        max_edge: int = Query(default=480, ge=0, le=2048),
        format: Literal["webp", "jpeg", "png"] = Query(default="webp"),
        fresh: bool = Query(default=False),
        if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    ) -> Response:
        clean = _safe_serial(serial)
        cache_key = (clean, max_edge, format)
        cached_response = _get_cached_preview_response(
            cache_key, fresh=fresh, if_none_match=if_none_match
        )
        if cached_response is not None:
            return cached_response

        if not runtime.fleet.is_device_in_discovery_cache(clean):
            try:
                await runtime.fleet.get_device(clean)
            except KeyError as exc:
                _evict_disconnected_preview_state(clean)
                runtime.fleet.invalidate_discovery_cache()
                raise HTTPException(status_code=404, detail=str(exc)) from exc

        try:
            async with _preview_lock(clean):
                cached_response = _get_cached_preview_response(
                    cache_key, fresh=fresh, if_none_match=if_none_match
                )
                if cached_response is not None:
                    return cached_response
                async with get_screenshot_semaphore():
                    raw_png = await runtime.fleet.take_screenshot(clean)
                if not raw_png or not raw_png.startswith(PNG_MAGIC):
                    raise RuntimeError(f"Invalid PNG screenshot for {clean}")
                encoded, media_type, etag = await asyncio.to_thread(
                    _encode_preview_with_etag, raw_png, max_edge=max_edge, fmt=format
                )
                _put_preview_cache(cache_key, encoded, media_type, etag)
                return _build_preview_response(
                    encoded,
                    media_type,
                    etag,
                    if_none_match=if_none_match,
                    allow_not_modified=not fresh,
                )
        except KeyError as exc:
            _evict_disconnected_preview_state(clean)
            runtime.fleet.invalidate_discovery_cache()
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(
                status_code=504, detail=f"Screenshot timed out for {clean}: {exc}"
            ) from exc
        except (RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail=f"Screenshot capture failed for {clean}: {exc}"
            ) from exc

    @app.get("/api/devices/{serial}/inspect")
    async def device_inspect(
        serial: str,
        url: str = "http://localhost:3000/checkout",
        include_screenshot: bool = Query(default=False),
        cache_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        clean = _safe_serial(serial)
        clean_url = _safe_url(url)
        exclude = None if include_screenshot else {"screenshot_b64"}
        cached = runtime.fleet.get_cached_inspect(clean)
        if (
            cached
            and cached.url == clean_url
            and include_screenshot
            and runtime.fleet.is_inspect_screenshot_stale(clean)
        ):
            try:
                refreshed = await runtime.fleet.refresh_stale_inspect_screenshot(clean)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            cached = refreshed if refreshed and refreshed.url == clean_url else None
        if cached and cached.url == clean_url:
            payload = cached.model_dump(exclude=exclude)
            if cache_only:
                payload["cached"] = True
            return payload
        if cache_only:
            try:
                dev = await runtime.fleet.get_device(clean)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            visual_qa = runtime.fleet.get_visual_qa_state(clean)
            if visual_qa is not None and visual_qa.url == clean_url:
                qa_issues = [i.model_dump() for i in visual_qa.qa_issues]
                black_screen_detected = visual_qa.black_screen_detected
            else:
                qa_issues = []
                black_screen_detected = False
            payload = {
                "serial": dev.serial,
                "url": dev.current_url,
                "latency_ms": dev.latency_ms,
                "lcp_sec": dev.lcp_sec,
                "console_logs": [],
                "network_logs": [],
                "network_requests": [],
                "black_screen_detected": black_screen_detected,
                "qa_issues": qa_issues,
                "scroll_percent": runtime.fleet.get_scroll_percent(
                    dev.serial, current_url=dev.current_url
                ),
                "cached": False,
            }
            if include_screenshot:
                payload["screenshot_b64"] = ""
            return payload
        try:
            results = await runtime.fleet.web_sync_and_inspect([clean], clean_url)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return results[0].model_dump(exclude=exclude)

    @app.get("/api/devices/{serial}/ui-tree")
    async def device_ui_tree(serial: str, xpath: str | None = None) -> list[dict[str, Any]]:
        clean = _safe_serial(serial)
        try:
            clean_xpath = validate_xpath(xpath)
            nodes = await runtime.fleet.get_ui_tree(clean, xpath=clean_xpath)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return [n.model_dump(by_alias=True) for n in nodes]

    @app.get("/api/devices/{serial}/notifications")
    async def device_notifications(
        serial: str,
        package: str | None = None,
        query: str | None = None,
        regex: str | None = None,
        otp_only: bool = False,
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await _execute_device_route(
            serial,
            lambda clean: runtime.fleet.triage_notifications(
                clean,
                package=package,
                query=query,
                regex=regex,
                otp_only=otp_only,
                limit=limit,
            ),
            error_status_map={ValueError: 422, KeyError: 404, NotImplementedError: 501},
        )

    @app.post(
        "/api/devices/{serial}/notifications/wait",
        dependencies=[Depends(require_auth)],
    )
    async def device_notifications_wait(
        serial: str, body: NotificationWaitRequest
    ) -> dict[str, Any]:
        return await _execute_device_route(
            serial,
            lambda clean: runtime.fleet.wait_for_notification(
                clean,
                package=body.package,
                query=body.query,
                regex=body.regex,
                otp_only=body.otp_only,
                timeout_s=body.timeout_s,
                poll_interval_s=body.poll_interval_s,
            ),
            error_status_map={ValueError: 422, KeyError: 404, NotImplementedError: 501},
        )

    @app.post(
        "/api/devices/{serial}/native-workflow",
        dependencies=[Depends(require_auth)],
    )
    async def device_native_workflow(
        serial: str, body: NativeWorkflowRequest
    ) -> dict[str, Any]:
        return await _execute_device_route(
            serial,
            lambda clean: runtime.fleet.run_native_workflow(
                clean,
                body.steps,
                hitl_on_failure=body.hitl_on_failure,
                workflow_name=body.workflow_name,
            ),
            error_status_map={ValueError: 422, KeyError: 404, NotImplementedError: 501},
        )

    @app.get("/api/jobs")
    async def list_jobs() -> list[dict[str, Any]]:
        return [j.model_dump() for j in runtime.orchestrator.list_jobs()]

    @app.post("/api/qa/sync", dependencies=[Depends(require_auth)])
    async def qa_sync(body: QaSyncRequest) -> list[dict[str, Any]]:
        clean_url = _safe_url(body.url)
        try:
            results = await runtime.fleet.web_sync_and_inspect(
                body.serials, clean_url, clear_cache=body.clear_cache
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        async def _seed_preview(res: Any) -> None:
            async with _preview_lock(res.serial):
                _invalidate_preview_cache(res.serial)
                if res.screenshot_b64:
                    try:
                        encoded, media_type, etag = await asyncio.to_thread(
                            _decode_and_encode_preview_b64,
                            res.screenshot_b64,
                            max_edge=480,
                            fmt="webp",
                        )
                        _put_preview_cache(
                            (res.serial, 480, "webp"),
                            encoded,
                            media_type,
                            etag,
                        )
                    except (ValueError, OSError):
                        logger.debug("Skipping preview_cache seed for %s", res.serial)

        if results:
            await asyncio.gather(*(_seed_preview(r) for r in results))
        exclude = None if body.include_screenshot else {"screenshot_b64"}
        return [r.model_dump(exclude=exclude) for r in results]

    @app.post("/api/qa/visual", dependencies=[Depends(require_auth)])
    async def qa_visual(body: VisualQaRequest) -> dict[str, list[dict[str, Any]]]:
        clean_url = _safe_url(body.url)
        try:
            mapping = await runtime.fleet.run_visual_qa(body.serials, clean_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        for serial in mapping:
            _invalidate_preview_cache(serial)
        return {k: [issue.model_dump() for issue in v] for k, v in mapping.items()}

    @app.post("/api/qa/visual/clear", dependencies=[Depends(require_auth)])
    async def qa_visual_clear(request: Request) -> dict[str, Any]:
        raw_bytes = await request.body()
        raw_serial: Any = None
        if raw_bytes.strip():
            try:
                import json

                parsed = json.loads(raw_bytes)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
            if parsed is not None:
                if not isinstance(parsed, dict):
                    raise HTTPException(status_code=400, detail="JSON body must be an object")
                raw_serial = parsed.get("serial")
        if raw_serial is not None and not isinstance(raw_serial, str):
            raise HTTPException(status_code=400, detail="serial must be a string")
        clean_serial = _safe_serial(raw_serial) if raw_serial else None
        cleared = runtime.fleet.clear_visual_qa_state(clean_serial)
        if cleared:
            await runtime.fleet.broadcast(
                "visual_qa_cleared",
                {"serial": clean_serial, "cleared": cleared},
            )
        return {"status": "ok", "serial": clean_serial, "cleared": cleared}

    @app.post("/api/audit-bundle", dependencies=[Depends(require_auth)])
    async def create_audit_bundle(body: AuditBundleRequest) -> dict[str, Any]:
        clean_url = _safe_url(body.url)
        clean_serials: list[str] | None = None
        if body.serials:
            try:
                clean_serials = validate_serials(body.serials)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        devices, inspections = await runtime.fleet.collect_inspections_for_audit(
            clean_url, clean_serials
        )

        bundle = await asyncio.to_thread(
            runtime.bundle_gen.generate,
            devices,
            inspections,
            target_url=clean_url,
            scope=body.scope,
            sheet_mode=body.sheet_mode,
            serials=clean_serials,
        )
        return _sanitize_bundle_for_http(bundle)

    @app.get("/api/audit-bundles")
    async def list_audit_bundles(
        limit: int = Query(default=20, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        bundles = await asyncio.to_thread(runtime.bundle_gen.list_bundles, limit=limit)
        return [_sanitize_bundle_for_http(item) for item in bundles]

    @app.get("/api/audit-bundles/diff")
    async def diff_audit_bundles(
        baseline: str = Query(..., min_length=1),
        target: str = Query(..., min_length=1),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(runtime.bundle_gen.diff_bundles, baseline, target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/audit-bundle/{bundle_id}/archive")
    async def get_audit_bundle_archive(bundle_id: str) -> FileResponse:
        try:
            safe_id = validate_safe_filename(bundle_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        archive_name = f"audit-bundle-{safe_id}.zip"
        target = await asyncio.to_thread(
            _resolve_existing_bundle_path, runtime.bundle_gen.output_root, safe_id, archive_name
        )
        if target is None:
            raise HTTPException(status_code=404, detail="Audit bundle archive not found")
        return FileResponse(target, media_type="application/zip", filename=archive_name)

    @app.get("/api/audit-bundle/{bundle_id}/file/{filename}")
    async def get_audit_bundle_file(bundle_id: str, filename: str) -> FileResponse:
        try:
            safe_id = validate_safe_filename(bundle_id)
            safe_file = validate_safe_filename(filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        target = await asyncio.to_thread(
            _resolve_existing_bundle_path, runtime.bundle_gen.output_root, safe_id, safe_file
        )
        if target is None:
            raise HTTPException(status_code=404, detail="Audit bundle file not found")
        return FileResponse(target)

    @app.post("/api/fleet/dispatch", dependencies=[Depends(require_auth)])
    async def fleet_dispatch(body: FleetDispatchRequest) -> list[dict[str, Any]]:
        clean_url = _safe_url(body.target_url)
        jobs = await runtime.orchestrator.dispatch(
            body.instruction,
            assignments=body.assignments,
            target_url=clean_url,
            wait=body.wait,
        )
        return [j.model_dump() for j in jobs]

    @app.post("/api/fleet/jobs/{serial}/cancel", dependencies=[Depends(require_auth)])
    async def cancel_fleet_job(serial: str) -> dict[str, Any]:
        clean = _safe_serial(serial)
        job = await runtime.orchestrator.cancel(clean)
        if not job:
            raise HTTPException(status_code=404, detail=f"No job found for {clean}")
        return job.model_dump()

    @app.post("/api/devices/{serial}/touch", dependencies=[Depends(require_auth)])
    async def touch_device(serial: str, body: TouchRequest) -> dict[str, Any]:
        def _run(clean: str) -> Any:
            runtime.fleet.record_human_interaction(clean)
            return runtime.fleet.tap_coordinates(clean, body.x_pct, body.y_pct)

        return await _execute_device_route(
            serial,
            _run,
            error_status_map={KeyError: 404},
            invalidate_cache=_invalidate_preview_cache,
        )

    @app.post("/api/devices/{serial}/swipe", dependencies=[Depends(require_auth)])
    async def swipe_device(serial: str, body: SwipeRequest) -> dict[str, Any]:
        def _run(clean: str) -> Any:
            runtime.fleet.record_human_interaction(clean)
            return runtime.fleet.swipe(
                clean,
                body.x1_pct,
                body.y1_pct,
                body.x2_pct,
                body.y2_pct,
                duration_ms=body.duration_ms,
            )

        return await _execute_device_route(
            serial,
            _run,
            error_status_map={NotImplementedError: 501, KeyError: 404},
            invalidate_cache=_invalidate_preview_cache,
        )

    @app.post("/api/devices/{serial}/soft-keyboard", dependencies=[Depends(require_auth)])
    async def soft_keyboard_device(
        serial: str, body: SoftKeyboardRequest | None = None
    ) -> dict[str, Any]:
        visible = body.visible if body is not None else None

        def _run(clean: str) -> Any:
            runtime.fleet.record_human_interaction(clean)
            return runtime.fleet.set_soft_keyboard(clean, visible=visible)

        return await _execute_device_route(
            serial,
            _run,
            error_status_map={NotImplementedError: 501, KeyError: 404},
            invalidate_cache=_invalidate_preview_cache,
        )

    @app.post("/api/devices/{serial}/keyevent", dependencies=[Depends(require_auth)])
    async def keyevent_device(serial: str, body: KeyeventRequest) -> dict[str, Any]:
        async def _run(clean: str) -> dict[str, Any]:
            validate_keycode(body.keycode)
            runtime.fleet.record_human_interaction(clean)
            res = await runtime.fleet.keyevent(clean, body.keycode)
            status = str(res.get("status") or "") if isinstance(res, dict) else ""
            if status.startswith("unsupported"):
                reason = str(res.get("reason") or "") if isinstance(res, dict) else ""
                detail = f"keyevent {body.keycode} is not supported on {clean} ({status}"
                detail += f": {reason})" if reason else ")"
                raise NotImplementedError(detail)
            if status != "skipped_push_app":
                _invalidate_preview_cache(clean)
            return res

        return await _execute_device_route(
            serial,
            _run,
            error_status_map={ValueError: 400, KeyError: 404, NotImplementedError: 501},
        )

    def _resolve_android_driver() -> AndroidAdbDriver | None:
        driver = runtime.fleet.driver
        if isinstance(driver, AndroidAdbDriver):
            return driver
        if isinstance(driver, CompositeDeviceDriver):
            for sub in driver.drivers:
                if isinstance(sub, AndroidAdbDriver):
                    return sub
        return None

    @app.post("/api/devices/{serial}/wifi/enable", dependencies=[Depends(require_auth)])
    async def enable_wifi_device(
        serial: str, body: EnableWifiAdbRequest | None = None
    ) -> dict[str, Any]:
        clean = _safe_serial(serial)
        android_driver = _resolve_android_driver()
        if android_driver is None:
            raise HTTPException(
                status_code=501,
                detail="Wi-Fi ADB is only available on Android drivers",
            )
        req = body or EnableWifiAdbRequest()
        try:
            res = await android_driver.enable_wifi_adb(clean, host=req.host, port=req.port)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        await runtime.fleet.broadcast(
            "devices_changed",
            {"reason": "wifi_enabled", "serial": clean, "target": res["target"]},
        )
        return res

    @app.post("/api/devices/{serial}/wifi/disable", dependencies=[Depends(require_auth)])
    async def disable_wifi_device(serial: str) -> dict[str, Any]:
        clean = _safe_serial(serial)
        android_driver = _resolve_android_driver()
        if android_driver is None:
            raise HTTPException(
                status_code=501,
                detail="Wi-Fi ADB is only available on Android drivers",
            )
        try:
            res = await android_driver.disable_wifi_adb(clean)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        await runtime.fleet.broadcast(
            "devices_changed",
            {
                "reason": "wifi_disabled",
                "serial": clean,
                "removed_targets": res["removed_targets"],
            },
        )
        return res

    @app.post("/api/devices/{serial}/action", dependencies=[Depends(require_auth)])
    async def action_device(serial: str, body: DeviceActionRequest) -> dict[str, Any]:
        def _run(clean: str) -> Any:
            runtime.fleet.record_human_interaction(clean)
            return _run_wda_or_fleet(
                clean,
                wda_call=lambda wda: wda.execute_action(body.action, params=body.params),
                fleet_call=lambda dev_serial: runtime.fleet.perform_action(
                    dev_serial, body.action, params=body.params
                ),
            )

        return await _execute_device_route(
            serial,
            _run,
            error_status_map={
                ValueError: 400,
                NotImplementedError: 501,
                KeyError: 404,
                WdaUnavailableError: 503,
            },
            invalidate_cache=_invalidate_preview_cache,
        )

    @app.post("/api/devices/{serial}/input-text", dependencies=[Depends(require_auth)])
    async def input_text_device(serial: str, body: InputTextRequest) -> dict[str, Any]:
        def _run(clean: str) -> Any:
            runtime.fleet.record_human_interaction(clean)
            return _run_wda_or_fleet(
                clean,
                wda_call=lambda wda: wda.execute_input_text(
                    body.text, clear_first=body.clear_first
                ),
                fleet_call=lambda dev_serial: runtime.fleet.input_text_safe(
                    dev_serial, body.text, clear_first=body.clear_first
                ),
            )

        return await _execute_device_route(
            serial,
            _run,
            error_status_map={KeyError: 404, WdaUnavailableError: 503},
            invalidate_cache=_invalidate_preview_cache,
        )

    @app.post("/api/devices/{serial}/scroll", dependencies=[Depends(require_auth)])
    async def scroll_device(serial: str, body: ScrollRequest) -> dict[str, Any]:
        return await _execute_device_route(
            serial,
            lambda clean: runtime.fleet.set_scroll(clean, body.percent),
            error_status_map={KeyError: 404},
            invalidate_cache=_invalidate_preview_cache,
        )

    @app.post("/api/hardware/{serial}/vbus-cycle", dependencies=[Depends(require_auth)])
    async def hardware_vbus_cycle(serial: str, body: VbusCycleRequest) -> dict[str, Any]:
        return await _execute_device_route(
            serial,
            lambda clean: runtime.fleet.hardware_vbus_cycle(clean, delay_sec=body.delay_sec),
            error_status_map={PermissionError: 403, KeyError: 404},
        )

    @app.post("/api/hardware/{serial}/charge-limit", dependencies=[Depends(require_auth)])
    async def hardware_charge_limit(serial: str, body: ChargeLimitRequest) -> dict[str, Any]:
        return await _execute_device_route(
            serial,
            lambda clean: runtime.fleet.set_charge_limit(clean, body.enabled),
            error_status_map={PermissionError: 403, KeyError: 404},
        )

    @app.post("/api/cockpit/focus", dependencies=[Depends(require_auth)])
    async def cockpit_focus(body: CockpitFocusRequest) -> dict[str, Any]:
        if body.action in {"live_touch", "select"} and body.serial is None and body.slot is None:
            raise HTTPException(
                status_code=422,
                detail="Either 'serial' or 'slot' is required for this action",
            )
        if body.action == "mode" and body.mode is None:
            raise HTTPException(status_code=422, detail="'mode' is required for action='mode'")
        if body.action == "layout" and body.layout is None:
            raise HTTPException(status_code=422, detail="'layout' is required for action='layout'")

        resolved_serial = await _resolve_cockpit_focus_serial(body.serial, body.slot)
        if body.action == "live_touch" and resolved_serial is not None:
            runtime.fleet.record_human_interaction(resolved_serial)

        payload: dict[str, Any] = {
            "action": body.action,
            "serial": resolved_serial,
            "slot": body.slot,
            "mode": body.mode,
            "layout": body.layout,
        }
        await runtime.fleet.broadcast("cockpit_focus", payload)
        return {"ok": True, **payload}

    @app.get("/api/automations")
    async def get_automations() -> dict[str, Any]:
        return automation_runner.snapshot()

    @app.post(
        "/api/automations/{serial}/{script_id}",
        dependencies=[Depends(require_auth)],
    )
    async def set_automation_enabled(
        serial: str,
        script_id: str,
        body: AutomationToggleRequest,
    ) -> dict[str, Any]:
        clean = _safe_serial(serial)
        clean_script_id = script_id.strip()
        if not clean_script_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", clean_script_id):
            raise HTTPException(status_code=400, detail=f"Invalid script_id: {script_id}")
        try:
            entry = automation_runner.set_enabled(clean, clean_script_id, body.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "serial": clean,
            "script_id": clean_script_id,
            **entry,
            "snapshot": automation_runner.snapshot(),
        }

    @app.get("/api/action-history")
    async def get_action_history(
        serial: str | None = Query(default=None),
        caller: str | None = Query(default=None),
        since_seq: int | None = Query(default=None, ge=0),
        limit: int = Query(default=50),
        order: str = Query(default="desc"),
    ) -> dict[str, Any]:
        clean_serial = _safe_serial(serial) if serial is not None and serial.strip() else None
        clean_caller: str | None = None
        if caller is not None and caller.strip():
            clean_caller = caller.strip().lower()
            if clean_caller not in {"api", "mcp", "automation", "cli"}:
                raise HTTPException(status_code=400, detail=f"Invalid caller: {caller}")
        clean_order = order.strip().lower()
        if clean_order not in ("asc", "desc"):
            raise HTTPException(status_code=400, detail=f"Invalid order: {order}")
        clamped_limit = max(1, min(200, int(limit)))
        return await asyncio.to_thread(
            action_history_store.list_actions,
            serial=clean_serial,
            caller=clean_caller,
            since_seq=since_seq,
            limit=clamped_limit,
            order=clean_order,
        )

    def _get_dogfood_root() -> Path:
        override = os.environ.get("DEVICELAB_DOGFOOD_DIR", "").strip()
        if override:
            return Path(override)
        return Path(runtime.bundle_gen.output_root) / "dogfood"

    @app.get("/api/dogfood/status")
    async def get_dogfood_status(
        limit: int = Query(default=5, ge=1, le=20),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            _build_dogfood_status_sync,
            _get_dogfood_root(),
            limit=int(limit),
            action_history_store=action_history_store,
        )

    @app.get("/api/dogfood/bundles/{bundle_id}/bundle-json")
    async def get_dogfood_bundle_json(bundle_id: str) -> dict[str, Any]:
        if not _DOGFOOD_BUNDLE_ID_RE.fullmatch(bundle_id):
            raise HTTPException(status_code=404, detail="Dogfood bundle not found")
        dogfood_root = _get_dogfood_root()
        meta_path = await asyncio.to_thread(
            _resolve_existing_bundle_path, dogfood_root, bundle_id, "meta.json"
        )
        hist_path = await asyncio.to_thread(
            _resolve_existing_bundle_path, dogfood_root, bundle_id, "action_history.json"
        )
        if meta_path is None and hist_path is None:
            raise HTTPException(status_code=404, detail="Dogfood bundle not found")
        meta_raw = await asyncio.to_thread(_read_json_file_safe, meta_path)
        hist_raw = await asyncio.to_thread(_read_json_file_safe, hist_path)
        trace_path = await asyncio.to_thread(
            _resolve_existing_bundle_path, dogfood_root, bundle_id, "agent_trace.json"
        )
        payload: dict[str, Any] = {
            "bundle_id": bundle_id,
            "meta": _sanitize_dogfood_value(meta_raw) if meta_raw is not None else None,
            "action_history": _sanitize_dogfood_value(hist_raw) if hist_raw is not None else None,
        }
        if trace_path is not None:
            trace_raw = await asyncio.to_thread(_read_json_file_safe, trace_path)
            if trace_raw is not None:
                payload["agent_trace"] = _sanitize_dogfood_value(trace_raw)
        return payload

    @app.get("/api/dogfood/bundles/{bundle_id}/files/{filename}")
    async def get_dogfood_bundle_file(bundle_id: str, filename: str) -> Response:
        if (
            not _DOGFOOD_BUNDLE_ID_RE.fullmatch(bundle_id)
            or filename not in _DOGFOOD_ALLOWED_FILES
        ):
            raise HTTPException(status_code=404, detail="Dogfood bundle file not found")
        target = await asyncio.to_thread(
            _resolve_existing_bundle_path, _get_dogfood_root(), bundle_id, filename
        )
        if target is None:
            raise HTTPException(status_code=404, detail="Dogfood bundle file not found")
        if filename in _DOGFOOD_JSON_FILES:
            sanitized, err_status = await asyncio.to_thread(
                _read_dogfood_json_for_download, target
            )
            if err_status is not None or sanitized is None:
                code = err_status or 422
                detail_map = {
                    404: "Dogfood bundle file not found",
                    413: "Dogfood JSON file exceeds size limit",
                    422: "Dogfood JSON file is invalid",
                }
                raise HTTPException(status_code=code, detail=detail_map.get(code, "Invalid file"))
            return JSONResponse(
                content=sanitized,
                headers={
                    "Content-Disposition": f'attachment; filename="{bundle_id}_{filename}"',
                },
            )
        return FileResponse(
            target,
            media_type=_DOGFOOD_MEDIA_TYPES[filename],
            filename=f"{bundle_id}_{filename}",
        )

    @app.get("/api/automations/events")
    async def get_automation_events(
        serial: str | None = Query(default=None),
        source_id: str | None = Query(default=None),
        since_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=50),
        order: str = Query(default="desc"),
    ) -> dict[str, Any]:
        if automation_runner is None:
            raise HTTPException(status_code=503, detail="Automation runner is not configured")
        clean_serial = _safe_serial(serial) if serial is not None and serial.strip() else None
        clean_source_id: str | None = None
        if source_id is not None and source_id.strip():
            clean_source_id = source_id.strip()
            if len(clean_source_id) > 80:
                raise HTTPException(status_code=400, detail="source_id exceeds max length of 80")
        clean_order = order.strip().lower()
        if clean_order not in ("asc", "desc"):
            raise HTTPException(status_code=400, detail=f"Invalid order: {order}")
        clamped_limit = max(1, min(200, int(limit)))
        result = await automation_runner.poll_events(
            serials=[clean_serial] if clean_serial else None,
            source_id=clean_source_id,
            since_seq=since_seq,
            limit=clamped_limit,
            wait_timeout_sec=0.0,
        )
        if clean_order == "desc":
            result = {**result, "events": list(reversed(result.get("events") or []))}
        return {"ok": True, **result}

    @app.delete(
        "/api/automations/watchers/{watcher_id}",
        dependencies=[Depends(require_auth)],
    )
    async def delete_automation_watcher(watcher_id: str) -> dict[str, Any]:
        if automation_runner is None:
            raise HTTPException(status_code=503, detail="Automation runner is not configured")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", watcher_id):
            raise HTTPException(status_code=400, detail=f"Invalid watcher_id: {watcher_id}")
        result = automation_runner.disarm_watcher(watcher_id=watcher_id)
        if not result.get("removed"):
            raise HTTPException(status_code=404, detail="Watcher not found")
        return {"ok": True, **result, "snapshot": automation_runner.snapshot()}

    @app.delete(
        "/api/automations/watchers",
        dependencies=[Depends(require_auth)],
    )
    async def delete_automation_watchers_for_serial(
        serial: str = Query(...),
    ) -> dict[str, Any]:
        if automation_runner is None:
            raise HTTPException(status_code=503, detail="Automation runner is not configured")
        clean_serial = _safe_serial(serial)
        result = automation_runner.disarm_watcher(serial=clean_serial)
        return {"ok": True, **result, "snapshot": automation_runner.snapshot()}

    @app.websocket("/ws/events")
    async def ws_events(
        websocket: WebSocket, token_q: str | None = Query(default=None, alias="token")
    ) -> None:
        if not verify_bearer_token(f"Bearer {token_q or ''}", token):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        queue = runtime.fleet.subscribe()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20.0)
                    await websocket.send_json(event)
                except TimeoutError:
                    await websocket.send_json({"type": "heartbeat"})
        except WebSocketDisconnect:
            pass
        finally:
            runtime.fleet.unsubscribe(queue)

    app.include_router(
        create_wda_router(
            require_auth=require_auth,
            client=wda_client,
            registry=reg,
            invalidate_cache=_invalidate_preview_cache,
        )
    )

    return app


app = create_app()
