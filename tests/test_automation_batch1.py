"""Tests for Phase 7 Batch 1: event store, non-interference, parallelism, hot-reload."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

from backend.automations import (
    AutomationContext,
    AutomationResult,
    AutomationRunner,
    BaseAutomation,
)
from backend.automations.event_store import (
    AutomationEventStore,
    sanitize_event_details,
    sanitize_event_text,
)
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceStatus
from tests.conftest import MockApiClient


class _CountingScript(BaseAutomation):
    id = "counting_watch"
    name = "Counting Watch"
    description = "Counts invocations"
    interval_sec = 30.0

    def __init__(self, *, emit_event: bool = False, fail_serials: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self._emit_event = emit_event
        self._fail_serials = fail_serials or set()

    async def run(self, ctx: AutomationContext) -> AutomationResult:
        self.calls.append(ctx.serial)
        if ctx.serial in self._fail_serials:
            raise RuntimeError(f"boom on {ctx.serial}")
        return AutomationResult(
            metric_text=f"count={len(self.calls)}",
            last_action="acted" if self._emit_event else None,
            emit_event=self._emit_event,
            event_type="triggered" if self._emit_event else None,
            event_summary=f"event on {ctx.serial}" if self._emit_event else None,
            state={"n": len(self.calls)},
        )


def _make_runner(
    tmp_path: Path,
    scripts: list[BaseAutomation],
    *,
    human_cooldown_sec: float = 30.0,
    max_concurrency: int = 4,
) -> tuple[Fleet, AutomationRunner]:
    fleet = Fleet(MockFleetDriver())
    runtime = SimpleNamespace(fleet=fleet)
    runner = AutomationRunner(
        runtime=runtime,
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.0,
        is_ios_fn=lambda _dev: False,
        state_path=tmp_path / "automations_state.json",
        scripts=scripts,
        human_cooldown_sec=human_cooldown_sec,
        max_concurrency=max_concurrency,
    )
    return fleet, runner


# 1. Non-interference scheduling
async def test_run_due_once_skips_locked_hitl_and_human_active(tmp_path: Path) -> None:
    script = _CountingScript(emit_event=True)
    fleet, runner = _make_runner(tmp_path, [script], human_cooldown_sec=30.0)
    devices = await fleet.list_devices()
    s_locked, s_hitl, s_human, s_ok = [d.serial for d in devices[:4]]

    for serial in (s_locked, s_hitl, s_human, s_ok):
        runner.set_enabled(serial, script.id, True)

    fleet.mark_status(s_hitl, DeviceStatus.HITL_REQUIRED)
    fleet.record_human_interaction(s_human)

    async with fleet.session(s_locked, "manual_test"):
        executed = await runner.run_due_once(now=1000.0)

    assert executed == 1
    assert script.calls == [s_ok]

    snap = runner.snapshot()
    assert snap["skip_by_serial"][s_locked]["reason"] == "skipped_locked"
    assert snap["skip_by_serial"][s_hitl]["reason"] == "skipped_hitl"
    assert snap["skip_by_serial"][s_human]["reason"] == "skipped_human_active"
    assert snap["latest_event_seq"] == 1

    # Explicit single-device run bypasses non-interference skip.
    explicit_res = await runner.run_script_for_device(s_hitl, script.id, now=1001.0)
    assert explicit_res["last_action"] == "acted"
    assert s_hitl in script.calls


# 2. Parallel execution & error isolation
async def test_run_due_once_parallel_and_isolates_errors(tmp_path: Path) -> None:
    fleet = Fleet(MockFleetDriver())
    runtime = SimpleNamespace(fleet=fleet)
    devices = await fleet.list_devices()
    s_a, s_b = devices[0].serial, devices[1].serial

    both_started = asyncio.Event()
    started: set[str] = set()
    completed: list[str] = []

    class _BarrierScript(BaseAutomation):
        id = "barrier_watch"
        name = "Barrier Watch"
        description = "Verifies parallel execution across serials"
        interval_sec = 30.0

        async def run(self, ctx: AutomationContext) -> AutomationResult:
            started.add(ctx.serial)
            if {s_a, s_b}.issubset(started):
                both_started.set()
            # Would hang if serial execution were used.
            await asyncio.wait_for(both_started.wait(), timeout=2.0)
            if ctx.serial == s_a:
                raise RuntimeError("simulated device failure")
            completed.append(ctx.serial)
            return AutomationResult(
                metric_text="ok",
                emit_event=True,
                event_type="triggered",
                event_summary="second device finished",
            )

    runner = AutomationRunner(
        runtime=runtime,
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.0,
        is_ios_fn=lambda _dev: False,
        state_path=tmp_path / "automations_state.json",
        scripts=[_BarrierScript()],
        max_concurrency=4,
    )
    runner.set_enabled(s_a, "barrier_watch", True)
    runner.set_enabled(s_b, "barrier_watch", True)

    executed = await runner.run_due_once(now=2000.0)
    assert executed == 2
    assert completed == [s_b]

    polled = await runner.poll_events(since_seq=0, limit=10)
    types_by_serial = {ev["serial"]: ev["event_type"] for ev in polled["events"]}
    assert types_by_serial[s_a] == "error"
    assert types_by_serial[s_b] == "triggered"


# 3. Cross-process SQLite WAL event store
async def test_sqlite_wal_event_store_cross_instance_poll_and_truncation(tmp_path: Path) -> None:
    db_path = tmp_path / "automations_events.db"
    writer = AutomationEventStore(db_path, max_events=3)
    reader = AutomationEventStore(db_path, max_events=3)

    # Start waiting before writer appends.
    async def _delayed_write() -> None:
        await asyncio.sleep(0.05)
        writer.append(
            serial="mock-android-01",
            source_id="watch_a",
            source_kind="watcher",
            event_type="triggered",
            summary="hello wal",
        )

    write_task = asyncio.create_task(_delayed_write())
    polled = await reader.poll(since_seq=0, limit=10, wait_timeout_sec=2.0)
    await write_task

    assert polled["timed_out"] is False
    assert len(polled["events"]) == 1
    assert polled["events"][0]["event_id"] == "evt_1"
    assert polled["events"][0]["summary"] == "hello wal"
    assert polled["cursor"] == "1"
    assert polled["latest_seq"] == 1
    assert polled["truncated"] is False
    assert polled["has_more"] is False

    # Write 4 more events so max_events=3 prunes seq 1 & 2.
    for i in range(2, 6):
        writer.append(
            serial="mock-android-01",
            source_id="watch_a",
            event_type="triggered",
            summary=f"evt {i}",
        )

    # Polling from since_seq=1 detects truncation (min_seq=3, 1 < 3 - 1).
    trunc_res = await reader.poll(since_seq=1, limit=2)
    assert trunc_res["truncated"] is True
    assert trunc_res["has_more"] is True
    assert trunc_res["next_poll_ms"] == 1000
    assert [e["seq"] for e in trunc_res["events"]] == [3, 4]
    assert trunc_res["cursor"] == "4"
    assert trunc_res["latest_seq"] == 5

    # Filtered poll with 0 matches preserves since_seq cursor so events aren't skipped.
    empty_filtered = await reader.poll(
        serials=["mock-ios-01"],
        since_seq=4,
        limit=10,
    )
    assert empty_filtered["events"] == []
    assert empty_filtered["cursor"] == "4"
    assert empty_filtered["latest_seq"] == 5
    assert empty_filtered["next_poll_ms"] == 2000


# 4. Sanitization (OTP, tokens, control chars, truncation)
def test_sanitize_event_text_and_details() -> None:
    raw = "line1\nBearer my-secret-tok\tcode 482910 sk-abcdefghij123456 " + ("x" * 100)
    sanitized = sanitize_event_text(
        raw,
        max_len=90,
        redact_numeric_codes=True,
        extra_secrets=("my-secret-tok",),
    )
    assert "\n" not in sanitized
    assert "\t" not in sanitized
    assert "my-secret-tok" not in sanitized
    assert "482910" not in sanitized
    assert "sk-abcdefghij123456" not in sanitized
    assert "[REDACTED]" in sanitized
    assert "[REDACTED_CODE]" in sanitized
    assert len(sanitized) <= 90
    assert sanitized.endswith("...")

    details = sanitize_event_details(
        {
            "otp_code": "123456",
            "authToken": "abc",
            "user_secret": "xyz",
            "password": "pw",
            "nested": {
                "note": "Bearer secret999 code 778899",
                "deep": {"a": 1, "b": "sk-1234567890abcdef"},
            },
        },
        redact_numeric_codes=True,
    )
    assert details["otp_code"] == "[REDACTED]"
    assert details["authToken"] == "[REDACTED]"
    assert details["user_secret"] == "[REDACTED]"
    assert details["password"] == "[REDACTED]"
    assert "secret999" not in details["nested"]["note"]
    assert "778899" not in details["nested"]["note"]
    assert "sk-1234567890abcdef" not in str(details["nested"]["deep"])


# 5. os.stat() hot-reload
async def test_runner_hot_reloads_external_state_file_changes(tmp_path: Path) -> None:
    script = _CountingScript()
    state_path = tmp_path / "automations_state.json"
    fleet, runner = _make_runner(tmp_path, [script])
    serial = (await fleet.list_devices())[0].serial

    assert runner.is_enabled(serial, script.id) is False

    # Write updated JSON externally using atomic rename + ensure mtime/size changes.
    payload = json.dumps({"enabled": {serial: {script.id: True}}}, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=tmp_path,
        prefix=".ext.",
        suffix=".tmp",
        delete=False,
    ) as tmp:
        tmp_path_file = Path(tmp.name)
        tmp.write(payload)
    os.replace(tmp_path_file, state_path)
    st = os.stat(state_path)
    os.utime(state_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    snap = runner.snapshot()
    assert snap["devices"][serial][script.id]["enabled"] is True

    executed = await runner.run_due_once(now=3000.0)
    assert executed == 1
    assert script.calls == [serial]


# 6. API human interaction hooks (Android REST + WDA middleware)
def test_api_records_human_interaction_for_rest_and_wda(api_client: MockApiClient) -> None:
    client = api_client.client
    headers = {"Authorization": f"Bearer {api_client.token}"}
    fleet = api_client.app.state.runtime.fleet

    s_android = "mock-android-01"
    s_ios = "mock-ios-01"
    assert fleet.is_human_active(s_android) is False
    assert fleet.is_human_active(s_ios) is False

    res_key = client.post(
        f"/api/devices/{s_android}/keyevent",
        headers=headers,
        json={"keycode": "KEYCODE_HOME"},
    )
    assert res_key.status_code == 200
    assert fleet.is_human_active(s_android) is True
    assert fleet.get_last_human_interaction(s_android) is not None

    # WDA middleware records human interaction without modifying backend/wda_proxy.py.
    client.post(f"/api/devices/{s_ios}/wda/tap", headers=headers, json={"x": 0.5, "y": 0.5})
    assert fleet.is_human_active(s_ios) is True
    assert fleet.get_last_human_interaction(s_ios) is not None

    # cockpit/focus with live_touch also records human interaction.
    s_android2 = "mock-android-02"
    assert fleet.is_human_active(s_android2) is False
    res_focus = client.post(
        "/api/cockpit/focus",
        headers=headers,
        json={"action": "live_touch", "serial": s_android2},
    )
    assert res_focus.status_code == 200
    assert fleet.is_human_active(s_android2) is True

    # Ensure no unexpected side effects from time check.
    assert fleet.is_human_active(s_android, cooldown_sec=0.0) is False
    assert time.monotonic() >= (fleet.get_last_human_interaction(s_android) or 0.0)
