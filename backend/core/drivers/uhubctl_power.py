"""Physical USB hub PPPS power cycling and 80% charge cutoff via uhubctl."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from typing import Any

from backend.core.errors import (
    ErrorCode,
    format_returncode_error,
    format_subprocess_error,
    recovery_fields,
)
from backend.core.security import allow_write, validate_serial

logger = logging.getLogger(__name__)


class UhubctlPowerDriver:
    """Safe wrapper around `uhubctl` (requires libusb >= 1.0.30 on macOS 26+)."""

    def __init__(self, port_map: dict[str, tuple[str, str]] | None = None) -> None:
        # Maps device serial -> (hub_location, usb_port)
        self.port_map = port_map or {}

    def _require_mapping(self, serial: str) -> tuple[str, str]:
        clean = validate_serial(serial)
        if clean not in self.port_map:
            raise KeyError("No PPPS USB hub mapping configured for device")
        return self.port_map[clean]

    async def vbus_cycle(self, serial: str, delay_sec: int = 3) -> dict[str, Any]:
        if not allow_write():
            raise PermissionError("DEVICELAB_ALLOW_WRITE=1 is required for VBUS power cycle")
        location, port = self._require_mapping(serial)
        clamped = max(3, min(10, int(delay_sec)))

        def _exec() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["uhubctl", "-l", location, "-p", port, "-a", "cycle", "-d", str(clamped)],
                capture_output=True,
                text=True,
                timeout=clamped + 15,
                shell=False,
            )

        try:
            proc = await asyncio.to_thread(_exec)
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("uhubctl vbus_cycle failed for %s: %s", serial, exc)
            return {
                "ok": False,
                "status": "error",
                "serial": serial,
                "location": location,
                "port": port,
                "delay_sec": clamped,
                "error": format_subprocess_error(exc),
                **recovery_fields(ErrorCode.DRIVER_ACTION_FAILED, retryable=True),
            }
        if proc.returncode != 0:
            logger.warning(
                "uhubctl vbus_cycle failed for %s (rc=%s): %s",
                serial,
                proc.returncode,
                (proc.stderr or proc.stdout or "").strip()[:300],
            )
            return {
                "ok": False,
                "status": "error",
                "serial": serial,
                "location": location,
                "port": port,
                "delay_sec": clamped,
                "returncode": proc.returncode,
                "error": format_returncode_error("uhubctl", proc.returncode),
                **recovery_fields(ErrorCode.DRIVER_ACTION_FAILED, retryable=True),
            }
        return {
            "ok": True,
            "status": "ok",
            "serial": serial,
            "location": location,
            "port": port,
            "delay_sec": clamped,
        }

    async def set_charge_limit(self, serial: str, enabled: bool) -> dict[str, Any]:
        if not allow_write():
            raise PermissionError("DEVICELAB_ALLOW_WRITE=1 is required for VBUS charge control")
        location, port = self._require_mapping(serial)
        action = "off" if enabled else "on"

        def _exec() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["uhubctl", "-l", location, "-p", port, "-a", action],
                capture_output=True,
                text=True,
                timeout=15,
                shell=False,
            )

        try:
            proc = await asyncio.to_thread(_exec)
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("uhubctl set_charge_limit failed for %s: %s", serial, exc)
            return {
                "ok": False,
                "status": "error",
                "serial": serial,
                "charging_cutoff_80": enabled,
                "error": format_subprocess_error(exc),
                **recovery_fields(ErrorCode.DRIVER_ACTION_FAILED, retryable=True),
            }
        if proc.returncode != 0:
            logger.warning(
                "uhubctl set_charge_limit failed for %s (rc=%s): %s",
                serial,
                proc.returncode,
                (proc.stderr or proc.stdout or "").strip()[:300],
            )
            return {
                "ok": False,
                "status": "error",
                "serial": serial,
                "charging_cutoff_80": enabled,
                "returncode": proc.returncode,
                "error": format_returncode_error("uhubctl", proc.returncode),
                **recovery_fields(ErrorCode.DRIVER_ACTION_FAILED, retryable=True),
            }
        return {
            "ok": True,
            "status": "ok",
            "serial": serial,
            "charging_cutoff_80": enabled,
        }
