"""Cross-process SQLite WAL ring store for DeviceLab action history."""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from backend.automations.event_store import sanitize_event_details, sanitize_event_text
from backend.modules.native_workflow import redact_otp_payload, redact_otp_text

logger = logging.getLogger(__name__)

DEFAULT_MAX_ROWS = 500
MIN_LIST_LIMIT = 1
MAX_LIST_LIMIT = 200
SQLITE_MAX_INT64 = (1 << 63) - 1
_ALLOWED_CALLERS = frozenset({"api", "mcp", "automation", "cli"})
_ALLOWLIST_DETAIL_KEYS = frozenset(
    {
        "selector",
        "near_text",
        "coords",
        "direction",
        "pattern",
        "app_id",
        "uri",
        "text_length",
        "matched_ref",
        "active_app",
        "nav_title",
        "error",
        "wheel_index",
        "stage",
        "steps_count",
        "visible",
        "swipes",
        "found",
        "reached_end",
        "clear_first",
        "safe_area",
    }
)
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/=]{120,}")
_REPO_DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent / "audit_output"

_ACTION_CALLER_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "devicelab_action_caller",
    default="cli",
)


def _normalize_caller(caller: str | None) -> str:
    val = str(caller or "").strip().lower()
    return val if val in _ALLOWED_CALLERS else "cli"


def get_action_caller() -> str:
    """Return the active action caller label ('api', 'mcp', 'automation', or 'cli')."""
    return _normalize_caller(_ACTION_CALLER_VAR.get())


def set_action_caller(caller: str) -> contextvars.Token[str]:
    """Set the active action caller label for the current async context."""
    return _ACTION_CALLER_VAR.set(_normalize_caller(caller))


@contextmanager
def action_caller_scope(caller: str) -> Iterator[None]:
    """Temporarily tag the action caller label within a sync/async block."""
    token = _ACTION_CALLER_VAR.set(_normalize_caller(caller))
    try:
        yield
    finally:
        _ACTION_CALLER_VAR.reset(token)


def resolve_action_history_db_path(*, default_dir: Path | None = None) -> Path:
    """Resolve shared action_history.db path aligned with AutomationEventStore / ActionPulse."""
    env_hist = os.environ.get("DEVICELAB_ACTION_HISTORY_DB_PATH", "").strip()
    if env_hist:
        return Path(env_hist)
    env_state = os.environ.get("DEVICELAB_AUTOMATION_STATE_PATH", "").strip()
    if env_state:
        return Path(env_state).parent / "action_history.db"
    if default_dir is not None:
        return Path(default_dir) / "action_history.db"
    env_output = os.environ.get("DEVICELAB_OUTPUT_DIR", "").strip()
    base_dir = Path(env_output) if env_output else _REPO_DEFAULT_OUTPUT_DIR
    return base_dir / "action_history.db"


def should_enable_action_history_disk(*, driver_mode: str | None = None) -> bool:
    """Avoid polluting default audit_output/ DBs during mock test runs."""
    if os.environ.get("DEVICELAB_ACTION_HISTORY_DB_PATH", "").strip():
        return True
    mode = (driver_mode or os.environ.get("DEVICELAB_DRIVER", "mock")).strip().lower()
    return mode != "mock"


def _scrub_blob_text(value: str, *, max_len: int = 240) -> str:
    cleaned = _BASE64_BLOB_RE.sub("[OMITTED_BLOB]", value)
    cleaned = redact_otp_text(cleaned, ())
    return sanitize_event_text(cleaned, max_len=max_len, redact_numeric_codes=True)


def sanitize_action_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """Project action details onto a strict allowlist with secret/OTP/blob redaction."""
    if not isinstance(details, dict):
        return {}
    projected: dict[str, Any] = {}
    for key, val in details.items():
        if key not in _ALLOWLIST_DETAIL_KEYS or val is None:
            continue
        if isinstance(val, str):
            projected[key] = _scrub_blob_text(val)
        elif isinstance(val, bool | int):
            projected[key] = val
        elif isinstance(val, float):
            projected[key] = round(val, 2) if math.isfinite(val) else 0.0
        elif isinstance(val, dict):
            nested: dict[str, Any] = {}
            for nk, nv in val.items():
                if nv is None:
                    continue
                if isinstance(nv, str):
                    nested[str(nk)] = _scrub_blob_text(nv, max_len=120)
                elif isinstance(nv, bool | int):
                    nested[str(nk)] = nv
                elif isinstance(nv, float):
                    nested[str(nk)] = round(nv, 2) if math.isfinite(nv) else 0.0
            if nested:
                projected[key] = nested
        elif isinstance(val, list | tuple):
            items: list[Any] = []
            for item in val[:8]:
                if isinstance(item, bool | int):
                    items.append(item)
                elif isinstance(item, float):
                    items.append(round(item, 2) if math.isfinite(item) else 0.0)
                elif isinstance(item, str):
                    items.append(_scrub_blob_text(item, max_len=80))
            if items:
                projected[key] = items
    sanitized = sanitize_event_details(projected, redact_numeric_codes=True)
    redacted = redact_otp_payload(sanitized, ())
    return redacted if isinstance(redacted, dict) else {}


class ActionHistoryStore:
    """Fail-safe SQLite WAL ring buffer storing sanitized MCP/API/CLI device actions."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
        enabled: bool = True,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else resolve_action_history_db_path()
        self._max_rows = max(1, int(max_rows))
        self._enabled = bool(enabled)
        self._lock = threading.Lock()
        self._initialized = False
        self._db_file_id: tuple[int, int] | None = None

    def _current_db_file_id(self) -> tuple[int, int] | None:
        if str(self._db_path) == ":memory:":
            return None
        try:
            st = os.stat(self._db_path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=2.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=2000;")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            if str(self._db_path) == ":memory:":
                return
            current_id = self._current_db_file_id()
            if current_id is not None and current_id == self._db_file_id:
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_history'"
                ).fetchone()
                if row is not None:
                    return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS action_history (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                serial TEXT NOT NULL,
                action TEXT NOT NULL,
                caller TEXT NOT NULL,
                ok INTEGER NOT NULL,
                elapsed_ms INTEGER NOT NULL,
                summary TEXT NOT NULL,
                details_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_action_history_serial_seq "
            "ON action_history(serial, seq DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_action_history_caller_seq "
            "ON action_history(caller, seq DESC)"
        )
        conn.commit()
        self._db_file_id = self._current_db_file_id()
        self._initialized = True

    def record(
        self,
        serial: str,
        action: str,
        *,
        ok: bool = True,
        elapsed_ms: int = 0,
        summary: str = "",
        details: dict[str, Any] | None = None,
        caller: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Append one sanitized action entry (best-effort, never raises)."""
        if not self._enabled:
            return None
        try:
            clean_serial = sanitize_event_text(
                _BASE64_BLOB_RE.sub("[OMITTED_BLOB]", str(serial or "")),
                max_len=128,
                redact_numeric_codes=False,
            )
            clean_action = _scrub_blob_text(str(action or ""), max_len=64)
            clean_caller = _normalize_caller(caller or get_action_caller())
            clean_ok = 1 if ok else 0
            clean_elapsed = max(0, int(elapsed_ms))
            clean_ts = float(ts) if ts is not None and math.isfinite(float(ts)) else time.time()
            clean_summary = _scrub_blob_text(summary, max_len=240)
            clean_details = sanitize_action_details(details)
            details_json = json.dumps(clean_details, ensure_ascii=False, separators=(",", ":"))

            with self._lock:
                conn = self._connect()
                try:
                    self._ensure_schema(conn)
                    cur = conn.execute(
                        """
                        INSERT INTO action_history
                            (ts, serial, action, caller, ok, elapsed_ms, summary, details_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_ts,
                            clean_serial,
                            clean_action,
                            clean_caller,
                            clean_ok,
                            clean_elapsed,
                            clean_summary,
                            details_json,
                        ),
                    )
                    seq = int(cur.lastrowid or 0)
                    cutoff_seq = seq - self._max_rows
                    if cutoff_seq > 0:
                        conn.execute("DELETE FROM action_history WHERE seq <= ?", (cutoff_seq,))
                    conn.commit()
                finally:
                    conn.close()

            return {
                "seq": seq,
                "ts": clean_ts,
                "serial": clean_serial,
                "action": clean_action,
                "caller": clean_caller,
                "ok": bool(clean_ok),
                "elapsed_ms": clean_elapsed,
                "summary": clean_summary,
                "details": clean_details,
            }
        except Exception as exc:
            logger.debug("Action history record skipped: %s", exc)
            return None

    def list_actions(
        self,
        *,
        serial: str | None = None,
        caller: str | None = None,
        since_seq: int | None = None,
        limit: int = 50,
        order: str = "desc",
    ) -> dict[str, Any]:
        """Query persisted action history rows across processes."""
        clamped_limit = max(MIN_LIST_LIMIT, min(MAX_LIST_LIMIT, int(limit)))
        clean_order = str(order or "desc").strip().lower()
        if clean_order not in {"asc", "desc"}:
            raise ValueError(f"Invalid order: {order!r}")
        if not self._enabled and not self._db_path.exists():
            return {"items": [], "latest_seq": 0, "count": 0}

        clauses: list[str] = []
        params: list[Any] = []
        if serial is not None and serial.strip():
            clauses.append("serial = ?")
            params.append(serial.strip())
        if caller is not None and caller.strip():
            clauses.append("caller = ?")
            params.append(caller.strip().lower())
        since_seq_overflow = False
        if since_seq is not None:
            int_since = int(since_seq)
            if int_since > SQLITE_MAX_INT64:
                since_seq_overflow = True
            elif int_since > 0:
                clauses.append("seq > ?")
                params.append(int_since)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_sql = "ASC" if clean_order == "asc" else "DESC"

        try:
            with self._lock:
                conn = self._connect()
                try:
                    self._ensure_schema(conn)
                    max_row = conn.execute("SELECT MAX(seq) FROM action_history").fetchone()
                    latest_seq = int(max_row[0] or 0) if max_row else 0
                    if since_seq_overflow:
                        return {"items": [], "latest_seq": latest_seq, "count": 0}
                    rows = conn.execute(
                        f"""
                        SELECT seq, ts, serial, action, caller, ok,
                               elapsed_ms, summary, details_json
                        FROM action_history
                        {where_sql}
                        ORDER BY seq {order_sql}
                        LIMIT ?
                        """,
                        (*params, clamped_limit),
                    ).fetchall()
                finally:
                    conn.close()
        except Exception as exc:
            logger.debug("Action history read skipped: %s", exc)
            return {"items": [], "latest_seq": 0, "count": 0}

        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                parsed_details = json.loads(row[8]) if row[8] else {}
            except Exception:
                parsed_details = {}
            items.append(
                {
                    "seq": int(row[0]),
                    "ts": float(row[1]),
                    "serial": str(row[2]),
                    "action": str(row[3]),
                    "caller": str(row[4]),
                    "ok": bool(row[5]),
                    "elapsed_ms": int(row[6]),
                    "summary": str(row[7]),
                    "details": parsed_details if isinstance(parsed_details, dict) else {},
                }
            )
        return {"items": items, "latest_seq": latest_seq, "count": len(items)}
