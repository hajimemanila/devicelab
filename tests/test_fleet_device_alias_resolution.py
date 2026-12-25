"""Tests for deterministic Fleet device alias resolution, ambiguity candidates, and security."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from backend.automations import (
    AutomationContext,
    AutomationResult,
    AutomationRunner,
    BaseAutomation,
)
from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.errors import (
    DEFAULT_CANDIDATE_LIMIT,
    AmbiguousDeviceError,
    DeviceNotFoundError,
    ErrorCode,
)
from backend.core.fleet import Fleet
from backend.core.models import DeviceFormFactor, DeviceInfo
from backend.core.orchestrator import FleetOrchestrator
from backend.mcp_server import TOOL_TAGS, create_mcp_server
from tests.helpers import make_mcp_stack


class _ControllableDriver(MockFleetDriver):
    """MockFleetDriver allowing custom device lists and tracking list/action calls."""

    def __init__(self, devices: list[DeviceInfo]) -> None:
        super().__init__()
        self._custom_devices: list[DeviceInfo] = list(devices)
        self.list_calls = 0
        self.action_calls: list[tuple[str, str]] = []

    def set_devices(self, devices: list[DeviceInfo]) -> None:
        self._custom_devices = list(devices)

    async def list_devices(self) -> list[DeviceInfo]:
        self.list_calls += 1
        return [d.model_copy(deep=True) for d in self._custom_devices]

    async def get_device(self, serial: str) -> DeviceInfo:
        for dev in self._custom_devices:
            if dev.serial == serial:
                return dev.model_copy(deep=True)
        raise KeyError(f"Device not found: {serial}")

    async def open_app(self, serial: str, package_or_bundle_id: str) -> dict[str, Any]:
        self.action_calls.append(("open_app", serial))
        return {"ok": True, "serial": serial, "package": package_or_bundle_id, "status": "ok"}


def _dev(
    serial: str,
    name: str,
    *,
    platform: str = "android",
    os_name: str = "Android 15",
    product_type: str | None = None,
    aliases: list[str] | None = None,
    connection_type: Literal["usb", "wifi"] | None = "usb",
    form_factor: DeviceFormFactor = DeviceFormFactor.PHONE,
) -> DeviceInfo:
    return DeviceInfo(
        serial=serial,
        name=name,
        os=os_name,
        browser="Chrome" if platform == "android" else "Safari",
        viewport="412x915",
        width=412,
        height=915,
        form_factor=form_factor,
        platform=platform,
        product_type=product_type or name,
        aliases=aliases if aliases is not None else [name, form_factor.value, platform],
        connection_type=connection_type,
    )


@pytest.mark.asyncio
async def test_resolve_serial_precedence_and_no_fuzzy_matching() -> None:
    d1 = _dev(
        "abcd-1111",
        "Pixel 8 Pro",
        product_type="husky",
        aliases=["Pixel 8 Pro", "Google", "husky", "phone", "usb", "android"],
    )
    d2 = _dev(
        "abcd-2222",
        "iPhone 15 Pro",
        platform="ios",
        os_name="iOS 18.4",
        product_type="iPhone16,1",
        aliases=["iPhone 15 Pro", "iPhone16,1", "iPhone", "ios"],
    )
    d3 = _dev(
        "wxyz-9999",
        "abcd-1111",  # name collides with d1's exact serial to verify Tier 1 > Tier 2
        product_type="Galaxy S25",
        aliases=["Galaxy S25", "Samsung", "phone", "wifi", "android"],
        connection_type="wifi",
    )
    driver = _ControllableDriver([d1, d2, d3])
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=10.0)

    # Tier 1: exact serial wins over another device's name
    assert await fleet.resolve_serial("abcd-1111") == "abcd-1111"

    # Tier 2: case-insensitive exact match on name, aliases, product_type
    assert await fleet.resolve_serial("pixel 8 pro") == "abcd-1111"
    assert await fleet.resolve_serial("  GOOGLE ") == "abcd-1111"
    assert await fleet.resolve_serial("iphone16,1") == "abcd-2222"
    assert await fleet.resolve_serial("galaxy s25") == "wxyz-9999"
    assert await fleet.resolve_serial("wifi") == "wxyz-9999"

    # Tier 3: unique case-insensitive serial prefix (>= 4 chars)
    assert await fleet.resolve_serial("WXYZ") == "wxyz-9999"
    assert await fleet.resolve_serial("abcd-2") == "abcd-2222"

    # Prefix < 4 chars must NOT match
    with pytest.raises(DeviceNotFoundError) as exc_short:
        await fleet.resolve_serial("wxy")
    assert exc_short.value.error_code == ErrorCode.DEVICE_NOT_FOUND  # type: ignore[attr-defined]
    assert len(exc_short.value.device_candidates) == 3

    # Shared 4+ char prefix raises AmbiguousDeviceError with only matching candidates
    with pytest.raises(AmbiguousDeviceError) as exc_prefix:
        await fleet.resolve_serial("abcd")
    assert exc_prefix.value.error_code == ErrorCode.AMBIGUOUS_DEVICE  # type: ignore[attr-defined]
    assert [c["serial"] for c in exc_prefix.value.device_candidates] == ["abcd-1111", "abcd-2222"]

    # No fuzzy substring or edit-distance matching
    for fuzzy_query in ("Pixel 8", "Pixel 8 Pr", "iPhone 15", "Galaxy"):
        with pytest.raises(DeviceNotFoundError):
            await fleet.resolve_serial(fuzzy_query)


@pytest.mark.asyncio
async def test_resolve_serial_refreshes_warm_cache_once_on_miss() -> None:
    d1 = _dev("usb-dev-0001", "Pixel 8 Pro")
    d2 = _dev("usb-dev-0002", "Galaxy S25", aliases=["Galaxy S25", "Samsung", "android"])
    driver = _ControllableDriver([d1])
    fleet = Fleet(driver=driver, discovery_cache_ttl_sec=60.0)

    # Warm discovery cache with only d1
    initial = await fleet.list_devices()
    assert [d.serial for d in initial] == ["usb-dev-0001"]
    assert driver.list_calls == 1

    # Plug in d2 while warm cache is still valid
    driver.set_devices([d1, d2])

    # Miss on warm cache triggers exactly one force_refresh and resolves d2
    assert await fleet.resolve_serial("Galaxy S25") == "usb-dev-0002"
    assert driver.list_calls == 2

    # Subsequent lookup hits refreshed warm cache with zero extra scans
    assert await fleet.resolve_serial("Samsung") == "usb-dev-0002"
    assert driver.list_calls == 2

    # Unknown query triggers at most one force_refresh and returns current candidates
    with pytest.raises(DeviceNotFoundError) as exc_miss:
        await fleet.resolve_serial("Nonexistent Phone")
    assert driver.list_calls == 3
    assert [c["serial"] for c in exc_miss.value.device_candidates] == [
        "usb-dev-0001",
        "usb-dev-0002",
    ]


@pytest.mark.asyncio
async def test_resolve_serial_single_device_fallback_and_candidate_bounding() -> None:
    d1 = _dev("only-dev-0001", "Pixel 8 Pro")
    driver = _ControllableDriver([d1])
    fleet = Fleet(driver=driver)

    # allow_single_fallback=False rejects empty/None
    with pytest.raises(ValueError, match="^Invalid device serial$"):
        await fleet.resolve_serial("")
    with pytest.raises(ValueError, match="^Invalid device serial$"):
        await fleet.resolve_serial(None)

    # allow_single_fallback=True selects sole connected device
    assert await fleet.resolve_serial("", allow_single_fallback=True) == "only-dev-0001"
    assert await fleet.resolve_serial(None, allow_single_fallback=True) == "only-dev-0001"
    dev = await fleet.get_device("", allow_single_fallback=True)
    assert dev.serial == "only-dev-0001"

    # Zero connected devices -> DeviceNotFoundError
    driver.set_devices([])
    fleet.invalidate_discovery_cache()
    with pytest.raises(DeviceNotFoundError) as exc_empty:
        await fleet.resolve_serial("", allow_single_fallback=True)
    assert exc_empty.value.device_candidates == []

    # > DEFAULT_CANDIDATE_LIMIT devices -> AmbiguousDeviceError bounded to DEFAULT_CANDIDATE_LIMIT
    many = [_dev(f"dev-{i:04d}", f"Phone {i}") for i in range(DEFAULT_CANDIDATE_LIMIT + 5)]
    driver.set_devices(many)
    fleet.invalidate_discovery_cache()
    with pytest.raises(AmbiguousDeviceError) as exc_many:
        await fleet.resolve_serial("", allow_single_fallback=True)
    assert len(exc_many.value.device_candidates) == DEFAULT_CANDIDATE_LIMIT
    first = exc_many.value.device_candidates[0]
    for key in ("serial", "name", "platform", "connection_type", "aliases", "locked"):
        assert key in first


@pytest.mark.asyncio
async def test_resolve_serial_rejects_shell_metacharacters_and_never_reaches_adb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called_subprocesses: list[Any] = []

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        called_subprocesses.append((args, kwargs))
        raise AssertionError("Subprocess must never be invoked for invalid device queries")

    monkeypatch.setattr("backend.core.drivers.android_adb.subprocess.run", _forbid_subprocess)
    adb_driver = AndroidAdbDriver(adb_bin="adb")
    fleet = Fleet(driver=adb_driver)

    for malicious in (
        "../bad;rm",
        "mock-android-01;rm -rf /",
        "$(whoami)",
        "pixel|cat /etc/passwd",
        "a/b",
        "bad\nserial",
        "x" * 129,
    ):
        with pytest.raises(ValueError, match="^Invalid device serial$"):
            await fleet.resolve_serial(malicious)
        with pytest.raises(ValueError, match="^Invalid device serial$"):
            await fleet.get_device(malicious)
        with pytest.raises(ValueError, match="^Invalid device serial$"):
            async with fleet.session(malicious, "op"):
                pass

    assert called_subprocesses == []


@pytest.mark.asyncio
async def test_fleet_and_mcp_alias_resolution_and_structured_recovery_payloads(
    tmp_path: Path,
) -> None:
    driver, fleet, mcp = make_mcp_stack(tmp_path)
    assert len(TOOL_TAGS) == 32

    # 1. Single-device Fleet entry points resolve friendly name, alias, and 4+ char prefix
    dev = await fleet.get_device("Pixel 8 Pro")
    assert dev.serial == "mock-android-01"
    async with fleet.session("iPhone 15 Pro (Mock)", "voice_check") as sess:
        assert sess.serial == "mock-ios-01"
    assert await fleet.resolve_serials(["Pixel 8 Pro", "mock-ipad"]) == [
        "mock-android-01",
        "mock-ipad-01",
    ]

    # 2. MCP single-device tools resolve unique friendly name / alias / prefix
    _, shot = await mcp.call_tool(
        "get_screenshot", {"serial": "Pixel 8 Pro", "include_base64": False}
    )
    assert shot["serial"] == "mock-android-01"
    assert shot["mime_type"] == "image/png"

    _, tap = await mcp.call_tool(
        "tap_element", {"serial": "iPhone16,1", "text": "Pay Now"}
    )
    assert tap["status"] == "ok"

    _, opened = await mcp.call_tool(
        "open_app", {"serial": "mock-ipad", "package_or_bundle_id": "Settings"}
    )
    assert opened["ok"] is True

    # 3. Ambiguous query ("android" matches mock-android-01 and mock-android-02)
    action_calls = 0
    orig_open_app = driver.open_app

    async def _counting_open_app(serial: str, pkg: str) -> dict[str, Any]:
        nonlocal action_calls
        action_calls += 1
        return await orig_open_app(serial, pkg)

    driver.open_app = _counting_open_app  # type: ignore[method-assign]

    _, ambig = await mcp.call_tool(
        "open_app", {"serial": "android", "package_or_bundle_id": "Settings"}
    )
    assert ambig["ok"] is False
    assert ambig["error_code"] == ErrorCode.AMBIGUOUS_DEVICE
    assert ambig["retryable"] is True
    assert isinstance(ambig["recovery_hint"], str) and ambig["recovery_hint"].strip()
    assert [c["serial"] for c in ambig["device_candidates"]] == [
        "mock-android-01",
        "mock-android-02",
    ]
    assert action_calls == 0

    # 4. Unknown alias returns device_not_found with connected device_candidates
    _, missing = await mcp.call_tool("get_screenshot", {"serial": "My Missing Phone"})
    assert missing["ok"] is False
    assert missing["error_code"] == ErrorCode.DEVICE_NOT_FOUND
    assert missing["retryable"] is True
    assert isinstance(missing["recovery_hint"], str) and missing["recovery_hint"].strip()
    assert len(missing["device_candidates"]) == 4
    candidate = missing["device_candidates"][0]
    for key in ("serial", "name", "platform", "connection_type", "aliases", "locked"):
        assert key in candidate

    # 5. Shell injection rejected cleanly as invalid_argument
    _, injected = await mcp.call_tool("get_screenshot", {"serial": "../bad;rm"})
    assert injected["ok"] is False
    assert injected["error_code"] == ErrorCode.INVALID_ARGUMENT
    assert injected["retryable"] is False
    assert "Invalid device serial" in injected["error"]


class _AliasTestScript(BaseAutomation):
    id = "alias_test_script"
    name = "Alias Test Script"
    description = "Emits an event for the resolved canonical serial."
    default_interval_sec = 60.0

    async def run(self, ctx: AutomationContext) -> AutomationResult:
        return AutomationResult(
            last_action=f"ran:{ctx.serial}",
            emit_event=True,
            event_type="action_executed",
            event_summary=f"Executed on {ctx.serial}",
        )


def _make_automation_mcp_stack(
    tmp_path: Path,
    *,
    driver: MockFleetDriver | None = None,
) -> tuple[MockFleetDriver, Fleet, FleetOrchestrator, AutomationRunner, Any, Path]:
    drv = driver or MockFleetDriver(simulated_delay_sec=0.0)
    fleet = Fleet(driver=drv, power_driver=drv)
    orchestrator = FleetOrchestrator(fleet)
    state_path = tmp_path / "automations_state.json"
    runner = AutomationRunner(
        runtime=SimpleNamespace(fleet=fleet),
        preview_cache={},
        preview_cache_ttl_fn=lambda _s: 1.0,
        is_ios_fn=lambda s: "ios" in s or "ipad" in s,
        scripts=[_AliasTestScript()],
        state_path=state_path,
    )
    mcp = create_mcp_server(
        fleet,
        orchestrator,
        AuditBundleGenerator(output_root=tmp_path),
        automation_runner=runner,
    )
    return drv, fleet, orchestrator, runner, mcp, state_path


@pytest.mark.asyncio
async def test_dispatch_fleet_jobs_resolves_aliases_and_rejects_collisions_and_unknowns(
    tmp_path: Path,
) -> None:
    _, _, orchestrator, _, mcp, _ = _make_automation_mcp_stack(tmp_path)

    # 1. Friendly name and 4+ char prefix dispatch to canonical serials
    _, dispatched = await mcp.call_tool(
        "dispatch_fleet_jobs",
        {
            "instruction": "Run checkout verification",
            "assignments": {
                "Pixel 8 Pro": "Verify Android checkout",
                "mock-ios": "Verify iOS checkout",
            },
        },
    )
    jobs = dispatched["result"]
    assert len(jobs) == 2
    assert [j["serial"] for j in jobs] == ["mock-android-01", "mock-ios-01"]
    for serial in ("mock-android-01", "mock-ios-01"):
        await orchestrator.cancel(serial)

    jobs_before = {j.serial: j.job_id for j in orchestrator.list_jobs()}

    # 2. Colliding keys resolve to the same canonical serial -> invalid_argument, zero new jobs
    _, collision_raw = await mcp.call_tool(
        "dispatch_fleet_jobs",
        {
            "instruction": "Collide",
            "assignments": {
                "Pixel 8 Pro": "Task A",
                "mock-android-01": "Task B",
            },
        },
    )
    collision = collision_raw["result"]
    assert collision["ok"] is False
    assert collision["error_code"] == ErrorCode.INVALID_ARGUMENT
    assert "mock-android-01" in collision["error"]
    assert {j.serial: j.job_id for j in orchestrator.list_jobs()} == jobs_before

    # 3. Ambiguous alias -> ambiguous_device with matching device_candidates, zero new jobs
    _, ambig_raw = await mcp.call_tool(
        "dispatch_fleet_jobs",
        {
            "instruction": "Ambiguous",
            "assignments": {"android": "Check Android"},
        },
    )
    ambig = ambig_raw["result"]
    assert ambig["ok"] is False
    assert ambig["error_code"] == ErrorCode.AMBIGUOUS_DEVICE
    assert [c["serial"] for c in ambig["device_candidates"]] == [
        "mock-android-01",
        "mock-android-02",
    ]
    assert {j.serial: j.job_id for j in orchestrator.list_jobs()} == jobs_before

    # 4. Unknown targets (including multi-item assignment with one valid and one unknown)
    for bad_assignments in (
        {"pixel-8-pro": "Check"},
        {"My Missing Phone": "Check"},
        {"Pixel 8 Pro": "Valid", "pixel-8-pro": "Unknown"},
    ):
        _, missing_raw = await mcp.call_tool(
            "dispatch_fleet_jobs",
            {"instruction": "Missing", "assignments": bad_assignments},
        )
        missing = missing_raw["result"]
        assert missing["ok"] is False
        assert missing["error_code"] == ErrorCode.DEVICE_NOT_FOUND
        assert len(missing["device_candidates"]) == 4
        assert {j.serial: j.job_id for j in orchestrator.list_jobs()} == jobs_before

    # 5. Shell-injection key rejected cleanly as invalid_argument
    _, injected_raw = await mcp.call_tool(
        "dispatch_fleet_jobs",
        {"instruction": "Inject", "assignments": {"../bad;rm": "Check"}},
    )
    injected = injected_raw["result"]
    assert injected["ok"] is False
    assert injected["error_code"] == ErrorCode.INVALID_ARGUMENT
    assert "Invalid device serial" in injected["error"]
    assert {j.serial: j.job_id for j in orchestrator.list_jobs()} == jobs_before


@pytest.mark.asyncio
async def test_automation_tools_resolve_aliases_and_persist_only_canonical_state(
    tmp_path: Path,
) -> None:
    _, _, _, runner, mcp, state_path = _make_automation_mcp_stack(tmp_path)

    # 1. set_automation_enabled resolves friendly name and writes canonical key
    _, enabled_res = await mcp.call_tool(
        "set_automation_enabled",
        {"serial": "Pixel 8 Pro", "script_id": "alias_test_script", "enabled": True},
    )
    assert enabled_res["ok"] is True
    assert enabled_res["serial"] == "mock-android-01"

    # 2. run_automation_once resolves 4+ char prefix and writes canonical event
    _, run_res = await mcp.call_tool(
        "run_automation_once",
        {"serial": "mock-ios", "script_id": "alias_test_script"},
    )
    assert run_res["ok"] is True
    assert run_res["serial"] == "mock-ios-01"

    # 3. arm_watcher resolves aliases and deduplicates canonical serials preserving order
    _, armed = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["Pixel 8 Pro", "mock-android-01", "mock-ios"],
            "trigger": {"type": "ui_element", "contains_any": ["Pay"]},
        },
    )
    assert armed["ok"] is True
    assert armed["watcher"]["serials"] == ["mock-android-01", "mock-ios-01"]

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert list(persisted["enabled"].keys()) == ["mock-android-01"]
    watcher_id = armed["watcher"]["watcher_id"]
    assert persisted["watchers"][watcher_id]["serials"] == ["mock-android-01", "mock-ios-01"]

    # 4. poll_automation_events resolves alias filter
    _, polled = await mcp.call_tool(
        "poll_automation_events",
        {"serials": ["mock-ios"], "since_seq": 0},
    )
    assert polled["ok"] is True
    assert len(polled["events"]) == 1
    assert polled["events"][0]["serial"] == "mock-ios-01"

    # 5. disarm_watcher resolves friendly name
    _, disarmed = await mcp.call_tool("disarm_watcher", {"serial": "Pixel 8 Pro"})
    assert disarmed["ok"] is True
    assert disarmed["detached"] == [armed["watcher"]["watcher_id"]]
    assert disarmed["removed"] == []

    # Snapshot state and event seq before error-path assertions (must remain untouched)
    state_before_errors = state_path.read_text(encoding="utf-8")
    seq_before_errors = runner._event_store.latest_seq()

    # 6. Ambiguous, unknown, and shell-injection queries across all 5 automation tools
    def _tool_cases(target: str) -> list[tuple[str, dict[str, Any]]]:
        return [
            (
                "set_automation_enabled",
                {"serial": target, "script_id": "alias_test_script", "enabled": True},
            ),
            (
                "run_automation_once",
                {"serial": target, "script_id": "alias_test_script"},
            ),
            (
                "arm_watcher",
                {
                    "serials": [target],
                    "trigger": {"type": "ui_element", "contains_any": ["Pay"]},
                },
            ),
            ("disarm_watcher", {"serial": target}),
            ("poll_automation_events", {"serials": [target], "since_seq": 0}),
        ]

    for tool_name, args in _tool_cases("android"):
        _, res = await mcp.call_tool(tool_name, args)
        assert res["ok"] is False, tool_name
        assert res["error_code"] == ErrorCode.AMBIGUOUS_DEVICE, tool_name
        assert [c["serial"] for c in res["device_candidates"]] == [
            "mock-android-01",
            "mock-android-02",
        ]

    for unknown_target in ("pixel-8-pro", "My Missing Phone"):
        for tool_name, args in _tool_cases(unknown_target):
            _, res = await mcp.call_tool(tool_name, args)
            assert res["ok"] is False, (tool_name, unknown_target)
            assert res["error_code"] == ErrorCode.DEVICE_NOT_FOUND, (tool_name, unknown_target)
            assert len(res["device_candidates"]) == 4

    for tool_name, args in _tool_cases("../bad;rm"):
        _, res = await mcp.call_tool(tool_name, args)
        assert res["ok"] is False, tool_name
        assert res["error_code"] == ErrorCode.INVALID_ARGUMENT, tool_name
        assert "Invalid device serial" in res["error"]

    # Multi-item arm_watcher must not pass through an unresolved serial
    _, bad_multi_arm = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["Pixel 8 Pro", "pixel-8-pro"],
            "trigger": {"type": "ui_element", "contains_any": ["Pay"]},
        },
    )
    assert bad_multi_arm["ok"] is False
    assert bad_multi_arm["error_code"] == ErrorCode.DEVICE_NOT_FOUND

    assert state_path.read_text(encoding="utf-8") == state_before_errors
    assert runner._event_store.latest_seq() == seq_before_errors


@pytest.mark.asyncio
async def test_disarm_watcher_and_poll_events_offline_canonical_fallback(
    tmp_path: Path,
) -> None:
    d_offline = _dev(
        "offline-dev-01",
        "Pixel 8 Pro",
        aliases=["Pixel 8 Pro", "Google", "android"],
    )
    d_online = _dev(
        "online-dev-02",
        "iPhone 15 Pro",
        platform="ios",
        os_name="iOS 18.4",
        aliases=["iPhone 15 Pro", "iPhone", "ios"],
    )
    driver = _ControllableDriver([d_offline, d_online])
    _, fleet, _, _, mcp, _ = _make_automation_mcp_stack(tmp_path, driver=driver)

    # Arm watcher and generate an event while offline-dev-01 is still connected
    _, armed = await mcp.call_tool(
        "arm_watcher",
        {
            "serials": ["Pixel 8 Pro"],
            "trigger": {"type": "ui_element", "contains_any": ["Pay"]},
        },
    )
    assert armed["ok"] is True
    assert armed["watcher"]["serials"] == ["offline-dev-01"]

    _, ran = await mcp.call_tool(
        "run_automation_once",
        {"serial": "Pixel 8 Pro", "script_id": "alias_test_script"},
    )
    assert ran["ok"] is True
    assert ran["serial"] == "offline-dev-01"

    # Disconnect offline-dev-01 so live discovery only returns online-dev-02
    driver.set_devices([d_online])
    fleet.invalidate_discovery_cache()

    # Historical event polling succeeds for disconnected canonical serial with stored events
    _, polled = await mcp.call_tool(
        "poll_automation_events",
        {"serials": ["offline-dev-01"], "since_seq": 0},
    )
    assert polled["ok"] is True
    assert len(polled["events"]) == 1
    assert polled["events"][0]["serial"] == "offline-dev-01"

    # Offline cleanup succeeds for disconnected canonical serial with armed watcher
    _, disarmed = await mcp.call_tool("disarm_watcher", {"serial": "offline-dev-01"})
    assert disarmed["ok"] is True
    assert disarmed["removed"] == [armed["watcher"]["watcher_id"]]

    # Unknown disconnected serials with no watcher or events still fail with device_not_found
    for tool_name, args in (
        ("disarm_watcher", {"serial": "ghost-dev-99"}),
        ("poll_automation_events", {"serials": ["ghost-dev-99"], "since_seq": 0}),
        ("disarm_watcher", {"serial": "Pixel 8 Pro"}),
        ("poll_automation_events", {"serials": ["Pixel 8 Pro"], "since_seq": 0}),
    ):
        _, res = await mcp.call_tool(tool_name, args)
        assert res["ok"] is False, (tool_name, args)
        assert res["error_code"] == ErrorCode.DEVICE_NOT_FOUND
        assert [c["serial"] for c in res["device_candidates"]] == ["online-dev-02"]


@pytest.mark.asyncio
async def test_six_fleet_and_automation_tool_descriptions_document_aliases(
    tmp_path: Path,
) -> None:
    _, _, _, _, mcp, _ = _make_automation_mcp_stack(tmp_path)
    assert len(TOOL_TAGS) == 32
    tools_by_name = {tool.name: tool for tool in await mcp.list_tools()}

    expected_params = {
        "dispatch_fleet_jobs": "assignments",
        "set_automation_enabled": "serial",
        "run_automation_once": "serial",
        "arm_watcher": "serials",
        "disarm_watcher": "serial",
        "poll_automation_events": "serials",
    }
    for tool_name, param_name in expected_params.items():
        desc = tools_by_name[tool_name].inputSchema["properties"][param_name]["description"].lower()
        assert "canonical serial" in desc, (tool_name, desc)
        assert "friendly name" in desc, (tool_name, desc)
        assert "alias" in desc, (tool_name, desc)
        assert "4+ character" in desc, (tool_name, desc)
