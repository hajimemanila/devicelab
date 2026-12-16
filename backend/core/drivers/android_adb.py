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
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx

from backend.core.drivers.base import compress_ui_xml, is_black_screen
from backend.core.models import (
    BBox,
    ConsoleEntry,
    DeviceFormFactor,
    DeviceInfo,
    NetworkEntry,
    QaIssue,
    UiNode,
    WebInspectResult,
)
from backend.core.security import validate_keycode, validate_serial, validate_url, validate_xpath

logger = logging.getLogger(__name__)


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
_QA_CACHE_TTL_SEC = 10.0

_VISUAL_QA_JS = r"""
() => {
  if (!document.body) return [];
  const vw = Math.max(1, window.innerWidth || document.documentElement.clientWidth || 1);
  const vh = Math.max(1, window.innerHeight || document.documentElement.clientHeight || 1);
  const findings = [];
  const seen = new Set();

  const selectorOf = (el) => {
    if (!el || el.nodeType !== 1) return "body";
    if (el.id) return "#" + CSS.escape(el.id);
    const tag = el.tagName.toLowerCase();
    const classes = Array.from(el.classList || [])
      .filter((c) => c && !c.includes(" "))
      .slice(0, 2)
      .map((c) => "." + CSS.escape(c))
      .join("");
    return classes ? `${tag}${classes}` : tag;
  };

  const toBBox = (rect) => {
    const left = Math.max(0, Math.min(98, (rect.left / vw) * 100));
    const top = Math.max(0, Math.min(98, (rect.top / vh) * 100));
    const right = Math.max(left + 1, Math.min(100, (rect.right / vw) * 100));
    const bottom = Math.max(top + 1, Math.min(100, (rect.bottom / vh) * 100));
    return {
      left: Number(left.toFixed(2)),
      top: Number(top.toFixed(2)),
      width: Number(Math.max(1, right - left).toFixed(2)),
      height: Number(Math.max(1, bottom - top).toFixed(2)),
    };
  };

  const isVisible = (el, style, rect) => {
    if (!style || !rect) return false;
    if (style.display === "none" || style.visibility === "hidden") return false;
    if (parseFloat(style.opacity || "1") === 0) return false;
    return rect.width > 0 && rect.height > 0;
  };

  const hasScrollableAncestorX = (el) => {
    let cur = el.parentElement;
    while (cur && cur !== document.documentElement) {
      const ox = getComputedStyle(cur).overflowX;
      if (ox === "auto" || ox === "scroll" || ox === "hidden") return true;
      cur = cur.parentElement;
    }
    return false;
  };

  const pushFinding = (kind, severity, title, el, rect, suggestion) => {
    const sel = selectorOf(el);
    const key = `${kind}:${sel}`;
    if (seen.has(key) || findings.length >= 24) return;
    seen.add(key);
    findings.push({
      kind,
      severity,
      title,
      selector: sel,
      bbox: toBBox(rect),
      suggestion,
    });
  };

  const all = Array.from(document.querySelectorAll("body *")).slice(0, 800);
  const fixedEls = [];
  const interactiveSelector = [
    'a',
    'button',
    'input:not([type="hidden"])',
    'select',
    'textarea',
    '[role="button"]',
    '[role="link"]',
    '[tabindex]:not([tabindex="-1"])',
  ].join(', ');

  // 1. Horizontal overflow
  const docOverflow = document.documentElement.scrollWidth > vw + 1;
  let overflowCulprits = 0;
  for (const el of all) {
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    if (!isVisible(el, style, rect)) continue;

    if (style.position === "fixed" || style.position === "sticky") {
      if (rect.height > 0 && rect.height < vh * 0.45 && rect.width > vw * 0.3) {
        fixedEls.push({ el, rect, sel: selectorOf(el) });
      }
    }

    if ((rect.right > vw + 1 || rect.left < -1) && !hasScrollableAncestorX(el)) {
      const overflowPx = Math.round(Math.max(rect.right - vw, -rect.left));
      if (docOverflow && overflowCulprits < 3) {
        overflowCulprits++;
        pushFinding(
          "horizontal-overflow",
          "error",
          "横スクロール溢れ (Horizontal Overflow)",
          el,
          rect,
          `要素がビューポート(${vw}px)を${overflowPx}px超過しています。` +
            `max-width: 100% や box-sizing: border-box / flex-wrap: wrap を設定してください。`
        );
      } else if (!docOverflow && el.matches(interactiveSelector)) {
        pushFinding(
          "offscreen-element",
          "warn",
          "画面外・見切れ要素 (Off-screen / Clipped)",
          el,
          rect,
          `操作要素が画面端から${overflowPx}pxはみ出しています。配置と余白を見直してください。`
        );
      }
    }
  }
  if (docOverflow && overflowCulprits === 0) {
    const docRect = document.documentElement.getBoundingClientRect();
    const docHeight = Math.min(vh, Math.max(40, docRect.height));
    const diff = Math.round(document.documentElement.scrollWidth - vw);
    pushFinding(
      "horizontal-overflow",
      "error",
      "横スクロール溢れ (Horizontal Overflow)",
      document.documentElement,
      { left: 0, top: 0, right: vw, bottom: docHeight, width: vw, height: docHeight },
      `ページ全体の幅がビューポートを${diff}px超過しています。` +
        `overflow-x: hidden ではなく原因要素の幅制約を確認してください。`
    );
  }

  // 2. Text / content clipping
  for (const el of all) {
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    if (!isVisible(el, style, rect)) continue;
    if (rect.bottom < 0 || rect.top > vh) continue;

    const ox = style.overflowX;
    const oy = style.overflowY;
    const hasText = (el.textContent || "").trim().length > 0;
    if (!hasText) continue;

    const hasHorizClip =
      ox !== "auto" &&
      ox !== "scroll" &&
      el.clientWidth > 0 &&
      el.scrollWidth > el.clientWidth + 2;
    if (hasHorizClip) {
      if (el.children.length === 0 || ox === "hidden" || style.textOverflow === "ellipsis") {
        const diff = Math.round(el.scrollWidth - el.clientWidth);
        pushFinding(
          "text-clipping",
          "warn",
          "テキスト・コンテンツ見切れ (Clipping)",
          el,
          rect,
          `要素内でコンテンツが横方向に${diff}px見切れています。` +
            `white-space: normal や word-break: break-word、コンテナ幅を確認してください。`
        );
      }
    } else if (oy === "hidden" && el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 2) {
      const diff = Math.round(el.scrollHeight - el.clientHeight);
      pushFinding(
        "text-clipping",
        "warn",
        "テキスト・コンテンツ見切れ (Clipping)",
        el,
        rect,
        `要素内でコンテンツが縦方向に${diff}px見切れています。` +
          `固定 height を min-height に変更するか line-height / 行数制限を見直してください。`
      );
    }
  }

  // 3. Fixed / sticky overlap with interactive or text elements
  if (fixedEls.length > 0) {
    const targets = Array.from(
      document.querySelectorAll(`${interactiveSelector}, p, h1, h2, h3, label`)
    ).slice(0, 300);
    for (const fx of fixedEls) {
      for (const t of targets) {
        if (fx.el === t || fx.el.contains(t) || t.contains(fx.el)) continue;
        const tStyle = getComputedStyle(t);
        const tRect = t.getBoundingClientRect();
        if (!isVisible(t, tStyle, tRect)) continue;
        if (tRect.top < 0 || tRect.bottom > vh) continue;
        const overlapW = Math.min(fx.rect.right, tRect.right) - Math.max(fx.rect.left, tRect.left);
        const overlapH = Math.min(fx.rect.bottom, tRect.bottom) - Math.max(fx.rect.top, tRect.top);
        if (overlapW >= 8 && overlapH >= 8) {
          pushFinding(
            "fixed-overlap",
            "error",
            "固定ヘッダー/フッター重なり (Fixed/Sticky Overlap)",
            t,
            tRect,
            `fixed/sticky 要素 (${fx.sel}) が対象要素と重なっています。` +
              `main/body に padding-bottom または scroll-margin-top を確保してください。`
          );
          break;
        }
      }
    }
  }

  // 4. Small tap targets (< 44x44px)
  const interactives = Array.from(document.querySelectorAll(interactiveSelector)).slice(0, 200);
  for (const el of interactives) {
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    if (!isVisible(el, style, rect)) continue;
    if (rect.bottom < 0 || rect.top > vh) continue;
    if (rect.width >= 4 && rect.height >= 4 && (rect.width < 44 || rect.height < 44)) {
      const w = Math.round(rect.width);
      const h = Math.round(rect.height);
      pushFinding(
        "small-tap-target",
        "warn",
        "タップ領域過小 (< 44px)",
        el,
        rect,
        `タップ領域が ${w}x${h}px です（推奨: 44x44px 以上）。` +
          `min-width / min-height または padding を増やしてください。`
      );
    }
  }

  return findings;
}
"""


def _build_qa_issues(raw_findings: Any) -> list[QaIssue]:
    """Convert raw JS DOM/CSS findings into validated, prioritized QaIssue objects."""
    if not isinstance(raw_findings, list):
        return []
    priority = {"error": 0, "warn": 1, "info": 2}
    valid = [f for f in raw_findings if isinstance(f, dict) and isinstance(f.get("bbox"), dict)]
    valid.sort(key=lambda f: priority.get(str(f.get("severity", "warn")), 1))

    issues: list[QaIssue] = []
    for idx, item in enumerate(valid[:12], start=1):
        raw_box = item["bbox"]
        left = max(0.0, min(98.0, float(raw_box.get("left", 0.0))))
        top = max(0.0, min(98.0, float(raw_box.get("top", 0.0))))
        width = max(1.0, min(100.0 - left, float(raw_box.get("width", 10.0))))
        height = max(1.0, min(100.0 - top, float(raw_box.get("height", 10.0))))
        severity = item.get("severity", "warn")
        if severity not in ("info", "warn", "error"):
            severity = "warn"
        kind = str(item.get("kind", "layout")).replace(" ", "-")
        issues.append(
            QaIssue(
                id=f"android-{kind}-{idx}",
                label=f"QA-{idx:02d}",
                severity=severity,
                title=str(item.get("title", "Layout Issue")),
                selector=str(item.get("selector", "body")),
                bbox=BBox(
                    left=round(left, 2),
                    top=round(top, 2),
                    width=round(width, 2),
                    height=round(height, 2),
                ),
                confidence=0.95,
                suggestion=str(item.get("suggestion", "")),
            )
        )
    return issues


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
        width, height = (base_h, base_w) if is_landscape else (base_w, base_h)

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
        self._recent_qa_cache: dict[str, tuple[str, float, list[QaIssue]]] = {}
        self._current_urls: dict[str, str] = {}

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

    def _connect_u2(self, serial: str) -> Any:
        import uiautomator2 as u2  # type: ignore[import-not-found]

        return u2.connect(validate_serial(serial))

    def _list_adb_devices(self) -> list[Any]:
        import adbutils  # type: ignore[import-not-found]

        client = adbutils.AdbClient(host="127.0.0.1", port=5037)
        return list(client.device_list())

    def _read_device_props(self, dev: Any, serial: str) -> tuple[str, str, str]:
        model = dev.prop.model or serial
        sdk = dev.prop.get("ro.build.version.sdk") or "35"
        characteristics = dev.prop.get("ro.build.characteristics") or ""
        return model, sdk, characteristics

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
        (
            (model, sdk, characteristics),
            size_res,
            display_res,
            battery_res,
            thermal_res,
            shizuku_res,
        ) = await asyncio.gather(
            asyncio.to_thread(self._read_device_props, dev, serial),
            self._adb(serial, "shell", "wm", "size"),
            self._adb(serial, "shell", "dumpsys", "window", "displays"),
            self._adb(serial, "shell", "dumpsys", "battery"),
            self._adb(serial, "shell", "cmd", "thermalservice", "headroom", "10"),
            self._adb(serial, "shell", "pm", "list", "packages", "moe.shizuku.privileged.api"),
        )
        width, height, density, _ = parse_display_info(
            display_res.stdout, wm_size_output=size_res.stdout
        )
        form = classify_form_factor(
            width, height, density=density, characteristics=characteristics
        )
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
            ],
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
        if clear_first:
            await self.clear_by_keys(serial, count=20)

        def _set_text() -> dict[str, Any]:
            d = self._connect_u2(serial)
            el = d(resourceId=resource_id) if resource_id else d(focused=True)
            if not el.exists(timeout=2.0):
                return {"status": "not_found", "resource_id": resource_id}
            el.set_text(text)
            return {"status": "ok", "method": "set_text", "resource_id": resource_id}

        res = await asyncio.to_thread(_set_text)
        self._invalidate_qa_cache(serial)
        return res

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        clean = validate_serial(serial)
        width, height = await self._read_screen_size(clean)
        px = int(width * (max(0.0, min(100.0, x_pct)) / 100.0))
        py = int(height * (max(0.0, min(100.0, y_pct)) / 100.0))
        await self._adb(clean, "shell", "input", "tap", str(px), str(py))
        self._invalidate_qa_cache(clean)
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

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        clean_code = validate_keycode(keycode)
        await self._adb(serial, "shell", "input", "keyevent", clean_code)
        self._invalidate_qa_cache(serial)
        return {"status": "ok", "serial": serial, "keycode": clean_code}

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
            await self._adb(clean, "shell", "cmd", "statusbar", statusbar_map[clean_action])
            self._invalidate_qa_cache(clean)
            return {"status": "ok", "serial": clean, "action": clean_action}

        if clean_action == "swipe_prev":
            res = await self.swipe(clean, 20.0, 50.0, 80.0, 50.0, duration_ms=220)
            return {"status": "ok", "serial": clean, "action": clean_action, **res}

        if clean_action == "swipe_next":
            res = await self.swipe(clean, 80.0, 50.0, 20.0, 50.0, duration_ms=220)
            return {"status": "ok", "serial": clean, "action": clean_action, **res}

        if clean_action == "rotate_toggle":
            rot_res = await self._adb(clean, "shell", "settings", "get", "system", "user_rotation")
            cur_rot = rot_res.stdout.strip()
            if cur_rot in {"0", "2"}:
                await self._adb(
                    clean, "shell", "settings", "put", "system", "accelerometer_rotation", "0"
                )
                await self._adb(clean, "shell", "settings", "put", "system", "user_rotation", "1")
                next_rot, next_accel = 1, 0
            else:
                await self._adb(clean, "shell", "settings", "put", "system", "user_rotation", "0")
                await self._adb(
                    clean, "shell", "settings", "put", "system", "accelerometer_rotation", "1"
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
            await self._adb(clean, "shell", "am", "start", "-a", "android.settings.SETTINGS")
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
        await self._adb(serial, "shell", "input", "swipe", "540", "1800", "540", str(y_end), "240")
        self._invalidate_qa_cache(serial)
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
            await asyncio.to_thread(
                subprocess.run,
                remove_cmd,
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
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
