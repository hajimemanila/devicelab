"""Driver protocols and deterministic UI/screenshot helpers."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from typing import Any, Protocol, runtime_checkable

from PIL import Image, ImageStat

from backend.core.models import BBox, DeviceInfo, QaIssue, UiNode, WebInspectResult
from backend.core.security import validate_xpath

# Flutter/HyperOS uiautomator dump omits hintText on empty interactive controls.
# Always whitelist these widget classes even when both text and content-desc are empty.
PRESERVED_EMPTY_WIDGET_CLASSES: frozenset[str] = frozenset(
    {
        "android.widget.EditText",
        "android.widget.Switch",
        "android.widget.RadioButton",
    }
)


def compress_ui_xml(xml_str: str, xpath: str | None = None) -> list[UiNode]:
    """Compress raw Android uiautomator XML into a compact list of UiNode items.

    Preserves interactive nodes and always retains EditText, Switch, and RadioButton
    elements even when text and content-desc are empty (anti-hintText-drop guard).
    """
    clean_xpath = validate_xpath(xpath)
    if not xml_str or not xml_str.strip():
        return []

    root = ET.fromstring(xml_str)
    if clean_xpath:
        try:
            candidates = root.findall(clean_xpath)
        except (SyntaxError, KeyError, RecursionError, TypeError) as exc:
            raise ValueError("Invalid XPath expression") from exc
    else:
        candidates = list(root.iter("node"))
        if not candidates:
            candidates = list(root.iter())

    nodes: list[UiNode] = []
    for idx, elem in enumerate(candidates):
        if elem.tag not in {"node", *PRESERVED_EMPTY_WIDGET_CLASSES} and not elem.attrib.get(
            "class"
        ):
            continue
        cls = elem.attrib.get("class", elem.tag if elem.tag != "node" else "")
        text = (elem.attrib.get("text") or "").strip()
        desc = (elem.attrib.get("content-desc") or "").strip()
        resource_id = (elem.attrib.get("resource-id") or "").strip()
        bounds = elem.attrib.get("bounds") or "[0,0][0,0]"
        clickable = elem.attrib.get("clickable", "false").lower() == "true"
        editable = (
            elem.attrib.get("editable", "false").lower() == "true"
            or cls == "android.widget.EditText"
        )

        is_whitelisted_empty = cls in PRESERVED_EMPTY_WIDGET_CLASSES
        has_signal = bool(text or desc or resource_id or clickable or editable)
        if not (has_signal or is_whitelisted_empty):
            continue

        nodes.append(
            UiNode(
                ref=f"n{idx + 1}",
                **{"class": cls},
                text=text,
                desc=desc,
                resource_id=resource_id,
                bounds=bounds,
                clickable=clickable,
                editable=editable,
            )
        )
    return nodes


PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def is_black_screen(png_bytes: bytes) -> bool:
    """Detect FLAG_SECURE / blank black screenshots via grayscale luminance statistics."""
    if not png_bytes:
        return False
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            mean_val = stat.mean[0] if stat.mean else 0.0
            stddev_val = stat.stddev[0] if stat.stddev else 0.0
            return mean_val < 6.0 and stddev_val < 4.0
    except Exception:
        return False


VISUAL_QA_JS = r"""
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


def build_qa_issues(raw_findings: Any, *, id_prefix: str = "android") -> list[QaIssue]:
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
                id=f"{id_prefix}-{kind}-{idx}",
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


@runtime_checkable
class DeviceDriver(Protocol):
    """Hardware-abstracted asynchronous device driver interface."""

    async def list_devices(self) -> list[DeviceInfo]: ...

    async def get_device(self, serial: str) -> DeviceInfo: ...

    async def take_screenshot(self, serial: str) -> bytes: ...

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]: ...

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]: ...

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]: ...

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]: ...

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]: ...

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]: ...

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]: ...

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult: ...

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]: ...

    async def list_apps(
        self, serial: str, *, include_system: bool = False
    ) -> dict[str, Any]: ...

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]: ...

    async def open_deep_link(self, serial: str, uri: str) -> dict[str, Any]: ...

    async def set_picker_value(
        self,
        serial: str,
        target_value: str,
        *,
        wheel_index: int = 0,
        max_steps: int = 15,
        order: str = "auto",
    ) -> dict[str, Any]: ...

    async def get_notifications(self, serial: str, *, limit: int = 20) -> dict[str, Any]: ...


@runtime_checkable
class Phase2InteractionDriver(Protocol):
    """Optional Phase 2 interaction protocol for swipe gestures and soft-keyboard toggling."""

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]: ...

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]: ...


@runtime_checkable
class PowerDriver(Protocol):
    """Hardware-abstracted USB hub VBUS power and charge-limit driver."""

    async def vbus_cycle(self, serial: str, delay_sec: int = 3) -> dict[str, Any]: ...

    async def set_charge_limit(self, serial: str, enabled: bool) -> dict[str, Any]: ...
