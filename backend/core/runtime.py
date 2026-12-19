"""Shared runtime wiring for API and MCP servers."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from backend.core.audit_bundle import (
    DEFAULT_MAX_AUDIT_BUNDLES,
    DEFAULT_MAX_AUDIT_BYTES,
    AuditBundleGenerator,
)
from backend.core.drivers.android_adb import AndroidAdbDriver, parse_adb_wifi_targets
from backend.core.drivers.base import DeviceDriver, PowerDriver
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.drivers.uhubctl_power import UhubctlPowerDriver
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator
from backend.wda_proxy import WdaProxyRegistry


@dataclass
class FleetRuntime:
    driver_mode: str
    fleet: Fleet
    orchestrator: FleetOrchestrator
    bundle_gen: AuditBundleGenerator
    wda_registry: WdaProxyRegistry = field(default_factory=WdaProxyRegistry)


DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent / "audit_output"


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def create_fleet_runtime(
    driver_mode: str | None = None,
    output_dir: Path | str | None = None,
    wda_registry: WdaProxyRegistry | None = None,
) -> FleetRuntime:
    """Instantiate driver, Fleet, FleetOrchestrator, and AuditBundleGenerator."""
    resolved_output = output_dir or os.environ.get("DEVICELAB_OUTPUT_DIR") or DEFAULT_OUTPUT_DIR
    max_bundles = _parse_positive_int_env("DEVICELAB_MAX_AUDIT_BUNDLES", DEFAULT_MAX_AUDIT_BUNDLES)
    max_bytes = _parse_positive_int_env("DEVICELAB_MAX_AUDIT_BYTES", DEFAULT_MAX_AUDIT_BYTES)
    mode = (driver_mode or os.environ.get("DEVICELAB_DRIVER", "mock")).strip().lower()
    reg = wda_registry or WdaProxyRegistry()
    power_driver: PowerDriver | None = None
    driver: DeviceDriver
    if mode == "android":
        driver = AndroidAdbDriver()
        power_driver = UhubctlPowerDriver()
    elif mode == "ios":
        driver = IosWebKitDriver(wda_registry=reg)
        power_driver = UhubctlPowerDriver()
    elif mode == "hybrid":
        driver = CompositeDeviceDriver(
            [AndroidAdbDriver(), IosWebKitDriver(wda_registry=reg)]
        )
        power_driver = UhubctlPowerDriver()
    else:
        mock = MockFleetDriver()
        driver = mock
        power_driver = mock
        mode = "mock"

    fleet = Fleet(driver=driver, power_driver=power_driver)
    orchestrator = FleetOrchestrator(fleet=fleet)
    bundle_gen = AuditBundleGenerator(
        output_root=resolved_output,
        max_bundles=max_bundles,
        max_total_bytes=max_bytes,
    )
    return FleetRuntime(
        driver_mode=mode,
        fleet=fleet,
        orchestrator=orchestrator,
        bundle_gen=bundle_gen,
        wda_registry=reg,
    )


async def autoconnect_wifi_adb_targets(runtime: FleetRuntime) -> list[str]:
    """Best-effort startup auto-connect for DEVICELAB_ADB_WIFI_TARGETS.

    No-op when DEVICELAB_ADB_WIFI_TARGETS is unset or no AndroidAdbDriver is active.
    Broadcasts `devices_changed` only when at least one new target connects.
    """
    if not parse_adb_wifi_targets():
        return []
    driver = runtime.fleet.driver
    candidates: list[AndroidAdbDriver] = []
    if isinstance(driver, AndroidAdbDriver):
        candidates.append(driver)
    elif isinstance(driver, CompositeDeviceDriver):
        candidates.extend(d for d in driver.drivers if isinstance(d, AndroidAdbDriver))
    if not candidates:
        return []
    connected: list[str] = []
    for android_driver in candidates:
        connected.extend(await android_driver.ensure_wifi_targets_connected())
    if connected:
        await runtime.fleet.broadcast(
            "devices_changed",
            {"reason": "adb_wifi_autoconnect", "serials": connected},
        )
    return connected
