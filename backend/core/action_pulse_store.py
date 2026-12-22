"""Ephemeral SQLite WAL store for cross-process UI action_pulse relay."""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MAX_ROWS = 200
DEFAULT_MAX_AGE_SEC = 5.0
_ALLOWED_KINDS = frozenset({"tap", "swipe", "picker"})
_ALLOWED_SOURCES = frozenset(
    {
        "tap_coordinates",
        "tap_element",
        "tap_ocr_text",
        "swipe",
        "set_picker_value",
    }
)
_REPO_DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent / "audit_output"


def clamp_pct(value: float | int) -> float:
    """Clamp percentage coordinate to [0.0, 100.0] rounded to 2 decimals."""
    num = float(value)
    if not math.isfinite(num):
        return 0.0
    return round(max(0.0, min(100.0, num)), 2)


def resolve_action_pulse_db_path(*, default_dir: Path | None = None) -> Path:
    """Resolve shared action_pulses.db path aligned with AutomationEventStore."""
    env_pulse = os.environ.get("DEVICELAB_ACTION_PULSE_DB_PATH", "").strip()
    if env_pulse:
        return Path(env_pulse)
    env_state = os.environ.get("DEVICELAB_AUTOMATION_STATE_PATH", "").strip()
    if env_state:
        return Path(env_state).parent / "action_pulses.db"
    if default_dir is not None:
        return Path(default_dir) / "action_pulses.db"
    env_output = os.environ.get("DEVICELAB_OUTPUT_DIR", "").strip()
    base_dir = Path(env_output) if env_output else _REPO_DEFAULT_OUTPUT_DIR
    return base_dir / "action_pulses.db"


def build_action_pulse_payload(
    *,
    serial: str,
    kind: str,
    source: str,
    x_pct: float,
    y_pct: float,
    x2_pct: float | None = None,
    y2_pct: float | None = None,
    duration_ms: int = 0,
    ok: bool = True,
    ts: float | None = None,
    seq: int | None = None,
) -> dict[str, Any]:
    """Construct the strict minimal action_pulse payload (zero raw text / OCR / OTP)."""
    clean_kind = kind if kind in _ALLOWED_KINDS else "tap"
    clean_source = source if source in _ALLOWED_SOURCES else "tap_coordinates"
    clean_x2 = clamp_pct(x2_pct) if x2_pct is not None else None
    clean_y2 = clamp_pct(y2_pct) if y2_pct is not None else None
    clean_dur = max(0, min(3000, int(duration_ms)))
    clean_ts = float(ts) if ts is not None and math.isfinite(float(ts)) else time.time()
    payload: dict[str, Any] = {
        "type": "action_pulse",
        "seq": int(seq) if seq is not None else None,
        "serial": str(serial),
        "kind": clean_kind,
        "source": clean_source,
        "x_pct": clamp_pct(x_pct),
        "y_pct": clamp_pct(y_pct),
        "x2_pct": clean_x2,
        "y2_pct": clean_y2,
        "duration_ms": clean_dur,
        "ok": bool(ok),
        "ts": clean_ts,
    }
    return payload


class ActionPulseStore:
    """Best-effort SQLite WAL ring store for ephemeral cross-process action pulses."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else resolve_action_pulse_db_path()
        self._max_rows = max(1, int(max_rows))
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

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=1.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=1000;")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            if str(self._db_path) == ":memory:":
                return
            current_id = self._current_db_file_id()
            if current_id is not None and current_id == self._db_file_id:
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_pulses'"
                ).fetchone()
                if row is not None:
                    return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS action_pulses (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                serial TEXT NOT NULL,
                kind TEXT NOT NULL,
                source TEXT NOT NULL,
                x_pct REAL NOT NULL,
                y_pct REAL NOT NULL,
                x2_pct REAL,
                y2_pct REAL,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                ok INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.commit()
        self._db_file_id = self._current_db_file_id()
        self._initialized = True

    def append(self, payload: dict[str, Any]) -> int | None:
        """Persist only allowlisted pulse metadata; return new seq or None on error."""
        try:
            clean = build_action_pulse_payload(
                serial=str(payload.get("serial", "")),
                kind=str(payload.get("kind", "tap")),
                source=str(payload.get("source", "tap_coordinates")),
                x_pct=float(payload.get("x_pct", 0.0)),
                y_pct=float(payload.get("y_pct", 0.0)),
                x2_pct=(
                    float(payload["x2_pct"]) if payload.get("x2_pct") is not None else None
                ),
                y2_pct=(
                    float(payload["y2_pct"]) if payload.get("y2_pct") is not None else None
                ),
                duration_ms=int(payload.get("duration_ms", 0)),
                ok=bool(payload.get("ok", True)),
                ts=float(payload["ts"]) if payload.get("ts") is not None else None,
            )
            if not clean["serial"]:
                return None
            with self._lock:
                conn = self._connect()
                try:
                    self._ensure_schema(conn)
                    cur = conn.execute(
                        """
                        INSERT INTO action_pulses
                            (ts, serial, kind, source, x_pct, y_pct, x2_pct, y2_pct,
                             duration_ms, ok)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean["ts"],
                            clean["serial"],
                            clean["kind"],
                            clean["source"],
                            clean["x_pct"],
                            clean["y_pct"],
                            clean["x2_pct"],
                            clean["y2_pct"],
                            clean["duration_ms"],
                            1 if clean["ok"] else 0,
                        ),
                    )
                    seq = int(cur.lastrowid) if cur.lastrowid is not None else None
                    # Prune oldest rows when exceeding max_rows
                    conn.execute(
                        """
                        DELETE FROM action_pulses
                        WHERE seq NOT IN (
                            SELECT seq FROM action_pulses
                            ORDER BY seq DESC
                            LIMIT ?
                        )
                        """,
                        (self._max_rows,),
                    )
                    conn.commit()
                    return seq
                finally:
                    conn.close()
        except Exception as exc:
            logger.debug("ActionPulseStore.append skipped: %s", exc)
            return None

    def latest_seq(self) -> int:
        """Return current highest seq (0 if empty or unavailable)."""
        try:
            with self._lock:
                conn = self._connect()
                try:
                    self._ensure_schema(conn)
                    row = conn.execute("SELECT MAX(seq) FROM action_pulses").fetchone()
                    return int(row[0]) if row and row[0] is not None else 0
                finally:
                    conn.close()
        except Exception as exc:
            logger.debug("ActionPulseStore.latest_seq skipped: %s", exc)
            return 0

    def fetch_since(
        self,
        since_seq: int,
        *,
        limit: int = 50,
        max_age_sec: float = DEFAULT_MAX_AGE_SEC,
        now: float | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Fetch fresh pulses with seq > since_seq in ascending order plus new last_seq."""
        clean_since = max(0, int(since_seq))
        clean_limit = max(1, min(200, int(limit)))
        clean_age = max(0.0, float(max_age_sec))
        cur_now = float(now) if now is not None else time.time()
        try:
            with self._lock:
                conn = self._connect()
                try:
                    self._ensure_schema(conn)
                    rows = conn.execute(
                        """
                        SELECT seq, ts, serial, kind, source, x_pct, y_pct,
                               x2_pct, y2_pct, duration_ms, ok
                        FROM action_pulses
                        WHERE seq > ?
                        ORDER BY seq ASC
                        LIMIT ?
                        """,
                        (clean_since, clean_limit),
                    ).fetchall()
                finally:
                    conn.close()
        except Exception as exc:
            logger.debug("ActionPulseStore.fetch_since skipped: %s", exc)
            return [], clean_since

        last_seq = clean_since
        pulses: list[dict[str, Any]] = []
        for row in rows:
            seq = int(row[0])
            ts = float(row[1])
            if seq > last_seq:
                last_seq = seq
            if cur_now - ts <= clean_age:
                pulses.append(
                    build_action_pulse_payload(
                        seq=seq,
                        ts=ts,
                        serial=str(row[2]),
                        kind=str(row[3]),
                        source=str(row[4]),
                        x_pct=float(row[5]),
                        y_pct=float(row[6]),
                        x2_pct=float(row[7]) if row[7] is not None else None,
                        y2_pct=float(row[8]) if row[8] is not None else None,
                        duration_ms=int(row[9]),
                        ok=bool(row[10]),
                    )
                )
        return pulses, last_seq
