"""Unit and contract tests for Phase 11 Batch 2 ActionHistoryStore, Fleet hooks, and API."""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.action_history_store import (
    MAX_LIST_LIMIT,
    MIN_LIST_LIMIT,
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


def test_action_history_concurrent_writes_wal_mode_and_no_lost_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent_action_history.db"
    num_threads = 4
    writes_per_thread = 10
    total_writes = num_threads * writes_per_thread
    store = ActionHistoryStore(db_path, max_rows=total_writes + 10, enabled=True)
    barrier = threading.Barrier(num_threads)

    def _worker(worker_idx: int) -> list[dict[str, Any] | None]:
        barrier.wait(timeout=5.0)
        return [
            store.record(
                f"mock-and-0{worker_idx + 1}",
                "tap_element",
                ok=True,
                elapsed_ms=worker_idx * 10 + i,
                caller="mcp",
                summary=f"worker-{worker_idx}-item-{i}",
            )
            for i in range(writes_per_thread)
        ]

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        nested_results = list(pool.map(_worker, range(num_threads)))

    results = [row for batch in nested_results for row in batch]
    assert all(row is not None for row in results)
    seqs = [int(row["seq"]) for row in results if row is not None]
    assert len(seqs) == total_writes
    assert len(set(seqs)) == total_writes
    assert sorted(seqs) == list(range(1, total_writes + 1))

    with sqlite3.connect(str(db_path)) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(journal_mode).lower() == "wal"

    listed = store.list_actions(limit=MAX_LIST_LIMIT, order="asc")
    assert listed["latest_seq"] == total_writes
    assert listed["count"] == total_writes
    assert [item["seq"] for item in listed["items"]] == list(range(1, total_writes + 1))


def test_action_history_busy_timeout_waits_for_brief_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "busy_timeout_wait.db"
    store = ActionHistoryStore(db_path, enabled=True)
    seed = store.record("mock-ios-01", "open_app", ok=True, caller="api", summary="seed")
    assert seed is not None

    lock_acquired = threading.Event()
    worker_errors: list[BaseException] = []

    def _hold_brief_lock() -> None:
        conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            lock_acquired.set()
            time.sleep(0.15)
            conn.execute("ROLLBACK;")
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            worker_errors.append(exc)
            lock_acquired.set()
        finally:
            conn.close()

    holder = threading.Thread(target=_hold_brief_lock, daemon=True)
    holder.start()
    try:
        assert lock_acquired.wait(timeout=2.0)
        row = store.record(
            "mock-ios-01",
            "swipe",
            ok=True,
            elapsed_ms=12,
            caller="mcp",
            summary="after brief lock",
        )
    finally:
        holder.join(timeout=2.0)

    assert not worker_errors
    assert row is not None
    assert row["seq"] == 2
    listed = store.list_actions(limit=10, order="asc")
    assert listed["latest_seq"] == 2
    assert [item["seq"] for item in listed["items"]] == [1, 2]


def test_action_history_write_contention_returns_none_fail_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "write_contention.db"
    store = ActionHistoryStore(db_path, enabled=True)
    seed = store.record("mock-ios-01", "open_app", ok=True, caller="api", summary="seed")
    assert seed is not None

    def _short_timeout_connect() -> sqlite3.Connection:
        conn = sqlite3.connect(str(db_path), timeout=0.05)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=50;")
        return conn

    monkeypatch.setattr(store, "_connect", _short_timeout_connect)

    blocker = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE;")
        failed = store.record(
            "mock-ios-01",
            "tap_element",
            ok=True,
            elapsed_ms=5,
            caller="mcp",
            summary="contended write",
        )
        assert failed is None
    finally:
        blocker.execute("ROLLBACK;")
        blocker.close()

    listed = store.list_actions(limit=10, order="asc")
    assert listed["latest_seq"] == 1
    assert listed["count"] == 1


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("corrupt_garbage.db", b"not-a-valid-sqlite-database!" * 32),
        (
            "corrupt_truncated_header.db",
            b"SQLite format 3\x00\x10\x00\x01\x01\x00\x40\x20\x20\x00\x00\x00\x01",
        ),
    ],
)
def test_action_history_corrupt_db_files_fail_safe(
    tmp_path: Path,
    filename: str,
    payload: bytes,
) -> None:
    db_path = tmp_path / filename
    db_path.write_bytes(payload)
    store = ActionHistoryStore(db_path, enabled=True)

    assert store.record("mock-ios-01", "open_app", ok=True, caller="api", summary="corrupt") is None
    assert store.list_actions(limit=10) == {"items": [], "latest_seq": 0, "count": 0}


def test_action_history_malformed_and_non_dict_details_json_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "malformed_details.db"
    store = ActionHistoryStore(db_path, enabled=True)
    seed = store.record(
        "mock-ios-01",
        "tap_element",
        ok=True,
        elapsed_ms=10,
        caller="mcp",
        summary="valid details",
        details={"text_length": 7, "matched_ref": "btn_ok"},
    )
    assert seed is not None

    bad_payloads = [
        "{not valid json",
        "[1, 2, 3]",
        '"plain-string"',
        "42",
        "null",
        "",
    ]
    with sqlite3.connect(str(db_path)) as conn:
        for idx, raw_json in enumerate(bad_payloads, start=1):
            conn.execute(
                """
                INSERT INTO action_history
                    (ts, serial, action, caller, ok, elapsed_ms, summary, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1700000000.0 + idx,
                    "mock-and-01",
                    "swipe",
                    "api",
                    1,
                    idx,
                    f"bad-details-{idx}",
                    raw_json,
                ),
            )
        conn.commit()

    listed = store.list_actions(limit=20, order="asc")
    assert listed["latest_seq"] == 1 + len(bad_payloads)
    assert listed["count"] == 1 + len(bad_payloads)
    assert listed["items"][0]["details"] == {"text_length": 7, "matched_ref": "btn_ok"}
    for item in listed["items"][1:]:
        assert item["details"] == {}


@pytest.mark.parametrize("raw_max_rows", [0, -5])
def test_action_history_max_rows_clamps_non_positive_to_one(
    tmp_path: Path,
    raw_max_rows: int,
) -> None:
    db_path = tmp_path / f"max_rows_{raw_max_rows}.db"
    store = ActionHistoryStore(db_path, max_rows=raw_max_rows, enabled=True)

    r1 = store.record("mock-ios-01", "open_app", caller="api", summary="r1")
    r2 = store.record("mock-ios-01", "swipe", caller="api", summary="r2")
    r3 = store.record("mock-ios-01", "tap_element", caller="api", summary="r3")
    assert r1 and r2 and r3

    listed = store.list_actions(limit=10, order="asc")
    assert listed["latest_seq"] == 3
    assert listed["count"] == 1
    assert [item["seq"] for item in listed["items"]] == [3]


def test_action_history_max_rows_exact_threshold_and_single_row_rotation(tmp_path: Path) -> None:
    single_store = ActionHistoryStore(tmp_path / "max_rows_1.db", max_rows=1, enabled=True)
    assert single_store.record("mock-ios-01", "open_app", caller="api", summary="s1") is not None
    assert [it["seq"] for it in single_store.list_actions(order="asc")["items"]] == [1]

    assert single_store.record("mock-ios-01", "swipe", caller="api", summary="s2") is not None
    after_second = single_store.list_actions(order="asc")
    assert after_second["latest_seq"] == 2
    assert [it["seq"] for it in after_second["items"]] == [2]

    threshold_store = ActionHistoryStore(tmp_path / "max_rows_3.db", max_rows=3, enabled=True)
    for i in range(1, 4):
        assert threshold_store.record("mock-and-01", "swipe", caller="mcp", summary=f"m{i}")
    # At seq == max_rows (cutoff_seq == 0), no rows are pruned.
    at_threshold = threshold_store.list_actions(limit=10, order="asc")
    assert at_threshold["latest_seq"] == 3
    assert at_threshold["count"] == 3
    assert [it["seq"] for it in at_threshold["items"]] == [1, 2, 3]

    # At seq == max_rows + 1 (cutoff_seq == 1), seq <= 1 is pruned.
    assert threshold_store.record("mock-and-01", "swipe", caller="mcp", summary="m4")
    past_threshold = threshold_store.list_actions(limit=10, order="asc")
    assert past_threshold["latest_seq"] == 4
    assert past_threshold["count"] == 3
    assert [it["seq"] for it in past_threshold["items"]] == [2, 3, 4]


def test_action_history_list_limit_clamping(tmp_path: Path) -> None:
    total_rows = MAX_LIST_LIMIT + 5
    db_path = tmp_path / "limit_clamping.db"
    store = ActionHistoryStore(db_path, max_rows=total_rows + 10, enabled=True)
    assert store.record("mock-ios-01", "open_app", caller="api", summary="row-1") is not None

    with sqlite3.connect(str(db_path)) as conn:
        conn.executemany(
            """
            INSERT INTO action_history
                (ts, serial, action, caller, ok, elapsed_ms, summary, details_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1700000000.0 + i, "mock-ios-01", "swipe", "api", 1, i, f"row-{i}", "{}")
                for i in range(2, total_rows + 1)
            ],
        )
        conn.commit()

    zero_limit = store.list_actions(limit=0, order="desc")
    assert zero_limit["count"] == MIN_LIST_LIMIT
    assert zero_limit["latest_seq"] == total_rows
    assert zero_limit["items"][0]["seq"] == total_rows

    neg_limit = store.list_actions(limit=-10, order="desc")
    assert neg_limit["count"] == MIN_LIST_LIMIT
    assert neg_limit["latest_seq"] == total_rows
    assert neg_limit["items"][0]["seq"] == total_rows

    huge_limit = store.list_actions(limit=999, order="desc")
    assert huge_limit["count"] == MAX_LIST_LIMIT
    assert huge_limit["latest_seq"] == total_rows
    assert huge_limit["items"][0]["seq"] == total_rows
    assert huge_limit["items"][-1]["seq"] == total_rows - MAX_LIST_LIMIT + 1


def test_action_history_list_query_edge_cases(tmp_path: Path) -> None:
    db_path = tmp_path / "query_edge_cases.db"
    store = ActionHistoryStore(db_path, enabled=True)
    store.record("mock-ios-01", "open_app", caller="mcp", summary="r1")
    store.record("mock-and-01", "swipe", caller="api", summary="r2")
    store.record("mock-ios-01", "tap_element", caller="cli", summary="r3")

    since_zero = store.list_actions(since_seq=0, order="asc")
    assert [it["seq"] for it in since_zero["items"]] == [1, 2, 3]

    since_neg = store.list_actions(since_seq=-99, order="asc")
    assert [it["seq"] for it in since_neg["items"]] == [1, 2, 3]

    since_large = store.list_actions(since_seq=10**18, order="asc")
    assert since_large == {"items": [], "latest_seq": 3, "count": 0}

    ws_filters = store.list_actions(serial="   ", caller=" \t ", order="asc")
    assert [it["seq"] for it in ws_filters["items"]] == [1, 2, 3]

    padded_filters = store.list_actions(serial="  mock-ios-01  ", caller="  MCP  ", order="asc")
    assert [it["seq"] for it in padded_filters["items"]] == [1]

    with pytest.raises(ValueError, match="Invalid order"):
        store.list_actions(order="invalid")


def test_action_history_disabled_store_behavior(tmp_path: Path) -> None:
    absent_db = tmp_path / "disabled_absent.db"
    disabled_store = ActionHistoryStore(absent_db, enabled=False)
    assert disabled_store.enabled is False
    assert disabled_store.record("mock-ios-01", "open_app", caller="api", summary="skip") is None
    assert not absent_db.exists()
    assert disabled_store.list_actions(limit=10) == {"items": [], "latest_seq": 0, "count": 0}
    assert not absent_db.exists()

    existing_db = tmp_path / "disabled_existing.db"
    writer = ActionHistoryStore(existing_db, enabled=True)
    assert writer.record("mock-ios-01", "open_app", caller="api", summary="persisted") is not None

    readonly_disabled = ActionHistoryStore(existing_db, enabled=False)
    assert readonly_disabled.record("mock-ios-01", "swipe", caller="api", summary="ignored") is None
    listed = readonly_disabled.list_actions(limit=10)
    assert listed["latest_seq"] == 1
    assert listed["count"] == 1
    assert listed["items"][0]["action"] == "open_app"


def _unlink_sqlite_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{db_path}{suffix}")
        if target.exists():
            target.unlink()


def test_action_history_recovers_after_db_unlink_and_replace(tmp_path: Path) -> None:
    db_path = tmp_path / "recoverable_history.db"
    store = ActionHistoryStore(db_path, enabled=True)

    r1 = store.record("mock-ios-01", "open_app", caller="api", summary="before unlink")
    assert r1 is not None and r1["seq"] == 1

    # Unlink DB + sidecars, then verify same instance recovers schema on write & read
    _unlink_sqlite_files(db_path)
    empty_after_unlink = store.list_actions(limit=10)
    assert empty_after_unlink == {"items": [], "latest_seq": 0, "count": 0}

    r2 = store.record("mock-ios-01", "swipe", caller="mcp", summary="after unlink")
    assert r2 is not None and r2["seq"] == 1
    listed = store.list_actions(limit=10)
    assert listed["latest_seq"] == 1
    assert listed["count"] == 1
    assert listed["items"][0]["action"] == "swipe"

    # Replace DB file with a brand-new empty SQLite DB (new inode)
    replacement = tmp_path / "replacement_empty.db"
    with sqlite3.connect(str(replacement)) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        conn.commit()
    _unlink_sqlite_files(db_path)
    replacement.replace(db_path)

    r3 = store.record("mock-and-01", "tap_element", caller="api", summary="after replace")
    assert r3 is not None and r3["seq"] == 1
    listed_replaced = store.list_actions(limit=10)
    assert listed_replaced["latest_seq"] == 1
    assert listed_replaced["count"] == 1
    assert listed_replaced["items"][0]["action"] == "tap_element"


def test_action_history_since_seq_int64_overflow_preserves_latest_seq(tmp_path: Path) -> None:
    db_path = tmp_path / "since_seq_overflow.db"
    store = ActionHistoryStore(db_path, enabled=True)
    assert store.record("mock-ios-01", "open_app", caller="mcp", summary="s1") is not None
    assert store.record("mock-and-01", "swipe", caller="api", summary="s2") is not None

    for huge_seq in (2**63, 10**25):
        res = store.list_actions(since_seq=huge_seq, order="asc")
        assert res == {"items": [], "latest_seq": 2, "count": 0}


def test_action_history_recovers_on_inode_reuse_after_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "inode_reuse_history.db"
    store = ActionHistoryStore(db_path, enabled=True)
    monkeypatch.setattr(store, "_current_db_file_id", lambda: (1, 1))

    r1 = store.record("mock-ios-01", "open_app", caller="api", summary="first")
    assert r1 is not None and r1["seq"] == 1

    # Simulate Linux ext4 inode reuse: unlink DB + sidecars while file_id stays (1, 1)
    _unlink_sqlite_files(db_path)
    assert store.list_actions(limit=10) == {"items": [], "latest_seq": 0, "count": 0}

    r2 = store.record("mock-ios-01", "swipe", caller="mcp", summary="after reuse")
    assert r2 is not None and r2["seq"] == 1
    listed = store.list_actions(limit=10)
    assert listed["latest_seq"] == 1
    assert listed["count"] == 1
    assert listed["items"][0]["action"] == "swipe"



