"""Tests for Phase 7 Batch 3: MCP watcher/event tools and Active/Passive E2E sync."""

from __future__ import annotations

import asyncio
import os
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import backend.mcp_server as mcp_server_module
from backend.automations import AutomationRunner
from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator

SEP_3415_KEYS = {
    "events",
    "cursor",
    "latest_seq",
    "truncated",
    "has_more",
    "next_poll_ms",
    "timed_out",
}


def _make_pair_stack(
    tmp_path: Path,
) -> tuple[Fleet, FleetOrchestrator, AuditBundleGenerator, AutomationRunner, AutomationRunner]:
    driver = MockFleetDriver()
    fleet = Fleet(driver)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(tmp_path / "bundles")
    runtime = SimpleNamespace(fleet=fleet, orchestrator=orchestrator, bundle_gen=bundle_gen)
    state_path = tmp_path / "automations_state.json"

    active_runner = AutomationRunner(
        runtime=runtime,
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.0,
        is_ios_fn=lambda _dev: False,
        state_path=state_path,
        scripts=[],
    )
    passive_runner = AutomationRunner(
        runtime=runtime,
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.0,
        is_ios_fn=lambda _dev: False,
        state_path=state_path,
        scripts=[],
    )
    return fleet, orchestrator, bundle_gen, active_runner, passive_runner


# 1. Tag separation & tool count contract
async def test_mcp_tool_tags_and_automation_isolation(tmp_path: Path) -> None:
    tags = mcp_server_module.TOOL_TAGS
    assert len(tags) == 30
    assert len(set(tags.values())) == 8
    auto_tag_tools = {name for name, tag in tags.items() if tag == "automation"}
    assert auto_tag_tools == {
        "list_automations",
        "set_automation_enabled",
        "run_automation_once",
        "arm_watcher",
        "disarm_watcher",
        "poll_automation_events",
    }

    fleet, orchestrator, bundle_gen, _, passive = _make_pair_stack(tmp_path)
    mcp_qa_fleet = mcp_server_module.create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"qa", "fleet"},
        automation_runner=passive,
    )
    qa_fleet_names = {t.name for t in await mcp_qa_fleet.list_tools()}
    assert qa_fleet_names.isdisjoint(
        {"arm_watcher", "disarm_watcher", "poll_automation_events"}
    )

    mcp_auto = mcp_server_module.create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"automation"},
        automation_runner=passive,
    )
    auto_names = {t.name for t in await mcp_auto.list_tools()}
    assert auto_names == {"list_devices"} | auto_tag_tools


# 2. Active / Passive cross-instance E2E flow
async def test_cross_instance_arm_fire_and_poll_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet, orchestrator, bundle_gen, active, passive = _make_pair_stack(tmp_path)
    assert passive._task is None  # Passive runner never calls .start()

    taps: list[tuple[str, float, float]] = []

    async def _fake_tap_norm(target: str, x: float, y: float) -> dict[str, Any]:
        taps.append((target, x, y))
        return {"ok": True}

    monkeypatch.setattr(active, "_tap_norm", _fake_tap_norm)

    mcp = mcp_server_module.create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"automation"},
        automation_runner=passive,
    )

    _, armed = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["mock-android-01"],
            "name": "pay-e2e",
            "trigger": {"type": "ui_element", "contains_any": ["Pay Now"]},
            "action": {"type": "tap_matched"},
            "one_shot": True,
        },
    )
    assert armed["ok"] is True
    wid = armed["watcher"]["watcher_id"]

    _, listed_before = await mcp.call_tool("list_automations", {})
    assert listed_before["ok"] is True
    assert listed_before["active_watcher_count"] == 1
    assert listed_before["watchers"][0]["watcher_id"] == wid

    # Ensure distinct mtime_ns for os.stat() hot-reload across runners
    state_file = tmp_path / "automations_state.json"
    st = os.stat(state_file)
    os.utime(state_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    executed = await active.run_due_once()
    assert executed == 1
    assert len(taps) == 1
    assert taps[0][0] == "mock-android-01"

    _, polled = await mcp.call_tool("poll_automation_events", {"since_seq": 0})
    assert polled["ok"] is True
    assert SEP_3415_KEYS.issubset(polled.keys())
    assert len(polled["events"]) == 1
    ev = polled["events"][0]
    assert ev["source_id"] == wid
    assert ev["source_kind"] == "watcher"
    assert ev["event_type"] == "action_executed"
    assert polled["timed_out"] is False

    _, listed_after = await mcp.call_tool("list_automations", {})
    assert listed_after["active_watcher_count"] == 0
    assert listed_after["watchers"] == []


# 3. Async race wait on poll_automation_events
async def test_poll_automation_events_wakes_before_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet, orchestrator, bundle_gen, active, passive = _make_pair_stack(tmp_path)

    async def _fake_tap_norm(target: str, x: float, y: float) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setattr(active, "_tap_norm", _fake_tap_norm)
    mcp = mcp_server_module.create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"automation"},
        automation_runner=passive,
    )

    _, armed = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["mock-android-01"],
            "trigger": {"type": "ui_element", "contains_any": ["Pay Now"]},
            "action": {"type": "tap_matched"},
            "one_shot": True,
        },
    )
    assert armed["ok"] is True

    state_file = tmp_path / "automations_state.json"
    st = os.stat(state_file)
    os.utime(state_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    async def _trigger_soon() -> None:
        await asyncio.sleep(0.1)
        await active.run_due_once()

    fire_task = asyncio.create_task(_trigger_soon())
    _, polled = await mcp.call_tool(
        "poll_automation_events",
        {"since_seq": 0, "wait_timeout_sec": 2.0},
    )
    await fire_task

    assert polled["ok"] is True
    assert polled["timed_out"] is False
    assert len(polled["events"]) == 1
    assert polled["events"][0]["source_id"] == armed["watcher"]["watcher_id"]


# 4. disarm_watcher & error handling (including automation_runner=None)
async def test_disarm_watcher_and_error_handling(tmp_path: Path) -> None:
    fleet, orchestrator, bundle_gen, _, passive = _make_pair_stack(tmp_path)

    # None runner fallback
    mcp_none = mcp_server_module.create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"automation"},
        automation_runner=None,
    )
    for name, args in [
        (
            "arm_watcher",
            {
                "serials": ["mock-android-01"],
                "trigger": {"type": "ui_element", "contains_any": ["Pay"]},
            },
        ),
        ("disarm_watcher", {"watcher_id": "w_missing"}),
        ("poll_automation_events", {"since_seq": 0}),
    ]:
        _, res = await mcp_none.call_tool(name, args)
        assert res["ok"] is False
        assert "not configured" in res["error"]

    mcp = mcp_server_module.create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"automation"},
        automation_runner=passive,
    )

    # ReDoS pattern rejected cleanly as {"ok": False, "error": ...}
    _, bad_regex = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["mock-android-01"],
            "trigger": {"type": "ui_element", "regex": "(a+)+$"},
        },
    )
    assert bad_regex["ok"] is False
    assert bad_regex["error"]

    # Invalid serial on disarm & poll rejected cleanly
    _, bad_disarm = await mcp.call_tool("disarm_watcher", {"serial": "bad;serial"})
    assert bad_disarm["ok"] is False
    _, bad_poll = await mcp.call_tool(
        "poll_automation_events", {"serials": ["bad;serial"]}
    )
    assert bad_poll["ok"] is False

    # Disarm by watcher_id and by serial
    _, w1 = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["mock-android-01"],
            "trigger": {"type": "ui_element", "contains_any": ["Pay"]},
        },
    )
    _, d1 = await mcp.call_tool("disarm_watcher", {"watcher_id": w1["watcher"]["watcher_id"]})
    assert d1["ok"] is True
    assert d1["count"] == 1

    _, w2 = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["mock-android-01", "mock-android-02"],
            "trigger": {"type": "ui_element", "contains_any": ["Pay"]},
        },
    )
    _, d2 = await mcp.call_tool("disarm_watcher", {"serial": "mock-android-01"})
    assert d2["ok"] is True
    assert d2["detached"] == [w2["watcher"]["watcher_id"]]
    assert d2["removed"] == []

    _, d3 = await mcp.call_tool("disarm_watcher", {"serial": "mock-android-02"})
    assert d3["ok"] is True
    assert d3["removed"] == [w2["watcher"]["watcher_id"]]


# 5. main() honors DEVICELAB_AUTOMATION_STATE_PATH and stays passive
def test_mcp_main_honors_env_state_path_and_stays_passive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_state = tmp_path / "custom" / "shared_state.json"
    monkeypatch.setenv("DEVICELAB_AUTOMATION_STATE_PATH", str(custom_state))
    captured: dict[str, Any] = {}

    class _FakeServer:
        def run(self, *, transport: str) -> None:
            captured["transport"] = transport

    def _fake_create_mcp_server(
        fleet: Any,
        orchestrator: Any,
        bundle_gen: Any,
        *,
        include_tags: set[str] | None = None,
        host: str = "127.0.0.1",
        port: int = 8802,
        automation_runner: Any | None = None,
    ) -> _FakeServer:
        captured["runner"] = automation_runner
        return _FakeServer()

    monkeypatch.setattr(mcp_server_module, "create_mcp_server", _fake_create_mcp_server)
    mcp_server_module.main(["--driver", "mock", "--transport", "stdio"])

    runner = captured["runner"]
    assert runner._state_path == custom_state
    assert runner._task is None
