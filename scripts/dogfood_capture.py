#!/usr/bin/env python3
"""Automated screen recording and action-history bundler for DeviceLab dogfooding.

Uses Python standard library only. Default binary paths target Homebrew on macOS
and can be overridden via environment variables:
  - DEVICELAB_FFMPEG_BIN   (default: /opt/homebrew/bin/ffmpeg)
  - DEVICELAB_FFPROBE_BIN  (default: /opt/homebrew/bin/ffprobe)
  - DEVICELAB_SCRCPY_BIN   (default: /opt/homebrew/bin/scrcpy)
  - DEVICELAB_BASE_URL     (default: http://127.0.0.1:8801)
  - DEVICELAB_DOGFOOD_DIR  (default: <repo>/audit_output/dogfood)
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:8801"
DEFAULT_FFMPEG_BIN = "/opt/homebrew/bin/ffmpeg"
DEFAULT_FFPROBE_BIN = "/opt/homebrew/bin/ffprobe"
DEFAULT_SCRCPY_BIN = "/opt/homebrew/bin/scrcpy"
DEFAULT_MAX_SECONDS = 180
MAX_SECONDS_LIMIT = 600
MIN_VALID_VIDEO_BYTES = 1024
FIRST_FRAME_WAIT_TIMEOUT_SEC = 3.0
FIRST_FRAME_POLL_INTERVAL_SEC = 0.1
ACTIVE_STATE_FILENAME = ".active_capture.json"
TOKEN_META_RE = re.compile(r'<meta\s+name="devicelab-token"\s+content="([^"]+)"')
SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
FIRST_FRAME_RE = re.compile(r"frame=\s*[1-9]\d*")
_MAX_SANITIZE_DEPTH = 32
_REDACTED = "[REDACTED]"
_IOS_UDID_RE = re.compile(r"\b(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f]{40})\b")
_WIFI_ADB_SERIAL_RE = re.compile(
    r"(?i)(?<![0-9.])"
    r"(?!127\.0\.0\.1(?::|%3A)(?!5555\b))"
    r"(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
    r"(?::|%3A)\d{2,5}\b"
)
_ANDROID_EMULATOR_SERIAL_RE = re.compile(r"\bemulator-\d{4,5}\b")
_ANDROID_USB_SERIAL_RE = re.compile(
    r"\b"
    r"(?=[A-Z0-9]{8,20}\b)"
    r"(?=[A-Z0-9]*[A-Z])"
    r"(?=[A-Z0-9]*\d)"
    r"[A-Z0-9]{8,20}\b"
)
_ANDROID_LOWER_HEX_SERIAL_RE = re.compile(
    r"\b"
    r"(?=[a-f0-9]{16}\b)"
    r"(?=[a-f0-9]*[a-f])"
    r"(?=[a-f0-9]*\d)"
    r"[a-f0-9]{16}\b"
)
_INLINE_SERIAL_RE = re.compile(
    r"(?i)\b(serial(?:_number)?|udid|device_id)(\s*[:=]\s*)([A-Za-z0-9._:%-]{6,64})\b"
)
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@\"'`]+@)")
_URL_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&#](?:access_token|refresh_token|id_token|auth_token|token|"
    r"api_?key|secret|client_secret|password|passwd|pass|auth|authorization|"
    r"session_?id|cookie|sig|signature|key|jwt)=)"
    r"([^&#\s\"'`),;\]}]+)"
)
_AUTH_BASIC_RE = re.compile(r"(?i)\b(Authorization\s*[:=]\s*Basic\s+)([A-Za-z0-9._~+/=-]+)")
_BASIC_AUTH_RE = re.compile(
    r"\b(Basic\s+)"
    r"(?=[A-Za-z0-9+/=]{8,}\b)"
    r"(?:(?=[A-Za-z0-9+/=]*[A-Z])(?=[A-Za-z0-9+/=]*[a-z])"
    r"|(?=[A-Za-z0-9+/=]*\d)|(?=[A-Za-z0-9+/=]*[+/=]))"
    r"[A-Za-z0-9+/]+={0,2}"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_BARE_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"
    r"(?![A-Za-z0-9_-])"
)
_X_API_KEY_RE = re.compile(r"(?i)\b(x-api-key)(\s*[:=]\s*)([^\s,;\"'&]+)")
_COOKIE_HEADER_RE = re.compile(r"(?i)\b((?:Set-)?Cookie)(\s*:\s*)([^\r\n\"']+)")
_SK_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b")
_GH_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{6,}\b")
_GITHUB_PAT_RE = re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b")
_USER_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9._-])/(?:Users|home)/[^/\s\"'`),;\]}]+")
_ROOT_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9._-])/root(?=/|(?![A-Za-z0-9._-]))")
_WIN_USER_HOME_PATH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9._-])[A-Z]:(?:\\+|/)Users(?:\\+|/)[^\\/\s\"'`),;\]}]+"
)
_VAR_FOLDERS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._-])(?:/private)?/var/folders(?:/[^/\s\"'`),;\]}]+){0,3}"
)
_PRIVATE_VAR_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._-])/private/var(?=/|(?![A-Za-z0-9._-]))"
)
_TMP_PATH_RE = re.compile(r"(?<![A-Za-z0-9._-])(?:/private)?/tmp(?=/|(?![A-Za-z0-9._-]))")
_SYSTEM_ROOT_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})
_KEY_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_SERIAL_KEY_EXACT = frozenset({"serial", "serials", "serial_number", "udid", "device_id"})
_SERIAL_KEY_SUFFIXES = (
    "_serial",
    "_serials",
    "_serial_number",
    "_udid",
    "_device_id",
)
_SENSITIVE_KEY_EXACT = frozenset(
    {
        "secret",
        "password",
        "passwd",
        "passcode",
        "token",
        "api_key",
        "apikey",
        "x_api_key",
        "authorization",
        "cookie",
        "cookies",
        "set_cookie",
        "otp",
        "private_key",
        "access_key",
        "dsn",
        "sentry_dsn",
        "database_url",
        "credentials",
        "credential",
        "session_id",
        "jwt",
        "bearer",
    }
)
_SENSITIVE_KEY_PARTS = frozenset(
    {
        "secret",
        "password",
        "passwd",
        "passcode",
        "authorization",
        "cookie",
        "cookies",
        "otp",
        "dsn",
        "credential",
        "credentials",
        "jwt",
        "bearer",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "_token",
    "_api_key",
    "_apikey",
    "_private_key",
    "_access_key",
    "_dsn",
    "_database_url",
    "_session_id",
    "_credential",
    "_credentials",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_base_url() -> str:
    return os.environ.get("DEVICELAB_BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def get_dogfood_root() -> Path:
    override = os.environ.get("DEVICELAB_DOGFOOD_DIR")
    if override:
        return Path(override)
    return _repo_root() / "audit_output" / "dogfood"


def get_active_state_path(output_root: Path | None = None) -> Path:
    root = output_root if output_root is not None else get_dogfood_root()
    return root / ACTIVE_STATE_FILENAME


def mask_serial(serial: str) -> str:
    clean = str(serial or "").strip()
    if len(clean) >= 4:
        return f"...{clean[-4:]}"
    return "..."


def _normalize_dict_key(key: Any) -> str:
    return _KEY_SPLIT_RE.sub("_", str(key).lower()).strip("_")


def _is_serial_key(key: Any) -> bool:
    norm = _normalize_dict_key(key)
    if not norm or norm == "serial_masked" or norm.endswith("_masked"):
        return False
    return norm in _SERIAL_KEY_EXACT or norm.endswith(_SERIAL_KEY_SUFFIXES)


def _is_sensitive_key(key: Any) -> bool:
    norm = _normalize_dict_key(key)
    if not norm:
        return False
    if norm in _SENSITIVE_KEY_EXACT or norm.endswith(_SENSITIVE_KEY_SUFFIXES):
        return True
    return any(part in _SENSITIVE_KEY_PARTS for part in norm.split("_"))


def _collect_known_serials(
    value: Any,
    *,
    serial: str | None = None,
    _depth: int = 0,
    _found: set[str] | None = None,
) -> tuple[str, ...]:
    found = _found if _found is not None else set()
    if _depth == 0 and serial:
        clean = str(serial).strip()
        if len(clean) >= 4 and not clean.startswith("..."):
            found.add(clean)
    if _depth >= _MAX_SANITIZE_DEPTH:
        return tuple(sorted(found, key=len, reverse=True))
    if isinstance(value, dict):
        for k, v in value.items():
            if _is_serial_key(k):
                if isinstance(v, str):
                    clean = v.strip()
                    if len(clean) >= 4 and not clean.startswith("..."):
                        found.add(clean)
                elif isinstance(v, (list, tuple)):
                    for item in v:
                        if isinstance(item, str):
                            clean = item.strip()
                            if len(clean) >= 4 and not clean.startswith("..."):
                                found.add(clean)
                        elif isinstance(item, (dict, list, tuple)):
                            _collect_known_serials(item, _depth=_depth + 1, _found=found)
            elif isinstance(v, (dict, list, tuple)):
                _collect_known_serials(v, _depth=_depth + 1, _found=found)
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                _collect_known_serials(item, _depth=_depth + 1, _found=found)
    if _depth == 0:
        return tuple(sorted(found, key=len, reverse=True))
    return ()


def _sanitize_text(text: str, *, known_serials: tuple[str, ...] = ()) -> str:
    out = text
    for raw_serial in known_serials:
        if raw_serial in out:
            out = out.replace(raw_serial, mask_serial(raw_serial))
    out = _IOS_UDID_RE.sub(lambda m: mask_serial(m.group(0)), out)
    out = _WIFI_ADB_SERIAL_RE.sub(lambda m: mask_serial(m.group(0)), out)
    out = _ANDROID_EMULATOR_SERIAL_RE.sub(lambda m: mask_serial(m.group(0)), out)
    out = _INLINE_SERIAL_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{mask_serial(m.group(3))}",
        out,
    )
    out = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}@", out)
    out = _URL_QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", out)
    out = _AUTH_BASIC_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", out)
    out = _BASIC_AUTH_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", out)
    out = _BEARER_TOKEN_RE.sub(f"Bearer {_REDACTED}", out)
    out = _BARE_JWT_RE.sub(_REDACTED, out)
    out = _X_API_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", out)
    out = _COOKIE_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", out)
    out = _SK_API_KEY_RE.sub(_REDACTED, out)
    out = _GH_TOKEN_RE.sub(_REDACTED, out)
    out = _GITHUB_PAT_RE.sub(_REDACTED, out)
    out = _GOOGLE_API_KEY_RE.sub(_REDACTED, out)
    out = _ANDROID_USB_SERIAL_RE.sub(lambda m: mask_serial(m.group(0)), out)
    out = _ANDROID_LOWER_HEX_SERIAL_RE.sub(lambda m: mask_serial(m.group(0)), out)
    out = _USER_HOME_PATH_RE.sub("~", out)
    out = _ROOT_HOME_PATH_RE.sub("~", out)
    out = _WIN_USER_HOME_PATH_RE.sub("~", out)
    out = _VAR_FOLDERS_PATH_RE.sub("<tmp>", out)
    out = _PRIVATE_VAR_PATH_RE.sub("<var>", out)
    out = _TMP_PATH_RE.sub("<tmp>", out)
    return out


def _dedupe_sanitized_key(key: str, existing: dict[str, Any]) -> str:
    if key not in existing:
        return key
    suffix = 2
    while f"{key}#{suffix}" in existing:
        suffix += 1
    return f"{key}#{suffix}"


def _sanitize_value(
    value: Any,
    *,
    serial: str | None = None,
    known_serials: tuple[str, ...] | None = None,
    _depth: int = 0,
) -> Any:
    serials = (
        _collect_known_serials(value, serial=serial)
        if known_serials is None
        else known_serials
    )
    if isinstance(value, str):
        return _sanitize_text(value, known_serials=serials)
    if isinstance(value, (list, tuple)):
        if _depth >= _MAX_SANITIZE_DEPTH:
            return "<max_depth>"
        return [
            _sanitize_value(item, known_serials=serials, _depth=_depth + 1)
            for item in value
        ]
    if isinstance(value, dict):
        if _depth >= _MAX_SANITIZE_DEPTH:
            return "<max_depth>"
        out: dict[str, Any] = {}
        for k, v in value.items():
            sanitized_k = _dedupe_sanitized_key(
                _sanitize_text(str(k), known_serials=serials),
                out,
            )
            if _is_sensitive_key(k):
                out[sanitized_k] = None if v is None else _REDACTED
                continue
            if _is_serial_key(k):
                if isinstance(v, str) and v.strip():
                    out[sanitized_k] = mask_serial(v)
                    continue
                if isinstance(v, (list, tuple)):
                    out[sanitized_k] = [
                        mask_serial(item)
                        if isinstance(item, str) and item.strip()
                        else _sanitize_value(item, known_serials=serials, _depth=_depth + 1)
                        for item in v
                    ]
                    continue
            out[sanitized_k] = _sanitize_value(v, known_serials=serials, _depth=_depth + 1)
        return out
    return value


def sanitize_task_slug(task: str, *, serial: str | None = None) -> str:
    known: tuple[str, ...] = ()
    if serial:
        clean_serial = str(serial).strip()
        if len(clean_serial) >= 4 and not clean_serial.startswith("..."):
            known = (clean_serial,)
    cleaned = _sanitize_text(str(task or "").strip(), known_serials=known)
    slug = SLUG_RE.sub("-", cleaned).strip("-._")
    return slug or "dogfood"


def validate_max_seconds(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Invalid max_seconds: {value!r} (must be an integer)")
    if value < 1 or value > MAX_SECONDS_LIMIT:
        raise ValueError(
            f"Invalid max_seconds: {value!r} (must be between 1 and {MAX_SECONDS_LIMIT})"
        )
    return value


def classify_platform(os_text: str) -> str:
    low = str(os_text or "").lower()
    if any(tok in low for tok in ("ios", "ipad", "iphone")):
        return "ios"
    return "android"


def fetch_ephemeral_token(base_url: str, *, timeout: float = 5.0) -> str | None:
    env_tok = os.environ.get("DEVICELAB_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        with urllib.request.urlopen(f"{base_url}/", timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except (urllib.error.URLError, OSError, TimeoutError):
        return None
    match = TOKEN_META_RE.search(html)
    return match.group(1) if match else None


def _http_get_json(
    url: str,
    *,
    token: str | None = None,
    timeout: float = 10.0,
) -> Any:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_devices(base_url: str, *, token: str | None = None) -> list[dict[str, Any]]:
    data = _http_get_json(f"{base_url}/api/devices", token=token)
    if isinstance(data, dict):
        raw = data.get("devices")
        if isinstance(raw, list):
            return [d for d in raw if isinstance(d, dict)]
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    raise ValueError("Unexpected /api/devices response shape")


def resolve_device(devices: list[dict[str, Any]], query: str) -> dict[str, Any]:
    """Resolve a device by exact serial, case-insensitive name, or serial suffix."""
    needle = str(query or "").strip()
    if not needle:
        raise ValueError("Device selector (--device) must be non-empty")
    needle_low = needle.lower()

    exact_serial = [d for d in devices if str(d.get("serial", "")) == needle]
    if len(exact_serial) == 1:
        return _normalize_device(exact_serial[0])

    exact_name = [d for d in devices if str(d.get("name", "")).strip().lower() == needle_low]
    if len(exact_name) == 1:
        return _normalize_device(exact_name[0])
    if len(exact_name) > 1:
        masked = ", ".join(mask_serial(str(d.get("serial", ""))) for d in exact_name)
        raise ValueError(f"Ambiguous device name {mask_serial(needle)!r}; matches: {masked}")

    suffix_matches = [
        d for d in devices if str(d.get("serial", "")).lower().endswith(needle_low)
    ]
    if len(suffix_matches) == 1:
        return _normalize_device(suffix_matches[0])
    if len(suffix_matches) > 1:
        masked = ", ".join(mask_serial(str(d.get("serial", ""))) for d in suffix_matches)
        raise ValueError(f"Ambiguous device suffix {mask_serial(needle)!r}; matches: {masked}")

    raise ValueError(f"Device not found for selector {mask_serial(needle)!r}")


def _normalize_device(raw: dict[str, Any]) -> dict[str, Any]:
    serial = str(raw.get("serial") or "").strip()
    if not serial:
        raise ValueError("Matched device has empty serial")
    name = str(raw.get("name") or "").strip() or mask_serial(serial)
    platform = classify_platform(str(raw.get("os") or ""))
    return {
        "serial": serial,
        "serial_masked": mask_serial(serial),
        "name": name,
        "platform": platform,
    }


def build_recording_command(
    *,
    platform: str,
    serial: str,
    output_mp4: Path,
    max_seconds: int = DEFAULT_MAX_SECONDS,
    base_url: str | None = None,
    ffmpeg_bin: str | None = None,
    scrcpy_bin: str | None = None,
) -> list[str]:
    """Build OS-specific low-bitrate VLM-friendly recording argv (shell=False)."""
    bounded_sec = validate_max_seconds(max_seconds)
    root_url = (base_url or get_base_url()).rstrip("/")
    if platform == "ios":
        bin_path = ffmpeg_bin or os.environ.get("DEVICELAB_FFMPEG_BIN", DEFAULT_FFMPEG_BIN)
        quoted_serial = urllib.parse.quote(serial, safe="")
        stream_url = f"{root_url}/api/devices/{quoted_serial}/wda/mjpeg"
        return [
            bin_path,
            "-y",
            "-use_wallclock_as_timestamps",
            "1",
            "-f",
            "mpjpeg",
            "-i",
            stream_url,
            "-t",
            str(bounded_sec),
            "-vf",
            "setpts=PTS-STARTPTS,fps=4,scale='min(720,iw)':-2",
            "-fps_mode",
            "cfr",
            "-c:v",
            "h264_videotoolbox",
            "-b:v",
            "800k",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]
    if platform == "android":
        bin_path = scrcpy_bin or os.environ.get("DEVICELAB_SCRCPY_BIN", DEFAULT_SCRCPY_BIN)
        return [
            bin_path,
            "-s",
            serial,
            "--no-window",
            "--no-playback",
            "--no-audio",
            "--max-size=720",
            "--max-fps=5",
            "--video-bit-rate=800K",
            f"--time-limit={bounded_sec}",
            f"--record={output_mp4}",
        ]
    raise ValueError(f"Unsupported platform: {platform!r}")


def fetch_latest_seq(base_url: str, serial: str, *, token: str | None = None) -> int:
    quoted = urllib.parse.quote(serial, safe="")
    url = f"{base_url}/api/action-history?serial={quoted}&limit=1&order=desc"
    try:
        data = _http_get_json(url, token=token)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return 0
    if isinstance(data, dict):
        val = data.get("latest_seq")
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return 0


def fetch_action_history_since(
    base_url: str,
    serial: str,
    before_seq: int,
    *,
    token: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    quoted = urllib.parse.quote(serial, safe="")
    url = (
        f"{base_url}/api/action-history"
        f"?serial={quoted}&since_seq={max(0, int(before_seq))}&limit={limit}&order=asc"
    )
    masked = mask_serial(serial)
    items: list[dict[str, Any]] = []
    after_seq = int(before_seq)
    try:
        data = _http_get_json(url, token=token)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return {
            "serial_masked": masked,
            "before_seq": int(before_seq),
            "after_seq": after_seq,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        }

    raw_items = data.get("items") if isinstance(data, dict) else []
    if isinstance(data, dict) and isinstance(data.get("latest_seq"), int):
        after_seq = max(after_seq, int(data["latest_seq"]))

    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            seq_val = entry.get("seq")
            if isinstance(seq_val, int) and seq_val <= before_seq:
                continue
            if isinstance(seq_val, int):
                after_seq = max(after_seq, seq_val)
            sanitized = _sanitize_value(entry, serial=serial)
            if not isinstance(sanitized, dict):
                continue
            if "serial" in sanitized:
                sanitized["serial"] = masked
            items.append(sanitized)

    failed_count = sum(1 for it in items if it.get("ok") is False)
    max_elapsed_ms = 0
    for it in items:
        elapsed = it.get("elapsed_ms")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            max_elapsed_ms = max(max_elapsed_ms, int(round(elapsed)))

    return {
        "serial_masked": masked,
        "before_seq": int(before_seq),
        "after_seq": after_seq,
        "count": len(items),
        "failed_count": failed_count,
        "max_elapsed_ms": max_elapsed_ms,
        "items": items,
    }


def probe_video_duration_sec(
    video_path: Path,
    *,
    ffprobe_bin: str | None = None,
) -> float | None:
    if not video_path.exists() or video_path.stat().st_size == 0:
        return None
    bin_path = ffprobe_bin or os.environ.get("DEVICELAB_FFPROBE_BIN", DEFAULT_FFPROBE_BIN)
    try:
        proc = subprocess.run(
            [
                bin_path,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        return round(float(raw), 3)
    except ValueError:
        return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_popen(proc: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    """Signal process group for real session-leader Popen instances, else send_signal."""
    if isinstance(proc, subprocess.Popen):
        try:
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    with contextlib.suppress(ProcessLookupError, OSError):
        if sig == signal.SIGTERM:
            proc.terminate()
        elif sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.send_signal(sig)


def _stop_popen(
    proc: subprocess.Popen[bytes],
    *,
    sigint_timeout: float = 8.0,
    sigterm_timeout: float = 3.0,
) -> int | None:
    rc = proc.poll()
    if rc is not None:
        return int(rc)
    for sig, wait_sec in (
        (signal.SIGINT, sigint_timeout),
        (signal.SIGTERM, sigterm_timeout),
        (signal.SIGKILL, 2.0),
    ):
        _signal_popen(proc, sig)
        try:
            waited = proc.wait(timeout=wait_sec)
            return int(waited) if isinstance(waited, int) else proc.poll()
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            break
    final_rc = proc.poll()
    return int(final_rc) if isinstance(final_rc, int) else None


def _stop_pid(
    pid: int,
    *,
    sigint_timeout: float = 8.0,
    sigterm_timeout: float = 3.0,
    poll_interval: float = 0.1,
) -> None:
    if not _is_pid_alive(pid):
        return
    use_pg = False
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        use_pg = os.getpgid(pid) == pid
    for sig, wait_sec in (
        (signal.SIGINT, sigint_timeout),
        (signal.SIGTERM, sigterm_timeout),
        (signal.SIGKILL, 2.0),
    ):
        try:
            if use_pg:
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
        except ProcessLookupError:
            return
        except (PermissionError, OSError):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if not _is_pid_alive(pid):
                return
            time.sleep(poll_interval)


def evaluate_recording_health(
    video_bytes: int,
    video_duration_sec: float | None,
) -> tuple[bool, str | None]:
    """Return (recording_ok, error_message) verifying finalized video size and duration."""
    if video_bytes <= MIN_VALID_VIDEO_BYTES:
        return False, f"video_bytes={video_bytes} <= {MIN_VALID_VIDEO_BYTES}"
    if (
        video_duration_sec is None
        or isinstance(video_duration_sec, bool)
        or not math.isfinite(float(video_duration_sec))
        or float(video_duration_sec) <= 0.0
    ):
        return False, f"invalid video_duration_sec={video_duration_sec!r}"
    return True, None


def _create_output_dir(output_root: Path, task: str, *, serial: str | None = None) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    slug = sanitize_task_slug(task, serial=serial)
    out_dir = output_root / f"{stamp}_{slug}"
    suffix = 1
    while out_dir.exists():
        out_dir = output_root / f"{stamp}_{slug}_{suffix}"
        suffix += 1
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def _write_json(path: Path, payload: dict[str, Any], *, private: bool = False) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if not private:
        path.write_text(text, encoding="utf-8")
        return
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fd = -1
            fp.write(text)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _read_private_json_text(path: Path) -> str:
    if not hasattr(os, "O_NOFOLLOW") and path.is_symlink():
        raise OSError(errno.ELOOP, "Refusing to follow symlink", str(path))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "State file is not a regular file", str(path))
        with os.fdopen(fd, "r", encoding="utf-8") as fp:
            fd = -1
            return fp.read()
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def compute_recording_sync_meta(
    popen_at_epoch: float,
    recording_exited_at_epoch: float,
    video_duration_sec: float | None,
    *,
    platform: str = "ios",
) -> tuple[float, float, float, str]:
    """Compute recording start epoch and source label.

    iOS (CFR ffmpeg) uses exit time minus probed duration (duration_backcalc).
    Android (VFR scrcpy) never uses duration_backcalc because static trailing
    intervals compress video_duration_sec, and scrcpy buffers stdout when
    redirected to a file so it goes straight to popen_fallback.
    """
    popen_r = round(float(popen_at_epoch), 3)
    exited_r = round(max(popen_r, float(recording_exited_at_epoch)), 3)
    if platform == "android":
        return popen_r, exited_r, popen_r, "popen_fallback"
    if (
        video_duration_sec is not None
        and not isinstance(video_duration_sec, bool)
        and math.isfinite(float(video_duration_sec))
        and float(video_duration_sec) > 0.0
    ):
        backcalc = exited_r - float(video_duration_sec)
        clamped = max(popen_r, min(exited_r, backcalc))
        return popen_r, exited_r, round(clamped, 3), "duration_backcalc"
    return popen_r, exited_r, popen_r, "popen_fallback"


def annotate_action_history_offsets(
    history_payload: dict[str, Any],
    recording_started_at_epoch: float | None,
) -> dict[str, Any]:
    """Annotate each action item with signed video_offset_sec (negative values preserved)."""
    valid_start = (
        isinstance(recording_started_at_epoch, (int, float))
        and not isinstance(recording_started_at_epoch, bool)
        and math.isfinite(float(recording_started_at_epoch))
    )
    items = history_payload.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            ts = item.get("ts")
            if (
                valid_start
                and isinstance(ts, (int, float))
                and not isinstance(ts, bool)
                and math.isfinite(float(ts))
            ):
                item["video_offset_sec"] = round(float(ts) - float(recording_started_at_epoch), 2)
            else:
                item["video_offset_sec"] = None
    return history_payload


def _truncate_text(value: str | None, *, max_len: int = 4000) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text[:max_len] if len(text) > max_len else text


def _is_system_root_symlink(parent: Path) -> bool:
    if str(parent) not in _SYSTEM_ROOT_SYMLINKS:
        return False
    try:
        target = os.readlink(parent)
    except OSError:
        return False
    expected = f"private/{parent.name}"
    return target in (expected, f"/{expected}")


def _has_symlinked_parent(path: Path) -> bool:
    for parent in path.parents:
        if not str(parent) or parent == Path(parent.anchor):
            continue
        try:
            st = os.lstat(parent)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            if _is_system_root_symlink(parent):
                continue
            return True
    return False


def _read_bounded_trace_file(
    trace_json: str,
    *,
    max_bytes: int,
) -> tuple[str | None, dict[str, Any] | None]:
    """Read a regular non-symlink trace file up to max_bytes, or return inline text."""
    if len(trace_json) >= 1024 or "\x00" in trace_json:
        return trace_json, None

    candidate = Path(trace_json)
    try:
        if candidate.is_symlink():
            return None, {"parse_error": "symlink_not_allowed"}
    except (OSError, ValueError):
        return trace_json, None

    try:
        lstat_res = os.lstat(candidate)
    except (FileNotFoundError, NotADirectoryError):
        return trace_json, None
    except OSError as exc:
        if exc.errno in (errno.ENAMETOOLONG, errno.EINVAL):
            return trace_json, None
        return None, {"parse_error": f"read_failed: {type(exc).__name__}"}

    if stat.S_ISLNK(lstat_res.st_mode) or _has_symlinked_parent(candidate):
        return None, {"parse_error": "symlink_not_allowed"}
    if not stat.S_ISREG(lstat_res.st_mode):
        return None, {"parse_error": "not_a_regular_file"}
    if lstat_res.st_size > max_bytes:
        return None, {
            "parse_error": "trace_file_too_large",
            "file_bytes": lstat_res.st_size,
            "max_bytes": max_bytes,
        }

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(candidate, open_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, {"parse_error": "symlink_not_allowed"}
        return None, {"parse_error": f"read_failed: {type(exc).__name__}"}

    try:
        with os.fdopen(fd, "rb") as fp:
            fstat_res = os.fstat(fp.fileno())
            if not stat.S_ISREG(fstat_res.st_mode):
                return None, {"parse_error": "not_a_regular_file"}
            if fstat_res.st_size > max_bytes:
                return None, {
                    "parse_error": "trace_file_too_large",
                    "file_bytes": fstat_res.st_size,
                    "max_bytes": max_bytes,
                }
            raw_bytes = fp.read(max_bytes + 1)
    except OSError as exc:
        return None, {"parse_error": f"read_failed: {type(exc).__name__}"}

    if len(raw_bytes) > max_bytes:
        return None, {"parse_error": "trace_file_too_large", "max_bytes": max_bytes}
    return raw_bytes.decode("utf-8", errors="replace"), None


def _build_agent_trace_payload(
    *,
    trace_json: str | None = None,
    final_response: str | None = None,
    agent_status: str | None = None,
    max_bytes: int = 256 * 1024,
    serial: str | None = None,
) -> dict[str, Any] | None:
    """Build sanitized bounded agent_trace.json payload if any field is provided."""
    if trace_json is None and final_response is None and agent_status is None:
        return None
    parsed_trace: Any = None
    if trace_json is not None:
        raw_text, file_error = _read_bounded_trace_file(trace_json, max_bytes=max_bytes)
        if file_error is not None:
            parsed_trace = file_error
        else:
            text_to_parse = raw_text or ""
            raw_size = len(text_to_parse.encode("utf-8"))
            if raw_size > max_bytes:
                parsed_trace = {
                    "parse_error": "trace_payload_too_large",
                    "payload_bytes": raw_size,
                    "max_bytes": max_bytes,
                }
            else:
                try:
                    parsed_trace = json.loads(text_to_parse)
                except (ValueError, RecursionError) as exc:
                    parsed_trace = {"parse_error": str(exc)[:200]}

    raw_payload: dict[str, Any] = {
        "agent_status": agent_status,
        "final_response": final_response,
        "trace": parsed_trace,
    }
    sanitized_payload = _sanitize_value(raw_payload, serial=serial)
    payload: dict[str, Any] = {
        "agent_status": _truncate_text(sanitized_payload.get("agent_status"), max_len=64),
        "final_response": _truncate_text(sanitized_payload.get("final_response"), max_len=4000),
        "trace": sanitized_payload.get("trace"),
    }
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_bytes:
        payload["trace"] = {"truncated": True, "original_bytes": len(encoded)}
    return payload


def _sanitize_recorder_log(log_path: Path, *, serial: str | None = None) -> None:
    """Scrub sensitive serials, credentials, and host paths from recorder.log in place."""
    try:
        lstat_res = os.lstat(log_path)
    except OSError:
        return
    if stat.S_ISLNK(lstat_res.st_mode) or not stat.S_ISREG(lstat_res.st_mode):
        return
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    known = _collect_known_serials(None, serial=serial)
    if serial:
        quoted = urllib.parse.quote(str(serial).strip(), safe="")
        if quoted and quoted not in known and len(quoted) >= 4:
            known = tuple(sorted({*known, quoted}, key=len, reverse=True))
    sanitized = _sanitize_text(raw, known_serials=known)
    if sanitized != raw:
        with contextlib.suppress(OSError):
            log_path.write_text(sanitized, encoding="utf-8")


def _finalize_bundle(
    *,
    out_dir: Path,
    recording_path: Path,
    task: str,
    platform: str,
    device_name: str,
    serial: str,
    started_at: str,
    before_seq: int,
    base_url: str,
    token: str | None,
    popen_at_epoch: float | None = None,
    recording_exited_at_epoch: float | None = None,
    recorder_returncode: int | None = None,
    command_returncode: int | None = None,
    prompt: str | None = None,
    trace_json: str | None = None,
    final_response: str | None = None,
    agent_status: str | None = None,
) -> dict[str, Any]:
    _sanitize_recorder_log(out_dir / "recorder.log", serial=serial)
    ended_epoch = (
        float(recording_exited_at_epoch)
        if recording_exited_at_epoch is not None
        else time.time()
    )
    start_epoch_fallback = float(popen_at_epoch) if popen_at_epoch is not None else ended_epoch
    ended_at = datetime.now(UTC).isoformat()

    video_bytes = recording_path.stat().st_size if recording_path.exists() else 0
    video_duration_sec = probe_video_duration_sec(recording_path)
    recording_ok, recording_error = evaluate_recording_health(video_bytes, video_duration_sec)
    popen_r, exited_r, rec_started_epoch, rec_started_source = compute_recording_sync_meta(
        start_epoch_fallback,
        ended_epoch,
        video_duration_sec,
        platform=platform,
    )

    history_payload = fetch_action_history_since(
        base_url, serial, before_seq, token=token
    )
    history_payload["popen_at_epoch"] = popen_r
    history_payload["recording_exited_at_epoch"] = exited_r
    history_payload["recording_started_at_epoch"] = rec_started_epoch
    history_payload["recording_started_at_source"] = rec_started_source
    annotate_action_history_offsets(history_payload, rec_started_epoch)
    _write_json(out_dir / "action_history.json", history_payload)

    meta: dict[str, Any] = {
        "task": sanitize_task_slug(task, serial=serial),
        "platform": platform,
        "device_name": _sanitize_value(device_name, serial=serial),
        "serial_masked": mask_serial(serial),
        "started_at": started_at,
        "ended_at": ended_at,
        "popen_at_epoch": popen_r,
        "recording_exited_at_epoch": exited_r,
        "recording_started_at_epoch": rec_started_epoch,
        "recording_started_at_source": rec_started_source,
        "before_seq": int(before_seq),
        "after_seq": int(history_payload["after_seq"]),
        "video_bytes": video_bytes,
        "video_duration_sec": video_duration_sec,
        "recording_ok": recording_ok,
        "recorder_returncode": recorder_returncode,
        "recording_error": recording_error,
        "action_history_count": int(history_payload["count"]),
        "action_history_failed_count": int(history_payload["failed_count"]),
    }
    if command_returncode is not None:
        meta["command_returncode"] = int(command_returncode)
    sanitized_prompt = (
        _sanitize_value(prompt, serial=serial) if prompt is not None else None
    )
    clean_prompt = _truncate_text(sanitized_prompt, max_len=4000)
    if clean_prompt is not None:
        meta["prompt"] = clean_prompt

    trace_payload = _build_agent_trace_payload(
        trace_json=trace_json,
        final_response=final_response,
        agent_status=agent_status,
        serial=serial,
    )
    if trace_payload is not None:
        _write_json(out_dir / "agent_trace.json", trace_payload)
        meta["has_agent_trace"] = True

    _write_json(out_dir / "meta.json", meta)
    result: dict[str, Any] = {
        **meta,
        "output_dir": str(out_dir),
        "recording_path": str(recording_path),
        "action_history_path": str(out_dir / "action_history.json"),
        "meta_path": str(out_dir / "meta.json"),
    }
    if trace_payload is not None:
        result["agent_trace_path"] = str(out_dir / "agent_trace.json")
    return result


def _wait_for_first_frame(
    log_path: Path,
    proc: Any,
    *,
    timeout_sec: float | None = None,
    poll_interval_sec: float = FIRST_FRAME_POLL_INTERVAL_SEC,
) -> bool:
    """Wait briefly for iOS ffmpeg to log frame >= 1; return False on timeout or early exit."""
    eff_timeout = (
        FIRST_FRAME_WAIT_TIMEOUT_SEC if timeout_sec is None else float(timeout_sec)
    )
    if eff_timeout <= 0.0:
        return False
    deadline = time.monotonic() + eff_timeout
    while True:
        try:
            if log_path.exists():
                text = log_path.read_text(encoding="utf-8", errors="ignore")
                if FIRST_FRAME_RE.search(text):
                    return True
        except OSError:
            pass
        poll_fn = getattr(proc, "poll", None)
        if callable(poll_fn) and poll_fn() is not None:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        time.sleep(min(float(poll_interval_sec), remaining))


def _launch_recorder(cmd: list[str], log_path: Path) -> subprocess.Popen[bytes]:
    with log_path.open("ab") as log_fp:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            shell=False,
        )


def cmd_run(
    *,
    device_query: str,
    task: str,
    max_seconds: int,
    command: list[str],
    output_root: Path | None = None,
    base_url: str | None = None,
    prompt: str | None = None,
    trace_json: str | None = None,
    final_response: str | None = None,
    agent_status: str | None = None,
) -> tuple[dict[str, Any], int]:
    if not command:
        raise ValueError("run mode requires a command after '--'")
    bounded_sec = validate_max_seconds(max_seconds)
    root_url = (base_url or get_base_url()).rstrip("/")
    out_root = output_root if output_root is not None else get_dogfood_root()
    token = fetch_ephemeral_token(root_url)
    dev = resolve_device(fetch_devices(root_url, token=token), device_query)

    before_seq = fetch_latest_seq(root_url, dev["serial"], token=token)
    out_dir = _create_output_dir(out_root, task, serial=dev["serial"])
    recording_path = out_dir / "recording.mp4"
    log_path = out_dir / "recorder.log"
    rec_cmd = build_recording_command(
        platform=dev["platform"],
        serial=dev["serial"],
        output_mp4=recording_path,
        max_seconds=bounded_sec,
        base_url=root_url,
    )
    started_at = datetime.now(UTC).isoformat()
    popen_at_epoch = round(time.time(), 3)
    rec_proc = _launch_recorder(rec_cmd, log_path)
    if dev["platform"] == "ios":
        _wait_for_first_frame(log_path, rec_proc)
    cmd_rc = 1
    try:
        completed = subprocess.run(command, check=False, shell=False)
        cmd_rc = int(completed.returncode)
    except Exception as exc:
        cmd_rc = 1
        safe_err = _sanitize_text(str(exc), known_serials=(dev["serial"],))
        print(f"Wrapped command failed: {safe_err}", file=sys.stderr)
    finally:
        recorder_rc = _stop_popen(rec_proc)
        recording_exited_at_epoch = round(time.time(), 3)
        summary = _finalize_bundle(
            out_dir=out_dir,
            recording_path=recording_path,
            task=task,
            platform=dev["platform"],
            device_name=dev["name"],
            serial=dev["serial"],
            started_at=started_at,
            before_seq=before_seq,
            base_url=root_url,
            token=token,
            popen_at_epoch=popen_at_epoch,
            recording_exited_at_epoch=recording_exited_at_epoch,
            recorder_returncode=recorder_rc,
            command_returncode=cmd_rc,
            prompt=prompt,
            trace_json=trace_json,
            final_response=final_response,
            agent_status=agent_status,
        )
    if not summary.get("recording_ok"):
        print(
            f"[dogfood_capture] ERROR: recording invalid ({summary.get('recording_error')})",
            file=sys.stderr,
        )
    final_rc = cmd_rc if cmd_rc != 0 else (0 if summary.get("recording_ok") else 2)
    return summary, final_rc


def _parse_state_pid(raw: Any) -> int:
    """Return strictly positive non-bool int PID, else 0."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 0


def cmd_start(
    *,
    device_query: str,
    task: str,
    max_seconds: int,
    output_root: Path | None = None,
    base_url: str | None = None,
    prompt: str | None = None,
) -> dict[str, Any]:
    bounded_sec = validate_max_seconds(max_seconds)
    root_url = (base_url or get_base_url()).rstrip("/")
    out_root = output_root if output_root is not None else get_dogfood_root()
    state_path = get_active_state_path(out_root)

    if state_path.exists() or state_path.is_symlink():
        try:
            raw_state_text = _read_private_json_text(state_path)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EINVAL) or state_path.is_symlink():
                raise RuntimeError(
                    f"Refusing symlink or non-regular .active_capture.json: {exc}"
                ) from exc
            raw_state_text = ""
        try:
            loaded = json.loads(raw_state_text) if raw_state_text else {}
        except ValueError:
            loaded = {}
        existing = loaded if isinstance(loaded, dict) else {}
        existing_pid = _parse_state_pid(existing.get("pid"))
        if existing_pid > 0 and _is_pid_alive(existing_pid):
            raise RuntimeError(
                f"Capture already active (pid={existing_pid}, "
                f"device={existing.get('serial_masked', '...')})"
            )
        with contextlib.suppress(OSError):
            state_path.unlink(missing_ok=True)

    token = fetch_ephemeral_token(root_url)
    dev = resolve_device(fetch_devices(root_url, token=token), device_query)
    before_seq = fetch_latest_seq(root_url, dev["serial"], token=token)
    out_dir = _create_output_dir(out_root, task, serial=dev["serial"])
    recording_path = out_dir / "recording.mp4"
    log_path = out_dir / "recorder.log"
    rec_cmd = build_recording_command(
        platform=dev["platform"],
        serial=dev["serial"],
        output_mp4=recording_path,
        max_seconds=bounded_sec,
        base_url=root_url,
    )
    started_at = datetime.now(UTC).isoformat()
    popen_at_epoch = round(time.time(), 3)
    rec_proc = _launch_recorder(rec_cmd, log_path)
    try:
        if dev["platform"] == "ios":
            _wait_for_first_frame(log_path, rec_proc)

        sanitized_device_name = _sanitize_value(dev["name"], serial=dev["serial"])
        state_payload: dict[str, Any] = {
            "pid": int(rec_proc.pid),
            "task": sanitize_task_slug(task, serial=dev["serial"]),
            "platform": dev["platform"],
            "device_name": sanitized_device_name,
            "serial": dev["serial"],
            "serial_masked": dev["serial_masked"],
            "started_at": started_at,
            "popen_at_epoch": popen_at_epoch,
            "max_seconds": bounded_sec,
            "before_seq": int(before_seq),
            "output_dir": str(out_dir),
            "recording_path": str(recording_path),
            "base_url": root_url,
        }
        sanitized_prompt = (
            _sanitize_value(prompt, serial=dev["serial"]) if prompt is not None else None
        )
        clean_prompt = _truncate_text(sanitized_prompt, max_len=4000)
        if clean_prompt is not None:
            state_payload["prompt"] = clean_prompt
        _write_json(state_path, state_payload, private=True)
    except BaseException:
        with contextlib.suppress(OSError):
            if hasattr(rec_proc, "poll") and hasattr(rec_proc, "wait"):
                _stop_popen(rec_proc)
            elif hasattr(rec_proc, "terminate"):
                rec_proc.terminate()
            elif hasattr(rec_proc, "kill"):
                rec_proc.kill()
        raise

    return {
        "status": "recording",
        "pid": int(rec_proc.pid),
        "task": state_payload["task"],
        "platform": state_payload["platform"],
        "device_name": state_payload["device_name"],
        "serial_masked": state_payload["serial_masked"],
        "started_at": started_at,
        "max_seconds": bounded_sec,
        "before_seq": int(before_seq),
        "output_dir": str(out_dir),
        "recording_path": str(recording_path),
    }


def cmd_stop(
    *,
    output_root: Path | None = None,
    base_url: str | None = None,
    trace_json: str | None = None,
    final_response: str | None = None,
    agent_status: str | None = None,
) -> dict[str, Any]:
    out_root = output_root if output_root is not None else get_dogfood_root()
    state_path = get_active_state_path(out_root)
    if not state_path.exists() and not state_path.is_symlink():
        raise RuntimeError("No active capture found (.active_capture.json missing)")

    try:
        raw_state_text = _read_private_json_text(state_path)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EINVAL) or state_path.is_symlink():
            raise RuntimeError(
                f"Refusing symlink or non-regular .active_capture.json: {exc}"
            ) from exc
        with contextlib.suppress(OSError):
            state_path.unlink(missing_ok=True)
        raise RuntimeError(f"Corrupt .active_capture.json removed: {exc}") from exc

    try:
        loaded_state = json.loads(raw_state_text)
    except ValueError as exc:
        with contextlib.suppress(OSError):
            state_path.unlink(missing_ok=True)
        raise RuntimeError(f"Corrupt .active_capture.json removed: {exc}") from exc

    if not isinstance(loaded_state, dict):
        with contextlib.suppress(OSError):
            state_path.unlink(missing_ok=True)
        raise RuntimeError("Corrupt .active_capture.json removed: expected JSON object")

    raw_output_dir = loaded_state.get("output_dir")
    raw_recording_path = loaded_state.get("recording_path")
    if (
        not isinstance(raw_output_dir, str)
        or not raw_output_dir.strip()
        or not isinstance(raw_recording_path, str)
        or not raw_recording_path.strip()
    ):
        with contextlib.suppress(OSError):
            state_path.unlink(missing_ok=True)
        raise RuntimeError(
            "Corrupt .active_capture.json removed: missing output_dir or recording_path"
        )

    state = loaded_state
    pid = _parse_state_pid(state.get("pid"))
    root_url = (base_url or str(state.get("base_url") or get_base_url())).rstrip("/")
    token = fetch_ephemeral_token(root_url)
    out_dir = Path(raw_output_dir)
    recording_path = Path(raw_recording_path)
    try:
        if pid > 0:
            _stop_pid(pid)
        recording_exited_at_epoch = round(time.time(), 3)
        raw_popen = state.get("popen_at_epoch")
        if (
            isinstance(raw_popen, (int, float))
            and not isinstance(raw_popen, bool)
            and math.isfinite(float(raw_popen))
            and float(raw_popen) > 0.0
        ):
            popen_at_epoch = float(raw_popen)
        else:
            try:
                popen_at_epoch = datetime.fromisoformat(
                    str(state.get("started_at") or "")
                ).timestamp()
            except ValueError:
                popen_at_epoch = recording_exited_at_epoch
        return _finalize_bundle(
            out_dir=out_dir,
            recording_path=recording_path,
            task=str(state.get("task") or "dogfood"),
            platform=str(state.get("platform") or "android"),
            device_name=str(state.get("device_name") or ""),
            serial=str(state.get("serial") or ""),
            started_at=str(state.get("started_at") or datetime.now(UTC).isoformat()),
            before_seq=int(state.get("before_seq") or 0),
            base_url=root_url,
            token=token,
            popen_at_epoch=popen_at_epoch,
            recording_exited_at_epoch=recording_exited_at_epoch,
            prompt=state.get("prompt") if isinstance(state.get("prompt"), str) else None,
            trace_json=trace_json,
            final_response=final_response,
            agent_status=agent_status,
        )
    finally:
        with contextlib.suppress(OSError):
            state_path.unlink()


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    if "--" in argv:
        split_idx = argv.index("--")
        head, tail = argv[:split_idx], argv[split_idx + 1 :]
    else:
        head, tail = argv, []

    parser = argparse.ArgumentParser(
        description="Record iOS/Android screen video and pair it with DeviceLab action_history."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    run_p = sub.add_parser("run", help="Start recording, run a command, and stop safely.")
    run_p.add_argument("--device", required=True, help="Device name, full serial, or suffix.")
    run_p.add_argument("--task", required=True, help="Task slug for output bundle directory.")
    run_p.add_argument(
        "--max-seconds",
        type=int,
        default=DEFAULT_MAX_SECONDS,
        help=(
            f"Hard recording duration limit (1..{MAX_SECONDS_LIMIT}, "
            f"default {DEFAULT_MAX_SECONDS})."
        ),
    )
    run_p.add_argument(
        "--prompt", default=None, help="Optional original user prompt (max 4000 chars)."
    )
    run_p.add_argument(
        "--trace-json", default=None, help="Optional agent trace JSON string or file path."
    )
    run_p.add_argument(
        "--final-response", default=None, help="Optional agent final response summary."
    )
    run_p.add_argument("--agent-status", default=None, help="Optional agent self-reported status.")

    start_p = sub.add_parser("start", help="Start background recording.")
    start_p.add_argument("--device", required=True, help="Device name, full serial, or suffix.")
    start_p.add_argument("--task", required=True, help="Task slug for output bundle directory.")
    start_p.add_argument(
        "--max-seconds",
        type=int,
        default=DEFAULT_MAX_SECONDS,
        help=(
            f"Hard recording duration limit (1..{MAX_SECONDS_LIMIT}, "
            f"default {DEFAULT_MAX_SECONDS})."
        ),
    )
    start_p.add_argument(
        "--prompt", default=None, help="Optional original user prompt (max 4000 chars)."
    )

    stop_p = sub.add_parser(
        "stop", help="Stop active background recording and bundle action_history."
    )
    stop_p.add_argument(
        "--trace-json", default=None, help="Optional agent trace JSON string or file path."
    )
    stop_p.add_argument(
        "--final-response", default=None, help="Optional agent final response summary."
    )
    stop_p.add_argument("--agent-status", default=None, help="Optional agent self-reported status.")
    args = parser.parse_args(head)
    return args, tail


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args, cmd_tail = _parse_args(raw_argv)
        if args.subcommand == "run":
            summary, rc = cmd_run(
                device_query=args.device,
                task=args.task,
                max_seconds=args.max_seconds,
                command=cmd_tail,
                prompt=args.prompt,
                trace_json=args.trace_json,
                final_response=args.final_response,
                agent_status=args.agent_status,
            )
            print(json.dumps(summary, ensure_ascii=False))
            return rc
        if args.subcommand == "start":
            summary = cmd_start(
                device_query=args.device,
                task=args.task,
                max_seconds=args.max_seconds,
                prompt=args.prompt,
            )
            print(json.dumps(summary, ensure_ascii=False))
            return 0
        if args.subcommand == "stop":
            summary = cmd_stop(
                trace_json=args.trace_json,
                final_response=args.final_response,
                agent_status=args.agent_status,
            )
            print(json.dumps(summary, ensure_ascii=False))
            if not summary.get("recording_ok"):
                print(
                    "[dogfood_capture] ERROR: recording invalid "
                    f"({summary.get('recording_error')})",
                    file=sys.stderr,
                )
                return 2
            return 0
        raise ValueError(f"Unsupported subcommand: {args.subcommand}")
    except Exception as exc:
        safe_err = _sanitize_text(str(exc))
        print(json.dumps({"ok": False, "error": safe_err}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
