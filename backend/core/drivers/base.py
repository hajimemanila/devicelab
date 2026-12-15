"""Driver protocols and deterministic UI/screenshot helpers."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from typing import Any, Protocol, runtime_checkable

from PIL import Image, ImageStat

from backend.core.models import DeviceInfo, QaIssue, UiNode, WebInspectResult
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


def is_black_screen(png_bytes: bytes) -> bool:
    """Detect FLAG_SECURE / blank black screenshots via grayscale luminance statistics."""
    if not png_bytes:
        return True
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            mean_val = stat.mean[0] if stat.mean else 0.0
            stddev_val = stat.stddev[0] if stat.stddev else 0.0
            return mean_val < 6.0 and stddev_val < 4.0
    except Exception:
        return False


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
