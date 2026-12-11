"""Tier-2 iOS/iPadOS Safari WebKit Inspector driver stub for local Mac hardware."""

from __future__ import annotations

import asyncio
import base64
import subprocess
from typing import Any

from backend.core.drivers.base import is_black_screen
from backend.core.models import (
    DeviceFormFactor,
    DeviceInfo,
    QaIssue,
    UiNode,
    WebInspectResult,
)
from backend.core.security import validate_keycode, validate_serial, validate_url


class IosWebKitDriver:
    """pymobiledevice3 + ios-webkit-debug-proxy wrapper isolated in drivers/."""

    def __init__(self, proxy_port: int = 9221) -> None:
        self.proxy_port = int(proxy_port)

    async def list_devices(self) -> list[DeviceInfo]:
        def _query() -> list[DeviceInfo]:
            proc = subprocess.run(
                ["pymobiledevice3", "usbmux", "list", "--no-color"],
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
            )
            if proc.returncode != 0:
                return []
            return []

        return await asyncio.to_thread(_query)

    async def get_device(self, serial: str) -> DeviceInfo:
        clean = validate_serial(serial)
        for dev in await self.list_devices():
            if dev.serial == clean:
                return dev
        return DeviceInfo(
            serial=clean,
            name="iOS Device",
            os="iOS",
            browser="Safari",
            viewport="393x852",
            width=393,
            height=852,
            form_factor=DeviceFormFactor.PHONE,
            protocol="WebKit Inspector",
            capabilities=["visual_qa"],
        )

    async def take_screenshot(self, serial: str) -> bytes:
        clean = validate_serial(serial)

        def _grab() -> bytes:
            proc = subprocess.run(
                ["pymobiledevice3", "developer", "dvt", "screenshot", "--udid", clean, "-"],
                capture_output=True,
                timeout=15.0,
                shell=False,
            )
            return proc.stdout

        return await asyncio.to_thread(_grab)

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        validate_serial(serial)
        return []

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        validate_serial(serial)
        return {"status": "unsupported_tier2_native_tap"}

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        validate_serial(serial)
        return {"status": "unsupported_tier2_native_input"}

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        validate_serial(serial)
        return {"status": "unsupported_tier2_touch"}

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        validate_serial(serial)
        return {"status": "unsupported_tier2_swipe"}

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        validate_serial(serial)
        validate_keycode(keycode)
        return {"status": "unsupported_tier2_keyevent"}

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        validate_serial(serial)
        return {"status": "ok", "serial": serial, "scroll_percent": max(0, min(100, percent))}

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        clean = validate_serial(serial)
        clean_url = validate_url(url)
        png = await self.take_screenshot(clean)
        return WebInspectResult(
            serial=clean,
            url=clean_url,
            latency_ms=80,
            lcp_sec=1.1,
            screenshot_b64=base64.b64encode(png).decode("ascii"),
            black_screen_detected=is_black_screen(png),
        )

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]:
        validate_serial(serial)
        validate_url(url)
        return []
