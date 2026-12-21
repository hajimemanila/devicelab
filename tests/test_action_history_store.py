"""Unit and contract tests for Phase 11 Batch 2 ActionHistoryStore, Fleet hooks, and API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.action_history_store import (
    ActionHistoryStore,
    action_caller_scope,
    should_enable_action_history_disk,
)
from backend.core.models import UiNode
from tests.helpers import make_mcp_stack


def test_action_history_store_wal_filters_and_pruning(tmp_path: Path) -> None:
    db_path = tmp_path / "action_history.db"
    store = ActionHistoryStore(db_path, max_rows=3, enabled=True)

    r1 = store.record("mock-ios-01", "open_app", ok=True, elapsed_ms=12, caller="mcp", summary="s1")
    r2 = store.record("mock-and-01", "swipe", ok=True, elapsed_ms=25, caller="api", summary="s2")
    r3 = store.record(
        "mock-ios-01", "tap_element", ok=False, elapsed_ms=40, caller="mcp", summary="s3"
    )
    r4 = store.record(
        "mock-ios-01", "tap_ocr_text", ok=True, elapsed_ms=55, caller="cli", summary="s4"
    )
    assert r1 and r2 and r3 and r4

    # Oldest row (seq 1) pruned by max_rows=3
    all_desc = store.list_actions(limit=10, order="desc")
    assert all_desc["latest_seq"] == 4
    assert [item["seq"] for item in all_desc["items"]] == [4, 3, 2]

    all_asc = store.list_actions(limit=10, order="asc")
    assert [item["seq"] for item in all_asc["items"]] == [2, 3, 4]

    by_serial = store.list_actions(serial="mock-ios-01", order="asc")
    assert [item["seq"] for item in by_serial["items"]] == [3, 4]

    by_caller = store.list_actions(caller="mcp")
    assert [item["seq"] for item in by_caller["items"]] == [3]

    by_since = store.list_actions(since_seq=2, order="asc")
    assert [item["seq"] for item in by_since["items"]] == [3, 4]

    limited = store.list_actions(limit=1, order="desc")
    assert limited["count"] == 1
    assert limited["items"][0]["seq"] == 4


def test_action_history_sanitizes_secrets_otp_and_blobs(tmp_path: Path) -> None:
    db_path = tmp_path / "action_history.db"
    store = ActionHistoryStore(db_path, enabled=True)
    huge_b64 = "A" * 200
    row = store.record(
        "mock-ios-01",
        "tap_element",
        ok=True,
        elapsed_ms=33,
        summary="Authorization: Bearer supersecret123 code 482913 " + huge_b64,
        details={
            "selector": {"text": "sk-1234567890abcdef OTP 918273"},
            "error": huge_b64,
            "image_base64": "should_be_dropped",
            "som_image_b64": "should_be_dropped",
            "text": "raw_plaintext_secret",
            "ui_tree": [{"ref": "n1"}],
            "text_length": 18,
        },
        caller="mcp",
    )
    assert row is not None
    stored = store.list_actions(limit=5)["items"][0]
    raw_summary = stored["summary"]
    raw_details = str(stored["details"])

    assert "supersecret123" not in raw_summary
    assert "482913" not in raw_summary
    assert "AAAA" * 20 not in raw_summary
    assert "[OMITTED_BLOB]" in raw_summary
    assert "Bearer [REDACTED]" in raw_summary

    assert "sk-1234567890abcdef" not in raw_details
    assert "918273" not in raw_details
    assert "image_base64" not in stored["details"]
    assert "som_image_b64" not in stored["details"]
    assert "text" not in stored["details"]
    assert "ui_tree" not in stored["details"]
    assert stored["details"]["text_length"] == 18


async def test_fleet_input_text_no_plaintext_and_near_text_single_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "action_history.db"
    store = ActionHistoryStore(db_path, enabled=True)
    _, fleet, mcp = make_mcp_stack(tmp_path)
    fleet.configure_action_history(enabled=True, store=store)

    async def _fake_input(
        serial: str, text: str, *, resource_id: str | None = None, clear_first: bool = True
    ) -> dict[str, Any]:
        return {"ok": True, "status": "ok", "length": len(text)}

    nodes = [
        UiNode(ref="r0", cls="XCUIElementTypeApplication", text="時計", bounds="[0,0][400,800]"),
        UiNode(ref="lbl", cls="XCUIElementTypeStaticText", text="8:00", bounds="[20,240][140,280]"),
        UiNode(ref="sw", cls="XCUIElementTypeSwitch", text="オン", bounds="[300,240][380,280]"),
    ]

    async def _fake_tree(serial: str, **kwargs: Any) -> list[UiNode]:
        return nodes

    async def _fake_tap_coords(serial: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(fleet.driver, "input_text_safe", _fake_input)
    monkeypatch.setattr(fleet.driver, "get_ui_tree", _fake_tree)
    monkeypatch.setattr(fleet.driver, "tap_coordinates", _fake_tap_coords)

    # 1. input_text_safe via MCP records caller='mcp' and text_length only (no plaintext)
    await mcp.call_tool(
        "input_text_safe",
        {"serial": "mock-ios-01", "text": "MySuperSecretPassword!", "resource_id": "pw"},
    )
    # 2. tap_element(near_text=...) nests tap_coordinates internally -> must record ONLY 1 row
    await mcp.call_tool(
        "tap_element",
        {"serial": "mock-ios-01", "text": "オン", "near_text": "8:00"},
    )

    items = store.list_actions(order="asc")["items"]
    assert len(items) == 2

    input_row = items[0]
    assert input_row["action"] == "input_text_safe"
    assert input_row["caller"] == "mcp"
    assert input_row["details"]["text_length"] == len("MySuperSecretPassword!")
    assert "MySuperSecretPassword!" not in str(input_row)

    tap_row = items[1]
    assert tap_row["action"] == "tap_element"
    assert tap_row["caller"] == "mcp"
    assert tap_row["details"]["near_text"] == "8:00"
    assert tap_row["details"]["matched_ref"] == "sw"


def test_mock_driver_disables_default_action_history_disk_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.delenv("DEVICELAB_ACTION_HISTORY_DB_PATH", raising=False)
    assert should_enable_action_history_disk() is False

    monkeypatch.setenv("DEVICELAB_ACTION_HISTORY_DB_PATH", "/tmp/explicit_hist_test.db")
    assert should_enable_action_history_disk() is True


def test_api_action_history_endpoint_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "action_history.db"
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setenv("DEVICELAB_ACTION_HISTORY_DB_PATH", str(db_path))

    app = create_app(output_dir=tmp_path)
    store: ActionHistoryStore = app.state.action_history_store
    with action_caller_scope("api"):
        store.record("mock-and-01", "swipe", ok=True, elapsed_ms=10, summary="api swipe")
    store.record(
        "mock-ios-01", "open_app", ok=True, elapsed_ms=20, caller="mcp", summary="mcp open"
    )

    client = TestClient(app)
    resp = client.get("/api/action-history?limit=10&order=desc")
    assert resp.status_code == 200
    body = resp.json()
    assert body["latest_seq"] == 2
    assert body["count"] == 2
    assert [it["action"] for it in body["items"]] == ["open_app", "swipe"]

    filtered = client.get("/api/action-history?caller=api&serial=mock-and-01")
    assert filtered.status_code == 200
    fbody = filtered.json()
    assert fbody["count"] == 1
    assert fbody["items"][0]["action"] == "swipe"

    bad_order = client.get("/api/action-history?order=sideways")
    assert bad_order.status_code == 400
    bad_caller = client.get("/api/action-history?caller=unknown")
    assert bad_caller.status_code == 400


def test_action_history_preserves_ios_udid_serial_for_filtering(tmp_path: Path) -> None:
    db_path = tmp_path / "action_history.db"
    store = ActionHistoryStore(db_path, enabled=True)
    ios_udid = "00001234-000199990A12345B"
    store.record(
        ios_udid,
        "open_app",
        ok=True,
        elapsed_ms=15,
        caller="api",
        summary="open_app code 987654",
    )
    res = store.list_actions(serial=ios_udid, limit=5, order="desc")
    assert res["count"] == 1
    item = res["items"][0]
    assert item["serial"] == ios_udid
    assert "[REDACTED_CODE]" not in item["serial"]
    # summary still masks numeric OTP-like codes
    assert "987654" not in item["summary"]
    assert "[REDACTED_CODE]" in item["summary"]
