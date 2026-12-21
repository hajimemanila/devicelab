"""Composite device driver routing operations across multiple underlying drivers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from backend.core.drivers.base import DeviceDriver
from backend.core.models import DeviceInfo, QaIssue, UiNode, WebInspectResult

logger = logging.getLogger(__name__)


class CompositeDeviceDriver:
    """DeviceDriver that combines multiple drivers (e.g., Android + iOS) side by side."""

    def __init__(self, drivers: Sequence[DeviceDriver]) -> None:
        self._drivers: tuple[DeviceDriver, ...] = tuple(drivers)
        self._routing: dict[str, DeviceDriver] = {}

    @property
    def drivers(self) -> tuple[DeviceDriver, ...]:
        """Return the tuple of underlying drivers."""
        return self._drivers

    async def list_devices(self) -> list[DeviceInfo]:
        results = await asyncio.gather(
            *(driver.list_devices() for driver in self._drivers),
            return_exceptions=True,
        )
        devices: list[DeviceInfo] = []
        new_routing: dict[str, DeviceDriver] = {}
        failed_drivers: set[DeviceDriver] = set()

        for driver, result in zip(self._drivers, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                logger.warning(
                    "Driver %s failed during list_devices(): %s",
                    type(driver).__name__,
                    result,
                )
                failed_drivers.add(driver)
                continue
            for dev in result:
                devices.append(dev)
                new_routing.setdefault(dev.serial, driver)

        if failed_drivers:
            for serial, owner in self._routing.items():
                if owner in failed_drivers and serial not in new_routing:
                    new_routing[serial] = owner

        self._routing = new_routing
        return devices

    async def _resolve_driver(self, serial: str) -> DeviceDriver:
        driver = self._routing.get(serial)
        if driver is not None:
            return driver
        await self.list_devices()
        driver = self._routing.get(serial)
        if driver is not None:
            return driver
        raise KeyError(f"Device not found: {serial}")

    async def get_device(self, serial: str) -> DeviceInfo:
        driver = await self._resolve_driver(serial)
        return await driver.get_device(serial)

    async def take_screenshot(self, serial: str) -> bytes:
        driver = await self._resolve_driver(serial)
        return await driver.take_screenshot(serial)

    async def get_ui_tree(self, serial: str, xpath: str | None = None) -> list[UiNode]:
        driver = await self._resolve_driver(serial)
        return await driver.get_ui_tree(serial, xpath=xpath)

    async def tap_element(
        self,
        serial: str,
        *,
        text: str | None = None,
        resource_id: str | None = None,
        desc: str | None = None,
    ) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.tap_element(
            serial,
            text=text,
            resource_id=resource_id,
            desc=desc,
        )

    async def input_text_safe(
        self,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.input_text_safe(
            serial,
            text,
            resource_id=resource_id,
            clear_first=clear_first,
        )

    async def tap_coordinates(self, serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.tap_coordinates(serial, x_pct, y_pct)

    async def swipe(
        self,
        serial: str,
        x1_pct: float,
        y1_pct: float,
        x2_pct: float,
        y2_pct: float,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.swipe(
            serial,
            x1_pct,
            y1_pct,
            x2_pct,
            y2_pct,
            duration_ms=duration_ms,
        )

    async def keyevent(self, serial: str, keycode: str | int) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.keyevent(serial, keycode)

    async def set_scroll(self, serial: str, percent: int) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.set_scroll(serial, percent)

    async def web_open_and_inspect(
        self, serial: str, url: str, clear_cache: bool = False
    ) -> WebInspectResult:
        driver = await self._resolve_driver(serial)
        return await driver.web_open_and_inspect(serial, url, clear_cache=clear_cache)

    async def run_visual_qa(self, serial: str, url: str) -> list[QaIssue]:
        driver = await self._resolve_driver(serial)
        return await driver.run_visual_qa(serial, url)

    async def list_apps(self, serial: str, *, include_system: bool = False) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.list_apps(serial, include_system=include_system)

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.open_app(serial, package_or_bundle_id)

    async def open_deep_link(self, serial: str, uri: str) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.open_deep_link(serial, uri)

    async def set_picker_value(
        self,
        serial: str,
        target_value: str,
        *,
        wheel_index: int = 0,
        max_steps: int = 15,
        order: str = "auto",
    ) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.set_picker_value(
            serial,
            target_value,
            wheel_index=wheel_index,
            max_steps=max_steps,
            order=order,
        )

    async def get_notifications(self, serial: str, *, limit: int = 20) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        return await driver.get_notifications(serial, limit=limit)

    async def perform_action(
        self, serial: str, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        action_fn = getattr(driver, "perform_action", None)
        if not callable(action_fn):
            raise NotImplementedError(
                f"Driver {type(driver).__name__} does not support unified device actions"
            )
        return await action_fn(serial, action, params=params)

    async def set_soft_keyboard(
        self, serial: str, visible: bool | None = None
    ) -> dict[str, Any]:
        driver = await self._resolve_driver(serial)
        kbd_fn = getattr(driver, "set_soft_keyboard", None)
        if not callable(kbd_fn):
            raise NotImplementedError(
                f"Driver {type(driver).__name__} does not support soft-keyboard toggling"
            )
        return await kbd_fn(serial, visible=visible)
