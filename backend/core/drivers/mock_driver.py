"""MockFleetDriver for zero-hardware local dev, cloud CI, and Stitch Loop."""

from __future__ import annotations

import asyncio
import base64
import io
import re
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse

from PIL import Image, ImageDraw

from backend.core.drivers.base import compress_ui_xml, is_black_screen
from backend.core.models import (
    BBox,
    ConsoleEntry,
    DeviceFormFactor,
    DeviceInfo,
    DeviceStatus,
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
)

_MOCK_XML = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node index="0" class="android.widget.FrameLayout" text="" content-desc="" resource-id=""
        clickable="false" editable="false" bounds="[0,0][1080,2400]">
    <node index="1" class="android.widget.TextView" text="Checkout" content-desc=""
          resource-id="com.devicelab.app:id/title" clickable="false" editable="false"
          bounds="[48,120][420,192]" />
    <node index="2" class="android.widget.EditText" text="" content-desc=""
          resource-id="com.devicelab.app:id/coupon_input" clickable="true" editable="true"
          bounds="[48,260][1032,380]" />
    <node index="3" class="android.widget.Switch" text="" content-desc=""
          resource-id="com.devicelab.app:id/express_switch" clickable="true" editable="false"
          bounds="[860,420][1032,500]" />
    <node index="4" class="android.widget.RadioButton" text="" content-desc=""
          resource-id="com.devicelab.app:id/card_radio" clickable="true" editable="false"
          bounds="[48,540][120,612]" />
    <node index="5" class="android.widget.Button" text="Pay Now" content-desc="Submit order"
          resource-id="com.devicelab.app:id/pay_btn" clickable="true" editable="false"
          bounds="[48,2100][1032,2260]" />
  </node>
</hierarchy>
"""


_ANDROID_CAPABILITIES = [
    "live_touch",
    "swipe",
    "keyevent",
    "input_text",
    "statusbar",
    "rotation",
    "wake",
    "visual_qa",
]
_IOS_CAPABILITIES = ["visual_qa"]

_SUPPORTED_ACTIONS = {
    "nav_back",
    "nav_home",
    "nav_recents",
    "volume_up",
    "volume_down",
    "wake_or_power",
    "open_notifications",
    "open_quick_settings",
    "close_statusbar",
    "swipe_prev",
    "swipe_next",
    "rotate_toggle",
    "open_settings",
    "open_url",
}

_MOCK_ANDROID_THIRD_PARTY_APPS = [
    "com.android.chrome",
    "com.devicelab.app",
    "com.example.shop",
]
_MOCK_ANDROID_SYSTEM_APPS = [
    "android",
    "com.android.settings",
    "com.android.systemui",
]
_MOCK_ANDROID_NOTIFICATIONS = [
    {
        "pkg": "com.devicelab.app",
        "title": "Build Complete",
        "text": "Preview build 42 is ready for QA",
    },
    {
        "pkg": "com.example.shop",
        "title": "Order Confirmed",
        "text": "Your test order #1024 has been placed",
    },
    {
        "pkg": "com.android.chrome",
        "title": "Download finished",
        "text": "checkout-report.pdf",
    },
]
_PACKAGE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")


def _is_ios_device(dev: DeviceInfo) -> bool:
    return dev.os.lower().startswith(("ios", "ipados"))


def _build_initial_devices() -> dict[str, DeviceInfo]:
    return {
        "mock-android-01": DeviceInfo(
            serial="mock-android-01",
            name="Pixel 8 Pro (Mock)",
            os="Android 15",
            browser="Chrome 134",
            viewport="412x915 · 2.6x",
            width=412,
            height=915,
            dpr=2.6,
            form_factor=DeviceFormFactor.PHONE,
            protocol="Playwright CDP",
            usb_port="1-1.1",
            battery_pct=78,
            charging_cutoff_80=True,
            thermal_headroom=0.94,
            shizuku_status="ShizukuPlus v2 active",
            adb_reverse="tcp:3000 -> tcp:3000",
            status=DeviceStatus.IDLE,
            latency_ms=42,
            lcp_sec=0.9,
            current_url="http://localhost:3000/checkout",
            capabilities=list(_ANDROID_CAPABILITIES),
            platform="android",
            os_version="15",
            product_type="Pixel 8 Pro",
            aliases=["Pixel 8 Pro (Mock)", "Pixel 8 Pro", "phone", "android"],
        ),
        "mock-android-02": DeviceInfo(
            serial="mock-android-02",
            name="Xiaomi 15 HyperOS (Mock)",
            os="Android 17 (SDK 37)",
            browser="Chrome 134",
            viewport="393x873 · 3x",
            width=393,
            height=873,
            dpr=3.0,
            form_factor=DeviceFormFactor.PHONE,
            protocol="Playwright CDP",
            usb_port="1-1.2",
            battery_pct=64,
            charging_cutoff_80=True,
            thermal_headroom=0.88,
            shizuku_status="ShizukuPlus active (SDK 37)",
            adb_reverse="tcp:3000 -> tcp:3000",
            status=DeviceStatus.IDLE,
            latency_ms=56,
            lcp_sec=1.3,
            current_url="http://localhost:3000/checkout",
            capabilities=list(_ANDROID_CAPABILITIES),
            platform="android",
            os_version="17",
            product_type="Xiaomi 15",
            aliases=["Xiaomi 15 HyperOS (Mock)", "Xiaomi 15", "phone", "android"],
        ),
        "mock-ios-01": DeviceInfo(
            serial="mock-ios-01",
            name="iPhone 15 Pro (Mock)",
            os="iOS 18.4",
            browser="Safari 18",
            viewport="393x852 · 3x",
            width=393,
            height=852,
            dpr=3.0,
            form_factor=DeviceFormFactor.PHONE,
            protocol="WebKit Inspector",
            usb_port="1-1.3",
            battery_pct=79,
            charging_cutoff_80=True,
            thermal_headroom=0.96,
            shizuku_status="N/A (iOS Tier 2)",
            adb_reverse="tunnel :8801",
            status=DeviceStatus.IDLE,
            latency_ms=84,
            lcp_sec=1.1,
            current_url="http://localhost:3000/checkout",
            capabilities=list(_IOS_CAPABILITIES),
            platform="ios",
            os_version="18.4",
            product_type="iPhone16,1",
            aliases=["iPhone 15 Pro (Mock)", "iPhone16,1", "iPhone", "ios"],
        ),
        "mock-ipad-01": DeviceInfo(
            serial="mock-ipad-01",
            name="iPad Air 11 (Mock)",
            os="iPadOS 18.4",
            browser="Safari 18",
            viewport="1180x820 · 2x",
            width=1180,
            height=820,
            dpr=2.0,
            form_factor=DeviceFormFactor.TABLET,
            protocol="WebKit Inspector",
            usb_port="1-1.4",
            battery_pct=55,
            charging_cutoff_80=True,
            thermal_headroom=0.98,
            shizuku_status="N/A (iPadOS Tier 2)",
            adb_reverse="tunnel :8801",
            status=DeviceStatus.IDLE,
            latency_ms=61,
            lcp_sec=0.8,
            current_url="http://localhost:3000/checkout",
            capabilities=list(_IOS_CAPABILITIES),
            platform="ios",
            os_version="18.4",
            product_type="iPad14,8",
            aliases=["iPad Air 11 (Mock)", "iPad14,8", "iPad", "ios"],
        ),
    }


def _route_from_url(url: str) -> str:
    parsed = urlparse(url)
    return parsed.path or "/"


def _render_mock_png(
    device: DeviceInfo,
    url: str,
    scroll_pct: int,
    issues: list[QaIssue],
    *,
    soft_keyboard_visible: bool = False,
) -> bytes:
    """Render a crisp synthetic device viewport PNG via Pillow."""
    route = _route_from_url(url)
    is_secure = "/secure-pay" in route or "/auth-pin" in route
    if device.form_factor == DeviceFormFactor.TABLET:
        w, h = 440, 310
    else:
        w, h = 240, 460

    if is_secure:
        img = Image.new("RGB", (w, h), color=(0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    img = Image.new("RGB", (w, h), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)

    # Top browser chrome bar
    draw.rectangle([0, 0, w, 34], fill=(22, 31, 49))
    draw.rectangle([10, 8, w - 10, 26], fill=(9, 13, 22), outline=(51, 65, 85))
    draw.text((16, 11), f"{route[:22]}", fill=(148, 163, 184))

    offset_y = int(scroll_pct * 1.1)

    # Hero summary card
    y0 = 46 - offset_y
    draw.rounded_rectangle([12, y0, w - 12, y0 + 78], radius=8, fill=(30, 41, 59))
    draw.text((22, y0 + 12), f"{device.name.split(' (')[0]}", fill=(248, 250, 252))
    draw.text((22, y0 + 30), f"{device.viewport} · {device.browser}", fill=(56, 189, 248))
    draw.rectangle([22, y0 + 50, 110, y0 + 64], fill=(16, 185, 129))

    # Form / content blocks
    for i in range(3):
        by = 136 + i * 68 - offset_y
        if by + 54 < 36 or by > h - 50:
            continue
        draw.rounded_rectangle(
            [12, by, w - 12, by + 54],
            radius=6,
            fill=(17, 24, 39),
            outline=(31, 43, 64),
        )
        draw.rectangle([22, by + 14, int(w * 0.58), by + 24], fill=(100, 116, 139))
        draw.rectangle([22, by + 32, int(w * 0.36), by + 40], fill=(71, 85, 105))

    # Sticky bottom bar (triggers visual QA issue on mock-ios-01 /checkout)
    footer_y = h - 46
    draw.rectangle([0, footer_y, w, h], fill=(22, 31, 49), outline=(51, 65, 85))
    cta_color = (167, 139, 250) if issues else (16, 185, 129)
    draw.rounded_rectangle([14, footer_y + 10, w - 14, h - 8], radius=6, fill=cta_color)
    draw.text((24, footer_y + 16), "Complete Order", fill=(9, 13, 22))

    # Scroll indicator track
    if scroll_pct > 0:
        bar_y = 40 + int((h - 90) * (scroll_pct / 100.0))
        draw.rectangle([w - 5, bar_y, w - 2, bar_y + 24], fill=(56, 189, 248))

    # Synthetic soft-keyboard occlusion overlay (100dvh viewport check)
    if soft_keyboard_visible:
        kbd_top = int(h * 0.66)
        draw.rectangle([0, kbd_top, w, h], fill=(28, 37, 54))
        draw.line([(0, kbd_top), (w, kbd_top)], fill=(56, 189, 248), width=2)
        draw.text((12, kbd_top + 6), "SOFT KBD · 100dvh", fill=(148, 163, 184))
        row_h = max(14, int((h - kbd_top - 34) / 3))
        for row_idx in range(3):
            ry = kbd_top + 22 + row_idx * (row_h + 4)
            cols = 8 if row_idx < 2 else 5
            gap = 4
            key_w = max(12, (w - 16 - gap * (cols - 1)) // cols)
            for col_idx in range(cols):
                kx = 8 + col_idx * (key_w + gap)
                draw.rounded_rectangle(
                    [kx, ry, min(w - 8, kx + key_w), min(h - 6, ry + row_h)],
                    radius=3,
                    fill=(51, 65, 85),
                    outline=(71, 85, 105),
                )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class MockFleetDriver:
    """In-memory mock implementation of DeviceDriver and PowerDriver."""

    def __init__(self, simulated_delay_sec: float = 0.0) -> None:
        self.simulated_delay_sec = simulated_delay_sec
        self._devices = _build_initial_devices()
        self._scroll_positions: dict[str, int] = {serial: 0 for serial in self._devices}
        self._inputs: dict[str, dict[str, str]] = {serial: {} for serial in self._devices}
        self._tap_history: dict[str, list[dict[str, Any]]] = {
            serial: [] for serial in self._devices
        }
        self._swipe_history: dict[str, list[dict[str, Any]]] = {
            serial: [] for serial in self._devices
        }
        self._soft_keyboard_visible: dict[str, bool] = {
            serial: False for serial in self._devices
        }
        self._last_deep_links: dict[str, str] = {}
        self._picker_values: dict[str, list[str]] = {
            serial: ["7", "30", "AM"] for serial in self._devices
        }
        self._mock_alerts: dict[str, dict[str, Any]] = {}
        self._last_inspect: dict[str, WebInspectResult] = {}

    async def _maybe_delay(self) -> None:
        if self.simulated_delay_sec > 0:
            await asyncio.sleep(self.simulated_delay_sec)

    def _require_device(self, serial: str) -> DeviceInfo:
        validate_serial(serial)
        if serial not in self._devices:
            raise KeyError(f"Unknown device serial: {serial}")
        return self._devices[serial]

    async def list_devices(self) -> list[DeviceInfo]:
        return [deepcopy(dev) for dev in self._devices.values()]

    async def get_device(self, serial: str) -> DeviceInfo:
        return deepcopy(self._require_device(serial))

    def _issues_for(self, serial: str, url: str) -> list[QaIssue]:
        route = _route_from_url(url)
        if "/secure-pay" in route or "/auth-pin" in route:
            return []
        if serial == "mock-ios-01" and "/checkout" in route:
            return [
                QaIssue(
                    id="ios-safe-area",
                    label="QA-01",
                    severity="warn",
                    title="fixed footer が safe-area-inset-bottom と干渉し 14px 見切れ",
                    selector="footer.checkout-sticky-bar",
                    bbox=BBox(left=4, top=82, width=92, height=15),
                    confidence=0.96,
                    suggestion=(
                        "padding-bottom: max(16px, env(safe-area-inset-bottom)) と "
                        "100dvh 基準へ変更"
                    ),
                )
            ]
        if serial == "mock-android-02" and "/checkout" in route:
            return [
                QaIssue(
                    id="android-horizontal-overflow",
                    label="QA-02",
                    severity="error",
                    title="クーポン入力行が 393px 幅を超過し 12px 横スクロール発生",
                    selector="div.coupon-row",
                    bbox=BBox(left=6, top=46, width=90, height=13),
                    confidence=0.93,
                    suggestion="grid-template-columns: minmax(0, 1fr) auto; overflow-x: clip;",
                )
            ]
        if serial == "mock-ios-01" and "/pricing" in route:
            return [
                QaIssue(
                    id="ios-table-clip",
                    label="QA-01",
                    severity="warn",
                    title="プラン比較表の右端列がクリップ",
                    selector="table.pricing-matrix",
                    bbox=BBox(left=8, top=34, width=88, height=28),
                    confidence=0.91,
                    suggestion="ラッパーに overflow-x: auto と sticky 1列目を設定",
                )
            ]
        return []

    async def take_screenshot(self, serial: str) -> bytes:
        await self._maybe_delay()
        dev = self._require_device(serial)
        issues = self._issues_for(serial, dev.current_url)
        scroll_pct = self._scroll_positions.get(serial, 0)
        kbd_visible = self._soft_keyboard_visible.get(serial, False)
        png = _render_mock_png(
            dev,
            dev.current_url,
            scroll_pct,
            issues,
            soft_keyboard_visible=kbd_visible,
        )
        if is_black_screen(png):
            dev.status = DeviceStatus.HITL_REQUIRED
        return png

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        await self._maybe_delay()
        self._require_device(serial)
        return await asyncio.to_thread(compress_ui_xml, _MOCK_XML, xpath)

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        await self._maybe_delay()
        self._require_device(serial)
        nodes = compress_ui_xml(_MOCK_XML)
        for node in nodes:
            if (
                (text and node.text == text)
                or (resource_id and node.resource_id == resource_id)
                or (desc and node.desc == desc)
            ):
                event = {"serial": serial, "ref": node.ref, "bounds": node.bounds}
                self._tap_history[serial].append(event)
                return {"status": "ok", "matched": node.model_dump(by_alias=True)}

        png = await self.take_screenshot(serial)
        return {
            "status": "not_found",
            "screenshot_b64": base64.b64encode(png).decode("ascii"),
            "black_screen_detected": is_black_screen(png),
        }

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        await self._maybe_delay()
        self._require_device(serial)
        target = resource_id or "active_focus"
        if clear_first or target not in self._inputs[serial]:
            self._inputs[serial][target] = text
        else:
            self._inputs[serial][target] += text
        return {
            "status": "ok",
            "method": "set_text",
            "cleared_by_keys": clear_first,
            "resource_id": target,
            "value": self._inputs[serial][target],
        }

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        await self._maybe_delay()
        dev = self._require_device(serial)
        px = int(dev.width * (max(0.0, min(100.0, x_pct)) / 100.0))
        py = int(dev.height * (max(0.0, min(100.0, y_pct)) / 100.0))
        self._tap_history[serial].append({"x": px, "y": py, "x_pct": x_pct, "y_pct": y_pct})
        return {"status": "ok", "serial": serial, "x": px, "y": py}

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        await self._maybe_delay()
        dev = self._require_device(serial)
        x1 = int(dev.width * (max(0.0, min(100.0, x1_pct)) / 100.0))
        y1 = int(dev.height * (max(0.0, min(100.0, y1_pct)) / 100.0))
        x2 = int(dev.width * (max(0.0, min(100.0, x2_pct)) / 100.0))
        y2 = int(dev.height * (max(0.0, min(100.0, y2_pct)) / 100.0))
        clamped_ms = max(50, min(3000, int(duration_ms)))
        swipe_event = {
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "x1_pct": x1_pct,
            "y1_pct": y1_pct,
            "x2_pct": x2_pct,
            "y2_pct": y2_pct,
            "duration_ms": clamped_ms,
        }
        self._swipe_history[serial].append(swipe_event)
        self._tap_history[serial].append(
            {"swipe": [x1, y1, x2, y2], "duration_ms": clamped_ms}
        )
        return {
            "status": "ok",
            "serial": serial,
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "duration_ms": clamped_ms,
        }

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]:
        await self._maybe_delay()
        dev = self._require_device(serial)
        next_visible = (
            not self._soft_keyboard_visible.get(serial, False)
            if visible is None
            else bool(visible)
        )
        self._soft_keyboard_visible[serial] = next_visible
        return {
            "status": "ok",
            "serial": serial,
            "soft_keyboard_visible": next_visible,
            "occluded_height_px": int(dev.height * 0.34) if next_visible else 0,
        }

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        await self._maybe_delay()
        self._require_device(serial)
        clean_code = validate_keycode(keycode)
        self._tap_history[serial].append({"keyevent": clean_code})
        return {"status": "ok", "serial": serial, "keycode": clean_code}

    async def perform_action(
        self, serial: str, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        await self._maybe_delay()
        dev = self._require_device(serial)
        clean_action = action.strip()
        if clean_action not in _SUPPORTED_ACTIONS:
            raise ValueError(f"Unsupported action: {action!r}")
        if "safari" in dev.browser.lower() or "ios" in serial.lower():
            raise NotImplementedError(f"Action {clean_action!r} is not supported on iOS devices")

        payload = params or {}
        if clean_action == "swipe_prev":
            await self.swipe(serial, 20.0, 50.0, 80.0, 50.0, duration_ms=220)
        elif clean_action == "swipe_next":
            await self.swipe(serial, 80.0, 50.0, 20.0, 50.0, duration_ms=220)
        elif clean_action == "open_url":
            raw_url = payload.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise ValueError("open_url action requires params.url")
            clean_url = validate_url(raw_url)
            dev.current_url = clean_url
            self._tap_history[serial].append({"action": clean_action, "url": clean_url})
            return {"status": "ok", "serial": serial, "action": clean_action, "url": clean_url}

        self._tap_history[serial].append({"action": clean_action})
        return {"status": "ok", "serial": serial, "action": clean_action}

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        await self._maybe_delay()
        self._require_device(serial)
        clamped = max(0, min(100, int(percent)))
        self._scroll_positions[serial] = clamped
        return {"status": "ok", "serial": serial, "scroll_percent": clamped}

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        await self._maybe_delay()
        dev = self._require_device(serial)
        clean_url = validate_url(url)
        dev.current_url = clean_url

        route = _route_from_url(clean_url)
        issues = self._issues_for(serial, clean_url)
        png = _render_mock_png(
            dev,
            clean_url,
            self._scroll_positions.get(serial, 0),
            issues,
            soft_keyboard_visible=self._soft_keyboard_visible.get(serial, False),
        )
        black = is_black_screen(png)

        console_logs: list[ConsoleEntry] = [
            ConsoleEntry(
                level="log",
                message=f"[DeviceLab] Navigated to {route} (clear_cache={clear_cache})",
                source=clean_url,
            )
        ]
        network_logs: list[NetworkEntry] = [
            NetworkEntry(method="GET", url=clean_url, status=200, duration_ms=dev.latency_ms),
            NetworkEntry(
                method="GET",
                url=f"{clean_url.rstrip('/')}/api/session",
                status=200,
                duration_ms=19,
                resource_type="fetch",
            ),
        ]

        if serial == "mock-android-02" and "/checkout" in route:
            console_logs.append(
                ConsoleEntry(
                    level="error",
                    message="TypeError: Cannot read properties of undefined (reading 'promoCode')",
                    source=f"{clean_url}/assets/checkout.js:142",
                )
            )
            network_logs.append(
                NetworkEntry(
                    method="POST",
                    url=f"{clean_url.rstrip('/')}/api/coupon/preview",
                    status=422,
                    duration_ms=38,
                    resource_type="fetch",
                )
            )

        if black:
            dev.status = DeviceStatus.HITL_REQUIRED
            console_logs.append(
                ConsoleEntry(
                    level="warn",
                    message="FLAG_SECURE black screen detected; transitioning to hitl_required",
                    source="devicelab://guard",
                )
            )
        elif any(c.level == "error" for c in console_logs):
            dev.status = DeviceStatus.ERROR
        else:
            dev.status = DeviceStatus.IDLE

        result = WebInspectResult(
            serial=serial,
            url=clean_url,
            latency_ms=dev.latency_ms,
            lcp_sec=dev.lcp_sec,
            console_logs=console_logs,
            network_logs=network_logs,
            screenshot_b64=base64.b64encode(png).decode("ascii"),
            black_screen_detected=black,
            qa_issues=issues,
            scroll_percent=self._scroll_positions.get(serial, 0),
            soft_keyboard_visible=self._soft_keyboard_visible.get(serial, False),
        )
        self._last_inspect[serial] = result
        return result

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]:
        await self._maybe_delay()
        dev = self._require_device(serial)
        clean_url = validate_url(url)
        dev.current_url = clean_url
        return self._issues_for(serial, clean_url)

    async def list_apps(self, serial: str, *, include_system: bool = False) -> dict[str, Any]:
        if not isinstance(include_system, bool):
            raise ValueError(f"Invalid include_system: {include_system!r} (must be a boolean)")
        await self._maybe_delay()
        dev = self._require_device(serial)
        if _is_ios_device(dev):
            return {
                "serial": serial,
                "supported": False,
                "reason": "list_apps is not supported on iOS",
                "include_system": include_system,
                "apps": [],
                "count": 0,
            }
        apps = sorted(
            _MOCK_ANDROID_THIRD_PARTY_APPS
            + (_MOCK_ANDROID_SYSTEM_APPS if include_system else [])
        )
        return {
            "serial": serial,
            "supported": True,
            "include_system": include_system,
            "apps": apps,
            "count": len(apps),
        }

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        if not isinstance(package_or_bundle_id, str) or not _PACKAGE_ID_RE.fullmatch(
            package_or_bundle_id
        ):
            raise ValueError(f"Invalid package_or_bundle_id: {package_or_bundle_id!r}")
        await self._maybe_delay()
        self._require_device(serial)
        return {
            "serial": serial,
            "ok": True,
            "supported": True,
            "package_or_bundle_id": package_or_bundle_id,
        }

    async def open_deep_link(self, serial: str, uri: str) -> dict[str, Any]:
        clean = validate_serial(serial)
        safe_uri = validate_deep_link(uri)
        await self._maybe_delay()
        self._require_device(clean)
        self._last_deep_links[clean] = safe_uri
        return {
            "ok": True,
            "serial": clean,
            "uri": safe_uri,
            "driver": "mock",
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
        del max_steps, order
        clean = validate_serial(serial)
        target = str(target_value or "").strip()
        if not target:
            raise ValueError("target_value must be a non-empty string")
        await self._maybe_delay()
        self._require_device(clean)
        wheels = self._picker_values.setdefault(clean, ["7", "30", "AM"])
        if wheel_index < 0 or wheel_index >= len(wheels):
            return {
                "ok": False,
                "error": f"wheel_index {wheel_index} out of range (wheel_count={len(wheels)})",
                "wheel_count": len(wheels),
                "wheel_index": wheel_index,
            }
        before = wheels[wheel_index]
        if before.strip().lower() == target.lower():
            return {
                "ok": True,
                "stage": "already_matched",
                "steps": 0,
                "before": before,
                "after": before,
                "wheel_index": wheel_index,
                "wheel_count": len(wheels),
            }
        wheels[wheel_index] = target
        return {
            "ok": True,
            "stage": "direct_value",
            "steps": 1,
            "before": before,
            "after": target,
            "wheel_index": wheel_index,
            "wheel_count": len(wheels),
        }

    def set_mock_alert(
        self,
        serial: str,
        *,
        kind: str = "alert",
        text: str = "Mock Permission Alert",
        labels: list[str] | None = None,
    ) -> None:
        """Install a deterministic mock system alert for testing handle_system_alert."""
        self._require_device(serial)
        self._mock_alerts[serial] = {
            "kind": kind,
            "text": text,
            "labels": list(labels) if labels is not None else [text, "Allow", "Don't Allow"],
        }

    def clear_mock_alert(self, serial: str) -> None:
        """Remove any active mock system alert for serial."""
        self._mock_alerts.pop(serial, None)

    async def handle_system_alert(
        self,
        serial: str,
        action: Literal["accept", "dismiss", "inspect"] = "accept",
    ) -> dict[str, Any]:
        clean_action = str(action or "accept").strip().lower()
        if clean_action not in {"accept", "dismiss", "inspect"}:
            raise ValueError(
                f"Invalid alert action: {action!r} (expected 'accept', 'dismiss', or 'inspect')"
            )
        await self._maybe_delay()
        self._require_device(serial)
        alert = self._mock_alerts.get(serial)
        if alert is None:
            return {"ok": False, "status": "no_alert", "serial": serial}
        if clean_action == "inspect":
            return {
                "ok": True,
                "status": "ok",
                "action": "inspect",
                "serial": serial,
                "kind": alert["kind"],
                "text": alert["text"],
                "labels": list(alert["labels"]),
            }
        self._mock_alerts.pop(serial, None)
        return {
            "ok": True,
            "status": "ok",
            "action": clean_action,
            "serial": serial,
            "kind": alert["kind"],
            "text": alert["text"],
        }

    async def get_notifications(self, serial: str, *, limit: int = 20) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
            raise ValueError(f"Invalid limit: {limit!r} (must be an integer between 1 and 100)")
        await self._maybe_delay()
        dev = self._require_device(serial)
        if _is_ios_device(dev):
            return {
                "serial": serial,
                "supported": False,
                "reason": "get_notifications is not supported on iOS",
                "notifications": [],
                "count": 0,
            }
        items = [dict(n) for n in _MOCK_ANDROID_NOTIFICATIONS[:limit]]
        return {
            "serial": serial,
            "supported": True,
            "notifications": items,
            "count": len(items),
        }

    async def vbus_cycle(self, serial: str, delay_sec: int = 3) -> dict[str, Any]:
        await self._maybe_delay()
        dev = self._require_device(serial)
        clamped = max(3, min(10, int(delay_sec)))
        dev.status = DeviceStatus.IDLE
        return {
            "status": "ok",
            "serial": serial,
            "usb_port": dev.usb_port,
            "delay_sec": clamped,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    async def set_charge_limit(self, serial: str, enabled: bool) -> dict[str, Any]:
        await self._maybe_delay()
        dev = self._require_device(serial)
        dev.charging_cutoff_80 = bool(enabled)
        return {
            "status": "ok",
            "serial": serial,
            "charging_cutoff_80": dev.charging_cutoff_80,
            "battery_pct": dev.battery_pct,
        }
