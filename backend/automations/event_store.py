"""Cross-process SQLite WAL event inbox and sanitizer for DeviceLab Automations."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
import time
import weakref
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.modules.native_workflow import redact_otp_text

_BEARER_TOKEN_RE = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_GH_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}")
_NUMERIC_CODE_RE = re.compile(r"(?<!\d)\d{4,8}(?!\d)")
_WS_RE = re.compile(r"\s+")
_SENSITIVE_KEY_TOKENS: tuple[str, ...] = ("otp", "token", "secret", "password")

DEFAULT_MAX_EVENTS = 300
MIN_POLL_LIMIT = 1
MAX_POLL_LIMIT = 200
MIN_POLL_WAIT_SEC = 0.0
MAX_POLL_WAIT_SEC = 60.0
SQLITE_POLL_SLICE_SEC = 0.2


def sanitize_event_text(
    text: str,
    *,
    max_len: int = 240,
    redact_numeric_codes: bool = False,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Normalize control chars/newlines, mask tokens and optional OTP codes, and truncate."""
    cleaned = str(text or "")
    secret_list = [s for s in extra_secrets if s]
    if secret_list:
        cleaned = redact_otp_text(cleaned, secret_list)
    cleaned = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    cleaned = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _SK_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _GH_TOKEN_RE.sub("[REDACTED]", cleaned)
    if redact_numeric_codes:
        cleaned = _NUMERIC_CODE_RE.sub("[REDACTED_CODE]", cleaned)
    if max_len > 0 and len(cleaned) > max_len:
        if max_len >= 4:
            return cleaned[: max_len - 3] + "..."
        return cleaned[:max_len]
    return cleaned


def _sanitize_value(
    value: Any,
    *,
    redact_numeric_codes: bool,
    depth: int,
) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return sanitize_event_text(value, redact_numeric_codes=redact_numeric_codes)
    if isinstance(value, dict):
        if depth >= 2:
            return sanitize_event_text(
                json.dumps(value, ensure_ascii=False, default=str),
                redact_numeric_codes=redact_numeric_codes,
            )
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_str = sanitize_event_text(str(key), max_len=64)
            key_lower = key_str.lower()
            if any(tok in key_lower for tok in _SENSITIVE_KEY_TOKENS):
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = _sanitize_value(
                    item,
                    redact_numeric_codes=redact_numeric_codes,
                    depth=depth + 1,
                )
        return out
    if isinstance(value, list | tuple):
        if depth >= 2:
            return sanitize_event_text(
                str(list(value[:20])),
                redact_numeric_codes=redact_numeric_codes,
            )
        return [
            _sanitize_value(item, redact_numeric_codes=redact_numeric_codes, depth=depth + 1)
            for item in value[:20]
        ]
    return sanitize_event_text(str(value), redact_numeric_codes=redact_numeric_codes)


def sanitize_event_details(
    details: dict[str, Any] | None,
    *,
    redact_numeric_codes: bool = False,
) -> dict[str, Any]:
    """Sanitize a shallow (<=2-level) event details dictionary."""
    if not isinstance(details, dict):
        return {}
    sanitized = _sanitize_value(
        details,
        redact_numeric_codes=redact_numeric_codes,
        depth=0,
    )
    return sanitized if isinstance(sanitized, dict) else {}


@dataclass
class AutomationEvent:
    """Structured event stored in the shared automation inbox."""

    seq: int
    event_id: str
    timestamp: float
    serial: str
    source_id: str
    source_kind: str
    event_type: str
    summary: str
    metric_text: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "serial": self.serial,
            "source_id": self.source_id,
            "source_kind": self.source_kind,
            "event_type": self.event_type,
            "summary": self.summary,
            "metric_text": self.metric_text,
            "details": dict(self.details),
        }


class AutomationEventStore:
    """SQLite WAL-backed (or in-memory) monotonic event inbox for cross-process polling."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        max_events: int = DEFAULT_MAX_EVENTS,
    ) -> None:
        self._db_path = Path(db_path) if db_path is not None else None
        self._max_events = max(1, int(max_events))
        self._lock = threading.Lock()
        self._mem_events: deque[AutomationEvent] = deque(maxlen=self._max_events)
        self._mem_seq = 0
        self._conditions: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Condition
        ] = weakref.WeakKeyDictionary()
        if self._db_path is not None:
            self._init_db()

    @property
    def db_path(self) -> Path | None:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS events (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp REAL NOT NULL,
                        serial TEXT NOT NULL,
                        source_id TEXT NOT NULL,
                        source_kind TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        metric_text TEXT,
                        details_json TEXT NOT NULL
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _get_condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        cond = self._conditions.get(loop)
        if cond is None:
            cond = asyncio.Condition()
            self._conditions[loop] = cond
        return cond

    async def _notify_waiters(self) -> None:
        cond = self._get_condition()
        async with cond:
            cond.notify_all()

    def latest_seq(self) -> int:
        if self._db_path is None:
            with self._lock:
                return self._mem_seq
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT MAX(seq) FROM events").fetchone()
                return int(row[0]) if row and row[0] is not None else 0
            finally:
                conn.close()

    def has_serial_events(self, serial: str) -> bool:
        if self._db_path is None:
            with self._lock:
                return any(ev.serial == serial for ev in self._mem_events)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT 1 FROM events WHERE serial = ? LIMIT 1",
                    (serial,),
                ).fetchone()
                return row is not None
            finally:
                conn.close()

    async def has_serial_events_async(self, serial: str) -> bool:
        return await asyncio.to_thread(self.has_serial_events, serial)

    def append(
        self,
        *,
        serial: str,
        source_id: str,
        source_kind: str = "plugin",
        event_type: str = "action_executed",
        summary: str = "",
        metric_text: str | None = None,
        details: dict[str, Any] | None = None,
        timestamp: float | None = None,
        redact_numeric_codes: bool = False,
        extra_secrets: Iterable[str] = (),
    ) -> AutomationEvent:
        ts = time.time() if timestamp is None else float(timestamp)
        safe_summary = sanitize_event_text(
            summary,
            max_len=240,
            redact_numeric_codes=redact_numeric_codes,
            extra_secrets=extra_secrets,
        )
        safe_metric = (
            sanitize_event_text(
                metric_text,
                max_len=120,
                redact_numeric_codes=redact_numeric_codes,
                extra_secrets=extra_secrets,
            )
            if metric_text is not None
            else None
        )
        safe_details = sanitize_event_details(
            details,
            redact_numeric_codes=redact_numeric_codes,
        )
        details_json = json.dumps(safe_details, ensure_ascii=False)

        if self._db_path is None:
            with self._lock:
                self._mem_seq += 1
                seq = self._mem_seq
                event = AutomationEvent(
                    seq=seq,
                    event_id=f"evt_{seq}",
                    timestamp=ts,
                    serial=str(serial),
                    source_id=str(source_id),
                    source_kind=str(source_kind),
                    event_type=str(event_type),
                    summary=safe_summary,
                    metric_text=safe_metric,
                    details=safe_details,
                )
                self._mem_events.append(event)
                return event

        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO events (
                        timestamp, serial, source_id, source_kind,
                        event_type, summary, metric_text, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        str(serial),
                        str(source_id),
                        str(source_kind),
                        str(event_type),
                        safe_summary,
                        safe_metric,
                        details_json,
                    ),
                )
                seq = int(cur.lastrowid)
                conn.execute(
                    """
                    DELETE FROM events
                    WHERE seq NOT IN (
                        SELECT seq FROM events ORDER BY seq DESC LIMIT ?
                    )
                    """,
                    (self._max_events,),
                )
                conn.commit()
            finally:
                conn.close()

        return AutomationEvent(
            seq=seq,
            event_id=f"evt_{seq}",
            timestamp=ts,
            serial=str(serial),
            source_id=str(source_id),
            source_kind=str(source_kind),
            event_type=str(event_type),
            summary=safe_summary,
            metric_text=safe_metric,
            details=safe_details,
        )

    async def append_async(
        self,
        *,
        serial: str,
        source_id: str,
        source_kind: str = "plugin",
        event_type: str = "action_executed",
        summary: str = "",
        metric_text: str | None = None,
        details: dict[str, Any] | None = None,
        timestamp: float | None = None,
        redact_numeric_codes: bool = False,
        extra_secrets: Iterable[str] = (),
    ) -> AutomationEvent:
        event = await asyncio.to_thread(
            self.append,
            serial=serial,
            source_id=source_id,
            source_kind=source_kind,
            event_type=event_type,
            summary=summary,
            metric_text=metric_text,
            details=details,
            timestamp=timestamp,
            redact_numeric_codes=redact_numeric_codes,
            extra_secrets=extra_secrets,
        )
        await self._notify_waiters()
        return event

    def _query_sync(
        self,
        *,
        serial_filter: set[str] | None,
        source_id: str | None,
        since_seq: int,
        limit: int,
    ) -> tuple[list[AutomationEvent], int, bool, bool]:
        if self._db_path is None:
            with self._lock:
                min_seq = self._mem_events[0].seq if self._mem_events else None
                latest_seq = self._mem_seq
                truncated = bool(
                    since_seq > 0 and min_seq is not None and since_seq < min_seq - 1
                )
                matches: list[AutomationEvent] = []
                for ev in self._mem_events:
                    if ev.seq <= since_seq:
                        continue
                    if serial_filter is not None and ev.serial not in serial_filter:
                        continue
                    if source_id is not None and ev.source_id != source_id:
                        continue
                    matches.append(ev)
                    if len(matches) > limit:
                        break
                has_more = len(matches) > limit
                return matches[:limit], latest_seq, truncated, has_more

        with self._lock:
            conn = self._connect()
            try:
                bounds = conn.execute("SELECT MIN(seq), MAX(seq) FROM events").fetchone()
                min_seq = int(bounds[0]) if bounds and bounds[0] is not None else None
                latest_seq = int(bounds[1]) if bounds and bounds[1] is not None else 0
                truncated = bool(
                    since_seq > 0 and min_seq is not None and since_seq < min_seq - 1
                )

                clauses = ["seq > ?"]
                params: list[Any] = [since_seq]
                if serial_filter is not None:
                    if not serial_filter:
                        return [], latest_seq, truncated, False
                    placeholders = ",".join("?" for _ in serial_filter)
                    clauses.append(f"serial IN ({placeholders})")
                    params.extend(sorted(serial_filter))
                if source_id is not None:
                    clauses.append("source_id = ?")
                    params.append(source_id)
                params.append(limit + 1)

                sql = (
                    "SELECT seq, timestamp, serial, source_id, source_kind, "
                    "event_type, summary, metric_text, details_json "
                    f"FROM events WHERE {' AND '.join(clauses)} "
                    "ORDER BY seq ASC LIMIT ?"
                )
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()

        has_more = len(rows) > limit
        matched: list[AutomationEvent] = []
        for row in rows[:limit]:
            try:
                details = json.loads(row[8]) if row[8] else {}
                if not isinstance(details, dict):
                    details = {}
            except ValueError:
                details = {}
            matched.append(
                AutomationEvent(
                    seq=int(row[0]),
                    event_id=f"evt_{int(row[0])}",
                    timestamp=float(row[1]),
                    serial=str(row[2]),
                    source_id=str(row[3]),
                    source_kind=str(row[4]),
                    event_type=str(row[5]),
                    summary=str(row[6]),
                    metric_text=str(row[7]) if row[7] is not None else None,
                    details=details,
                )
            )
        return matched, latest_seq, truncated, has_more

    def _build_poll_response(
        self,
        *,
        matched: list[AutomationEvent],
        latest_seq: int,
        truncated: bool,
        has_more: bool,
        since_seq: int,
        filtered: bool,
        timed_out: bool,
    ) -> dict[str, Any]:
        if matched:
            cursor_seq = matched[-1].seq
        elif not filtered:
            cursor_seq = max(since_seq, latest_seq)
        else:
            cursor_seq = since_seq
        return {
            "events": [e.to_dict() for e in matched],
            "cursor": str(cursor_seq),
            "latest_seq": latest_seq,
            "truncated": truncated,
            "has_more": has_more,
            "next_poll_ms": 1000 if has_more else 2000,
            "timed_out": timed_out,
        }

    async def poll(
        self,
        *,
        serials: list[str] | None = None,
        source_id: str | None = None,
        since_seq: int = 0,
        limit: int = 50,
        wait_timeout_sec: float = 0.0,
    ) -> dict[str, Any]:
        clean_limit = max(MIN_POLL_LIMIT, min(MAX_POLL_LIMIT, int(limit)))
        clean_wait = max(MIN_POLL_WAIT_SEC, min(MAX_POLL_WAIT_SEC, float(wait_timeout_sec)))
        clean_since = max(0, int(since_seq))
        serial_filter = {str(s) for s in serials if s} if serials is not None else None
        clean_source = (
            source_id.strip() if isinstance(source_id, str) and source_id.strip() else None
        )
        filtered = serial_filter is not None or clean_source is not None

        matched, latest_seq, truncated, has_more = await asyncio.to_thread(
            self._query_sync,
            serial_filter=serial_filter,
            source_id=clean_source,
            since_seq=clean_since,
            limit=clean_limit,
        )
        if matched or clean_wait <= 0.0:
            return self._build_poll_response(
                matched=matched,
                latest_seq=latest_seq,
                truncated=truncated,
                has_more=has_more,
                since_seq=clean_since,
                filtered=filtered,
                timed_out=False,
            )

        deadline = time.monotonic() + clean_wait
        cond = self._get_condition()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return self._build_poll_response(
                    matched=[],
                    latest_seq=latest_seq,
                    truncated=truncated,
                    has_more=False,
                    since_seq=clean_since,
                    filtered=filtered,
                    timed_out=True,
                )
            wait_slice = (
                min(remaining, SQLITE_POLL_SLICE_SEC)
                if self._db_path is not None
                else remaining
            )
            try:
                async with cond:
                    await asyncio.wait_for(cond.wait(), timeout=wait_slice)
            except TimeoutError:
                pass
            matched, latest_seq, truncated, has_more = await asyncio.to_thread(
                self._query_sync,
                serial_filter=serial_filter,
                source_id=clean_source,
                since_seq=clean_since,
                limit=clean_limit,
            )
            if matched:
                return self._build_poll_response(
                    matched=matched,
                    latest_seq=latest_seq,
                    truncated=truncated,
                    has_more=has_more,
                    since_seq=clean_since,
                    filtered=filtered,
                    timed_out=False,
                )
