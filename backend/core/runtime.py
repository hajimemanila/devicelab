"""Shared runtime wiring for API and MCP servers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.base import DeviceDriver, PowerDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.drivers.uhubctl_power import UhubctlPowerDriver
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator


@dataclass
class FleetRuntime:
    driver_mode: str
    fleet: Fleet
    orchestrator: FleetOrchestrator
    bundle_gen: AuditBundleGenerator


DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent / "audit_output"


def create_fleet_runtime(
    driver_mode: str | None = None,
    output_dir: Path | str | None = None,
) -> FleetRuntime:
    """Instantiate driver, Fleet, FleetOrchestrator, and AuditBundleGenerator."""
    resolved_output = output_dir or os.environ.get("DEVICELAB_OUTPUT_DIR") or DEFAULT_OUTPUT_DIR
    mode = (driver_mode or os.environ.get("DEVICELAB_DRIVER", "mock")).strip().lower()
    power_driver: PowerDriver | None = None
    driver: DeviceDriver
    if mode == "android":
        driver = AndroidAdbDriver()
        power_driver = UhubctlPowerDriver()
    elif mode == "ios":
        driver = IosWebKitDriver()
        power_driver = UhubctlPowerDriver()
    else:
        mock = MockFleetDriver()
        driver = mock
        power_driver = mock
        mode = "mock"

    fleet = Fleet(driver=driver, power_driver=power_driver)
    orchestrator = FleetOrchestrator(fleet=fleet)
    bundle_gen = AuditBundleGenerator(output_root=resolved_output)
    return FleetRuntime(
        driver_mode=mode,
        fleet=fleet,
        orchestrator=orchestrator,
        bundle_gen=bundle_gen,
    )
