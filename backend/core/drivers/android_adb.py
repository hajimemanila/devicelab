"""Real Android ADB + uiautomator2 v3 + Playwright CDP driver.

Strictly follows HyperOS 4 / Android SDK 37 guardrails in AGENTS.md and SPEC.md:
- Never calls d.unlock() (uses KEYCODE_WAKEUP + 2 vertical swipes).
- Never calls d.send_keys() (uses clear_by_keys() in chunks of 5 + el.set_text()).
- Preserves empty EditText, Switch, and RadioButton nodes in compress_ui_xml().
- Foregrounds Chrome before CDP and always creates tabs via context.new_page().
- Verifies permissions with cmd appops get read-back (Verify-after-Write).
- Checks FLAG_SECURE black screen before VLM calls.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal

import httpx

from backend.core.drivers.base import (
    PNG_MAGIC,
    VISUAL_QA_JS,
    build_qa_issues,
    compress_ui_xml,
    is_black_screen,
)
from backend.core.errors import (
    DeviceLabDriverError,
    DeviceLabDriverTimeoutError,
    ErrorCode,
    ensure_recovery_fields,
    format_returncode_error,
    format_subprocess_error,
)
from backend.core.models import (
    ConsoleEntry,
    DeviceFormFactor,
    DeviceInfo,
    NetworkEntry,
    QaIssue,
    UiNode,
    WebInspectResult,
)
from backend.core.security import (
    validate_deep_link,
    validate_keycode,
    validate_serial,
    validate_url,
    validate_xpath,
)
from backend.core.wifi_store import (
    WifiTargetStore,
    parse_adb_wifi_targets,
    select_preferred_ipv4,
    validate_wifi_host,
    validate_wifi_target,
)

logger = logging.getLogger(__name__)

_PUSH_UPDATE_PACKAGES = frozenset({"com.discord"})
_OVERVIEW_SCROLL_SWIPE_X_PCT = 50.0
# (x1_pct, y1_pct, x2_pct, y2_pct, duration_ms)
# PgUp starts at y=45% to stay below browser toolbars/fixed headers and avoid pull-to-refresh.
_OVERVIEW_SCROLL_SWIPES: dict[str, tuple[float, float, float, float, int]] = {
    "KEYCODE_PAGE_DOWN": (
        _OVERVIEW_SCROLL_SWIPE_X_PCT,
        72.0,
        _OVERVIEW_SCROLL_SWIPE_X_PCT,
        28.0,
        260,
    ),
    "KEYCODE_PAGE_UP": (
        _OVERVIEW_SCROLL_SWIPE_X_PCT,
        45.0,
        _OVERVIEW_SCROLL_SWIPE_X_PCT,
        82.0,
        290,
    ),
}


def _parse_foreground_package(output: str) -> str | None:
    """Extract foreground Android package name from dumpsys window/activity output."""
    if not output:
        return None
    for key in ("mCurrentFocus", "mFocusedApp", "topResumedActivity", "mResumedActivity"):
        match = re.search(
            rf"{key}[^/\n]*\s([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)/",
            output,
        )
        if match:
            return match.group(1)
    return None


def resolve_adb_bin(adb_bin: str = "adb") -> str:
    """Resolve adb binary path even when spawned with a minimal PATH."""
    if adb_bin != "adb":
        return adb_bin
    found = shutil.which("adb")
    if found:
        return found
    homebrew_adb = Path("/opt/homebrew/bin/adb")
    if homebrew_adb.is_file():
        return str(homebrew_adb)
    return adb_bin


def build_cdp_forward_cmd(adb_bin: str, serial: str) -> list[str]:
    """Build argument list for dynamic per-serial Chrome CDP port forwarding."""
    return [
        adb_bin,
        "-s",
        validate_serial(serial),
        "forward",
        "tcp:0",
        "localabstract:chrome_devtools_remote",
    ]


def build_cdp_remove_cmd(adb_bin: str, serial: str, local_port: int) -> list[str]:
    """Build argument list to tear down a per-serial Chrome CDP port forward."""
    return [adb_bin, "-s", validate_serial(serial), "forward", "--remove", f"tcp:{int(local_port)}"]


def parse_thermal_headroom(output: str) -> float:
    """Parse `cmd thermalservice headroom 10` output (e.g. `Headroom in 10 seconds: 0.29790002`)."""
    if not output:
        return 1.0
    segment = output.rsplit(":", 1)[-1] if ":" in output else output
    match = re.search(r"[-+]?\d+(?:\.\d+)?", segment)
    if match:
        return round(float(match.group(0)), 4)
    all_matches = re.findall(r"[-+]?\d+(?:\.\d+)?", output)
    return round(float(all_matches[-1]), 4) if all_matches else 1.0


DEFAULT_MAX_CONCURRENT_ADB = 16
DEFAULT_ADB_WIFI_CONNECT_TIMEOUT_SEC = 2.0
DEFAULT_ADB_WIFI_COOLDOWN_SEC = 20.0
_QA_CACHE_TTL_SEC = 10.0


def is_wifi_serial(serial: str) -> bool:
    """Return True when an ADB serial is a TCP/Wi-Fi `host:port` identifier."""
    return ":" in serial


def deduplicate_usb_wifi_devices(
    devices: list[DeviceInfo],
    hw_serial_map: dict[str, str],
    store_entries: list[dict[str, str]] | None = None,
) -> list[DeviceInfo]:
    """Deduplicate USB and Wi-Fi transports sharing the same `ro.serialno` (USB preferred).

    - When both USB and Wi-Fi entries exist for the same non-empty hardware serial,
      only the USB entry is kept with `connection_type="usb"` and `wifi_target=<wifi_serial>`.
    - When only Wi-Fi is connected (USB unplugged), the Wi-Fi entry is kept with
      `connection_type="wifi"` and `wifi_target=<wifi_serial>`.
    - For USB entries with a registered Wi-Fi target in `store_entries`, `wifi_target`
      is populated even when the Wi-Fi socket is not currently listed.
    """
    store_by_hw: dict[str, str] = {}
    for entry in store_entries or []:
        hw = str(entry.get("hardware_serial") or "").strip()
        tgt = str(entry.get("target") or "").strip()
        if hw and tgt and hw not in store_by_hw:
            store_by_hw[hw] = tgt

    usb_by_hw: dict[str, DeviceInfo] = {}
    wifi_by_hw: dict[str, list[DeviceInfo]] = {}
    result: list[DeviceInfo] = []

    for dev in devices:
        is_wifi = is_wifi_serial(dev.serial)
        hw = (hw_serial_map.get(dev.serial) or "").strip()
        if is_wifi:
            dev.connection_type = "wifi"
            dev.wifi_target = dev.serial
            if hw:
                wifi_by_hw.setdefault(hw, []).append(dev)
        else:
            dev.connection_type = "usb"
            if hw:
                usb_by_hw[hw] = dev

    emitted_wifi_hw: set[str] = set()
    for dev in devices:
        is_wifi = is_wifi_serial(dev.serial)
        hw = (hw_serial_map.get(dev.serial) or "").strip()
        if is_wifi:
            if hw and hw in usb_by_hw:
                # Duplicate Wi-Fi transport suppressed in favor of USB.
                continue
            if hw:
                if hw in emitted_wifi_hw:
                    continue
                emitted_wifi_hw.add(hw)
            result.append(dev)
        else:
            if hw and hw in wifi_by_hw:
                dev.wifi_target = wifi_by_hw[hw][0].serial
            elif hw and hw in store_by_hw:
                dev.wifi_target = store_by_hw[hw]
            elif dev.serial in store_by_hw:
                dev.wifi_target = store_by_hw[dev.serial]
            result.append(dev)

    return result


def _is_adb_connect_success(res: subprocess.CompletedProcess[str]) -> bool:
    if res.returncode != 0:
        return False
    out = (res.stdout or "").strip().lower()
    if any(
        err in out
        for err in ("cannot connect", "failed to connect", "unable to connect", "error:")
    ):
        return False
    return "connected to " in out or "already connected to " in out

_VISUAL_QA_JS = VISUAL_QA_JS


def _build_qa_issues(raw_findings: Any) -> list[QaIssue]:
    return build_qa_issues(raw_findings, id_prefix="android")


def _parse_screen_size(output: str) -> tuple[int, int]:
    size_match = re.search(r"(\d+)x(\d+)", output)
    if size_match:
        return int(size_match.group(1)), int(size_match.group(2))
    return 1080, 2400


def parse_display_info(
    dumpsys_output: str, wm_size_output: str = ""
) -> tuple[int, int, int, bool]:
    """Parse current display size, density, and landscape rotation from dumpsys/wm size."""
    cur_match = re.search(r"\bcur=(\d+)x(\d+)", dumpsys_output)
    init_match = re.search(r"\binit=(\d+)x(\d+)\s+(\d+)dpi", dumpsys_output)

    if init_match:
        density = int(init_match.group(3))
    else:
        dpi_match = re.search(r"(\d+)dpi", dumpsys_output)
        density = int(dpi_match.group(1)) if dpi_match else 420

    rot_match = re.search(
        r"\bmRotation=(?:ROTATION_)?(0|90|180|270|1|2|3)\b", dumpsys_output
    )
    if not rot_match:
        rot_match = re.search(r"\bmCurrentRotation=ROTATION_(0|90|180|270)\b", dumpsys_output)
    if not rot_match:
        rot_match = re.search(r"\bSurfaceOrientation:\s*(0|1|2|3)\b", dumpsys_output)
    rot_val = rot_match.group(1) if rot_match else "0"
    is_landscape = rot_val in {"1", "3", "90", "270"}

    if cur_match:
        width, height = int(cur_match.group(1)), int(cur_match.group(2))
    else:
        if re.search(r"(\d+)x(\d+)", wm_size_output):
            base_w, base_h = _parse_screen_size(wm_size_output)
        elif init_match:
            base_w, base_h = int(init_match.group(1)), int(init_match.group(2))
        else:
            base_w, base_h = 1080, 2400
        if is_landscape and base_w < base_h:
            width, height = base_h, base_w
        else:
            width, height = base_w, base_h

    return width, height, density, is_landscape


def classify_form_factor(
    width: int, height: int, density: int = 420, characteristics: str = ""
) -> DeviceFormFactor:
    """Classify device form factor using ro.build.characteristics or sw600dp threshold."""
    if "tablet" in characteristics.lower():
        return DeviceFormFactor.TABLET
    effective_density = density if density > 0 else 420
    smallest_width_dp = min(width, height) / (effective_density / 160.0)
    return DeviceFormFactor.TABLET if smallest_width_dp >= 600.0 else DeviceFormFactor.PHONE


def _parse_battery_pct(output: str) -> int:
    match = re.search(r"^\s*level:\s*(\d+)", output, flags=re.MULTILINE)
    return int(match.group(1)) if match else 75


def _parse_shizuku_status(res: subprocess.CompletedProcess[str]) -> str:
    if res.returncode == 0 and "moe.shizuku.privileged.api" in res.stdout:
        return "ShizukuPlus / Shizuku-Next installed"
    return "Shizuku not installed"


_PACKAGE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")
_WEBAPK_PREFIX = "org.chromium.webapk."
_WEBAPK_MAX_LOOKUPS = 16
_WEBAPK_LOOKUP_TIMEOUT_SEC = 2.5
_WEBAPK_LOOKUP_CONCURRENCY = 4
_WEBAPK_TOTAL_BUDGET_SEC = 5.0
_WEBAPK_AUTHORITY_RE = re.compile(r'\bAuthority:\s*"([^"\s]+)"')
_WEBAPK_HOST_RE = re.compile(r'\bhost:\s*"([^"\s]+)"', re.IGNORECASE)


def parse_webapk_host(dumpsys_output: str) -> str | None:
    """Extract normalized authority/host from `dumpsys package <webapk_pkg>` output."""
    text = dumpsys_output or ""
    for pattern in (_WEBAPK_AUTHORITY_RE, _WEBAPK_HOST_RE):
        match = pattern.search(text)
        if match:
            candidate = match.group(1).strip().lower()
            if ":" in candidate and candidate.endswith(":wildcard"):
                candidate = candidate.rsplit(":", 1)[0]
            candidate = candidate.split(":", 1)[0].strip()
            if candidate:
                return candidate
    url_match = re.search(r"https?://([A-Za-z0-9.-]+)", text)
    if url_match:
        return url_match.group(1).strip().lower()
    return None
_NOTIF_RECORD_RE = re.compile(r"NotificationRecord\([^)]*\bpkg=([^\s,):]+)")
_NOTIF_TITLE_RE = re.compile(r"\bandroid\.title=(.+)$")
_NOTIF_TEXT_RE = re.compile(r"\bandroid\.text=(.+)$")
_IME_SHOWN_RE = re.compile(r"\bmInputShown=(true|false)\b")


def parse_ime_shown(output: str) -> bool:
    """Parse `dumpsys input_method` output to determine whether IME is currently shown."""
    match = _IME_SHOWN_RE.search(output or "")
    return bool(match and match.group(1) == "true")
_DUMPSYS_WRAPPED_VALUE_RE = re.compile(
    r"^(?:String|CharSequence|SpannableString|SpannedString|SpannableStringBuilder)"
    r"(?:\[\d+\])?\s*\((.*)\)$"
)


def parse_pm_list_packages(output: str) -> list[str]:
    """Parse `pm list packages` output into sorted deduplicated package IDs."""
    packages: set[str] = set()
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("package:"):
            continue
        remainder = line.removeprefix("package:").strip()
        tokens = remainder.split()
        if not tokens:
            continue
        if any(":" not in tok and "=" not in tok for tok in tokens[1:]):
            continue
        first = tokens[0]
        pkg = first.rsplit("=", 1)[-1].strip() if "=" in first else first
        if pkg and _PACKAGE_ID_RE.fullmatch(pkg):
            packages.add(pkg)
    return sorted(packages)


def _clean_dumpsys_extra_value(raw: str) -> str:
    cleaned = raw.rstrip("\r").strip()
    if not cleaned or cleaned in {"null", "None"}:
        return ""
    wrapped = _DUMPSYS_WRAPPED_VALUE_RE.match(cleaned)
    if wrapped:
        inner = wrapped.group(1).strip()
        return "" if inner in {"", "null", "None"} else inner
    return cleaned


def parse_dumpsys_notifications(output: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """Extract notification pkg, title, and text from `dumpsys notification --noredact`."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError(f"Invalid limit: {limit!r} (must be an integer)")
    max_items = max(0, limit)
    if max_items == 0 or not output:
        return []
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in output.splitlines():
        rec_match = _NOTIF_RECORD_RE.search(line)
        if rec_match:
            if current is not None:
                records.append(current)
            current = {"pkg": rec_match.group(1), "title": "", "text": ""}
            continue
        if current is None:
            continue
        if not current["title"]:
            title_match = _NOTIF_TITLE_RE.search(line)
            if title_match:
                current["title"] = _clean_dumpsys_extra_value(title_match.group(1))
                continue
        if not current["text"]:
            text_match = _NOTIF_TEXT_RE.search(line)
            if text_match:
                current["text"] = _clean_dumpsys_extra_value(text_match.group(1))
    if current is not None:
        records.append(current)
    return records[:max_items]


class AndroidAdbDriver:
    """Concrete Android driver isolated from core orchestration and tests."""

    def __init__(
        self,
        adb_bin: str = "adb",
        cdp_port: int = 0,
        max_concurrent_adb: int = DEFAULT_MAX_CONCURRENT_ADB,
        *,
        wifi_targets: list[str] | None = None,
        wifi_store: WifiTargetStore | None = None,
        wifi_connect_timeout_sec: float = DEFAULT_ADB_WIFI_CONNECT_TIMEOUT_SEC,
        wifi_cooldown_sec: float = DEFAULT_ADB_WIFI_COOLDOWN_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.adb_bin = resolve_adb_bin(adb_bin)
        self.cdp_port = int(cdp_port)
        self._max_concurrent_adb = max(1, int(max_concurrent_adb))
        self._adb_semaphore = asyncio.Semaphore(self._max_concurrent_adb)
        self._recent_qa_cache: dict[str, tuple[str, float, list[QaIssue]]] = {}
        self._current_urls: dict[str, str] = {}
        self._hw_serial_cache: dict[str, str] = {}
        self._wifi_store = wifi_store or WifiTargetStore()
        self._wifi_targets_override = (
            parse_adb_wifi_targets(",".join(wifi_targets)) if wifi_targets is not None else None
        )
        self._wifi_connect_timeout_sec = max(0.1, float(wifi_connect_timeout_sec))
        self._wifi_cooldown_sec = max(0.0, float(wifi_cooldown_sec))
        self._clock = clock
        self._wifi_cooldown_until: dict[str, float] = {}
        self._wifi_connect_lock = asyncio.Lock()

    def _get_wifi_targets(self) -> list[str]:
        if self._wifi_targets_override is not None:
            return list(self._wifi_targets_override)
        return self._wifi_store.merge_with_env()

    def _read_hw_serial(self, dev: Any, serial: str) -> str:
        cached = self._hw_serial_cache.get(serial)
        if cached is not None:
            return cached
        hw_serial = ""
        try:
            prop = getattr(dev, "prop", None)
            if prop is not None:
                hw_serial = str(prop.get("ro.serialno") or "").strip()
        except Exception:
            hw_serial = ""
        if not hw_serial and not is_wifi_serial(serial):
            hw_serial = serial
        if hw_serial:
            self._hw_serial_cache[serial] = hw_serial
        return hw_serial

    async def _resolve_hw_serial(self, serial: str) -> str:
        clean = validate_serial(serial)
        cached = self._hw_serial_cache.get(clean)
        if cached:
            return cached
        res = await self._adb(clean, "shell", "getprop", "ro.serialno", timeout=5.0)
        hw_serial = (res.stdout or "").strip() if res.returncode == 0 else ""
        if not hw_serial and not is_wifi_serial(clean):
            hw_serial = clean
        if hw_serial:
            self._hw_serial_cache[clean] = hw_serial
        return hw_serial

    async def enable_wifi_adb(
        self,
        serial: str,
        *,
        host: str | None = None,
        port: int = 5555,
    ) -> dict[str, Any]:
        """Enable TCP/IP ADB, connect `<host>:<port>`, and persist to Wi-Fi target store."""
        clean = validate_serial(serial)
        if isinstance(port, bool) or not isinstance(port, int) or port < 1 or port > 65535:
            raise ValueError(f"Invalid Wi-Fi ADB port: {port!r}")
        try:
            hw_serial = await self._resolve_hw_serial(clean)
        except subprocess.TimeoutExpired as exc:
            logger.warning("adb getprop ro.serialno timed out for %s: %s", clean, exc)
            raise DeviceLabDriverTimeoutError(
                f"adb getprop timed out ({format_subprocess_error(exc)})",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        except OSError as exc:
            logger.warning("adb getprop ro.serialno failed for %s: %s", clean, exc)
            raise DeviceLabDriverError(
                f"adb getprop failed: {format_subprocess_error(exc)}",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        if host is not None and host.strip():
            target_host = validate_wifi_host(host)
        else:
            ip_res = await self._adb_checked(
                clean,
                "shell",
                "ip",
                "-o",
                "-4",
                "addr",
                "show",
                operation="adb ip addr",
                timeout=5.0,
            )
            detected = select_preferred_ipv4(ip_res.stdout)
            if not detected:
                raise ValueError("Could not detect IPv4 address for device")
            target_host = validate_wifi_host(detected)

        target = validate_wifi_target(f"{target_host}:{port}")
        await self._adb_checked(
            clean,
            "tcpip",
            str(port),
            operation="adb tcpip",
            timeout=5.0,
        )

        try:
            conn_res = await asyncio.to_thread(
                self._run_adb_global,
                "connect",
                target,
                timeout=self._wifi_connect_timeout_sec,
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("adb connect %s timed out: %s", target, exc)
            raise DeviceLabDriverTimeoutError(
                f"adb connect timed out ({format_subprocess_error(exc)})",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        except OSError as exc:
            logger.warning("adb connect %s failed: %s", target, exc)
            raise DeviceLabDriverError(
                f"adb connect failed: {format_subprocess_error(exc)}",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        if not _is_adb_connect_success(conn_res):
            err = (conn_res.stdout or conn_res.stderr or "").strip()
            logger.warning(
                "adb connect %s failed (rc=%s): %s",
                target,
                conn_res.returncode,
                err[:300],
            )
            raise DeviceLabDriverError(
                format_returncode_error("adb connect", conn_res.returncode),
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            )

        self._wifi_cooldown_until.pop(target, None)
        if hw_serial:
            self._hw_serial_cache[target] = hw_serial
        self._wifi_store.upsert(target, hardware_serial=hw_serial)
        return {
            "status": "ok",
            "serial": clean,
            "target": target,
            "hardware_serial": hw_serial,
        }

    async def disable_wifi_adb(self, serial: str) -> dict[str, Any]:
        """Remove Wi-Fi target from store, disconnect it, and revert USB device to USB mode."""
        clean = validate_serial(serial)
        hw_serial = self._hw_serial_cache.get(clean) or (
            "" if is_wifi_serial(clean) else clean
        )
        removed = self._wifi_store.remove(
            target=clean if is_wifi_serial(clean) else None,
            hardware_serial=hw_serial or None,
        )
        targets_to_disconnect: list[str] = []
        for candidate in (*removed, clean if is_wifi_serial(clean) else ""):
            if candidate and candidate not in targets_to_disconnect:
                targets_to_disconnect.append(candidate)

        for target in targets_to_disconnect:
            self._wifi_cooldown_until.pop(target, None)
            with suppress(subprocess.TimeoutExpired, OSError):
                await asyncio.to_thread(
                    self._run_adb_global,
                    "disconnect",
                    target,
                    timeout=self._wifi_connect_timeout_sec,
                )

        usb_serial: str | None = None
        if not is_wifi_serial(clean):
            usb_serial = clean
        elif hw_serial:
            for cached_serial, cached_hw in self._hw_serial_cache.items():
                if not is_wifi_serial(cached_serial) and cached_hw == hw_serial:
                    usb_serial = cached_serial
                    break
        if usb_serial:
            with suppress(subprocess.TimeoutExpired, OSError, RuntimeError):
                await self._adb(usb_serial, "usb", timeout=5.0)

        return {
            "status": "ok",
            "serial": clean,
            "removed_targets": targets_to_disconnect,
        }

    def _run_adb_global(self, *args: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
        cmd = [self.adb_bin, *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, shell=False)

    def _list_adb_device_states(self) -> dict[str, str]:
        """Return mapping of serial -> state ('device', 'offline', etc.) via `adb devices`."""
        try:
            res = self._run_adb_global("devices", timeout=self._wifi_connect_timeout_sec)
        except (subprocess.TimeoutExpired, OSError):
            return {}
        if res.returncode != 0:
            return {}
        states: dict[str, str] = {}
        for line in (res.stdout or "").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("List of devices"):
                continue
            parts = stripped.split()
            if len(parts) >= 2:
                states[parts[0]] = parts[1]
        return states

    async def _connect_wifi_target(self, target: str) -> bool:
        try:
            res = await asyncio.to_thread(
                self._run_adb_global,
                "connect",
                target,
                timeout=self._wifi_connect_timeout_sec,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.debug("adb connect %s failed/timed out: %s", target, exc)
            self._wifi_cooldown_until[target] = self._clock() + self._wifi_cooldown_sec
            return False
        if _is_adb_connect_success(res):
            self._wifi_cooldown_until.pop(target, None)
            logger.info("Auto-connected wireless ADB target %s", target)
            return True
        logger.debug(
            "adb connect %s rejected (rc=%s): %s",
            target,
            res.returncode,
            (res.stdout or res.stderr or "").strip(),
        )
        self._wifi_cooldown_until[target] = self._clock() + self._wifi_cooldown_sec
        return False

    async def ensure_wifi_targets_connected(
        self,
        *,
        existing_online: set[str] | None = None,
    ) -> list[str]:
        """Try connecting missing/offline DEVICELAB_ADB_WIFI_TARGETS with short timeout & cooldown.

        Returns the list of targets that successfully connected during this call.
        """
        targets = self._get_wifi_targets()
        if not targets:
            return []
        async with self._wifi_connect_lock:
            now = self._clock()
            if existing_online is None:
                states = await asyncio.to_thread(self._list_adb_device_states)
                online = {serial for serial, st in states.items() if st == "device"}
            else:
                online = set(existing_online)
            due_targets: list[str] = []
            for target in targets:
                if target in online:
                    self._wifi_cooldown_until.pop(target, None)
                    continue
                if now < self._wifi_cooldown_until.get(target, 0.0):
                    continue
                due_targets.append(target)
            if not due_targets:
                return []
            results = await asyncio.gather(
                *(self._connect_wifi_target(t) for t in due_targets),
                return_exceptions=True,
            )
            return [
                target
                for target, ok in zip(due_targets, results, strict=True)
                if ok is True
            ]

    def _invalidate_qa_cache(self, serial: str) -> None:
        with suppress(ValueError):
            self._recent_qa_cache.pop(validate_serial(serial), None)

    def _run_adb(
        self, serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        clean = validate_serial(serial)
        cmd = [self.adb_bin, "-s", clean, *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, shell=False)

    async def _adb(
        self, serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        async with self._adb_semaphore:
            return await asyncio.to_thread(self._run_adb, serial, *args, timeout=timeout)

    async def _adb_checked(
        self,
        serial: str,
        *args: str,
        operation: str,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        try:
            res = await self._adb(serial, *args, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            logger.warning("%s timed out for %s: %s", operation, serial, exc)
            raise DeviceLabDriverTimeoutError(
                f"{operation} timed out ({format_subprocess_error(exc)})",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        except OSError as exc:
            logger.warning("%s failed for %s: %s", operation, serial, exc)
            raise DeviceLabDriverError(
                f"{operation} failed: {format_subprocess_error(exc)}",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()[:300]
            logger.warning(
                "%s failed for %s (rc=%s): %s",
                operation,
                serial,
                res.returncode,
                detail,
            )
            raise DeviceLabDriverError(
                format_returncode_error(operation, res.returncode),
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            )
        return res

    def _connect_u2(self, serial: str) -> Any:
        import uiautomator2 as u2  # type: ignore[import-not-found]

        return u2.connect(validate_serial(serial))

    def _list_adb_devices(self) -> list[Any]:
        import adbutils  # type: ignore[import-not-found]

        client = adbutils.AdbClient(host="127.0.0.1", port=5037)
        return list(client.device_list())

    def _read_device_props(
        self, dev: Any, serial: str
    ) -> tuple[str, str, str, str, str, str]:
        model = dev.prop.model or serial
        sdk = dev.prop.get("ro.build.version.sdk") or "35"
        release = (dev.prop.get("ro.build.version.release") or "").strip()
        characteristics = dev.prop.get("ro.build.characteristics") or ""
        manufacturer = (dev.prop.get("ro.product.manufacturer") or "").strip()
        device_name = (dev.prop.get("ro.product.device") or "").strip()
        return model, sdk, release, characteristics, manufacturer, device_name

    def _read_battery_pct(self, serial: str) -> int:
        res = self._run_adb(serial, "shell", "dumpsys", "battery")
        return _parse_battery_pct(res.stdout)

    def _read_thermal_headroom(self, serial: str) -> float:
        res = self._run_adb(serial, "shell", "cmd", "thermalservice", "headroom", "10")
        return parse_thermal_headroom(res.stdout)

    def _read_shizuku_status(self, serial: str) -> str:
        res = self._run_adb(serial, "shell", "pm", "list", "packages", "moe.shizuku.privileged.api")
        return _parse_shizuku_status(res)

    async def _read_screen_size(self, serial: str) -> tuple[int, int]:
        clean = validate_serial(serial)
        res = await self._adb(clean, "shell", "wm", "size")
        if res.returncode != 0:
            raise KeyError("Android device not connected")
        return _parse_screen_size(res.stdout)

    async def _read_display_size(self, serial: str) -> tuple[int, int]:
        """Read rotation-aware display dimensions via dumpsys window displays / dumpsys input."""
        clean = validate_serial(serial)
        size_res, display_res = await asyncio.gather(
            self._adb(clean, "shell", "wm", "size"),
            self._adb(clean, "shell", "dumpsys", "window", "displays"),
        )
        if size_res.returncode != 0:
            raise KeyError("Android device not connected")
        display_out = display_res.stdout if display_res.returncode == 0 else ""
        if not display_out.strip():
            with suppress(OSError, subprocess.SubprocessError):
                input_res = await self._adb(clean, "shell", "dumpsys", "input", timeout=5.0)
                if input_res.returncode == 0:
                    display_out = input_res.stdout
        width, height, _, _ = parse_display_info(display_out, wm_size_output=size_res.stdout)
        return width, height

    async def _inspect_device(self, dev: Any) -> DeviceInfo:
        serial = validate_serial(dev.serial)
        (
            (model, sdk, release, characteristics, manufacturer, device_name),
            hw_serial,
            size_res,
            display_res,
            battery_res,
            thermal_res,
            shizuku_res,
        ) = await asyncio.gather(
            asyncio.to_thread(self._read_device_props, dev, serial),
            asyncio.to_thread(self._read_hw_serial, dev, serial),
            self._adb(serial, "shell", "wm", "size"),
            self._adb(serial, "shell", "dumpsys", "window", "displays"),
            self._adb(serial, "shell", "dumpsys", "battery"),
            self._adb(serial, "shell", "cmd", "thermalservice", "headroom", "10"),
            self._adb(serial, "shell", "pm", "list", "packages", "moe.shizuku.privileged.api"),
        )
        if hw_serial:
            self._hw_serial_cache[serial] = hw_serial
        width, height, density, _ = parse_display_info(
            display_res.stdout, wm_size_output=size_res.stdout
        )
        form = classify_form_factor(
            width, height, density=density, characteristics=characteristics
        )
        dpr = round(density / 160.0, 2) if density > 0 else 2.0
        os_label = f"Android {release} (SDK {sdk})" if release else f"Android SDK {sdk}"
        os_version = release or sdk
        connection_type: Literal["usb", "wifi"] = "wifi" if is_wifi_serial(serial) else "usb"
        aliases: list[str] = []
        seen_aliases: set[str] = set()
        for candidate in (
            model,
            manufacturer,
            device_name,
            form.value,
            connection_type,
            "android",
        ):
            clean_candidate = str(candidate or "").strip()
            if clean_candidate and clean_candidate.lower() not in seen_aliases:
                seen_aliases.add(clean_candidate.lower())
                aliases.append(clean_candidate)
        return DeviceInfo(
            serial=serial,
            name=model,
            os=os_label,
            browser="Chrome",
            viewport=f"{width}x{height}",
            width=width,
            height=height,
            dpr=dpr,
            form_factor=form,
            protocol="Playwright CDP",
            battery_pct=_parse_battery_pct(battery_res.stdout),
            thermal_headroom=parse_thermal_headroom(thermal_res.stdout),
            shizuku_status=_parse_shizuku_status(shizuku_res),
            current_url=self._current_urls.get(serial, "http://localhost:3000/checkout"),
            capabilities=[
                "live_touch",
                "swipe",
                "keyevent",
                "input_text",
                "statusbar",
                "rotation",
                "wake",
                "visual_qa",
                "ui_tree",
                "list_apps",
                "open_app",
            ],
            connection_type=connection_type,
            wifi_target=serial if connection_type == "wifi" else None,
            platform="android",
            os_version=os_version,
            product_type=model,
            aliases=aliases,
        )

    async def list_devices(self) -> list[DeviceInfo]:
        raw_devices = await asyncio.to_thread(self._list_adb_devices)
        if self._get_wifi_targets():
            online_serials = {str(getattr(d, "serial", "")) for d in raw_devices}
            reconnected = await self.ensure_wifi_targets_connected(
                existing_online=online_serials
            )
            if reconnected:
                raw_devices = await asyncio.to_thread(self._list_adb_devices)
        if not raw_devices:
            return []
        probe_results = await asyncio.gather(
            *(self._inspect_device(dev) for dev in raw_devices),
            return_exceptions=True,
        )
        inspected: list[DeviceInfo] = []
        for dev, item in zip(raw_devices, probe_results, strict=True):
            if isinstance(item, BaseException):
                if isinstance(item, asyncio.CancelledError):
                    raise item
                logger.warning(
                    "Skipping Android device %s due to probe failure: %s",
                    getattr(dev, "serial", "<unknown>"),
                    item,
                )
                continue
            inspected.append(item)
        store_entries = self._wifi_store.load_entries()
        return deduplicate_usb_wifi_devices(
            inspected, self._hw_serial_cache, store_entries=store_entries
        )

    async def get_device(self, serial: str) -> DeviceInfo:
        clean = validate_serial(serial)
        raw_devices = await asyncio.to_thread(self._list_adb_devices)
        for dev in raw_devices:
            if dev.serial == clean:
                return await self._inspect_device(dev)
        raise KeyError("Android device not connected")

    async def unlock(self, serial: str) -> None:
        """Unlock screen using KEYCODE_WAKEUP + 2 vertical swipes (HyperOS safe)."""
        await self._adb(serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
        await asyncio.sleep(0.4)
        await self._adb(serial, "shell", "input", "swipe", "540", "1900", "540", "600", "280")
        await asyncio.sleep(0.6)
        await self._adb(serial, "shell", "input", "swipe", "540", "1900", "540", "600", "280")

    async def clear_by_keys(self, serial: str, count: int = 20) -> None:
        """Delete characters by sending KEYCODE_DEL (67) in chunks of 5."""
        remaining = max(0, int(count))
        while remaining > 0:
            batch = min(5, remaining)
            args = ["shell", "input", "keyevent"] + ["67"] * batch
            await self._adb(serial, *args)
            remaining -= batch

    async def grant_permission_verified(
        self, serial: str, package: str, permission: str, appop: str | None = None
    ) -> bool:
        """Grant permission and verify via cmd appops get read-back."""
        await self._adb(serial, "shell", "pm", "grant", package, permission)
        if appop:
            await self._adb(serial, "shell", "cmd", "appops", "set", package, appop, "allow")
            res = await self._adb(serial, "shell", "cmd", "appops", "get", package, appop)
            return "allow" in res.stdout.lower()
        return True

    async def check_shizuku_health(self, serial: str) -> str:
        """Check ShizukuPlus / Shizuku-Next compatibility on Android 17 (SDK 37)."""
        return await asyncio.to_thread(self._read_shizuku_status, validate_serial(serial))

    async def get_thermal_headroom(self, serial: str) -> float:
        """Read Android 15+ thermal headroom forecast."""
        return await asyncio.to_thread(self._read_thermal_headroom, validate_serial(serial))

    async def take_screenshot(self, serial: str) -> bytes:
        def _grab() -> bytes:
            clean = validate_serial(serial)
            try:
                proc = subprocess.run(
                    [self.adb_bin, "-s", clean, "exec-out", "screencap", "-p"],
                    capture_output=True,
                    timeout=15.0,
                    shell=False,
                )
            except subprocess.TimeoutExpired as exc:
                logger.warning("Android screencap timed out for %s: %s", clean, exc)
                raise DeviceLabDriverTimeoutError(
                    "screencap timed out",
                    error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                    retryable=True,
                ) from exc
            except OSError as exc:
                logger.warning("Android screencap failed for %s: %s", clean, exc)
                raise DeviceLabDriverError(
                    f"screencap failed: {format_subprocess_error(exc)}",
                    error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                    retryable=True,
                ) from exc
            if proc.returncode != 0:
                stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                logger.warning(
                    "Android screencap failed for %s (rc=%s): %s",
                    clean,
                    proc.returncode,
                    stderr[:300],
                )
                raise DeviceLabDriverError(
                    format_returncode_error("screencap", proc.returncode),
                    error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                    retryable=True,
                )
            data = proc.stdout
            if not data:
                raise DeviceLabDriverError(
                    "screencap returned empty output",
                    error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                    retryable=True,
                )
            if not data.startswith(PNG_MAGIC):
                raise DeviceLabDriverError(
                    "screencap returned invalid PNG data",
                    error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                    retryable=True,
                )
            return data

        return await asyncio.to_thread(_grab)

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        clean_xpath = validate_xpath(xpath)

        def _dump() -> str:
            d = self._connect_u2(serial)
            return str(d.dump_hierarchy())

        xml_str = await asyncio.to_thread(_dump)
        return await asyncio.to_thread(compress_ui_xml, xml_str, clean_xpath)

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
        include_post_hint: bool = False,
    ) -> dict[str, Any]:
        def _tap() -> dict[str, Any]:
            d = self._connect_u2(serial)
            selector: dict[str, str] = {}
            if text:
                selector["text"] = text
            if resource_id:
                selector["resourceId"] = resource_id
            if desc:
                selector["description"] = desc
            el = d(**selector)
            if el.exists(timeout=2.0):
                extra: dict[str, Any] = {}
                try:
                    info = el.info
                    if isinstance(info, dict):
                        b = info.get("bounds") or info.get("visibleBounds")
                        if isinstance(b, dict):
                            left = int(b["left"])
                            top = int(b["top"])
                            right = int(b["right"])
                            bottom = int(b["bottom"])
                            if right > left and bottom > top:
                                extra["bounds"] = f"[{left},{top}][{right},{bottom}]"
                                extra["x"] = (left + right) // 2
                                extra["y"] = (top + bottom) // 2
                except Exception:
                    extra = {}
                el.click()
                if include_post_hint:
                    post_hint: dict[str, Any] = {}
                    time.sleep(0.25)
                    try:
                        d_info = d.info
                        if isinstance(d_info, dict):
                            pkg = d_info.get("currentPackageName")
                            if isinstance(pkg, str) and pkg.strip():
                                post_hint["active_app"] = pkg.strip()
                    except Exception:
                        pass
                    try:
                        post_info = el.info
                        if isinstance(post_info, dict):
                            post_hint["element_still_present"] = True
                            if "checked" in post_info:
                                post_hint["checked"] = bool(post_info["checked"])
                    except Exception:
                        pass
                    if post_hint:
                        extra["post_hint"] = post_hint
                return {"status": "ok", "selector": selector, **extra}
            return {"status": "not_found"}

        res = await asyncio.to_thread(_tap)
        self._invalidate_qa_cache(serial)
        if res["status"] == "not_found":
            png = await self.take_screenshot(serial)
            res["screenshot_b64"] = base64.b64encode(png).decode("ascii")
            res["black_screen_detected"] = is_black_screen(png)
        return res

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        def _find_element() -> tuple[Any, bool]:
            d = self._connect_u2(serial)
            el = d(resourceId=resource_id) if resource_id else d(focused=True)
            return el, bool(el.exists(timeout=2.0))

        el, exists = await asyncio.to_thread(_find_element)
        if not exists:
            self._invalidate_qa_cache(serial)
            return {"status": "not_found", "resource_id": resource_id}

        if clear_first:
            await self.clear_by_keys(serial, count=20)

        await asyncio.to_thread(el.set_text, text)
        self._invalidate_qa_cache(serial)
        return {"status": "ok", "method": "set_text", "resource_id": resource_id}

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        clean = validate_serial(serial)
        width, height = await self._read_screen_size(clean)
        px = int(width * (max(0.0, min(100.0, x_pct)) / 100.0))
        py = int(height * (max(0.0, min(100.0, y_pct)) / 100.0))
        await self._adb_checked(
            clean, "shell", "input", "tap", str(px), str(py), operation="adb input tap"
        )
        self._invalidate_qa_cache(clean)
        return {"status": "ok", "serial": clean, "x": px, "y": py}

    async def _swipe_with_size(
        self,
        serial: str,
        width: int,
        height: int,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        x1 = int(width * (max(0.0, min(100.0, x1_pct)) / 100.0))
        y1 = int(height * (max(0.0, min(100.0, y1_pct)) / 100.0))
        x2 = int(width * (max(0.0, min(100.0, x2_pct)) / 100.0))
        y2 = int(height * (max(0.0, min(100.0, y2_pct)) / 100.0))
        clamped_ms = max(50, min(3000, int(duration_ms)))
        await self._adb_checked(
            clean,
            "shell",
            "input",
            "swipe",
            str(x1),
            str(y1),
            str(x2),
            str(y2),
            str(clamped_ms),
            operation="adb input swipe",
        )
        self._invalidate_qa_cache(clean)
        return {
            "status": "ok",
            "serial": clean,
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "duration_ms": clamped_ms,
        }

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
        width, height = await self._read_screen_size(clean)
        return await self._swipe_with_size(
            clean, width, height, x1_pct, y1_pct, x2_pct, y2_pct, duration_ms=duration_ms
        )

    async def _read_foreground_package(
        self,
        serial: str,
        *,
        raise_on_error: bool = False,
    ) -> str | None:
        clean = validate_serial(serial)
        succeeded_any = False
        last_error: str | None = None
        last_exc: Exception | None = None
        for cmd in (
            ("shell", "dumpsys", "window"),
            ("shell", "dumpsys", "activity", "activities"),
        ):
            try:
                res = await self._adb(clean, *cmd, timeout=5.0)
            except (OSError, subprocess.SubprocessError) as exc:
                last_error = format_subprocess_error(exc)
                last_exc = exc
                continue
            if res.returncode != 0:
                last_error = f"adb exited {res.returncode}"
                last_exc = None
                continue
            succeeded_any = True
            pkg = _parse_foreground_package(res.stdout)
            if pkg:
                return pkg
        if raise_on_error and not succeeded_any and last_error is not None:
            msg = f"Failed to read foreground package: {last_error}"
            if last_exc is not None:
                raise RuntimeError(msg) from last_exc
            raise RuntimeError(msg)
        return None

    async def handle_system_alert(
        self,
        serial: str,
        action: Literal["accept", "dismiss", "inspect"] = "accept",
    ) -> dict[str, Any]:
        """Inspect, accept, or dismiss an active Android permissioncontroller dialog."""
        clean = validate_serial(serial)
        clean_action = str(action or "accept").strip().lower()
        if clean_action not in {"accept", "dismiss", "inspect"}:
            raise ValueError(
                f"Invalid alert action: {action!r} (expected 'accept', 'dismiss', or 'inspect')"
            )
        perm_pkgs = frozenset(
            {
                "com.android.permissioncontroller",
                "com.google.android.permissioncontroller",
            }
        )
        fg_pkg = await self._read_foreground_package(clean, raise_on_error=True)
        if fg_pkg not in perm_pkgs:
            return {
                "ok": False,
                "status": "no_alert",
                "serial": clean,
                "foreground_package": fg_pkg,
            }

        nodes = await self.get_ui_tree(clean)
        if clean_action == "inspect":
            labels: list[str] = []
            seen: set[str] = set()
            for node in nodes:
                val = str(node.text or node.desc or "").strip()
                if val and val not in seen:
                    seen.add(val)
                    labels.append(val[:60])
                if len(labels) >= 4:
                    break
            return {
                "ok": True,
                "status": "ok",
                "action": "inspect",
                "serial": clean,
                "foreground_package": fg_pkg,
                "labels": labels,
            }

        if clean_action == "accept":
            id_candidates = (
                "permission_allow_button",
                "permission_allow_foreground_only_button",
                "permission_allow_one_time_button",
                "permission_allow_all_button",
            )
            text_candidates = (
                "while using the app",
                "only this time",
                "allow",
                "アプリの使用時のみ",
                "今回のみ",
                "許可",
            )
        else:
            id_candidates = (
                "permission_deny_button",
                "permission_deny_and_dont_ask_again_button",
            )
            text_candidates = (
                "don't allow",
                "don’t allow",
                "deny",
                "許可しない",
                "拒否",
            )

        target: UiNode | None = None
        for res_id in id_candidates:
            for node in nodes:
                if res_id in (node.resource_id or ""):
                    target = node
                    break
            if target is not None:
                break
        if target is None:
            for cand in text_candidates:
                for node in nodes:
                    if not node.clickable:
                        continue
                    txt = str(node.text or node.desc or "").strip().lower()
                    if txt == cand:
                        target = node
                        break
                if target is not None:
                    break
        if target is None:
            return {
                "ok": False,
                "status": "not_found",
                "serial": clean,
                "action": clean_action,
                "foreground_package": fg_pkg,
                "error": f"No {clean_action} button found in permission dialog",
            }

        tap_res = await self.tap_element(
            clean,
            resource_id=target.resource_id or None,
            text=None if target.resource_id else (target.text or None),
            desc=None if (target.resource_id or target.text) else (target.desc or None),
        )
        tap_failed = (
            tap_res.get("ok") is False
            or tap_res.get("status") in {"not_found", "error", "failed"}
        )
        return {
            "ok": not tap_failed,
            "status": "ok" if not tap_failed else str(tap_res.get("status") or "failed"),
            "serial": clean,
            "action": clean_action,
            "foreground_package": fg_pkg,
            "matched_ref": target.ref,
            "matched_text": target.text,
        }

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_code = validate_keycode(keycode)
        if clean_code in _OVERVIEW_SCROLL_SWIPES:
            x1, y1, x2, y2, duration_ms = _OVERVIEW_SCROLL_SWIPES[clean_code]
            width, height = await self._read_display_size(clean)
            swipe_res = await self._swipe_with_size(
                clean,
                width,
                height,
                x1,
                y1,
                x2,
                y2,
                duration_ms=duration_ms,
            )
            return {
                **swipe_res,
                "status": "ok",
                "serial": clean,
                "keycode": clean_code,
                "mode": "swipe",
            }
        if clean_code == "KEYCODE_F5":
            pkg = await self._read_foreground_package(clean)
            pkg_lower = pkg.lower() if pkg else ""
            if pkg_lower in _PUSH_UPDATE_PACKAGES:
                return {
                    "status": "skipped_push_app",
                    "serial": clean,
                    "keycode": clean_code,
                    "package": pkg,
                    "reason": "push_update_app",
                }
            refresh_res = await self._adb(
                clean, "shell", "input", "keyevent", "KEYCODE_REFRESH"
            )
            if refresh_res.returncode != 0:
                await self._adb_checked(
                    clean,
                    "shell",
                    "input",
                    "keyevent",
                    clean_code,
                    operation="adb input keyevent",
                )
            self._invalidate_qa_cache(clean)
            return {
                "status": "ok",
                "serial": clean,
                "keycode": clean_code,
                "package": pkg,
                "mode": "keyevent",
            }
        await self._adb_checked(
            clean, "shell", "input", "keyevent", clean_code, operation="adb input keyevent"
        )
        self._invalidate_qa_cache(clean)
        return {"status": "ok", "serial": clean, "keycode": clean_code}

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]:
        """Toggle or hide the Android soft keyboard without root privileges.

        Uses `dumpsys input_method` (`mInputShown`) to read real state.
        Hiding dispatches `KEYCODE_BACK` only when the IME is shown so pages do not navigate back.
        Non-root Android cannot force-open an IME without an active input focus; when requested
        while hidden, reports the honest read-back state with `action="show_requested"`.
        """
        clean = validate_serial(serial)
        ime_res = await self._adb(clean, "shell", "dumpsys", "input_method")
        current_visible = parse_ime_shown(ime_res.stdout) if ime_res.returncode == 0 else False
        target_visible = (not current_visible) if visible is None else bool(visible)
        action = "noop"
        actual_visible = current_visible

        if not target_visible and current_visible:
            await self._adb(clean, "shell", "input", "keyevent", "KEYCODE_BACK")
            action = "hide"
            after_res = await self._adb(clean, "shell", "dumpsys", "input_method")
            actual_visible = (
                parse_ime_shown(after_res.stdout) if after_res.returncode == 0 else False
            )
        elif target_visible and not current_visible:
            action = "show_requested"

        self._invalidate_qa_cache(clean)
        return {
            "serial": clean,
            "status": "ok",
            "soft_keyboard_visible": actual_visible,
            "requested_visible": target_visible,
            "action": action,
        }

    async def _is_screen_off(self, serial: str) -> bool:
        res = await self._adb(serial, "shell", "dumpsys", "power")
        out = res.stdout
        return (
            "mWakefulness=Asleep" in out
            or "mWakefulness=Dozing" in out
            or "Display Power: state=OFF" in out
        )

    async def perform_action(
        self, serial: str, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_action = action.strip()
        payload = params or {}

        keycode_map = {
            "nav_back": "KEYCODE_BACK",
            "nav_home": "KEYCODE_HOME",
            "nav_recents": "KEYCODE_APP_SWITCH",
            "volume_up": "KEYCODE_VOLUME_UP",
            "volume_down": "KEYCODE_VOLUME_DOWN",
        }
        if clean_action in keycode_map:
            res = await self.keyevent(clean, keycode_map[clean_action])
            return {"status": "ok", "serial": clean, "action": clean_action, **res}

        if clean_action == "wake_or_power":
            if await self._is_screen_off(clean):
                await self.unlock(clean)
                self._invalidate_qa_cache(clean)
                return {"status": "ok", "serial": clean, "action": clean_action, "woke": True}
            await self.keyevent(clean, "KEYCODE_POWER")
            return {"status": "ok", "serial": clean, "action": clean_action, "woke": False}

        statusbar_map = {
            "open_notifications": "expand-notifications",
            "open_quick_settings": "expand-settings",
            "close_statusbar": "collapse",
        }
        if clean_action in statusbar_map:
            await self._adb_checked(
                clean,
                "shell",
                "cmd",
                "statusbar",
                statusbar_map[clean_action],
                operation="adb statusbar",
            )
            self._invalidate_qa_cache(clean)
            return {"status": "ok", "serial": clean, "action": clean_action}

        if clean_action == "swipe_prev":
            res = await self.swipe(clean, 20.0, 50.0, 80.0, 50.0, duration_ms=220)
            return {"status": "ok", "serial": clean, "action": clean_action, **res}

        if clean_action == "swipe_next":
            res = await self.swipe(clean, 80.0, 50.0, 20.0, 50.0, duration_ms=220)
            return {"status": "ok", "serial": clean, "action": clean_action, **res}

        if clean_action == "rotate_toggle":
            rot_res = await self._adb_checked(
                clean,
                "shell",
                "settings",
                "get",
                "system",
                "user_rotation",
                operation="adb settings get",
            )
            cur_rot = rot_res.stdout.strip()
            if cur_rot in {"0", "2"}:
                await self._adb_checked(
                    clean,
                    "shell",
                    "settings",
                    "put",
                    "system",
                    "accelerometer_rotation",
                    "0",
                    operation="adb settings put",
                )
                await self._adb_checked(
                    clean,
                    "shell",
                    "settings",
                    "put",
                    "system",
                    "user_rotation",
                    "1",
                    operation="adb settings put",
                )
                next_rot, next_accel = 1, 0
            else:
                await self._adb_checked(
                    clean,
                    "shell",
                    "settings",
                    "put",
                    "system",
                    "user_rotation",
                    "0",
                    operation="adb settings put",
                )
                await self._adb_checked(
                    clean,
                    "shell",
                    "settings",
                    "put",
                    "system",
                    "accelerometer_rotation",
                    "1",
                    operation="adb settings put",
                )
                next_rot, next_accel = 0, 1
            self._invalidate_qa_cache(clean)
            return {
                "status": "ok",
                "serial": clean,
                "action": clean_action,
                "user_rotation": next_rot,
                "accelerometer_rotation": next_accel,
            }

        if clean_action == "open_settings":
            await self._adb_checked(
                clean,
                "shell",
                "am",
                "start",
                "-a",
                "android.settings.SETTINGS",
                operation="adb open settings",
            )
            self._invalidate_qa_cache(clean)
            return {"status": "ok", "serial": clean, "action": clean_action}

        if clean_action == "open_url":
            raw_url = payload.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise ValueError("open_url action requires params.url")
            clean_url = validate_url(raw_url)
            res = await self.web_open_and_inspect(clean, clean_url)
            return {
                "status": "ok",
                "serial": clean,
                "action": clean_action,
                "url": res.url,
                "latency_ms": res.latency_ms,
            }

        raise ValueError(f"Unsupported action: {action!r}")

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        clamped = max(0, min(100, int(percent)))
        y_end = max(300, 1800 - clamped * 12)
        await self._adb_checked(
            serial,
            "shell",
            "input",
            "swipe",
            "540",
            "1800",
            "540",
            str(y_end),
            "240",
            operation="adb input swipe",
        )
        self._invalidate_qa_cache(serial)
        return {"status": "ok", "serial": serial, "scroll_percent": clamped}

    async def _forward_cdp_port(self, serial: str) -> int:
        if self.cdp_port > 0:
            await self._adb_checked(
                serial,
                "forward",
                f"tcp:{self.cdp_port}",
                "localabstract:chrome_devtools_remote",
                operation="adb forward",
            )
            return self.cdp_port

        cmd = build_cdp_forward_cmd(self.adb_bin, serial)
        try:
            proc = await asyncio.to_thread(
                subprocess.run, cmd, capture_output=True, text=True, timeout=15.0, shell=False
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("adb forward timed out for %s: %s", serial, exc)
            raise DeviceLabDriverTimeoutError(
                f"adb forward timed out ({format_subprocess_error(exc)})",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        except OSError as exc:
            logger.warning("adb forward failed for %s: %s", serial, exc)
            raise DeviceLabDriverError(
                f"adb forward failed: {format_subprocess_error(exc)}",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        if proc.returncode != 0:
            logger.warning(
                "adb forward failed for %s (rc=%s): %s",
                serial,
                proc.returncode,
                (proc.stderr or "").strip()[:300],
            )
            raise DeviceLabDriverError(
                format_returncode_error("adb forward", proc.returncode),
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            )
        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        if not lines:
            logger.warning("adb forward returned empty stdout for %s", serial)
            raise DeviceLabDriverError(
                "adb forward returned empty port output",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            )
        try:
            port = int(lines[-1])
        except ValueError as exc:
            logger.warning(
                "adb forward returned invalid port for %s: %r", serial, lines[-1][:100]
            )
            raise DeviceLabDriverError(
                "adb forward returned invalid port output",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            ) from exc
        if port < 1 or port > 65535:
            logger.warning("adb forward returned out-of-range port for %s: %s", serial, port)
            raise DeviceLabDriverError(
                "adb forward returned invalid port output",
                error_code=ErrorCode.DRIVER_ACTION_FAILED,
                retryable=True,
            )
        return port

    async def _wait_cdp_ready(self, local_port: int, timeout_sec: float = 6.0) -> None:
        deadline = time.monotonic() + timeout_sec
        endpoint = f"http://127.0.0.1:{local_port}/json/version"
        async with httpx.AsyncClient(timeout=1.0) as client:
            while time.monotonic() < deadline:
                with suppress(Exception):
                    resp = await client.get(endpoint)
                    if resp.status_code == 200 and resp.content:
                        return
                await asyncio.sleep(0.3)
        raise TimeoutError(f"Chrome CDP did not become ready on port {local_port}")

    @asynccontextmanager
    async def _cdp_page_session(
        self,
        serial: str,
        url: str,
        *,
        clear_cache: bool = False,
        console_logs: list[ConsoleEntry] | None = None,
        network_logs: list[NetworkEntry] | None = None,
    ) -> AsyncIterator[Any]:
        clean_serial = validate_serial(serial)
        clean_url = validate_url(url)
        # Foreground Chrome before connecting CDP (background :9222/json hangs on HyperOS)
        await self._adb(
            clean_serial,
            "shell",
            "am",
            "start",
            "-n",
            "com.android.chrome/com.google.android.apps.chrome.Main",
        )
        local_port = await self._forward_cdp_port(clean_serial)

        from playwright.async_api import async_playwright  # type: ignore[import-not-found]

        try:
            await self._wait_cdp_ready(local_port)
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{local_port}")
                page = None
                try:
                    context = (
                        browser.contexts[0] if browser.contexts else await browser.new_context()
                    )
                    normalized_target = clean_url.rstrip("/")
                    existing_pages = list(getattr(context, "pages", []) or [])
                    matched_page = next(
                        (
                            candidate
                            for candidate in existing_pages
                            if str(getattr(candidate, "url", "") or "").rstrip("/")
                            == normalized_target
                        ),
                        None,
                    )
                    http_pages = [
                        candidate
                        for candidate in existing_pages
                        if str(getattr(candidate, "url", "") or "").startswith(
                            ("http://", "https://")
                        )
                    ]
                    if matched_page is not None:
                        page = matched_page
                    elif http_pages:
                        page = http_pages[-1]
                    else:
                        # Always create tabs on context, never browser.new_page()
                        page = await context.new_page()
                    if console_logs is not None:
                        page.on(
                            "console",
                            lambda msg: console_logs.append(
                                ConsoleEntry(
                                    level="error" if msg.type == "error" else "log",
                                    message=msg.text,
                                )
                            ),
                        )
                    if network_logs is not None:
                        page.on(
                            "response",
                            lambda resp: network_logs.append(
                                NetworkEntry(url=resp.url, status=resp.status)
                            ),
                        )
                    if clear_cache:
                        await context.clear_cookies()
                    await page.bring_to_front()
                    if matched_page is None:
                        await page.goto(clean_url, wait_until="domcontentloaded", timeout=20000)
                        with suppress(Exception):
                            await page.wait_for_load_state("load", timeout=5000)
                        await page.bring_to_front()
                    yield page
                finally:
                    with suppress(Exception):
                        await browser.close()
        finally:
            remove_cmd = build_cdp_remove_cmd(self.adb_bin, clean_serial, local_port)
            try:
                await asyncio.to_thread(
                    subprocess.run,
                    remove_cmd,
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    shell=False,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                logger.warning(
                    "adb forward --remove failed for %s (port=%s): %s",
                    clean_serial,
                    local_port,
                    format_subprocess_error(exc),
                )

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        clean_serial = validate_serial(serial)
        clean_url = validate_url(url)
        if clear_cache:
            self._invalidate_qa_cache(clean_serial)

        console_logs: list[ConsoleEntry] = []
        network_logs: list[NetworkEntry] = []
        t0 = time.monotonic()
        has_body = False
        raw_findings: list[dict[str, Any]] = []
        try:
            async with self._cdp_page_session(
                clean_serial,
                clean_url,
                clear_cache=clear_cache,
                console_logs=console_logs,
                network_logs=network_logs,
            ) as page:
                has_body = await page.evaluate("!!document.querySelector('body')")
                raw_findings = await page.evaluate(_VISUAL_QA_JS) if has_body else []
                try:
                    sig = inspect.signature(page.screenshot)
                    accepts_timeout = "timeout" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                    shot_coro = (
                        page.screenshot(timeout=8000)
                        if accepts_timeout
                        else page.screenshot()
                    )
                    png = await asyncio.wait_for(shot_coro, timeout=8.5)
                except Exception as exc:
                    logger.warning(
                        "CDP page.screenshot failed for %s (%s); falling back to take_screenshot",
                        clean_serial,
                        exc,
                    )
                    png = await self.take_screenshot(clean_serial)
        except Exception as exc:
            logger.warning(
                "CDP web_open_and_inspect failed for %s (%s); falling back to take_screenshot",
                clean_serial,
                exc,
            )
            png = await self.take_screenshot(clean_serial)

        black = is_black_screen(png)
        qa_issues = [] if black else _build_qa_issues(raw_findings)
        self._current_urls[clean_serial] = clean_url
        self._recent_qa_cache[clean_serial] = (clean_url, time.monotonic(), list(qa_issues))
        latency_ms = int((time.monotonic() - t0) * 1000)
        return WebInspectResult(
            serial=clean_serial,
            url=clean_url,
            latency_ms=latency_ms,
            lcp_sec=round(latency_ms / 1000.0, 2) if has_body else 0.0,
            console_logs=console_logs,
            network_logs=network_logs,
            screenshot_b64=base64.b64encode(png).decode("ascii"),
            black_screen_detected=black,
            qa_issues=qa_issues,
        )

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]:
        clean_serial = validate_serial(serial)
        clean_url = validate_url(url)
        self._current_urls[clean_serial] = clean_url
        cached = self._recent_qa_cache.get(clean_serial)
        if cached is not None:
            cached_url, cached_ts, cached_issues = cached
            if cached_url == clean_url and (time.monotonic() - cached_ts) < _QA_CACHE_TTL_SEC:
                return list(cached_issues)

        async with self._cdp_page_session(clean_serial, clean_url) as page:
            has_body = await page.evaluate("!!document.querySelector('body')")
            raw_findings = await page.evaluate(_VISUAL_QA_JS) if has_body else []

        qa_issues = _build_qa_issues(raw_findings)
        self._recent_qa_cache[clean_serial] = (clean_url, time.monotonic(), list(qa_issues))
        return qa_issues

    async def _resolve_webapk_metadata(
        self, clean_serial: str, apps: list[str]
    ) -> dict[str, dict[str, str]]:
        """Best-effort resolve authority/host metadata for org.chromium.webapk.* packages."""
        candidates = [
            pkg
            for pkg in apps
            if pkg.startswith(_WEBAPK_PREFIX) and _PACKAGE_ID_RE.fullmatch(pkg)
        ][:_WEBAPK_MAX_LOOKUPS]
        if not candidates:
            return {}
        sem = asyncio.Semaphore(_WEBAPK_LOOKUP_CONCURRENCY)
        deadline = time.monotonic() + _WEBAPK_TOTAL_BUDGET_SEC
        resolved: dict[str, dict[str, str]] = {}

        async def _lookup_one(pkg: str) -> None:
            async with sem:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                per_call_timeout = min(_WEBAPK_LOOKUP_TIMEOUT_SEC, remaining)
                try:
                    res = await asyncio.wait_for(
                        self._adb(
                            clean_serial,
                            "shell",
                            "dumpsys",
                            "package",
                            pkg,
                            timeout=per_call_timeout,
                        ),
                        timeout=per_call_timeout,
                    )
                except (subprocess.TimeoutExpired, TimeoutError, OSError) as exc:
                    err_detail = (
                        format_subprocess_error(exc)
                        if isinstance(exc, (subprocess.TimeoutExpired, OSError))
                        else f"TimeoutError ({per_call_timeout:.2f}s)"
                    )
                    logger.warning(
                        "WebAPK dumpsys lookup skipped for %s: %s",
                        pkg,
                        err_detail,
                    )
                    return
                if res.returncode != 0:
                    return
                host = parse_webapk_host(res.stdout)
                if host:
                    resolved[pkg] = {"host": host, "source": "dumpsys_package"}

        tasks = [asyncio.create_task(_lookup_one(pkg)) for pkg in candidates]
        remaining_total = max(0.0, deadline - time.monotonic())
        _done, pending = await asyncio.wait(tasks, timeout=remaining_total)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return resolved

    async def list_apps(self, serial: str, *, include_system: bool = False) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not isinstance(include_system, bool):
            raise ValueError(f"Invalid include_system: {include_system!r} (must be a boolean)")
        args: tuple[str, ...] = (
            ("shell", "pm", "list", "packages")
            if include_system
            else ("shell", "pm", "list", "packages", "-3")
        )
        try:
            res = await self._adb(clean, *args)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "serial": clean,
                "ok": False,
                "supported": True,
                "include_system": include_system,
                "apps": [],
                "count": 0,
                "error": format_subprocess_error(exc),
            }
        if res.returncode != 0:
            logger.warning(
                "adb list_apps failed for %s (rc=%s): %s",
                clean,
                res.returncode,
                (res.stderr or res.stdout or "").strip()[:300],
            )
            return {
                "serial": clean,
                "ok": False,
                "supported": True,
                "include_system": include_system,
                "apps": [],
                "count": 0,
                "error": format_returncode_error("adb pm list packages", res.returncode),
            }
        apps = parse_pm_list_packages(res.stdout)
        result: dict[str, Any] = {
            "serial": clean,
            "ok": True,
            "supported": True,
            "include_system": include_system,
            "apps": apps,
            "count": len(apps),
        }
        webapk_metadata = await self._resolve_webapk_metadata(clean, apps)
        if webapk_metadata:
            result["webapk_metadata"] = webapk_metadata
        return result

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not isinstance(package_or_bundle_id, str) or not _PACKAGE_ID_RE.fullmatch(
            package_or_bundle_id
        ):
            raise ValueError(f"Invalid package_or_bundle_id: {package_or_bundle_id!r}")
        try:
            res = await self._adb(
                clean,
                "shell",
                "monkey",
                "-p",
                package_or_bundle_id,
                "-c",
                "android.intent.category.LAUNCHER",
                "1",
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            err_msg = format_subprocess_error(exc)
            is_timeout = isinstance(exc, subprocess.TimeoutExpired)
            return ensure_recovery_fields(
                {
                    "serial": f"...{clean[-4:]}" if len(clean) >= 4 else "***",
                    "ok": False,
                    "supported": True,
                    "package_or_bundle_id": package_or_bundle_id,
                    "returncode": -1,
                    "output": err_msg,
                    "error": err_msg,
                },
                default_error_code=(
                    ErrorCode.WAIT_TIMEOUT if is_timeout else ErrorCode.DRIVER_ACTION_FAILED
                ),
                default_retryable_flag=True,
                default_recovery_hint_text=(
                    "App launch timed out; verify device responsiveness or call "
                    "list_apps and retry."
                    if is_timeout
                    else "Verify ADB connectivity and retry open_app."
                ),
                tool_name="open_app",
            )
        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        combined_lower = f"{stdout}\n{stderr}".lower()
        no_activity = (
            "no activities found to run" in combined_lower
            or "monkey aborted" in combined_lower
        )
        ok = res.returncode == 0 and not no_activity
        if ok:
            self._invalidate_qa_cache(clean)
            return {
                "serial": clean,
                "ok": True,
                "supported": True,
                "package_or_bundle_id": package_or_bundle_id,
                "returncode": res.returncode,
                "output": "",
            }
        logger.warning(
            "adb open_app failed for %s (%s, rc=%s): %s",
            clean,
            package_or_bundle_id,
            res.returncode,
            (stderr or stdout)[:300],
        )
        output_msg = format_returncode_error("adb monkey", res.returncode)
        if no_activity:
            error_msg = f"No launchable activity found for {package_or_bundle_id!r}"
            hint = (
                "Verify the package ID with list_apps (or inspect app_candidates) "
                "and retry open_app with an installed package."
            )
        else:
            error_msg = output_msg
            hint = (
                "Verify the package ID with list_apps and device ADB state, then retry open_app."
            )
        return ensure_recovery_fields(
            {
                "serial": f"...{clean[-4:]}" if len(clean) >= 4 else "***",
                "ok": False,
                "supported": True,
                "package_or_bundle_id": package_or_bundle_id,
                "returncode": res.returncode,
                "output": output_msg,
                "error": error_msg,
            },
            default_error_code=ErrorCode.DRIVER_ACTION_FAILED,
            default_retryable_flag=True,
            default_recovery_hint_text=hint,
            tool_name="open_app",
        )

    async def open_deep_link(self, serial: str, uri: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        safe_uri = validate_deep_link(uri)
        try:
            res = await self._adb(
                clean,
                "shell",
                "am",
                "start",
                "-W",
                "-a",
                "android.intent.action.VIEW",
                "-d",
                shlex.quote(safe_uri),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "ok": False,
                "serial": clean,
                "uri": safe_uri,
                "driver": "android_adb",
                "error": format_subprocess_error(exc),
            }
        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        combined_lower = f"{stdout}\n{stderr}".lower()
        ok = (
            res.returncode == 0
            and "error:" not in combined_lower
            and "unable to resolve intent" not in combined_lower
        )
        if ok:
            self._invalidate_qa_cache(clean)
            return {
                "ok": True,
                "serial": clean,
                "uri": safe_uri,
                "driver": "android_adb",
            }
        logger.warning(
            "adb open_deep_link failed for %s (rc=%s): %s",
            clean,
            res.returncode,
            (stderr or stdout)[:300],
        )
        return {
            "ok": False,
            "serial": clean,
            "uri": safe_uri,
            "driver": "android_adb",
            "error": format_returncode_error("adb am start", res.returncode),
        }

    async def get_notifications(self, serial: str, *, limit: int = 20) -> dict[str, Any]:
        clean = validate_serial(serial)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
            raise ValueError(f"Invalid limit: {limit!r} (must be an integer between 1 and 100)")
        try:
            res = await self._adb(clean, "shell", "dumpsys", "notification", "--noredact")
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "serial": clean,
                "ok": False,
                "supported": True,
                "notifications": [],
                "count": 0,
                "error": format_subprocess_error(exc),
            }
        if res.returncode != 0:
            logger.warning(
                "adb get_notifications failed for %s (rc=%s): %s",
                clean,
                res.returncode,
                (res.stderr or res.stdout or "").strip()[:300],
            )
            return {
                "serial": clean,
                "ok": False,
                "supported": True,
                "notifications": [],
                "count": 0,
                "error": format_returncode_error("adb dumpsys notification", res.returncode),
            }
        notifications = parse_dumpsys_notifications(res.stdout, limit=limit)
        return {
            "serial": clean,
            "ok": True,
            "supported": True,
            "notifications": notifications,
            "count": len(notifications),
        }

    async def set_picker_value(
        self,
        serial: str,
        target_value: str,
        *,
        wheel_index: int = 0,
        max_steps: int = 15,
        order: str = "auto",
    ) -> dict[str, Any]:
        """Set an Android NumberPicker wheel via direct edit or incremental swipe fallback."""
        clean = validate_serial(serial)
        target = str(target_value or "").strip()
        if not target:
            raise ValueError("target_value must be a non-empty string")
        clamped_steps = max(1, min(30, int(max_steps)))
        nodes = await self.get_ui_tree(clean)
        pickers = [
            n
            for n in nodes
            if "numberpicker" in n.cls.lower() or "picker" in n.cls.lower()
        ]
        if not pickers:
            return {"ok": False, "error": "No picker wheel found", "wheel_count": 0}
        if wheel_index < 0 or wheel_index >= len(pickers):
            return {
                "ok": False,
                "error": f"wheel_index {wheel_index} out of range (wheel_count={len(pickers)})",
                "wheel_count": len(pickers),
            }
        node = pickers[wheel_index]
        initial = node.text
        if initial.strip().lower() == target.lower():
            return {
                "ok": True,
                "stage": "already_matched",
                "steps": 0,
                "before": initial,
                "after": initial,
                "wheel_index": wheel_index,
                "wheel_count": len(pickers),
            }
        if node.editable and node.resource_id:
            await self.input_text_safe(
                clean, target, resource_id=node.resource_id, clear_first=True
            )
            after_nodes = await self.get_ui_tree(clean)
            after_pickers = [
                n
                for n in after_nodes
                if "numberpicker" in n.cls.lower() or "picker" in n.cls.lower()
            ]
            cur = after_pickers[wheel_index].text if wheel_index < len(after_pickers) else None
            if cur and cur.strip().lower() == target.lower():
                return {
                    "ok": True,
                    "stage": "direct_value",
                    "steps": 1,
                    "before": initial,
                    "after": cur,
                    "wheel_index": wheel_index,
                    "wheel_count": len(pickers),
                }
        bounds_match = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", node.bounds.strip())
        if bounds_match is None:
            return {
                "ok": False,
                "stage": "exhausted",
                "steps": 0,
                "before": initial,
                "after": initial,
                "recommend_hitl": True,
                "error": "Picker wheel bounds invalid",
            }
        x1, y1, x2, y2 = (int(bounds_match.group(i)) for i in range(1, 5))
        width, height = await self._read_screen_size(clean)
        cx_pct = ((x1 + x2) / 2.0 / max(1, width)) * 100.0
        y_top_pct = ((y1 + (y2 - y1) * 0.25) / max(1, height)) * 100.0
        y_bot_pct = ((y1 + (y2 - y1) * 0.75) / max(1, height)) * 100.0
        y_start, y_end = (y_top_pct, y_bot_pct) if order == "previous" else (y_bot_pct, y_top_pct)
        cur = initial
        no_change = 0
        steps = 0
        while steps < clamped_steps and no_change < 3:
            prev = cur
            await self.swipe(clean, cx_pct, y_start, cx_pct, y_end, duration_ms=250)
            steps += 1
            after_nodes = await self.get_ui_tree(clean)
            after_pickers = [
                n
                for n in after_nodes
                if "numberpicker" in n.cls.lower() or "picker" in n.cls.lower()
            ]
            cur = after_pickers[wheel_index].text if wheel_index < len(after_pickers) else cur
            if cur.strip().lower() == target.lower():
                return {
                    "ok": True,
                    "stage": "adaptive_step",
                    "steps": steps,
                    "before": initial,
                    "after": cur,
                    "wheel_index": wheel_index,
                    "wheel_count": len(pickers),
                }
            no_change = no_change + 1 if cur == prev else 0
        return {
            "ok": False,
            "stage": "exhausted",
            "steps": steps,
            "before": initial,
            "after": cur,
            "wheel_index": wheel_index,
            "wheel_count": len(pickers),
            "recommend_hitl": True,
            "error": f"Failed to set Android picker wheel {wheel_index} to {target!r}",
        }
