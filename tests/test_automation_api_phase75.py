"""Tests for Phase 7.5 Batch 1: Automation watchers/events REST API and WS notifications."""

from __future__ import annotations

import asyncio
import os
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend.automations import AutomationRunner
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet

WS_ALLOWED_KEYS = {
    "reason",
    "serial",
    "source_id",
    "event_type",
    "latest_event_seq",
    "active_watcher_count",
}


def _make_runner_stack(tmp_path: Path) -> tuple[Fleet, AutomationRunner]:
    driver = MockFleetDriver()
    fleet = Fleet(driver)
    runtime = SimpleNamespace(fleet=fleet)
    runner = AutomationRunner(
        runtime=runtime,
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.0,
        is_ios_fn=lambda _dev: False,
        state_path=tmp_path / "automations_state.json",
        scripts=[],
    )
    return fleet, runner


# 1. GET /api/automations/events
def test_get_automation_events_empty_and_filters(api_client: Any) -> None:
    app, client, _, _ = api_client
    empty = client.get("/api/automations/events")
    assert empty.status_code == 200
    body = empty.json()
    assert body["ok"] is True
    assert body["events"] == []
    assert {"latest_seq", "cursor", "truncated", "has_more", "next_poll_ms", "timed_out"}.issubset(
        body.keys()
    )

    runner: AutomationRunner = app.state.automation_runner
    asyncio.run(
        runner.event_store.append_async(
            serial="mock-android-01",
            source_id="w_alpha",
            source_kind="watcher",
            event_type="triggered",
            summary="first event",
        )
    )
    asyncio.run(
        runner.event_store.append_async(
            serial="mock-android-02",
            source_id="w_beta",
            source_kind="watcher",
            event_type="action_executed",
            summary="second event",
        )
    )

    res_desc = client.get("/api/automations/events?order=desc")
    assert res_desc.status_code == 200
    desc_events = res_desc.json()["events"]
    assert [e["source_id"] for e in desc_events] == ["w_beta", "w_alpha"]

    res_asc = client.get("/api/automations/events?order=asc")
    assert res_asc.status_code == 200
    asc_events = res_asc.json()["events"]
    assert [e["source_id"] for e in asc_events] == ["w_alpha", "w_beta"]

    res_serial = client.get("/api/automations/events?serial=mock-android-01")
    assert res_serial.status_code == 200
    assert [e["source_id"] for e in res_serial.json()["events"]] == ["w_alpha"]

    res_source = client.get("/api/automations/events?source_id=w_beta")
    assert res_source.status_code == 200
    assert [e["source_id"] for e in res_source.json()["events"]] == ["w_beta"]

    first_seq = asc_events[0]["seq"]
    res_since = client.get(f"/api/automations/events?since_seq={first_seq}&order=asc")
    assert res_since.status_code == 200
    assert [e["source_id"] for e in res_since.json()["events"]] == ["w_beta"]

    assert client.get("/api/automations/events?serial=bad;serial").status_code == 400
    assert client.get("/api/automations/events?order=invalid").status_code == 400
    assert client.get(f"/api/automations/events?source_id={'a' * 81}").status_code == 400


# 2. DELETE /api/automations/watchers/{watcher_id}
def test_delete_single_watcher_auth_and_validation(api_client: Any) -> None:
    app, client, _, headers = api_client
    runner: AutomationRunner = app.state.automation_runner
    armed = runner.arm_watcher(
        watcher_id="w_api_single",
        serials=["mock-android-01"],
        trigger={"type": "ui_element", "contains_any": ["Pay Now"]},
        action={"type": "emit_only"},
    )
    wid = armed["watcher_id"]

    # Unauthorized without Bearer token
    unauth = client.delete(f"/api/automations/watchers/{wid}")
    assert unauth.status_code in (401, 403)

    # Invalid watcher_id rejected
    bad_chars = client.delete("/api/automations/watchers/bad$id", headers=headers)
    assert bad_chars.status_code in (400, 404)
    too_long = client.delete(f"/api/automations/watchers/{'x' * 65}", headers=headers)
    assert too_long.status_code in (400, 404)

    # Authorized delete succeeds
    ok_res = client.delete(f"/api/automations/watchers/{wid}", headers=headers)
    assert ok_res.status_code == 200
    ok_body = ok_res.json()
    assert ok_body["ok"] is True
    assert ok_body["removed"] == [wid]
    assert ok_body["snapshot"]["active_watcher_count"] == 0

    # Deleting again returns 404
    missing = client.delete(f"/api/automations/watchers/{wid}", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Watcher not found"


# 3. DELETE /api/automations/watchers?serial=...
def test_delete_watchers_by_serial_preserves_other_devices(api_client: Any) -> None:
    app, client, _, headers = api_client
    runner: AutomationRunner = app.state.automation_runner
    runner.arm_watcher(
        watcher_id="w_shared",
        serials=["mock-android-01", "mock-android-02"],
        trigger={"type": "ui_element", "contains_any": ["Pay Now"]},
        action={"type": "emit_only"},
    )
    runner.arm_watcher(
        watcher_id="w_only_01",
        serials=["mock-android-01"],
        trigger={"type": "ui_element", "contains_any": ["Checkout"]},
        action={"type": "emit_only"},
    )
    runner.arm_watcher(
        watcher_id="w_only_02",
        serials=["mock-android-02"],
        trigger={"type": "ui_element", "contains_any": ["OK"]},
        action={"type": "emit_only"},
    )

    assert client.delete("/api/automations/watchers?serial=mock-android-01").status_code in (
        401,
        403,
    )
    bad_serial = client.delete("/api/automations/watchers?serial=bad;serial", headers=headers)
    assert bad_serial.status_code == 400

    res = client.delete(
        "/api/automations/watchers?serial=mock-android-01", headers=headers
    )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["removed"] == ["w_only_01"]
    assert body["detached"] == ["w_shared"]

    remaining = {w["watcher_id"]: w["serials"] for w in body["snapshot"]["watchers"]}
    assert remaining == {
        "w_shared": ["mock-android-02"],
        "w_only_02": ["mock-android-02"],
    }


# 4. WS automation_updated minimal metadata broadcast
async def test_automation_updated_ws_broadcasts_minimal_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet, runner = _make_runner_stack(tmp_path)
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def _spy_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        emitted.append((event_type, dict(payload)))

    monkeypatch.setattr(fleet, "broadcast", _spy_broadcast)

    # 1) arm_watcher -> watchers_changed
    runner.arm_watcher(
        watcher_id="w_ws_test",
        serials=["mock-android-01"],
        trigger={"type": "ui_element", "contains_any": ["Pay Now"]},
        action={"type": "emit_only"},
    )
    await asyncio.sleep(0)

    # 2) run_due_once -> event + watchers_changed (one_shot auto-disarm)
    await runner.run_due_once()
    await asyncio.sleep(0)

    # 3) disarm_watcher -> watchers_changed
    runner.arm_watcher(
        watcher_id="w_ws_disarm",
        serials=["mock-android-01"],
        trigger={"type": "ui_element", "contains_any": ["NeverMatch"]},
        action={"type": "emit_only"},
    )
    runner.disarm_watcher(watcher_id="w_ws_disarm")
    await asyncio.sleep(0)

    # 4) external JSON update -> _maybe_reload_state -> state_reloaded
    _, external = _make_runner_stack(tmp_path)
    external.arm_watcher(
        watcher_id="w_ws_ext",
        serials=["mock-android-01"],
        trigger={"type": "ui_element", "contains_any": ["Pay Now"]},
        action={"type": "emit_only"},
    )
    state_file = tmp_path / "automations_state.json"
    st = os.stat(state_file)
    os.utime(state_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    runner._maybe_reload_state()
    await asyncio.sleep(0)

    auto_events = [payload for et, payload in emitted if et == "automation_updated"]
    reasons = [p["reason"] for p in auto_events]
    assert "watchers_changed" in reasons
    assert "event" in reasons
    assert "state_reloaded" in reasons

    # Ensure strictly minimal metadata (no raw summary/text/ocr payloads)
    for payload in auto_events:
        assert set(payload.keys()) == WS_ALLOWED_KEYS
        assert "summary" not in payload
        assert "Pay Now" not in str(payload)
