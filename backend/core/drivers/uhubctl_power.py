"""Physical USB hub PPPS power cycling and 80% charge cutoff via uhubctl."""

from __future__ import annotations

import asyncio
import subprocess
from typing import Any

from backend.core.security import allow_write, validate_serial


class UhubctlPowerDriver:
    """Safe wrapper around `uhubctl` (requires libusb >= 1.0.30 on macOS 26+)."""

    def __init__(self, port_map: dict[str, tuple[str, str]] | None = None) -> None:
        # Maps device serial -> (hub_location, usb_port)
        self.port_map = port_map or {}

    def _require_mapping(self, serial: str) -> tuple[str, str]:
        clean = validate_serial(serial)
        if clean not in self.port_map:
            raise KeyError(f"No PPPS USB hub mapping configured for {clean}")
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

        proc = await asyncio.to_thread(_exec)
        return {
            "status": "ok" if proc.returncode == 0 else "error",
            "serial": serial,
            "location": location,
            "port": port,
            "delay_sec": clamped,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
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

        proc = await asyncio.to_thread(_exec)
        return {
            "status": "ok" if proc.returncode == 0 else "error",
            "serial": serial,
            "charging_cutoff_80": enabled,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
