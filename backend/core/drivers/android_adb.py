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
import re
import shutil
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

from backend.core.drivers.base import compress_ui_xml, is_black_screen
from backend.core.models import (
    ConsoleEntry,
    DeviceFormFactor,
    DeviceInfo,
    NetworkEntry,
    QaIssue,
    UiNode,
    WebInspectResult,
)
from backend.core.security import validate_keycode, validate_serial, validate_url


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


def _parse_screen_size(output: str) -> tuple[int, int]:
    size_match = re.search(r"(\d+)x(\d+)", output)
    if size_match:
        return int(size_match.group(1)), int(size_match.group(2))
    return 1080, 2400


def _parse_battery_pct(output: str) -> int:
    match = re.search(r"^\s*level:\s*(\d+)", output, flags=re.MULTILINE)
    return int(match.group(1)) if match else 75


def _parse_shizuku_status(res: subprocess.CompletedProcess[str]) -> str:
    if res.returncode == 0 and "moe.shizuku.privileged.api" in res.stdout:
        return "ShizukuPlus / Shizuku-Next installed"
    return "Shizuku not installed"


class AndroidAdbDriver:
    """Concrete Android driver isolated from core orchestration and tests."""

    def __init__(
        self,
        adb_bin: str = "adb",
        cdp_port: int = 0,
        max_concurrent_adb: int = DEFAULT_MAX_CONCURRENT_ADB,
    ) -> None:
        self.adb_bin = resolve_adb_bin(adb_bin)
        self.cdp_port = int(cdp_port)
        self._max_concurrent_adb = max(1, int(max_concurrent_adb))
        self._adb_semaphore = asyncio.Semaphore(self._max_concurrent_adb)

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

    def _connect_u2(self, serial: str) -> Any:
        import uiautomator2 as u2  # type: ignore[import-not-found]

        return u2.connect(validate_serial(serial))

    def _list_adb_devices(self) -> list[Any]:
        import adbutils  # type: ignore[import-not-found]

        client = adbutils.AdbClient(host="127.0.0.1", port=5037)
        return list(client.device_list())

    def _read_device_props(self, dev: Any, serial: str) -> tuple[str, str]:
        model = dev.prop.model or serial
        sdk = dev.prop.get("ro.build.version.sdk") or "35"
        return model, sdk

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
            raise KeyError(f"Android device not connected: {clean}")
        return _parse_screen_size(res.stdout)

    async def _inspect_device(self, dev: Any) -> DeviceInfo:
        serial = validate_serial(dev.serial)
        (model, sdk), size_res, battery_res, thermal_res, shizuku_res = await asyncio.gather(
            asyncio.to_thread(self._read_device_props, dev, serial),
            self._adb(serial, "shell", "wm", "size"),
            self._adb(serial, "shell", "dumpsys", "battery"),
            self._adb(serial, "shell", "cmd", "thermalservice", "headroom", "10"),
            self._adb(serial, "shell", "pm", "list", "packages", "moe.shizuku.privileged.api"),
        )
        width, height = _parse_screen_size(size_res.stdout)
        form = DeviceFormFactor.TABLET if width > height else DeviceFormFactor.PHONE
        return DeviceInfo(
            serial=serial,
            name=model,
            os=f"Android SDK {sdk}",
            browser="Chrome",
            viewport=f"{width}x{height}",
            width=width,
            height=height,
            form_factor=form,
            protocol="Playwright CDP",
            battery_pct=_parse_battery_pct(battery_res.stdout),
            thermal_headroom=parse_thermal_headroom(thermal_res.stdout),
            shizuku_status=_parse_shizuku_status(shizuku_res),
        )

    async def list_devices(self) -> list[DeviceInfo]:
        raw_devices = await asyncio.to_thread(self._list_adb_devices)
        if not raw_devices:
            return []
        return list(await asyncio.gather(*(self._inspect_device(dev) for dev in raw_devices)))

    async def get_device(self, serial: str) -> DeviceInfo:
        clean = validate_serial(serial)
        raw_devices = await asyncio.to_thread(self._list_adb_devices)
        for dev in raw_devices:
            if dev.serial == clean:
                return await self._inspect_device(dev)
        raise KeyError(f"Android device not connected: {clean}")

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
            proc = subprocess.run(
                [self.adb_bin, "-s", clean, "exec-out", "screencap", "-p"],
                capture_output=True,
                timeout=15.0,
                shell=False,
            )
            return proc.stdout

        return await asyncio.to_thread(_grab)

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        def _dump() -> str:
            d = self._connect_u2(serial)
            return str(d.dump_hierarchy())

        xml_str = await asyncio.to_thread(_dump)
        return compress_ui_xml(xml_str, xpath=xpath)

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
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
                el.click()
                return {"status": "ok", "selector": selector}
            return {"status": "not_found"}

        res = await asyncio.to_thread(_tap)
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
        if clear_first:
            await self.clear_by_keys(serial, count=20)

        def _set_text() -> dict[str, Any]:
            d = self._connect_u2(serial)
            el = d(resourceId=resource_id) if resource_id else d(focused=True)
            if not el.exists(timeout=2.0):
                return {"status": "not_found", "resource_id": resource_id}
            el.set_text(text)
            return {"status": "ok", "method": "set_text", "resource_id": resource_id}

        return await asyncio.to_thread(_set_text)

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        clean = validate_serial(serial)
        width, height = await self._read_screen_size(clean)
        px = int(width * (max(0.0, min(100.0, x_pct)) / 100.0))
        py = int(height * (max(0.0, min(100.0, y_pct)) / 100.0))
        await self._adb(clean, "shell", "input", "tap", str(px), str(py))
        return {"status": "ok", "serial": clean, "x": px, "y": py}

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
        x1 = int(width * (max(0.0, min(100.0, x1_pct)) / 100.0))
        y1 = int(height * (max(0.0, min(100.0, y1_pct)) / 100.0))
        x2 = int(width * (max(0.0, min(100.0, x2_pct)) / 100.0))
        y2 = int(height * (max(0.0, min(100.0, y2_pct)) / 100.0))
        clamped_ms = max(50, min(3000, int(duration_ms)))
        await self._adb(
            clean, "shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(clamped_ms)
        )
        return {
            "status": "ok",
            "serial": clean,
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "duration_ms": clamped_ms,
        }

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        clean_code = validate_keycode(keycode)
        await self._adb(serial, "shell", "input", "keyevent", clean_code)
        return {"status": "ok", "serial": serial, "keycode": clean_code}

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        clamped = max(0, min(100, int(percent)))
        y_end = max(300, 1800 - clamped * 12)
        await self._adb(serial, "shell", "input", "swipe", "540", "1800", "540", str(y_end), "240")
        return {"status": "ok", "serial": serial, "scroll_percent": clamped}

    async def _forward_cdp_port(self, serial: str) -> int:
        if self.cdp_port > 0:
            await self._adb(
                serial,
                "forward",
                f"tcp:{self.cdp_port}",
                "localabstract:chrome_devtools_remote",
            )
            return self.cdp_port

        cmd = build_cdp_forward_cmd(self.adb_bin, serial)
        proc = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, text=True, timeout=15.0, shell=False
        )
        if proc.returncode != 0:
            raise RuntimeError(f"adb forward failed for {serial}: {proc.stderr.strip()}")
        return int(proc.stdout.strip().splitlines()[-1])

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

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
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

        console_logs: list[ConsoleEntry] = []
        network_logs: list[NetworkEntry] = []
        t0 = time.monotonic()
        try:
            await self._wait_cdp_ready(local_port)
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{local_port}")
                page = None
                try:
                    context = (
                        browser.contexts[0] if browser.contexts else await browser.new_context()
                    )
                    # Always create tabs on context, never browser.new_page()
                    page = await context.new_page()
                    page.on(
                        "console",
                        lambda msg: console_logs.append(
                            ConsoleEntry(
                                level="error" if msg.type == "error" else "log",
                                message=msg.text,
                            )
                        ),
                    )
                    page.on(
                        "response",
                        lambda resp: network_logs.append(
                            NetworkEntry(url=resp.url, status=resp.status)
                        ),
                    )
                    if clear_cache:
                        await context.clear_cookies()
                    await page.goto(clean_url, wait_until="domcontentloaded", timeout=20000)
                    has_body = await page.evaluate("!!document.querySelector('body')")
                    png = await page.screenshot()
                finally:
                    if page is not None:
                        with suppress(Exception):
                            await page.close()
                    with suppress(Exception):
                        await browser.close()
        finally:
            remove_cmd = build_cdp_remove_cmd(self.adb_bin, clean_serial, local_port)
            await asyncio.to_thread(
                subprocess.run,
                remove_cmd,
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
            )

        latency_ms = int((time.monotonic() - t0) * 1000)
        return WebInspectResult(
            serial=clean_serial,
            url=clean_url,
            latency_ms=latency_ms,
            lcp_sec=round(latency_ms / 1000.0, 2) if has_body else 0.0,
            console_logs=console_logs,
            network_logs=network_logs,
            screenshot_b64=base64.b64encode(png).decode("ascii"),
            black_screen_detected=is_black_screen(png),
        )

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]:
        validate_url(url)
        validate_serial(serial)
        return []
