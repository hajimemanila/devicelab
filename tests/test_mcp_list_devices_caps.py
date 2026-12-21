"""Tests verifying standalone MCP list_devices enriches iOS WDA capabilities consistently."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator
from backend.mcp_server import create_mcp_server
from backend.wda_proxy import WDA_IOS_CAPABILITIES


async def _call_list_devices(mcp: Any) -> list[dict[str, Any]]:
    content, structured = await mcp.call_tool("list_devices", {})
    if isinstance(structured, dict) and "result" in structured:
        return list(structured["result"])
    return json.loads(content[0].text)


async def test_mcp_list_devices_enriches_ios_only_when_wda_routing_enabled(tmp_path: Path) -> None:
    fleet = Fleet(MockFleetDriver())
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(tmp_path / "bundles")

    base_devs = {d.serial: list(d.capabilities) for d in await fleet.list_devices()}
    mcp_on = create_mcp_server(fleet, orchestrator, bundle_gen, wda_ios_routing=True)
    devs_on = await _call_list_devices(mcp_on)
    by_serial_on = {d["serial"]: d for d in devs_on}

    ios_caps = by_serial_on["mock-ios-01"]["capabilities"]
    for cap in WDA_IOS_CAPABILITIES:
        assert cap in ios_caps

    assert by_serial_on["mock-android-01"]["capabilities"] == base_devs["mock-android-01"]


async def test_mcp_list_devices_does_not_add_wda_caps_when_disabled(tmp_path: Path) -> None:
    fleet = Fleet(MockFleetDriver())
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(tmp_path / "bundles")

    base_devs = {d.serial: list(d.capabilities) for d in await fleet.list_devices()}
    mcp_off = create_mcp_server(fleet, orchestrator, bundle_gen, wda_ios_routing=False)
    devs_off = await _call_list_devices(mcp_off)
    for d in devs_off:
        assert d["capabilities"] == base_devs[d["serial"]]
