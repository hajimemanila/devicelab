"""Tests for Phase 13 Batch 1: MCP ToolAnnotations coverage and classification."""

from __future__ import annotations

import pytest

from backend.core.runtime import create_fleet_runtime
from backend.mcp_server import TOOL_ANNOTATIONS, TOOL_TAGS, create_mcp_server


def test_tool_annotations_exact_coverage_and_counts() -> None:
    assert len(TOOL_TAGS) == 32
    assert set(TOOL_ANNOTATIONS.keys()) == set(TOOL_TAGS.keys())

    ro = [k for k, v in TOOL_ANNOTATIONS.items() if v.readOnlyHint is True]
    destructive = [k for k, v in TOOL_ANNOTATIONS.items() if v.destructiveHint is True]
    standard = [
        k
        for k, v in TOOL_ANNOTATIONS.items()
        if v.readOnlyHint is not True and v.destructiveHint is not True
    ]
    open_world = [k for k, v in TOOL_ANNOTATIONS.items() if v.openWorldHint is True]

    assert len(ro) == 13
    assert set(destructive) == {"hardware_vbus_cycle", "disarm_watcher", "dispatch_fleet_jobs"}
    assert len(standard) == 16
    assert set(open_world) == {"open_deep_link", "web_sync_and_inspect"}


@pytest.mark.asyncio
async def test_registered_mcp_tools_expose_annotations() -> None:
    runtime = create_fleet_runtime(driver_mode="mock")
    server = create_mcp_server(runtime.fleet, runtime.orchestrator, runtime.bundle_gen)
    tools = await server.list_tools()
    assert len(tools) == 32
    by_name = {t.name: t for t in tools}
    for name, expected in TOOL_ANNOTATIONS.items():
        actual = by_name[name].annotations
        assert actual is not None
        assert actual.readOnlyHint == expected.readOnlyHint
        assert actual.destructiveHint == expected.destructiveHint
        assert actual.openWorldHint == expected.openWorldHint
