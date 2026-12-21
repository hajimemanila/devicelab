"""Background scheduler and state persistence for DeviceLab Automation plugins."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tempfile
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from backend.automations.base import AutomationContext, BaseAutomation
from backend.automations.event_store import AutomationEventStore
from backend.automations.registry import load_automations
from backend.core.models import DeviceStatus

logger = logging.getLogger(__name__)

DEFAULT_AUTOMATIONS_STATE_PATH = Path.home() / ".devicelab" / "automations_state.json"
AUTOMATION_TICK_INTERVAL_SEC = 5.0
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_HUMAN_COOLDOWN_SEC = 30.0


@dataclass
class _ScriptRuntimeState:
    last_run_at: float | None = None
    last_attempt_at: float = 0.0
    last_action: str | None = None
    metric_text: str | None = None
    last_error: str | None = None
    script_state: dict[str, Any] | None = None

    def to_dict(self, *, enabled: bool) -> dict[str, Any]:
        return {
            "enabled": enabled,
            "last_run_at": self.last_run_at,
            "last_action": self.last_action,
            "metric_text": self.metric_text,
            "last_error": self.last_error,
        }


class AutomationRunner:
    """Loads automation scripts, persists per-device toggles, and runs them periodically."""

    def __init__(
        self,
        *,
        runtime: Any,
        preview_cache: OrderedDict[tuple[str, int, str], tuple[float, bytes, str, str]],
        preview_cache_ttl_fn: Callable[[], float],
        is_ios_fn: Callable[[Any], bool],
        wda_resolver: Callable[[str], Any] | None = None,
        state_path: Path | None = None,
        scripts_dir: Path | None = None,
        scripts: list[BaseAutomation] | None = None,
        tick_interval_sec: float = AUTOMATION_TICK_INTERVAL_SEC,
        event_db_path: Path | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        human_cooldown_sec: float = DEFAULT_HUMAN_COOLDOWN_SEC,
    ) -> None:
        self._runtime = runtime
        self._preview_cache = preview_cache
        self._preview_cache_ttl_fn = preview_cache_ttl_fn
        self._is_ios_fn = is_ios_fn
        self._wda_resolver = wda_resolver
        self._state_path = (
            Path(state_path) if state_path is not None else DEFAULT_AUTOMATIONS_STATE_PATH
        )
        resolved_event_db = (
            Path(event_db_path)
            if event_db_path is not None
            else (
                Path(state_path).with_name("automations_events.db")
                if state_path is not None
                else None
            )
        )
        self._event_store = AutomationEventStore(resolved_event_db)
        self._max_concurrency = max(1, int(max_concurrency))
        self._human_cooldown_sec = max(0.0, float(human_cooldown_sec))
        self._scripts: list[BaseAutomation] = (
            list(scripts) if scripts is not None else load_automations(scripts_dir)
        )
        self._scripts_by_id: dict[str, BaseAutomation] = {s.id: s for s in self._scripts}
        self._tick_interval_sec = max(0.1, float(tick_interval_sec))
        self._state_stat: tuple[int, int] | None = self._read_state_stat()
        self._enabled: dict[str, dict[str, bool]] = self._load_enabled_state()
        self._states: dict[tuple[str, str], _ScriptRuntimeState] = {}
        self._skip_stats: dict[str, dict[str, Any]] = {}
        self._task: asyncio.Task[None] | None = None
        self._stopped = False

    @property
    def scripts(self) -> list[BaseAutomation]:
        return list(self._scripts)

    @property
    def event_store(self) -> AutomationEventStore:
        return self._event_store

    def _read_state_stat(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self._state_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _parse_enabled_state(self) -> dict[str, dict[str, bool]] | None:
        if not self._state_path.is_file():
            return None
        raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        enabled_map = raw.get("enabled") if isinstance(raw, dict) else None
        if not isinstance(enabled_map, dict):
            return None
        clean: dict[str, dict[str, bool]] = {}
        for serial, per_script in enabled_map.items():
            if not isinstance(serial, str) or not isinstance(per_script, dict):
                continue
            inner = {
                str(sid): bool(val)
                for sid, val in per_script.items()
                if isinstance(sid, str) and isinstance(val, bool)
            }
            if inner:
                clean[serial] = inner
        return clean

    def _load_enabled_state(self) -> dict[str, dict[str, bool]]:
        try:
            parsed = self._parse_enabled_state()
            return parsed if parsed is not None else {}
        except Exception as exc:
            logger.warning("Failed to load automations_state.json: %s", exc)
            return {}

    def _maybe_reload_state(self) -> None:
        current_stat = self._read_state_stat()
        if current_stat is None or current_stat == self._state_stat:
            return
        try:
            parsed = self._parse_enabled_state()
        except Exception as exc:
            logger.warning("Failed to hot-reload automations_state.json: %s", exc)
            return
        if parsed is None:
            return
        prev = self._enabled
        self._enabled = parsed
        self._state_stat = current_stat
        all_serials = set(prev.keys()) | set(parsed.keys())
        for serial in all_serials:
            for script_id in self._scripts_by_id:
                was_on = bool(prev.get(serial, {}).get(script_id, False))
                now_on = bool(parsed.get(serial, {}).get(script_id, False))
                if was_on != now_on:
                    rt = self._states.setdefault((serial, script_id), _ScriptRuntimeState())
                    if not now_on:
                        rt.metric_text = None
                        rt.script_state = {}
                    else:
                        rt.last_attempt_at = 0.0

    def _save_enabled_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"enabled": self._enabled}, ensure_ascii=False, indent=2) + "\n"
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._state_path.parent,
                prefix=".automations_state.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(payload)
            os.replace(tmp_path, self._state_path)
            self._state_stat = self._read_state_stat()
        except Exception as exc:
            logger.warning("Failed to persist automations_state.json: %s", exc)

    def is_enabled(self, serial: str, script_id: str) -> bool:
        self._maybe_reload_state()
        return bool(self._enabled.get(serial, {}).get(script_id, False))

    def set_enabled(self, serial: str, script_id: str, enabled: bool) -> dict[str, Any]:
        self._maybe_reload_state()
        if script_id not in self._scripts_by_id:
            raise KeyError(f"Unknown automation script: {script_id}")
        per_script = self._enabled.setdefault(serial, {})
        per_script[script_id] = bool(enabled)
        self._save_enabled_state()

        rt = self._states.setdefault((serial, script_id), _ScriptRuntimeState())
        if not enabled:
            rt.metric_text = None
            rt.script_state = {}
        else:
            # Allow prompt first execution on next loop tick.
            rt.last_attempt_at = 0.0
        return rt.to_dict(enabled=bool(enabled))

    async def poll_events(
        self,
        *,
        serials: list[str] | None = None,
        source_id: str | None = None,
        since_seq: int = 0,
        limit: int = 50,
        wait_timeout_sec: float = 0.0,
    ) -> dict[str, Any]:
        return await self._event_store.poll(
            serials=serials,
            source_id=source_id,
            since_seq=since_seq,
            limit=limit,
            wait_timeout_sec=wait_timeout_sec,
        )

    def snapshot(self) -> dict[str, Any]:
        self._maybe_reload_state()
        scripts_payload = [
            {
                "id": s.id,
                "name": s.name,
                "description": s.description,
                "interval_sec": s.interval_sec,
            }
            for s in self._scripts
        ]
        all_serials = sorted(
            set(self._enabled.keys()) | {serial for serial, _ in self._states}
        )
        devices_payload: dict[str, dict[str, dict[str, Any]]] = {}
        metric_by_serial: dict[str, str] = {}

        for serial in all_serials:
            per_script_out: dict[str, dict[str, Any]] = {}
            for script in self._scripts:
                enabled = bool(self._enabled.get(serial, {}).get(script.id, False))
                rt = self._states.get((serial, script.id))
                entry = (
                    rt.to_dict(enabled=enabled)
                    if rt is not None
                    else _ScriptRuntimeState().to_dict(enabled=enabled)
                )
                per_script_out[script.id] = entry
                if enabled and entry["metric_text"] and serial not in metric_by_serial:
                    metric_by_serial[serial] = str(entry["metric_text"])
            devices_payload[serial] = per_script_out

        return {
            "scripts": scripts_payload,
            "devices": devices_payload,
            "metric_by_serial": metric_by_serial,
            "latest_event_seq": self._event_store.latest_seq(),
            "skip_by_serial": {k: dict(v) for k, v in self._skip_stats.items()},
        }

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopped = False
        self._task = asyncio.create_task(self._loop(), name="devicelab-automation-runner")

    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while not self._stopped:
            try:
                await self.run_due_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Automation loop error: %s", exc)
            await asyncio.sleep(self._tick_interval_sec)

    def _get_cached_image_bytes(self, serial: str) -> bytes | None:
        now = time.monotonic()
        ttl = max(0.0, float(self._preview_cache_ttl_fn()))
        best_edge = -1
        best_bytes: bytes | None = None
        for (c_serial, max_edge, _fmt), (ts, encoded, _mime, _etag) in list(
            self._preview_cache.items()
        ):
            if c_serial != serial or now - ts >= ttl:
                continue
            if max_edge > best_edge:
                best_edge = max_edge
                best_bytes = encoded
        return best_bytes

    async def _load_device_image(self, serial: str) -> Image.Image:
        cached = self._get_cached_image_bytes(serial)
        if cached:
            with Image.open(io.BytesIO(cached)) as img:
                return img.convert("RGB")
        raw_png = await self._runtime.fleet.take_screenshot(serial)
        with Image.open(io.BytesIO(raw_png)) as img:
            return img.convert("RGB")

    async def _is_ios_serial(self, serial: str) -> bool:
        try:
            dev = await self._runtime.fleet.get_device(serial)
            return bool(self._is_ios_fn(dev))
        except Exception:
            return False

    async def _tap_norm(self, serial: str, x_norm: float, y_norm: float) -> dict[str, Any]:
        cx = max(0.0, min(1.0, float(x_norm)))
        cy = max(0.0, min(1.0, float(y_norm)))
        is_ios = await self._is_ios_serial(serial)
        if is_ios and self._wda_resolver is not None:
            async with self._runtime.fleet.session(serial, "automation_tap"):
                wda = self._wda_resolver(serial)
                return await wda.tap(cx, cy)
        return await self._runtime.fleet.tap_coordinates(serial, cx * 100.0, cy * 100.0)

    def _get_interference_reason(self, serial: str) -> str | None:
        fleet = getattr(self._runtime, "fleet", None)
        if fleet is None:
            return None
        if hasattr(fleet, "get_lock_state"):
            try:
                if fleet.get_lock_state(serial).get("locked") is True:
                    return "skipped_locked"
            except ValueError:
                pass
        if hasattr(fleet, "get_status_override"):
            try:
                if fleet.get_status_override(serial) == DeviceStatus.HITL_REQUIRED:
                    return "skipped_hitl"
            except ValueError:
                pass
        if hasattr(fleet, "is_human_active"):
            try:
                if fleet.is_human_active(serial, cooldown_sec=self._human_cooldown_sec):
                    return "skipped_human_active"
            except ValueError:
                pass
        return None

    async def run_script_for_device(
        self,
        serial: str,
        script_id: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        script = self._scripts_by_id[script_id]
        ts = time.time() if now is None else now
        rt = self._states.setdefault((serial, script_id), _ScriptRuntimeState())
        rt.last_attempt_at = ts

        ctx = AutomationContext(
            serial=serial,
            get_image=lambda: self._load_device_image(serial),
            tap_norm=lambda x, y: self._tap_norm(serial, x, y),
            prev_state=dict(rt.script_state or {}),
            now=ts,
        )
        try:
            result = await script.run(ctx)
        except Exception as exc:
            logger.warning("Automation %s failed on %s: %s", script_id, serial, exc)
            rt.last_error = str(exc)
            await self._event_store.append_async(
                serial=serial,
                source_id=script_id,
                source_kind="plugin",
                event_type="error",
                summary=str(exc),
                metric_text=rt.metric_text,
                details={"script_id": script_id},
                timestamp=ts,
            )
            return rt.to_dict(enabled=bool(self._enabled.get(serial, {}).get(script_id, False)))

        rt.last_run_at = ts
        rt.last_error = None
        if result.state is not None:
            rt.script_state = dict(result.state)
        if result.last_action:
            rt.last_action = result.last_action
        if result.metric_text:
            rt.metric_text = result.metric_text

        if result.last_action or result.emit_event:
            summary = result.event_summary or result.last_action or f"{script_id} triggered"
            await self._event_store.append_async(
                serial=serial,
                source_id=script_id,
                source_kind="plugin",
                event_type=result.event_type or "action_executed",
                summary=summary,
                metric_text=result.metric_text or rt.metric_text,
                details=result.event_details or {},
                timestamp=ts,
            )
        return rt.to_dict(enabled=bool(self._enabled.get(serial, {}).get(script_id, False)))

    async def run_due_once(self, *, now: float | None = None) -> int:
        self._maybe_reload_state()
        if not self._scripts:
            return 0
        ts = time.time() if now is None else now

        try:
            devices = await self._runtime.fleet.list_devices()
            active_serials = {str(d.serial) for d in devices if getattr(d, "serial", None)}
        except Exception as exc:
            logger.debug("Skipping automation tick (list_devices failed): %s", exc)
            return 0

        eligible: list[tuple[str, list[BaseAutomation]]] = []
        for serial in sorted(active_serials):
            due_scripts: list[BaseAutomation] = []
            for script in self._scripts:
                if not bool(self._enabled.get(serial, {}).get(script.id, False)):
                    continue
                rt = self._states.setdefault((serial, script.id), _ScriptRuntimeState())
                if rt.last_attempt_at > 0 and (ts - rt.last_attempt_at) < script.interval_sec:
                    continue
                due_scripts.append(script)
            if not due_scripts:
                continue
            reason = self._get_interference_reason(serial)
            if reason is not None:
                prev = self._skip_stats.get(serial, {})
                prev_count = int(prev.get("count", 0)) if prev.get("reason") == reason else 0
                self._skip_stats[serial] = {
                    "reason": reason,
                    "count": prev_count + 1,
                    "ts": ts,
                }
                continue
            eligible.append((serial, due_scripts))

        if not eligible:
            return 0

        sem = asyncio.Semaphore(self._max_concurrency)

        async def _run_serial(serial: str, scripts: list[BaseAutomation]) -> int:
            async with sem:
                count = 0
                for script in scripts:
                    await self.run_script_for_device(serial, script.id, now=ts)
                    count += 1
                return count

        results = await asyncio.gather(
            *(_run_serial(serial, scripts) for serial, scripts in eligible),
            return_exceptions=True,
        )
        executed = 0
        for (serial, _), res in zip(eligible, results, strict=True):
            if isinstance(res, Exception):
                logger.warning("Automation serial task failed for %s: %s", serial, res)
            else:
                executed += int(res)
        return executed
