"""Tier-2 iOS/iPadOS Safari WebKit Inspector driver for local Mac hardware."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import weakref
import xml.etree.ElementTree as ET
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any, Literal

import websockets

from backend.core.drivers.base import VISUAL_QA_JS, build_qa_issues, is_black_screen
from backend.core.errors import (
    DeviceLabDriverError,
    DeviceLabDriverTimeoutError,
    ErrorCode,
    format_returncode_error,
    format_safe_exception,
    format_subprocess_error,
    recovery_fields,
    sanitize_error_message,
)
from backend.core.models import (
    BBox,
    DeviceFormFactor,
    DeviceInfo,
    QaIssue,
    UiNode,
    WebInspectResult,
)
from backend.core.security import (
    validate_deep_link,
    validate_keycode,
    validate_serial,
    validate_url,
)
from backend.wda_proxy import WdaProxyClient, WdaProxyRegistry

logger = logging.getLogger(__name__)


class _IosWebInspectResult(WebInspectResult):
    """WebInspectResult extended with navigation outcome metadata."""

    navigated: bool = True
    navigation_method: str = "webkit_inspector"
    navigation_error: str | None = None

_DEFAULT_PHONE_VIEWPORT = (390, 844)
_DEFAULT_TABLET_VIEWPORT = (820, 1180)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
_PACKAGE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")
_QA_CACHE_TTL_SEC = 10.0
_IOS_OVERVIEW_SCROLL_SWIPE_DURATION_SEC = 0.24
_IOS_OVERVIEW_SCROLL_SWIPE_X_NORM = 0.5
_IOS_OVERVIEW_SCROLL_SWIPE_NORM: dict[str, tuple[float, float, float, float]] = {
    "KEYCODE_PAGE_DOWN": (
        _IOS_OVERVIEW_SCROLL_SWIPE_X_NORM,
        0.72,
        _IOS_OVERVIEW_SCROLL_SWIPE_X_NORM,
        0.28,
    ),
    "KEYCODE_PAGE_UP": (
        _IOS_OVERVIEW_SCROLL_SWIPE_X_NORM,
        0.28,
        _IOS_OVERVIEW_SCROLL_SWIPE_X_NORM,
        0.72,
    ),
}
_IOS_PULL_REFRESH_SWIPE_NORM = (0.5, 0.22, 0.5, 0.78)
_IOS_PULL_REFRESH_DURATION_SEC = 0.35
_WDA_CMD_R_ACTIONS: dict[str, Any] = {
    "actions": [
        {
            "type": "key",
            "id": "keyboard1",
            "actions": [
                {"type": "keyDown", "value": "\uE03D"},
                {"type": "keyDown", "value": "r"},
                {"type": "pause", "duration": 40},
                {"type": "keyUp", "value": "r"},
                {"type": "keyUp", "value": "\uE03D"},
            ],
        }
    ]
}

DEFAULT_IOS_SCREENSHOT_CONCURRENCY = 2
MIN_IOS_SCREENSHOT_CONCURRENCY = 1
MAX_IOS_SCREENSHOT_CONCURRENCY = 8
_IOS_SCREENSHOT_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


def get_ios_screenshot_concurrency() -> int:
    """Return global max concurrent iOS screenshot captures (default 2, clamped 1..8)."""
    raw = os.environ.get("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", "").strip()
    if not raw:
        return DEFAULT_IOS_SCREENSHOT_CONCURRENCY
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_IOS_SCREENSHOT_CONCURRENCY
    return max(MIN_IOS_SCREENSHOT_CONCURRENCY, min(MAX_IOS_SCREENSHOT_CONCURRENCY, parsed))


def get_ios_screenshot_semaphore() -> asyncio.Semaphore:
    """Return the loop-bound global Semaphore guarding concurrent iOS dvt screenshot calls."""
    loop = asyncio.get_running_loop()
    limit = get_ios_screenshot_concurrency()
    cached = _IOS_SCREENSHOT_SEMAPHORES.get(loop)
    if cached is None or cached[0] != limit:
        sem = asyncio.Semaphore(limit)
        _IOS_SCREENSHOT_SEMAPHORES[loop] = (limit, sem)
        return sem
    return cached[1]


def resolve_pymobiledevice3_bin() -> str:
    """Prefer pymobiledevice3 alongside sys.executable (.venv/bin), else PATH or Homebrew."""
    for candidate in (
        Path(sys.executable).parent / "pymobiledevice3",
        Path(sys.executable).resolve().parent / "pymobiledevice3",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("pymobiledevice3")
    if found:
        return found
    for fallback in ("/opt/homebrew/bin/pymobiledevice3", "/usr/local/bin/pymobiledevice3"):
        if os.path.isfile(fallback) and os.access(fallback, os.X_OK):
            return fallback
    return "pymobiledevice3"

_IOS_LOGICAL_VIEWPORTS: dict[str, tuple[int, int]] = {
    # iPhone models
    "iPhone13,2": (390, 844),
    "iPhone13,3": (390, 844),
    "iPhone13,4": (428, 926),
    "iPhone14,2": (390, 844),
    "iPhone14,3": (428, 926),
    "iPhone14,7": (390, 844),
    "iPhone15,2": (393, 852),
    "iPhone15,3": (430, 932),
    "iPhone16,1": (393, 852),
    "iPhone16,2": (430, 932),
    "iPhone17,1": (402, 874),
    "iPhone17,2": (440, 956),
    "iPhone17,3": (393, 852),
    "iPhone17,4": (430, 932),
    # iPad models
    "iPad13,16": (820, 1180),
    "iPad13,17": (820, 1180),
    "iPad14,1": (744, 1133),
    "iPad14,2": (744, 1133),
    "iPad14,8": (820, 1180),
    "iPad14,9": (820, 1180),
    "iPad16,3": (834, 1210),
    "iPad16,5": (1032, 1376),
}

_IOS_INSPECT_JS = (
    "(() => {\n"
    f"  const findings = ({VISUAL_QA_JS})();\n"
    "  const nav = performance.getEntriesByType "
    "? performance.getEntriesByType('navigation')[0] : null;\n"
    "  const lcpSec = nav && nav.domInteractive > 0 "
    "? Number((nav.domInteractive / 1000).toFixed(2)) : 0;\n"
    "  return JSON.stringify({\n"
    "    readyState: document.readyState || 'complete',\n"
    "    lcpSec,\n"
    "    findings: Array.isArray(findings) ? findings : [],\n"
    "  });\n"
    "})()"
)


def _resolve_logical_viewport(product_type: str, is_ipad: bool) -> tuple[int, int]:
    if product_type in _IOS_LOGICAL_VIEWPORTS:
        return _IOS_LOGICAL_VIEWPORTS[product_type]
    return _DEFAULT_TABLET_VIEWPORT if is_ipad else _DEFAULT_PHONE_VIEWPORT


def parse_usbmux_devices(
    raw_json: str, current_urls: dict[str, str] | None = None
) -> list[DeviceInfo]:
    """Parse `pymobiledevice3 usbmux list` JSON stdout into DeviceInfo items."""
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_json or "").strip()
    if not cleaned:
        return []
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return []

    if isinstance(parsed, dict) and isinstance(parsed.get("devices"), list):
        entries = parsed["devices"]
    elif isinstance(parsed, list):
        entries = parsed
    else:
        return []

    devices: list[DeviceInfo] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_serial = entry.get("UniqueDeviceID") or entry.get("Identifier")
        if not isinstance(raw_serial, str) or not raw_serial.strip():
            continue
        try:
            serial = validate_serial(raw_serial.strip())
        except ValueError:
            continue
        if serial in seen:
            continue
        seen.add(serial)

        product_type = str(entry.get("ProductType") or "").strip()
        device_class = str(entry.get("DeviceClass") or "").strip()
        version = str(entry.get("ProductVersion") or "").strip()
        device_name = str(entry.get("DeviceName") or "").strip()

        is_ipad = "ipad" in product_type.lower() or "ipad" in device_class.lower()
        form_factor = DeviceFormFactor.TABLET if is_ipad else DeviceFormFactor.PHONE
        os_prefix = "iPadOS" if is_ipad else "iOS"
        os_label = f"{os_prefix} {version}" if version else os_prefix
        default_class = "iPad" if is_ipad else "iPhone"
        name = device_name or product_type or default_class
        width, height = _resolve_logical_viewport(product_type, is_ipad)

        aliases: list[str] = []
        seen_aliases: set[str] = set()
        for candidate in (device_name, product_type, device_class, default_class, "ios"):
            if candidate and candidate.lower() not in seen_aliases:
                seen_aliases.add(candidate.lower())
                aliases.append(candidate)

        devices.append(
            DeviceInfo(
                serial=serial,
                name=name,
                os=os_label,
                browser="Safari",
                viewport=f"{width}x{height}",
                width=width,
                height=height,
                form_factor=form_factor,
                protocol="WebKit Inspector",
                shizuku_status=f"N/A ({os_prefix} Tier 2)",
                adb_reverse=f"proxy :{9221}",
                current_url=(current_urls or {}).get(serial, "http://localhost:3000/checkout"),
                capabilities=["visual_qa"],
                platform="ios",
                os_version=version,
                product_type=product_type or None,
                aliases=aliases,
            )
        )
    return devices


def _clamp_bbox(raw_box: Any) -> BBox:
    if not isinstance(raw_box, dict):
        return BBox(left=0.0, top=0.0, width=100.0, height=12.0)
    left = max(0.0, min(98.0, float(raw_box.get("left", 0.0))))
    top = max(0.0, min(98.0, float(raw_box.get("top", 0.0))))
    width = max(1.0, min(100.0 - left, float(raw_box.get("width", 10.0))))
    height = max(1.0, min(100.0 - top, float(raw_box.get("height", 10.0))))
    return BBox(
        left=round(left, 2),
        top=round(top, 2),
        width=round(width, 2),
        height=round(height, 2),
    )


_WDA_ALWAYS_KEEP_TYPES: frozenset[str] = frozenset(
    {
        "XCUIElementTypeAlert",
        "XCUIElementTypeSheet",
        "XCUIElementTypePickerWheel",
        "XCUIElementTypeSwitch",
        "XCUIElementTypeSlider",
        "XCUIElementTypeTextField",
        "XCUIElementTypeSecureTextField",
        "XCUIElementTypeSearchField",
        "XCUIElementTypeButton",
    }
)
_WDA_CLICKABLE_TYPES: frozenset[str] = frozenset(
    {
        "XCUIElementTypeButton",
        "XCUIElementTypeCell",
        "XCUIElementTypeSwitch",
        "XCUIElementTypeLink",
        "XCUIElementTypeTab",
        "XCUIElementTypeMenuItem",
        "XCUIElementTypePickerWheel",
        "XCUIElementTypeTextField",
        "XCUIElementTypeSecureTextField",
        "XCUIElementTypeSearchField",
        "XCUIElementTypeSegmentedControl",
    }
)
_WDA_EDITABLE_TYPES: frozenset[str] = frozenset(
    {
        "XCUIElementTypeTextField",
        "XCUIElementTypeSecureTextField",
        "XCUIElementTypeTextView",
        "XCUIElementTypeSearchField",
        "XCUIElementTypePickerWheel",
    }
)
_WDA_VALUE_BEARING_TYPES: frozenset[str] = frozenset(
    {
        "XCUIElementTypePickerWheel",
        "XCUIElementTypeSwitch",
        "XCUIElementTypeSlider",
        "XCUIElementTypeTextField",
        "XCUIElementTypeSecureTextField",
        "XCUIElementTypeSearchField",
        "XCUIElementTypeTextView",
    }
)
_WDA_WRAPPER_TYPES: frozenset[str] = frozenset(
    {
        "XCUIElementTypeApplication",
        "XCUIElementTypeWindow",
        "XCUIElementTypeOther",
    }
)
_BOUNDS_RECT_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_LEADING_INT_RE = re.compile(r"(-?\d+)")
_NUMERIC_TOKEN_RE = re.compile(r"^([^\d]*?)(\d+)([^\d]*)$")


def _extract_system_alert_hint(post_nodes: list[UiNode]) -> dict[str, Any] | None:
    """Detect XCUIElementTypeAlert/Sheet from already-fetched UI tree (zero extra RTT)."""
    alert_idx: int | None = None
    alert_node: UiNode | None = None
    for idx, node in enumerate(post_nodes):
        if node.cls in {"XCUIElementTypeAlert", "XCUIElementTypeSheet"}:
            alert_idx = idx
            alert_node = node
            break
    if alert_node is None or alert_idx is None:
        return None
    kind = "alert" if alert_node.cls == "XCUIElementTypeAlert" else "sheet"
    alert_bounds = _parse_bounds_tuple(alert_node.bounds)
    labels: list[str] = []
    seen: set[str] = set()

    def _push_label(raw: str | None) -> None:
        val = str(raw or "").strip()
        if not val or val in seen or len(labels) >= 4:
            return
        seen.add(val)
        labels.append(val[:60])

    _push_label(alert_node.text)
    if alert_bounds is not None:
        ax1, ay1, ax2, ay2 = alert_bounds
        for cand in post_nodes[alert_idx + 1 :]:
            if len(labels) >= 4:
                break
            cb = _parse_bounds_tuple(cand.bounds)
            if cb is None:
                continue
            cx = (cb[0] + cb[2]) / 2.0
            cy = (cb[1] + cb[3]) / 2.0
            if ax1 <= cx <= ax2 and ay1 <= cy <= ay2:
                _push_label(cand.text)
    if not labels:
        for cand in post_nodes[alert_idx + 1 : alert_idx + 6]:
            if len(labels) >= 4:
                break
            _push_label(cand.text)
    return {"visible": True, "kind": kind, "labels": labels}


def _extract_leading_int(text: str | None) -> int | None:
    if text is None:
        return None
    match = _LEADING_INT_RE.search(str(text))
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _parse_numeric_token(text: str | None) -> tuple[str, str, int, str, int] | None:
    """Extract (prefix, num_str, num_val, suffix, zero_padded_width) for single-number labels."""
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    match = _NUMERIC_TOKEN_RE.match(raw)
    if match is None:
        return None
    prefix, num_str, suffix = match.group(1), match.group(2), match.group(3)
    try:
        num_val = int(num_str)
    except ValueError:
        return None
    pad_width = len(num_str) if len(num_str) > 1 and num_str.startswith("0") else 0
    return (prefix, num_str, num_val, suffix, pad_width)


def _format_picker_hint(current: str | None) -> str:
    """Return a concise, locale-agnostic format hint derived from the current picker value."""
    raw = "" if current is None else str(current).strip()
    tok = _parse_numeric_token(raw)
    if tok is None:
        return f"label(example={raw!r})"
    prefix, num_str, _num_val, suffix, pad_width = tok
    width = pad_width if pad_width > 0 else len(num_str)
    parts = [f"width={width}"]
    if prefix:
        parts.append(f"prefix={prefix!r}")
    if suffix:
        parts.append(f"suffix={suffix!r}")
    parts.append(f"example={raw!r}")
    return f"numeric({', '.join(parts)})"


def _build_direct_picker_candidates(current: str | None, target: str) -> list[str]:
    """Build up to 3 deduplicated direct-value candidates formatted like the current wheel."""
    tgt_clean = str(target or "").strip()
    if not tgt_clean:
        return []
    cur_tok = _parse_numeric_token(current)
    tgt_tok = _parse_numeric_token(tgt_clean)
    if cur_tok is None or tgt_tok is None:
        return [tgt_clean]

    cur_prefix, cur_num_str, _cur_val, cur_suffix, cur_pad_width = cur_tok
    _tgt_prefix, _tgt_num_str, tgt_val, _tgt_suffix, tgt_pad_width = tgt_tok

    padded_width = cur_pad_width or (len(cur_num_str) if len(cur_num_str) >= 2 else tgt_pad_width)
    padded_num = f"{tgt_val:0{padded_width}d}" if padded_width > 0 else str(tgt_val)
    plain_num = str(tgt_val)

    raw_candidates: list[str] = [padded_num, plain_num]
    if cur_pad_width > 0 or (len(cur_num_str) >= 2 and tgt_val == 0):
        raw_candidates.append(f"{cur_prefix}{padded_num}{cur_suffix}")
    else:
        raw_candidates.append(f"{cur_prefix}{plain_num}{cur_suffix}")

    raw_candidates.append(tgt_clean)

    deduped: list[str] = []
    for cand in raw_candidates:
        if cand and cand not in deduped:
            deduped.append(cand)
            if len(deduped) >= 3:
                break
    return deduped


def _picker_value_matches(current: str | None, target: str) -> bool:
    """Compare picker wheel values supporting zero-padded numeric labels and optional affixes."""
    if current is None:
        return False
    cur_norm = str(current).strip().casefold()
    tgt_norm = str(target).strip().casefold()
    if not tgt_norm:
        return False
    if cur_norm == tgt_norm:
        return True
    cur_tok = _parse_numeric_token(cur_norm)
    tgt_tok = _parse_numeric_token(tgt_norm)
    if cur_tok is not None and tgt_tok is not None and cur_tok[2] == tgt_tok[2]:
        cur_prefix, cur_suffix = cur_tok[0].strip(), cur_tok[3].strip()
        tgt_prefix, tgt_suffix = tgt_tok[0].strip(), tgt_tok[3].strip()
        prefix_ok = not tgt_prefix or (cur_prefix == tgt_prefix)
        suffix_ok = not tgt_suffix or (cur_suffix == tgt_suffix)
        if prefix_ok and suffix_ok:
            return True
    return False


def _parse_wda_float(raw: str | None) -> float:
    if raw is None:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _parse_bounds_tuple(bounds: str) -> tuple[int, int, int, int] | None:
    match = _BOUNDS_RECT_RE.fullmatch((bounds or "").strip())
    if match is None:
        return None
    x1, y1, x2, y2 = (int(match.group(i)) for i in range(1, 5))
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2, y2)


def _node_matches_simple_xpath(node: UiNode, xpath: str) -> bool:
    """Safely filter UiNode against simple XPath patterns without crashing."""
    expr = xpath.strip()
    if not expr:
        return True
    type_match = re.search(r"(XCUIElementType[A-Za-z0-9_]+)", expr)
    if type_match and node.cls != type_match.group(1):
        return False
    attr_matches = re.findall(r"@([A-Za-z0-9_-]+)\s*=\s*['\"]([^'\"]*)['\"]", expr)
    if attr_matches:
        for attr, expected in attr_matches:
            key = attr.lower()
            if key in {"label", "text"} and node.text != expected:
                return False
            if key in {"name", "resource-id", "resource_id"} and node.resource_id != expected:
                return False
            if key in {"value", "desc", "content-desc"} and (
                expected not in node.desc and node.text != expected
            ):
                return False
            if key == "type" and node.cls != expected:
                return False
        return True
    if type_match:
        return True
    return expr.lower() in f"{node.cls} {node.text} {node.desc} {node.resource_id}".lower()


def parse_wda_source_xml(xml_text: str, *, xpath: str | None = None) -> list[UiNode]:
    """Convert WDA /source XML hierarchy into compressed UiNode list preserving control values."""
    if not isinstance(xml_text, str) or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    nodes: list[UiNode] = []
    idx = 0
    for elem in root.iter():
        attribs = elem.attrib or {}
        node_type = (attribs.get("type") or elem.tag or "").strip()
        if not node_type or node_type == "AppiumAUT":
            continue
        if str(attribs.get("visible", "true")).strip().lower() == "false":
            continue
        x = _parse_wda_float(attribs.get("x"))
        y = _parse_wda_float(attribs.get("y"))
        w = _parse_wda_float(attribs.get("width"))
        h = _parse_wda_float(attribs.get("height"))
        if w <= 0 or h <= 0:
            continue

        label = (attribs.get("label") or "").strip()
        value = (attribs.get("value") or "").strip()
        name = (attribs.get("name") or "").strip()
        enabled = str(attribs.get("enabled", "true")).strip().lower() == "true"
        accessible = str(attribs.get("accessible", "false")).strip().lower() == "true"

        clickable = node_type in _WDA_CLICKABLE_TYPES or (accessible and enabled)
        editable = node_type in _WDA_EDITABLE_TYPES
        always_keep = node_type in _WDA_ALWAYS_KEEP_TYPES
        has_any_text = bool(label or value or name)

        if node_type in _WDA_WRAPPER_TYPES and not has_any_text and not clickable and not editable:
            continue
        if not always_keep and not has_any_text and not clickable and not editable:
            continue

        text = label or value or name
        desc_parts: list[str] = []
        if node_type in _WDA_VALUE_BEARING_TYPES and value and value != text:
            desc_parts.append(f"value={value}")
        if name and name != text and name not in desc_parts:
            desc_parts.append(name)
        if label and label != text and label not in desc_parts:
            desc_parts.append(label)
        if value and value != text and f"value={value}" not in desc_parts:
            desc_parts.append(f"value={value}")
        desc = " | ".join(desc_parts)

        x1 = int(round(x))
        y1 = int(round(y))
        x2 = int(round(x + w))
        y2 = int(round(y + h))
        if x2 <= x1 or y2 <= y1:
            continue

        idx += 1
        node = UiNode(
            ref=f"n{idx}",
            cls=node_type,
            text=text,
            desc=desc,
            resource_id=name,
            bounds=f"[{x1},{y1}][{x2},{y2}]",
            clickable=clickable,
            editable=editable,
        )
        if xpath and not _node_matches_simple_xpath(node, xpath):
            continue
        nodes.append(node)
    return nodes


class IosWebKitDriver:
    """pymobiledevice3 + ios-webkit-debug-proxy wrapper isolated in drivers/."""

    def __init__(
        self,
        proxy_port: int = 9221,
        wda_client: Any = None,
        wda_registry: WdaProxyRegistry | None = None,
    ) -> None:
        self.proxy_port = int(proxy_port)
        self._current_urls: dict[str, str] = {}
        self._recent_qa_cache: dict[str, tuple[str, float, list[QaIssue]]] = {}
        self._wda_client = wda_client
        self._wda_registry = wda_registry or WdaProxyRegistry()

    def _invalidate_qa_cache(self, serial: str) -> None:
        with suppress(ValueError):
            self._recent_qa_cache.pop(validate_serial(serial), None)

    def _get_wda_client(self, serial: str | None = None) -> Any:
        if self._wda_client is not None:
            return self._wda_client
        if serial:
            return self._wda_registry.resolve(serial)
        return WdaProxyClient()

    def _resolve_wda_optional(self, serial: str) -> Any | None:
        if self._wda_client is not None:
            return self._wda_client
        if self._wda_registry is None:
            return None
        try:
            return self._wda_registry.resolve(serial)
        except Exception as exc:
            logger.debug("WDA unavailable for %s: %s", serial, exc)
            return None

    async def _ensure_safari_foreground(self, serial: str) -> bool:
        """Best-effort bring Safari to foreground via WDA without resetting tabs."""
        try:
            wda = self._get_wda_client(serial)
            if hasattr(wda, "_get_http_client") and hasattr(wda, "wda_url"):
                try:
                    client = wda._get_http_client()
                    resp = await client.get(f"{wda.wda_url}/wda/activeAppInfo", timeout=1.5)
                    if resp.status_code == 200:
                        bundle_id = (resp.json().get("value") or {}).get("bundleId")
                        if bundle_id == "com.apple.mobilesafari":
                            return True
                except Exception:
                    pass
            await wda.activate_app("com.apple.mobilesafari")
            await asyncio.sleep(0.3)
            return True
        except Exception as exc:
            logger.debug("Best-effort Safari foreground failed for %s: %s", serial, exc)
            return False

    async def list_devices(self) -> list[DeviceInfo]:
        def _query() -> list[DeviceInfo]:
            env = {**os.environ, "NO_COLOR": "1"}
            try:
                proc = subprocess.run(
                    [resolve_pymobiledevice3_bin(), "usbmux", "list"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    shell=False,
                    env=env,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                return []
            if proc.returncode != 0:
                return []
            return parse_usbmux_devices(proc.stdout, self._current_urls)

        return await asyncio.to_thread(_query)

    async def get_device(self, serial: str) -> DeviceInfo:
        clean = validate_serial(serial)
        for dev in await self.list_devices():
            if dev.serial == clean:
                return dev
        raise KeyError("iOS device not connected")

    async def take_screenshot(self, serial: str) -> bytes:
        clean = validate_serial(serial)

        def _grab() -> bytes:
            env = {**os.environ, "NO_COLOR": "1"}
            with tempfile.TemporaryDirectory(prefix="devicelab-ios-shot-") as tmpdir:
                out_path = Path(tmpdir) / "screenshot.png"
                try:
                    proc = subprocess.run(
                        [
                            resolve_pymobiledevice3_bin(),
                            "developer",
                            "dvt",
                            "screenshot",
                            "--udid",
                            clean,
                            str(out_path),
                        ],
                        capture_output=True,
                        timeout=15.0,
                        shell=False,
                        env=env,
                    )
                except subprocess.TimeoutExpired as exc:
                    logger.warning("iOS screenshot capture timed out for %s: %s", clean, exc)
                    raise DeviceLabDriverTimeoutError(
                        "iOS screenshot capture timed out",
                        error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                        retryable=True,
                    ) from exc
                except (FileNotFoundError, OSError) as exc:
                    logger.warning("iOS screenshot capture failed for %s: %s", clean, exc)
                    raise DeviceLabDriverError(
                        f"iOS screenshot capture failed: {format_subprocess_error(exc)}",
                        error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                        retryable=True,
                    ) from exc
                if proc.returncode != 0 or not out_path.is_file():
                    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
                    logger.warning(
                        "iOS screenshot capture failed for %s (rc=%s): %s",
                        clean,
                        proc.returncode,
                        stderr_text[:300],
                    )
                    raise DeviceLabDriverError(
                        format_returncode_error("iOS screenshot capture", proc.returncode),
                        error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                        retryable=True,
                    )
                raw = out_path.read_bytes()
                if not raw:
                    raise DeviceLabDriverError(
                        "iOS screenshot capture returned empty output",
                        error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED,
                        retryable=True,
                    )
                return raw

        async with get_ios_screenshot_semaphore():
            return await asyncio.to_thread(_grab)

    async def _fetch_json_list(self, endpoint: str) -> list[dict[str, Any]]:
        def _get() -> list[dict[str, Any]]:
            try:
                with urllib.request.urlopen(endpoint, timeout=3.0) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                if not isinstance(data, list):
                    return []
                return [item for item in data if isinstance(item, dict)]
            except Exception:
                return []

        return await asyncio.to_thread(_get)

    async def _fetch_proxy_targets(self, endpoint: str | None = None) -> list[dict[str, Any]]:
        target_endpoint = endpoint or f"http://127.0.0.1:{self.proxy_port}/json"
        return await self._fetch_json_list(target_endpoint)

    @staticmethod
    def _select_ws_url_from_tabs(
        tabs: list[dict[str, Any]],
        *,
        serial: str,
        target_url: str | None = None,
    ) -> str | None:
        valid_tabs: list[dict[str, Any]] = []
        for tab in tabs:
            ws_url = tab.get("webSocketDebuggerUrl")
            if isinstance(ws_url, str) and ws_url.startswith(("ws://", "wss://")):
                valid_tabs.append(tab)
        if not valid_tabs:
            return None

        # In flat mode, prefer tabs explicitly tagged with matching serial if any exist.
        serial_matched = [
            tab
            for tab in valid_tabs
            if (tab.get("deviceId") or tab.get("udid") or tab.get("id") or "") == serial
        ]
        pool = serial_matched or valid_tabs

        desired = (target_url or "").strip().rstrip("/")
        if desired:
            matching_tabs = [
                tab
                for tab in pool
                if str(tab.get("url") or "").strip().rstrip("/") == desired
            ]
            if matching_tabs:
                return str(matching_tabs[-1]["webSocketDebuggerUrl"])

        http_tabs = [
            tab
            for tab in pool
            if str(tab.get("url") or "").strip().startswith(("http://", "https://"))
        ]
        if http_tabs:
            return str(http_tabs[-1]["webSocketDebuggerUrl"])

        return str(pool[-1]["webSocketDebuggerUrl"])

    async def _resolve_debugger_ws_url(
        self, serial: str, target_url: str | None = None
    ) -> str | None:
        clean = validate_serial(serial)
        desired_url = target_url or self._current_urls.get(clean)
        targets = await self._fetch_proxy_targets()
        if not targets:
            return None

        # Flat format (direct tab list or legacy mocks with webSocketDebuggerUrl)
        if any(
            isinstance(t.get("webSocketDebuggerUrl"), str)
            and str(t.get("webSocketDebuggerUrl")).startswith(("ws://", "wss://"))
            for t in targets
        ):
            return self._select_ws_url_from_tabs(
                targets, serial=clean, target_url=desired_url
            )

        # Two-hop iwdp format: 9221/json returns device entries pointing to per-device ports
        matched_device: dict[str, Any] | None = None
        for entry in targets:
            entry_udid = str(
                entry.get("deviceId") or entry.get("udid") or entry.get("id") or ""
            ).strip()
            if entry_udid == clean:
                matched_device = entry
                break
        if matched_device is None and len(targets) == 1:
            only_udid = str(
                targets[0].get("deviceId") or targets[0].get("udid") or targets[0].get("id") or ""
            ).strip()
            if not only_udid:
                matched_device = targets[0]
        if matched_device is None:
            return None

        raw_device_url = str(matched_device.get("url") or "").strip()
        if not raw_device_url:
            return None
        if not raw_device_url.startswith(("http://", "https://")):
            raw_device_url = f"http://{raw_device_url}"
        device_endpoint = raw_device_url.rstrip("/")
        if not device_endpoint.endswith("/json"):
            device_endpoint = f"{device_endpoint}/json"

        device_tabs = await self._fetch_json_list(device_endpoint)
        return self._select_ws_url_from_tabs(
            device_tabs, serial=clean, target_url=desired_url
        )

    async def _send_inspector_commands(
        self, ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        responses: list[dict[str, Any]] = []
        async with websockets.connect(ws_url, open_timeout=3.0, close_timeout=2.0) as ws:
            target_id: str | None = None
            target_type: str | None = None
            outer_id = 0
            inner_id = 0

            def _record_target_event(msg: dict[str, Any]) -> None:
                nonlocal target_id, target_type
                if msg.get("method") != "Target.targetCreated":
                    return
                params = msg.get("params") or {}
                info = params.get("targetInfo") or {}
                tid = info.get("targetId")
                ttype = str(info.get("type") or "")
                if (
                    isinstance(tid, str)
                    and tid
                    and (
                        target_id is None
                        or (
                            ttype in ("page", "web-page")
                            and target_type not in ("page", "web-page")
                        )
                    )
                ):
                    target_id = tid
                    target_type = ttype

            async def _drain_target_events(duration_sec: float) -> None:
                deadline = time.monotonic() + duration_sec
                while time.monotonic() < deadline:
                    remaining = max(0.02, deadline - time.monotonic())
                    try:
                        raw_ev = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except (TimeoutError, IndexError):
                        break
                    ev = json.loads(raw_ev)
                    if isinstance(ev, dict):
                        _record_target_event(ev)
                    if target_id is not None and target_type in ("page", "web-page"):
                        break

            async def _send_direct(method: str, params: dict[str, Any]) -> dict[str, Any]:
                nonlocal outer_id
                outer_id += 1
                req_id = outer_id
                await ws.send(json.dumps({"id": req_id, "method": method, "params": params}))
                while True:
                    raw_reply = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    reply = json.loads(raw_reply)
                    if isinstance(reply, dict):
                        _record_target_event(reply)
                        if reply.get("id") == req_id:
                            return reply

            async def _send_target(method: str, params: dict[str, Any]) -> dict[str, Any]:
                nonlocal outer_id, inner_id
                outer_id += 1
                inner_id += 1
                cur_inner_id = inner_id
                wrapped = {
                    "id": outer_id,
                    "method": "Target.sendMessageToTarget",
                    "params": {
                        "targetId": target_id,
                        "message": json.dumps(
                            {"id": cur_inner_id, "method": method, "params": params}
                        ),
                    },
                }
                await ws.send(json.dumps(wrapped))
                while True:
                    raw_reply = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    reply = json.loads(raw_reply)
                    if not isinstance(reply, dict):
                        continue
                    _record_target_event(reply)
                    if reply.get("method") == "Target.dispatchMessageFromTarget":
                        rparams = reply.get("params") or {}
                        if rparams.get("targetId") == target_id and isinstance(
                            rparams.get("message"), str
                        ):
                            inner_reply = json.loads(rparams["message"])
                            if (
                                isinstance(inner_reply, dict)
                                and inner_reply.get("id") == cur_inner_id
                            ):
                                return inner_reply

            await _drain_target_events(0.15)
            for method, params in commands:
                if target_id is not None:
                    reply = await _send_target(method, params)
                else:
                    reply = await _send_direct(method, params)
                    err = reply.get("error")
                    if isinstance(err, dict) and err.get("code") == -32601:
                        if target_id is None:
                            await _drain_target_events(1.0)
                        if target_id is not None:
                            reply = await _send_target(method, params)
                responses.append(reply)
        return responses

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        clean = validate_serial(serial)
        wda = self._resolve_wda_optional(clean)
        if wda is None or not callable(getattr(wda, "get_source", None)):
            return []
        try:
            xml_text = await wda.get_source()
        except Exception as exc:
            logger.warning("iOS WDA get_source failed for %s: %s", clean, exc)
            raise DeviceLabDriverError(
                f"iOS WDA get_source failed: {format_safe_exception(exc)}",
                error_code=ErrorCode.DRIVER_WDA_UNAVAILABLE,
                retryable=True,
            ) from exc
        return parse_wda_source_xml(xml_text, xpath=xpath)

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
        include_post_hint: bool = False,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        wda = self._resolve_wda_optional(clean)
        if wda is None or not callable(getattr(wda, "tap", None)):
            return {"status": "unsupported_tier2_native_tap", "ok": False}

        selector: dict[str, str] = {}
        if text:
            selector["text"] = text
        if resource_id:
            selector["resource_id"] = resource_id
        if desc:
            selector["desc"] = desc

        nodes = await self.get_ui_tree(clean)
        matched: UiNode | None = None
        for exact in (True, False):
            for node in nodes:
                if text:
                    if exact and node.text != text:
                        continue
                    if not exact and text.lower() not in node.text.lower():
                        continue
                if resource_id:
                    if exact and node.resource_id != resource_id:
                        continue
                    if not exact and resource_id.lower() not in node.resource_id.lower():
                        continue
                if desc:
                    if exact and node.desc != desc:
                        continue
                    if not exact and desc.lower() not in node.desc.lower():
                        continue
                matched = node
                break
            if matched is not None:
                break

        if matched is None:
            return {"status": "not_found", "ok": False, "selector": selector}

        bounds = _parse_bounds_tuple(matched.bounds)
        if bounds is None:
            return {
                "status": "not_found",
                "ok": False,
                "reason": "matched element has invalid bounds",
                "selector": selector,
            }
        x1, y1, x2, y2 = bounds
        cx_pt = (x1 + x2) / 2.0
        cy_pt = (y1 + y2) / 2.0

        win_w = 0.0
        win_h = 0.0
        get_win_fn = getattr(wda, "get_window_size", None)
        if callable(get_win_fn):
            try:
                win = await get_win_fn()
                if isinstance(win, dict):
                    win_w = float(win.get("width") or 0.0)
                    win_h = float(win.get("height") or 0.0)
            except Exception:
                pass
        if win_w <= 0 or win_h <= 0:
            for item in nodes:
                b = _parse_bounds_tuple(item.bounds)
                if b is not None:
                    win_w = max(win_w, float(b[2]))
                    win_h = max(win_h, float(b[3]))
        win_w = max(1.0, win_w)
        win_h = max(1.0, win_h)
        x_pct = max(0.0, min(100.0, (cx_pt / win_w) * 100.0))
        y_pct = max(0.0, min(100.0, (cy_pt / win_h) * 100.0))
        tap_res = await self.tap_coordinates(clean, x_pct, y_pct)
        out: dict[str, Any] = {
            **tap_res,
            "selector": selector,
            "matched_ref": matched.ref,
            "matched_text": matched.text,
            "matched_bounds": matched.bounds,
        }
        if include_post_hint and tap_res.get("ok") is True:
            post_hint = await self._build_ios_tap_post_hint(clean, wda, len(nodes))
            if post_hint:
                out["post_hint"] = post_hint
        return out

    async def _build_ios_tap_post_hint(
        self,
        serial: str,
        wda: Any,
        pre_element_count: int,
    ) -> dict[str, Any]:
        hint: dict[str, Any] = {}
        await asyncio.sleep(0.35)
        req_no_session_fn = getattr(wda, "_request_no_session", None)
        req_fn = getattr(wda, "_request", None)
        if callable(req_no_session_fn) or callable(req_fn):
            try:
                if callable(req_no_session_fn):
                    app_info = await req_no_session_fn("GET", "/wda/activeAppInfo")
                else:
                    app_info = await req_fn("GET", "/wda/activeAppInfo", session_scoped=False)
                if isinstance(app_info, dict):
                    val = app_info.get("value")
                    bundle_id = val.get("bundleId") if isinstance(val, dict) else None
                    if isinstance(bundle_id, str) and bundle_id.strip():
                        hint["active_app"] = bundle_id.strip()
            except Exception:
                pass
        try:
            post_nodes = await self.get_ui_tree(serial)
            hint["element_count"] = len(post_nodes)
            hint["element_count_delta"] = len(post_nodes) - pre_element_count
            if "active_app" not in hint and post_nodes:
                root_text = str(post_nodes[0].text or "").strip()
                if post_nodes[0].cls == "XCUIElementTypeApplication" and root_text:
                    hint["active_app"] = root_text
            for node in post_nodes:
                if node.cls == "XCUIElementTypeNavigationBar" and node.text:
                    nav = str(node.text).strip()
                    if nav:
                        hint["nav_title"] = nav[:40]
                        break
            alert_hint = _extract_system_alert_hint(post_nodes)
            if alert_hint is not None:
                hint["system_alert"] = alert_hint
        except Exception:
            pass
        return hint

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        clean = validate_serial(serial)
        wda = self._resolve_wda_optional(clean)
        exec_fn = getattr(wda, "execute_input_text", None) if wda is not None else None
        keys_fn = getattr(wda, "keys", None) if wda is not None else None
        if wda is None or (not callable(exec_fn) and not callable(keys_fn)):
            return {"status": "unsupported_tier2_native_input", "ok": False}

        if resource_id:
            focus_res = await self.tap_element(clean, resource_id=resource_id)
            if focus_res.get("ok") is False or focus_res.get("status") == "not_found":
                return focus_res

        try:
            if callable(exec_fn):
                await exec_fn(text, clear_first=clear_first)
            else:
                await keys_fn(text)
        except Exception as exc:
            logger.warning("iOS WDA input_text failed for %s: %s", clean, exc)
            safe_err = f"wda_input_text_failed: {format_safe_exception(exc)}"
            return {
                "status": "error",
                "ok": False,
                "serial": clean,
                "resource_id": resource_id,
                "error": safe_err,
                "reason": safe_err,
                **recovery_fields(ErrorCode.DRIVER_WDA_UNAVAILABLE, retryable=True),
            }
        self._invalidate_qa_cache(clean)
        return {
            "status": "ok",
            "ok": True,
            "method": "wda_keys",
            "resource_id": resource_id,
            "length": len(text),
        }

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        clean = validate_serial(serial)
        wda = self._resolve_wda_optional(clean)
        if wda is None or not callable(getattr(wda, "tap", None)):
            return {"status": "unsupported_tier2_touch", "ok": False}
        x_norm = max(0.0, min(1.0, float(x_pct) / 100.0))
        y_norm = max(0.0, min(1.0, float(y_pct) / 100.0))
        try:
            wda_res = await wda.tap(x_norm, y_norm)
        except Exception as exc:
            logger.warning("iOS WDA tap failed for %s: %s", clean, exc)
            return {
                "status": "error",
                "ok": False,
                "reason": f"wda_tap_failed: {format_safe_exception(exc)}",
            }
        self._invalidate_qa_cache(clean)
        extra = wda_res if isinstance(wda_res, dict) else {}
        return {
            **extra,
            "status": "ok",
            "ok": True,
            "serial": clean,
            "x_norm": x_norm,
            "y_norm": y_norm,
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
        wda = self._resolve_wda_optional(clean)
        if wda is None or not callable(getattr(wda, "swipe", None)):
            return {"status": "unsupported_tier2_swipe", "ok": False}
        x1_norm = max(0.0, min(1.0, float(x1_pct) / 100.0))
        y1_norm = max(0.0, min(1.0, float(y1_pct) / 100.0))
        x2_norm = max(0.0, min(1.0, float(x2_pct) / 100.0))
        y2_norm = max(0.0, min(1.0, float(y2_pct) / 100.0))
        duration_sec = max(0.05, float(duration_ms) / 1000.0)
        try:
            wda_res = await wda.swipe(
                x1_norm,
                y1_norm,
                x2_norm,
                y2_norm,
                duration=duration_sec,
            )
        except Exception as exc:
            logger.warning("iOS WDA swipe failed for %s: %s", clean, exc)
            return {
                "status": "error",
                "ok": False,
                "reason": f"wda_swipe_failed: {format_safe_exception(exc)}",
            }
        self._invalidate_qa_cache(clean)
        extra = wda_res if isinstance(wda_res, dict) else {}
        return {
            **extra,
            "status": "ok",
            "ok": True,
            "serial": clean,
            "duration_ms": duration_ms,
        }

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]:
        """Hide the iOS soft keyboard via WDA; showing without focus is unsupported."""
        clean = validate_serial(serial)
        if visible is True:
            return {
                "ok": False,
                "status": "unsupported",
                "serial": clean,
                "requested_visible": True,
                "error": "Programmatically showing the iOS soft keyboard is not supported",
            }
        wda = self._resolve_wda_optional(clean)
        dismiss_fn = getattr(wda, "dismiss_keyboard", None) if wda is not None else None
        if wda is None or not callable(dismiss_fn):
            return {"status": "unsupported_tier2_keyboard", "ok": False, "serial": clean}
        try:
            wda_res = await dismiss_fn()
        except Exception as exc:
            logger.warning("iOS WDA dismiss_keyboard failed for %s: %s", clean, exc)
            return {
                "status": "error",
                "ok": False,
                "serial": clean,
                "reason": f"wda_dismiss_keyboard_failed: {format_safe_exception(exc)}",
            }
        self._invalidate_qa_cache(clean)
        extra = wda_res if isinstance(wda_res, dict) else {}
        ok = bool(extra.get("ok", True))
        already_hidden = bool(extra.get("already_hidden", False))
        dismissed = bool(extra.get("dismissed", ok and not already_hidden))
        kb_visible = bool(extra.get("soft_keyboard_visible", not ok))
        action = "noop" if already_hidden else ("hide" if dismissed else "hide_failed")
        result: dict[str, Any] = {
            "serial": clean,
            "status": "ok" if ok else "error",
            "ok": ok,
            "soft_keyboard_visible": kb_visible,
            "requested_visible": False if visible is False else None,
            "action": action,
            "dismissed": dismissed,
            "already_hidden": already_hidden,
        }
        if "method" in extra:
            result["method"] = extra["method"]
        if "error" in extra and extra["error"] is not None:
            result["error"] = sanitize_error_message(extra["error"])
        return result

    async def handle_system_alert(
        self,
        serial: str,
        action: Literal["accept", "dismiss", "inspect"] = "accept",
    ) -> dict[str, Any]:
        """Inspect, accept, or dismiss an active iOS system alert via WDA."""
        clean = validate_serial(serial)
        clean_action = str(action or "accept").strip().lower()
        if clean_action not in {"accept", "dismiss", "inspect"}:
            raise ValueError(
                f"Invalid alert action: {action!r} (expected 'accept', 'dismiss', or 'inspect')"
            )
        wda = self._resolve_wda_optional(clean)
        method_name = {
            "inspect": "get_alert_text",
            "accept": "accept_alert",
            "dismiss": "dismiss_alert",
        }[clean_action]
        alert_fn = getattr(wda, method_name, None) if wda is not None else None
        if wda is None or not callable(alert_fn):
            return {
                "ok": False,
                "supported": False,
                "status": "unsupported",
                "serial": clean,
                "action": clean_action,
            }
        try:
            raw_res = await alert_fn()
        except Exception as exc:
            logger.warning("iOS WDA %s failed for %s: %s", method_name, clean, exc)
            return {
                "ok": False,
                "status": "error",
                "serial": clean,
                "action": clean_action,
                "error": format_safe_exception(exc),
            }
        if clean_action in {"accept", "dismiss"}:
            self._invalidate_qa_cache(clean)
        res = dict(raw_res) if isinstance(raw_res, dict) else {}
        res.setdefault("serial", clean)
        res.setdefault("action", clean_action)
        return res

    async def set_picker_value(
        self,
        serial: str,
        target_value: str,
        *,
        wheel_index: int = 0,
        max_steps: int = 15,
        order: str = "auto",
    ) -> dict[str, Any]:
        """Set an iOS XCUIElementTypePickerWheel using 3-stage hybrid convergence."""
        clean = validate_serial(serial)
        target = str(target_value or "").strip()
        if not target:
            raise ValueError("target_value must be a non-empty string")
        clean_order_arg = str(order or "auto").strip().lower()
        if clean_order_arg not in {"auto", "next", "previous"}:
            raise ValueError(f"Invalid order: {order!r} (expected 'auto', 'next', or 'previous')")
        clamped_steps = max(1, min(30, int(max_steps)))
        wda = self._resolve_wda_optional(clean)
        if (
            wda is None
            or not callable(getattr(wda, "find_elements", None))
            or not callable(getattr(wda, "get_element_attribute", None))
        ):
            return {
                "ok": False,
                "status": "unsupported_tier2_picker",
                "error": "WDA client is not configured",
            }

        scope_fn = getattr(wda, "tree_snapshot_scope", None)
        try:
            async with scope_fn() if callable(scope_fn) else nullcontext():
                return await self._set_picker_value_in_scope(
                    clean,
                    wda,
                    target,
                    wheel_index=wheel_index,
                    clamped_steps=clamped_steps,
                    clean_order_arg=clean_order_arg,
                )
        except Exception as exc:
            return self._wda_picker_error(clean, wheel_index, exc)

    def _wda_picker_error(
        self, serial: str, wheel_index: int, exc: Exception
    ) -> dict[str, Any]:
        logger.warning("iOS WDA set_picker_value failed for %s: %s", serial, exc)
        safe_err = f"wda_picker_failed: {format_safe_exception(exc)}"
        return {
            "ok": False,
            "status": "error",
            "serial": serial,
            "wheel_index": wheel_index,
            "error": safe_err,
            "reason": safe_err,
            **recovery_fields(ErrorCode.DRIVER_WDA_UNAVAILABLE, retryable=True),
        }

    async def _set_picker_value_in_scope(
        self,
        clean: str,
        wda: Any,
        target: str,
        *,
        wheel_index: int,
        clamped_steps: int,
        clean_order_arg: str,
    ) -> dict[str, Any]:
        try:
            wheel_ids = await wda.find_elements("class name", "XCUIElementTypePickerWheel")
        except Exception as exc:
            return self._wda_picker_error(clean, wheel_index, exc)
        if not wheel_ids:
            return {
                "ok": False,
                "error": "No picker wheel found",
                "wheel_count": 0,
                "wheel_index": wheel_index,
            }

        rect_fn = getattr(wda, "get_element_rect", None)
        sortable: list[tuple[float, float, int, str, dict[str, Any] | None]] = []
        for idx, eid in enumerate(wheel_ids):
            x_val = float(idx)
            y_val = 0.0
            rect_dict: dict[str, Any] | None = None
            if callable(rect_fn):
                try:
                    rect = await rect_fn(eid)
                    if isinstance(rect, dict):
                        rect_dict = rect
                        x_val = float(rect.get("x") or 0.0)
                        y_val = float(rect.get("y") or 0.0)
                except Exception:
                    pass
            sortable.append((x_val, y_val, idx, eid, rect_dict))
        sortable.sort(key=lambda item: (item[0], item[1], item[2]))
        sorted_ids = [item[3] for item in sortable]
        wheel_count = len(sorted_ids)
        if wheel_index < 0 or wheel_index >= wheel_count:
            return {
                "ok": False,
                "error": f"wheel_index {wheel_index} out of range (wheel_count={wheel_count})",
                "wheel_count": wheel_count,
                "wheel_index": wheel_index,
            }

        eid = sorted_ids[wheel_index]
        target_rect = sortable[wheel_index][4]

        async def _attach_all_wheels(result: dict[str, Any], cur_val: str | None) -> dict[str, Any]:
            values: list[str] = []
            for idx, wid in enumerate(sorted_ids):
                if idx == wheel_index:
                    values.append("" if cur_val is None else str(cur_val))
                    continue
                try:
                    wval = await wda.get_element_attribute(wid, "value")
                except Exception:
                    return result
                if wval is None:
                    return result
                values.append(str(wval))
            result["all_wheels"] = values
            return result

        wheel_center_pct: dict[str, float] = {}
        get_win_fn = getattr(wda, "get_window_size", None)
        if isinstance(target_rect, dict) and callable(get_win_fn):
            try:
                win = await get_win_fn()
                win_w = float(win.get("width") or 0.0) if isinstance(win, dict) else 0.0
                win_h = float(win.get("height") or 0.0) if isinstance(win, dict) else 0.0
                rw = float(target_rect.get("width") or 0.0)
                rh = float(target_rect.get("height") or 0.0)
                if win_w > 0 and win_h > 0 and rw > 0 and rh > 0:
                    cx = float(target_rect.get("x") or 0.0) + rw / 2.0
                    cy = float(target_rect.get("y") or 0.0) + rh / 2.0
                    wheel_center_pct = {
                        "x_pct": round(max(0.0, min(100.0, (cx / win_w) * 100.0)), 2),
                        "y_pct": round(max(0.0, min(100.0, (cy / win_h) * 100.0)), 2),
                    }
            except Exception:
                wheel_center_pct = {}

        try:
            initial = await wda.get_element_attribute(eid, "value")
        except Exception as exc:
            return self._wda_picker_error(clean, wheel_index, exc)
        if _picker_value_matches(initial, target):
            return await _attach_all_wheels(
                {
                    "ok": True,
                    "stage": "already_matched",
                    "steps": 0,
                    "before": initial,
                    "after": initial,
                    "current_value": initial,
                    "format_hint": _format_picker_hint(initial),
                    "wheel_index": wheel_index,
                    "wheel_count": wheel_count,
                    **wheel_center_pct,
                },
                initial,
            )

        # Stage 1: Direct value set with format-normalized candidates (up to 3)
        steps = 0
        set_fn = getattr(wda, "set_element_value", None)
        cur = initial
        if callable(set_fn):
            candidates = _build_direct_picker_candidates(initial, target)
            for cand in candidates:
                try:
                    await set_fn(eid, cand)
                    steps += 1
                    cur = await wda.get_element_attribute(eid, "value")
                    if _picker_value_matches(cur, target):
                        self._invalidate_qa_cache(clean)
                        return await _attach_all_wheels(
                            {
                                "ok": True,
                                "stage": "direct_value",
                                "steps": steps,
                                "before": initial,
                                "after": cur,
                                "current_value": cur,
                                "format_hint": _format_picker_hint(cur),
                                "wheel_index": wheel_index,
                                "wheel_count": wheel_count,
                                **wheel_center_pct,
                            },
                            cur,
                        )
                except Exception as exc:
                    logger.debug(
                        "Direct picker value set failed on %s with %r (%s); trying next",
                        clean,
                        cand,
                        exc,
                    )

        # Stage 2: Adaptive offset step convergence with overshoot reversal
        select_fn = getattr(wda, "select_picker_wheel_value", None)
        if callable(select_fn):
            tgt_tok = _parse_numeric_token(target)
            cur_tok = _parse_numeric_token(cur)
            tgt_num = tgt_tok[2] if tgt_tok is not None else None
            cur_num = cur_tok[2] if cur_tok is not None else None
            if clean_order_arg in {"next", "previous"}:
                cur_order = clean_order_arg
            elif tgt_num is not None and cur_num is not None:
                cur_order = "next" if tgt_num > cur_num else "previous"
            else:
                cur_order = "next"

            if tgt_num is not None and cur_num is not None:
                diff = abs(tgt_num - cur_num)
                if diff >= 4:
                    offset = 0.18
                elif diff >= 2:
                    offset = 0.14
                else:
                    offset = 0.12
            else:
                offset = 0.12
            stall_this_dir = 0
            directions_exhausted = 0
            reversed_once = False

            while steps < clamped_steps:
                prev_val = cur
                prev_tok = _parse_numeric_token(prev_val)
                prev_num = prev_tok[2] if prev_tok is not None else None
                try:
                    await select_fn(eid, order=cur_order, offset=offset)
                except Exception as exc:
                    logger.debug("Picker step failed (%s, %s): %s", cur_order, offset, exc)
                    stall_this_dir += 1
                    steps += 1
                    if stall_this_dir >= 3:
                        directions_exhausted += 1
                        if directions_exhausted >= 2:
                            break
                        cur_order = "previous" if cur_order == "next" else "next"
                        stall_this_dir = 0
                        reversed_once = True
                    continue

                steps += 1
                try:
                    cur = await wda.get_element_attribute(eid, "value")
                except Exception as exc:
                    return self._wda_picker_error(clean, wheel_index, exc)
                if _picker_value_matches(cur, target):
                    self._invalidate_qa_cache(clean)
                    return await _attach_all_wheels(
                        {
                            "ok": True,
                            "stage": "adaptive_step",
                            "steps": steps,
                            "before": initial,
                            "after": cur,
                            "current_value": cur,
                            "format_hint": _format_picker_hint(cur),
                            "wheel_index": wheel_index,
                            "wheel_count": wheel_count,
                            **wheel_center_pct,
                        },
                        cur,
                    )

                new_tok = _parse_numeric_token(cur)
                new_num = new_tok[2] if new_tok is not None else None
                if cur == prev_val:
                    stall_this_dir += 1
                    if offset < 0.16:
                        offset = 0.16
                    elif offset < 0.20:
                        offset = 0.20
                    if stall_this_dir >= 2 and not reversed_once and tgt_num is None:
                        cur_order = "previous" if cur_order == "next" else "next"
                        reversed_once = True
                        stall_this_dir = 0
                    elif stall_this_dir >= 3:
                        directions_exhausted += 1
                        if directions_exhausted >= 2:
                            break
                        cur_order = "previous" if cur_order == "next" else "next"
                        stall_this_dir = 0
                        reversed_once = True
                    continue

                # Moved! Reset stall counter and detect numeric overshoot.
                stall_this_dir = 0
                directions_exhausted = 0
                if tgt_num is not None and prev_num is not None and new_num is not None:
                    crossed_forward = cur_order == "next" and prev_num < tgt_num < new_num
                    crossed_backward = cur_order == "previous" and prev_num > tgt_num > new_num
                    if crossed_forward or crossed_backward:
                        cur_order = "previous" if cur_order == "next" else "next"
                        offset = max(0.08, round(offset - 0.04, 2))
                        reversed_once = True

        # Stage 3: Hard exhaustion / recommend HITL
        return await _attach_all_wheels(
            {
                "ok": False,
                "stage": "exhausted",
                "steps": steps,
                "before": initial,
                "after": cur,
                "current_value": cur,
                "format_hint": _format_picker_hint(cur),
                "wheel_index": wheel_index,
                "wheel_count": wheel_count,
                "recommend_hitl": True,
                "error": f"Failed to set picker wheel {wheel_index} to {target!r} (last={cur!r})",
                **wheel_center_pct,
            },
            cur,
        )

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        clean = validate_serial(serial)
        clean_code = validate_keycode(keycode)
        if clean_code == "KEYCODE_F5":
            reload_error: str | None = None
            ws_url: str | None = None
            try:
                ws_url = await self._resolve_debugger_ws_url(clean)
            except Exception as exc:
                logger.warning("iOS iwdp lookup failed for %s: %s", clean, exc)
                reload_error = f"iwdp_unavailable: {format_safe_exception(exc)}"
            if ws_url:
                try:
                    replies = await self._send_inspector_commands(
                        ws_url, [("Page.reload", {"ignoreCache": False})]
                    )
                    if any(isinstance(r, dict) and "error" in r for r in (replies or [])):
                        err = next(
                            r.get("error")
                            for r in replies
                            if isinstance(r, dict) and "error" in r
                        )
                        logger.warning("iOS Page.reload returned error for %s: %s", clean, err)
                        err_code = err.get("code") if isinstance(err, dict) else None
                        reload_error = (
                            f"iwdp_reload_error (code={err_code})"
                            if isinstance(err_code, int) and not isinstance(err_code, bool)
                            else "iwdp_reload_error"
                        )
                    else:
                        self._invalidate_qa_cache(clean)
                        return {
                            "status": "ok",
                            "serial": clean,
                            "keycode": clean_code,
                            "mode": "iwdp_reload",
                        }
                except Exception as exc:
                    logger.warning("iOS Page.reload failed for %s: %s", clean, exc)
                    reload_error = f"iwdp_reload_failed: {format_safe_exception(exc)}"
            elif reload_error is None:
                reload_error = "no_webkit_inspector_target"

            # 2. Try WDA Cmd+R keyboard action before pull-to-refresh swipe.
            cmd_r_error: str | None = None
            wda: Any = None
            try:
                wda = self._get_wda_client(clean)
                if hasattr(wda, "_request_with_session"):
                    await wda._request_with_session(
                        "POST",
                        "/session/{sid}/actions",
                        json_body=_WDA_CMD_R_ACTIONS,
                    )
                    self._invalidate_qa_cache(clean)
                    return {
                        "status": "ok",
                        "serial": clean,
                        "keycode": clean_code,
                        "mode": "wda_cmd_r",
                        "fallback_reason": reload_error,
                    }
                cmd_r_error = "wda_cmd_r_unavailable"
            except Exception as exc:
                logger.warning("iOS WDA Cmd+R failed for %s: %s", clean, exc)
                cmd_r_error = f"wda_cmd_r_failed: {format_safe_exception(exc)}"

            # 3. Fall back to WDA Pull-to-Refresh swipe when iwdp and Cmd+R are unavailable.
            fx, fy, tx, ty = _IOS_PULL_REFRESH_SWIPE_NORM
            try:
                if wda is None:
                    wda = self._get_wda_client(clean)
                swipe_res = await wda.swipe(
                    fx, fy, tx, ty, duration=_IOS_PULL_REFRESH_DURATION_SEC
                )
            except Exception as exc:
                logger.warning("iOS WDA pull-to-refresh failed for %s: %s", clean, exc)
                return {
                    "status": "unsupported_tier2_keyevent",
                    "reason": (
                        f"{reload_error}; {cmd_r_error}; "
                        f"wda_pull_refresh_failed: {format_safe_exception(exc)}"
                    ),
                }
            self._invalidate_qa_cache(clean)
            extra = swipe_res if isinstance(swipe_res, dict) else {}
            return {
                **extra,
                "status": "ok",
                "serial": clean,
                "keycode": clean_code,
                "mode": "wda_pull_refresh",
                "fallback_reason": f"{reload_error}; {cmd_r_error}",
            }
        if clean_code in _IOS_OVERVIEW_SCROLL_SWIPE_NORM:
            fx, fy, tx, ty = _IOS_OVERVIEW_SCROLL_SWIPE_NORM[clean_code]
            try:
                wda = self._get_wda_client(clean)
                swipe_res = await wda.swipe(
                    fx, fy, tx, ty, duration=_IOS_OVERVIEW_SCROLL_SWIPE_DURATION_SEC
                )
            except Exception as exc:
                logger.warning("iOS WDA swipe failed for %s (%s): %s", clean, clean_code, exc)
                return {
                    "status": "unsupported_tier2_keyevent",
                    "reason": f"wda_swipe_failed: {format_safe_exception(exc)}",
                }
            self._invalidate_qa_cache(clean)
            extra = swipe_res if isinstance(swipe_res, dict) else {}
            return {
                **extra,
                "status": "ok",
                "serial": clean,
                "keycode": clean_code,
                "mode": "wda_swipe",
            }
        return {"status": "unsupported_tier2_keyevent"}

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        clean = validate_serial(serial)
        self._invalidate_qa_cache(clean)
        clamped = max(0, min(100, int(percent)))
        ws_url = await self._resolve_debugger_ws_url(clean)
        if ws_url:
            scroll_expr = (
                "(() => { const h = Math.max(0, document.documentElement.scrollHeight - "
                f"window.innerHeight); window.scrollTo(0, Math.round(h * ({clamped} / 100))); "
                f"return {clamped}; }})()"
            )
            with suppress(Exception):
                await self._send_inspector_commands(
                    ws_url,
                    [("Runtime.evaluate", {"expression": scroll_expr, "returnByValue": True})],
                )
        return {"status": "ok", "serial": clean, "scroll_percent": clamped}

    @staticmethod
    def _parse_inspector_eval_reply(reply: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(reply, dict):
            return None
        if "error" in reply:
            logger.warning("WebKit Inspector command error: %s", reply.get("error"))
            return None
        res = reply.get("result")
        if not isinstance(res, dict):
            return None
        if "exceptionDetails" in res:
            logger.warning(
                "WebKit Inspector Runtime.evaluate exception: %s",
                res.get("exceptionDetails"),
            )
            return None
        val = res.get("result", {}).get("value")
        if isinstance(val, str):
            try:
                val = json.loads(val)
            except json.JSONDecodeError:
                logger.warning("Failed to decode WebKit Inspector JSON result")
                return None
        return val if isinstance(val, dict) else None

    @staticmethod
    def _extract_qa_issues(eval_metrics: dict[str, Any] | None) -> list[QaIssue]:
        if eval_metrics is None:
            return []
        if "findings" in eval_metrics:
            return build_qa_issues(eval_metrics.get("findings"), id_prefix="ios")
        sw = int(eval_metrics.get("scrollWidth") or 0)
        vw = int(eval_metrics.get("innerWidth") or 0)
        if vw > 0 and sw > vw + 1:
            overflow_px = sw - vw
            selector = str(eval_metrics.get("overflowSelector") or "document.documentElement")
            return [
                QaIssue(
                    id="ios-horizontal-overflow-1",
                    label="QA-01",
                    severity="error",
                    title="横スクロール溢れ (Horizontal Overflow)",
                    selector=selector,
                    bbox=_clamp_bbox(eval_metrics.get("overflowBbox")),
                    confidence=0.95,
                    suggestion=(
                        f"要素がビューポート({vw}px)を{overflow_px}px超過しています。"
                        "max-width: 100% や overflow-x の制約を確認してください。"
                    ),
                )
            ]
        return []

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        clean = validate_serial(serial)
        clean_url = validate_url(url)
        self._invalidate_qa_cache(clean)

        t0 = time.monotonic()
        eval_metrics: dict[str, Any] | None = None
        navigated = False
        navigation_method = "none"
        navigation_error: str | None = None
        wda_error: str | None = None

        eval_cmd: tuple[str, dict[str, Any]] = (
            "Runtime.evaluate",
            {"expression": _IOS_INSPECT_JS, "returnByValue": True},
        )
        post_wda_cmds: list[tuple[str, dict[str, Any]]] = []
        if clear_cache:
            post_wda_cmds.append(("Network.clearBrowserCache", {}))
            post_wda_cmds.append(("Page.navigate", {"url": clean_url}))
        post_wda_cmds.append(eval_cmd)

        fallback_cmds: list[tuple[str, dict[str, Any]]] = []
        if clear_cache:
            fallback_cmds.append(("Network.clearBrowserCache", {}))
        fallback_cmds.append(("Page.navigate", {"url": clean_url}))
        fallback_cmds.append(eval_cmd)

        # 1. Prefer WDA open_url to navigate Safari's foreground active tab directly.
        try:
            wda = self._get_wda_client(clean)
            await wda.open_url(clean_url)
            await asyncio.sleep(0.8)
            navigated = True
            navigation_method = "wda"
            ws_url = await self._resolve_debugger_ws_url(clean, target_url=clean_url)
            if ws_url:
                try:
                    replies = await self._send_inspector_commands(ws_url, post_wda_cmds)
                    eval_metrics = self._parse_inspector_eval_reply(
                        replies[-1] if replies else {}
                    )
                except Exception as exc:
                    logger.warning(
                        "WebKit Inspector post-WDA evaluation failed for %s: %s", clean, exc
                    )
        except Exception as exc:
            logger.warning("iOS WDA open_url failed for %s: %s", clean, exc)
            wda_error = f"WDA open_url failed: {format_safe_exception(exc)}"

        # 2. Fallback to WebKit Inspector Page.navigate when WDA is unavailable.
        if not navigated:
            ws_url = await self._resolve_debugger_ws_url(clean, target_url=clean_url)
            if ws_url:
                await self._ensure_safari_foreground(clean)
                try:
                    replies = await self._send_inspector_commands(ws_url, fallback_cmds)
                    eval_metrics = self._parse_inspector_eval_reply(
                        replies[-1] if replies else {}
                    )
                    navigated = True
                    navigation_method = "webkit_inspector"
                except Exception as exc:
                    logger.warning(
                        "WebKit Inspector navigation failed for %s: %s", clean, exc
                    )
                    navigation_error = (
                        f"WebKit Inspector failed: {format_safe_exception(exc)}; {wda_error}"
                    )
            else:
                navigation_error = f"WebKit Inspector target unavailable; {wda_error}"

        if navigated:
            self._current_urls[clean] = clean_url

        png = await self.take_screenshot(clean)
        black = is_black_screen(png)
        elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
        qa_issues = [] if black else self._extract_qa_issues(eval_metrics)
        if navigated and eval_metrics is not None and not black:
            self._recent_qa_cache[clean] = (clean_url, time.monotonic(), list(qa_issues))

        if eval_metrics is not None:
            raw_lcp = float(eval_metrics.get("lcpSec") or 0.0)
            lcp_sec = raw_lcp if raw_lcp > 0 else round(elapsed_ms / 1000.0, 2)
            latency_ms = elapsed_ms
        else:
            lcp_sec = 1.1
            latency_ms = 80

        return _IosWebInspectResult(
            serial=clean,
            url=clean_url,
            latency_ms=latency_ms,
            lcp_sec=lcp_sec,
            screenshot_b64=base64.b64encode(png).decode("ascii"),
            black_screen_detected=black,
            qa_issues=qa_issues,
            navigated=navigated,
            navigation_method=navigation_method,
            navigation_error=navigation_error,
        )

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]:
        clean = validate_serial(serial)
        clean_url = validate_url(url)
        cached = self._recent_qa_cache.get(clean)
        if cached is not None:
            cached_url, cached_ts, cached_issues = cached
            if cached_url == clean_url and (time.monotonic() - cached_ts) < _QA_CACHE_TTL_SEC:
                return list(cached_issues)

        if self._current_urls.get(clean) == clean_url:
            await self._ensure_safari_foreground(clean)
            ws_url = await self._resolve_debugger_ws_url(clean, target_url=clean_url)
            if ws_url:
                try:
                    replies = await self._send_inspector_commands(
                        ws_url,
                        [
                            (
                                "Runtime.evaluate",
                                {"expression": _IOS_INSPECT_JS, "returnByValue": True},
                            )
                        ],
                    )
                    eval_metrics = self._parse_inspector_eval_reply(
                        replies[-1] if replies else {}
                    )
                    png = await self.take_screenshot(clean)
                    black = is_black_screen(png)
                    issues = [] if black else self._extract_qa_issues(eval_metrics)
                    if black:
                        self._invalidate_qa_cache(clean)
                        issues.append(
                            QaIssue(
                                id="ios-black-screen",
                                label=f"QA-{len(issues) + 1:02d}",
                                severity="error",
                                title="黒画面検知 (Protected / Blank Screen)",
                                selector="body",
                                bbox=BBox(left=0.0, top=0.0, width=100.0, height=100.0),
                                confidence=0.95,
                                suggestion=(
                                    "保護画面または画面消灯の可能性があります。"
                                    "端末ロック解除および HITL 確認を行ってください。"
                                ),
                            )
                        )
                    elif eval_metrics is not None:
                        self._recent_qa_cache[clean] = (clean_url, time.monotonic(), list(issues))
                    else:
                        self._invalidate_qa_cache(clean)
                    return issues
                except Exception as exc:
                    logger.warning("Direct iOS run_visual_qa eval failed for %s: %s", clean, exc)

        res = await self.web_open_and_inspect(clean, clean_url)
        issues = list(res.qa_issues)
        if res.black_screen_detected:
            issues.append(
                QaIssue(
                    id="ios-black-screen",
                    label=f"QA-{len(issues) + 1:02d}",
                    severity="error",
                    title="黒画面検知 (Protected / Blank Screen)",
                    selector="body",
                    bbox=BBox(left=0.0, top=0.0, width=100.0, height=100.0),
                    confidence=0.95,
                    suggestion=(
                        "保護画面または画面消灯の可能性があります。"
                        "端末ロック解除および HITL 確認を行ってください。"
                    ),
                )
            )
        return issues

    async def list_apps(self, serial: str, *, include_system: bool = False) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not isinstance(include_system, bool):
            raise ValueError(f"Invalid include_system: {include_system!r} (must be a boolean)")
        return {
            "serial": clean,
            "supported": False,
            "reason": "list_apps is not supported on iOS",
            "include_system": include_system,
            "apps": [],
            "count": 0,
        }

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        if not isinstance(package_or_bundle_id, str) or not _PACKAGE_ID_RE.fullmatch(
            package_or_bundle_id
        ):
            raise ValueError(f"Invalid package_or_bundle_id: {package_or_bundle_id!r}")
        self._invalidate_qa_cache(clean)
        wda = self._resolve_wda_optional(clean)
        if wda is None:
            return {
                "serial": f"...{clean[-4:]}" if len(clean) >= 4 else "***",
                "ok": False,
                "supported": False,
                "reason": "WDA client is not configured",
                "package_or_bundle_id": package_or_bundle_id,
            }
        launch_fn = getattr(wda, "launch_app", None)
        activate_fn = getattr(wda, "activate_app", None)
        launchers = [fn for fn in (launch_fn, activate_fn) if callable(fn)]
        if not launchers:
            return {
                "serial": f"...{clean[-4:]}" if len(clean) >= 4 else "***",
                "ok": False,
                "supported": False,
                "reason": "WDA client does not support launch_app",
                "package_or_bundle_id": package_or_bundle_id,
            }
        last_exc: Exception | None = None
        for idx, launcher in enumerate(launchers):
            try:
                wda_res = await launcher(package_or_bundle_id)
                return {
                    "serial": clean,
                    "ok": True,
                    "supported": True,
                    "package_or_bundle_id": package_or_bundle_id,
                    "wda_result": wda_res,
                }
            except Exception as exc:
                last_exc = exc
                if idx == 0 and len(launchers) > 1:
                    logger.debug(
                        "WDA launch_app failed for %s (%s); trying activate_app fallback",
                        clean,
                        exc,
                    )
        if last_exc is not None:
            logger.warning(
                "iOS WDA open_app failed for %s (%s): %s",
                clean,
                package_or_bundle_id,
                last_exc,
            )
        return {
            "serial": f"...{clean[-4:]}" if len(clean) >= 4 else "***",
            "ok": False,
            "supported": True,
            "reason": (
                format_safe_exception(last_exc) if last_exc is not None else "WDA launch failed"
            ),
            "package_or_bundle_id": package_or_bundle_id,
        }

    async def open_deep_link(self, serial: str, uri: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        safe_uri = validate_deep_link(uri)
        try:
            wda = self._get_wda_client(clean)
        except Exception as exc:
            logger.warning("iOS WDA client lookup failed for %s: %s", clean, exc)
            return {
                "ok": False,
                "serial": clean,
                "uri": safe_uri,
                "error": format_safe_exception(exc),
            }
        if wda is None:
            return {
                "ok": False,
                "serial": clean,
                "uri": safe_uri,
                "error": "WDA client is not configured",
            }
        req_fn = getattr(wda, "_request_with_session", None)
        open_url_fn = getattr(wda, "open_url", None)
        if not callable(req_fn) and not callable(open_url_fn):
            return {
                "ok": False,
                "serial": clean,
                "uri": safe_uri,
                "error": "WDA client does not support opening deep links",
            }
        try:
            if callable(req_fn):
                wda_res = await req_fn(
                    "POST",
                    "/session/{sid}/url",
                    json_body={"url": safe_uri},
                )
            else:
                wda_res = await open_url_fn(safe_uri)
        except Exception as exc:
            logger.warning("iOS WDA open_deep_link failed for %s: %s", clean, exc)
            return {
                "ok": False,
                "serial": clean,
                "uri": safe_uri,
                "error": format_safe_exception(exc),
            }
        self._invalidate_qa_cache(clean)
        return {
            "ok": True,
            "serial": clean,
            "uri": safe_uri,
            "driver": "ios_webkit",
            "wda_result": wda_res,
        }

    async def get_notifications(self, serial: str, *, limit: int = 20) -> dict[str, Any]:
        clean = validate_serial(serial)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
            raise ValueError(f"Invalid limit: {limit!r} (must be an integer between 1 and 100)")
        return {
            "serial": clean,
            "supported": False,
            "reason": "get_notifications is not supported on iOS",
            "notifications": [],
            "count": 0,
        }
