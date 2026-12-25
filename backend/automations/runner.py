"""Background scheduler and state persistence for DeviceLab Automation plugins."""

from __future__ import annotations

import asyncio
import inspect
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
from backend.automations.watchers import (
    MAX_WATCHERS_PER_DEVICE,
    MAX_WATCHERS_TOTAL,
    WatcherRuntimeState,
    WatcherSpec,
    evaluate_watcher_for_serial,
    validate_and_build_watcher,
    watcher_from_dict,
)
from backend.core.errors import format_safe_exception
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
        loaded_enabled, loaded_watchers = self._load_state()
        self._enabled: dict[str, dict[str, bool]] = loaded_enabled
        self._watchers: dict[str, WatcherSpec] = loaded_watchers
        self._watcher_states: dict[tuple[str, str], WatcherRuntimeState] = {}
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

    def _parse_state(self) -> tuple[dict[str, dict[str, bool]], dict[str, WatcherSpec]] | None:
        if not self._state_path.is_file():
            return None
        raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        enabled_map = raw.get("enabled")
        clean_enabled: dict[str, dict[str, bool]] = {}
        if isinstance(enabled_map, dict):
            for serial, per_script in enabled_map.items():
                if not isinstance(serial, str) or not isinstance(per_script, dict):
                    continue
                inner = {
                    str(sid): bool(val)
                    for sid, val in per_script.items()
                    if isinstance(sid, str) and isinstance(val, bool)
                }
                if inner:
                    clean_enabled[serial] = inner
        elif "watchers" not in raw:
            return None

        clean_watchers: dict[str, WatcherSpec] = {}
        watchers_map = raw.get("watchers")
        if isinstance(watchers_map, dict):
            for wid, w_raw in watchers_map.items():
                if not isinstance(w_raw, dict):
                    continue
                try:
                    spec = watcher_from_dict(
                        {**w_raw, "watcher_id": w_raw.get("watcher_id") or wid}
                    )
                except ValueError as exc:
                    logger.warning("Skipping invalid persisted watcher %s: %s", wid, exc)
                    continue
                clean_watchers[spec.watcher_id] = spec
        return clean_enabled, clean_watchers

    def _load_state(self) -> tuple[dict[str, dict[str, bool]], dict[str, WatcherSpec]]:
        try:
            parsed = self._parse_state()
            return parsed if parsed is not None else ({}, {})
        except Exception as exc:
            logger.warning("Failed to load automations_state.json: %s", exc)
            return {}, {}

    def _load_enabled_state(self) -> dict[str, dict[str, bool]]:
        enabled, _ = self._load_state()
        return enabled

    def _maybe_reload_state(self) -> None:
        current_stat = self._read_state_stat()
        if current_stat is None or current_stat == self._state_stat:
            return
        try:
            parsed = self._parse_state()
        except Exception as exc:
            logger.warning("Failed to hot-reload automations_state.json: %s", exc)
            return
        if parsed is None:
            return
        new_enabled, new_watchers = parsed
        prev_enabled = self._enabled
        self._enabled = new_enabled
        self._watchers = new_watchers
        self._state_stat = current_stat
        all_serials = set(prev_enabled.keys()) | set(new_enabled.keys())
        for serial in all_serials:
            for script_id in self._scripts_by_id:
                was_on = bool(prev_enabled.get(serial, {}).get(script_id, False))
                now_on = bool(new_enabled.get(serial, {}).get(script_id, False))
                if was_on != now_on:
                    rt = self._states.setdefault((serial, script_id), _ScriptRuntimeState())
                    if not now_on:
                        rt.metric_text = None
                        rt.script_state = {}
                    else:
                        rt.last_attempt_at = 0.0
        stale_w_keys = [
            key
            for key in self._watcher_states
            if key[0] not in self._watchers or key[1] not in self._watchers[key[0]].serials
        ]
        for key in stale_w_keys:
            self._watcher_states.pop(key, None)
        self._emit_ws_update("state_reloaded")

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            state_obj: dict[str, Any] = {"enabled": self._enabled}
            if self._watchers:
                state_obj["watchers"] = {
                    wid: spec.to_dict() for wid, spec in self._watchers.items()
                }
            payload = json.dumps(state_obj, ensure_ascii=False, indent=2) + "\n"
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

    def _save_enabled_state(self) -> None:
        self._save_state()

    def _emit_ws_update(
        self,
        reason: str,
        *,
        serial: str | None = None,
        source_id: str | None = None,
        event_type: str | None = None,
    ) -> None:
        fleet = getattr(self._runtime, "fleet", None)
        broadcast = getattr(fleet, "broadcast", None)
        if not callable(broadcast):
            return
        payload: dict[str, Any] = {
            "reason": reason,
            "serial": serial,
            "source_id": source_id,
            "event_type": event_type,
            "latest_event_seq": self._event_store.latest_seq(),
            "active_watcher_count": len(self._watchers),
        }
        try:
            result = broadcast("automation_updated", payload)
            if inspect.isawaitable(result):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    if inspect.iscoroutine(result):
                        result.close()
                    return
                task = loop.create_task(result)
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except Exception as exc:
            logger.debug("Skipping automation WS broadcast (%s): %s", reason, exc)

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
        self._emit_ws_update("enabled_changed", serial=serial, source_id=script_id)
        return rt.to_dict(enabled=bool(enabled))

    def arm_watcher(
        self,
        *,
        serials: list[str],
        trigger: dict[str, Any],
        action: dict[str, Any] | None = None,
        name: str | None = None,
        watcher_id: str | None = None,
        interval_sec: float = 5.0,
        ttl_sec: float = 1800.0,
        one_shot: bool = True,
        max_fires: int = 1,
        cooldown_sec: float = 10.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        self._maybe_reload_state()
        spec = validate_and_build_watcher(
            serials=serials,
            trigger=trigger,
            action=action,
            name=name,
            watcher_id=watcher_id,
            interval_sec=interval_sec,
            ttl_sec=ttl_sec,
            one_shot=one_shot,
            max_fires=max_fires,
            cooldown_sec=cooldown_sec,
            created_at=now,
        )
        existing_without = {k: v for k, v in self._watchers.items() if k != spec.watcher_id}
        if len(existing_without) + 1 > MAX_WATCHERS_TOTAL:
            raise ValueError(f"Watcher limit exceeded (max {MAX_WATCHERS_TOTAL} total)")
        for serial in spec.serials:
            dev_count = sum(1 for w in existing_without.values() if serial in w.serials)
            if dev_count + 1 > MAX_WATCHERS_PER_DEVICE:
                raise ValueError(
                    f"Watcher limit exceeded for {serial} (max {MAX_WATCHERS_PER_DEVICE})"
                )
        self._watchers[spec.watcher_id] = spec
        for serial in spec.serials:
            self._watcher_states.pop((spec.watcher_id, serial), None)
        self._save_state()
        self._emit_ws_update("watchers_changed", source_id=spec.watcher_id)
        return spec.to_dict()

    def disarm_watcher(
        self,
        *,
        watcher_id: str | None = None,
        serial: str | None = None,
    ) -> dict[str, Any]:
        self._maybe_reload_state()
        clean_wid = (
            watcher_id.strip() if isinstance(watcher_id, str) and watcher_id.strip() else None
        )
        clean_serial = serial.strip() if isinstance(serial, str) and serial.strip() else None
        if clean_wid is None and clean_serial is None:
            raise ValueError("Either 'watcher_id' or 'serial' is required")

        removed: list[str] = []
        detached: list[str] = []
        if clean_wid is not None:
            spec = self._watchers.pop(clean_wid, None)
            if spec is not None:
                removed.append(clean_wid)
                for s in spec.serials:
                    self._watcher_states.pop((clean_wid, s), None)
        else:
            for wid in list(self._watchers.keys()):
                spec = self._watchers[wid]
                if clean_serial not in spec.serials:
                    continue
                remaining = [s for s in spec.serials if s != clean_serial]
                self._watcher_states.pop((wid, clean_serial), None)
                if remaining:
                    spec.serials = remaining
                    detached.append(wid)
                else:
                    self._watchers.pop(wid, None)
                    removed.append(wid)
        if removed or detached:
            self._save_state()
            self._emit_ws_update(
                "watchers_changed",
                serial=clean_serial,
                source_id=clean_wid,
            )
        return {"removed": removed, "detached": detached, "count": len(removed) + len(detached)}

    def list_watchers(
        self,
        *,
        serial: str | None = None,
        include_expired: bool = False,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self._maybe_reload_state()
        ts = time.time() if now is None else float(now)
        out: list[dict[str, Any]] = []
        for spec in self._watchers.values():
            if not include_expired and ts >= spec.expires_at:
                continue
            if serial is not None and serial not in spec.serials:
                continue
            out.append(spec.to_dict())
        return out

    def has_armed_watcher_for_serial(self, serial: str) -> bool:
        self._maybe_reload_state()
        return any(serial in spec.serials for spec in self._watchers.values())

    async def has_known_serial(self, serial: str) -> bool:
        if self.has_armed_watcher_for_serial(serial):
            return True
        return await self._event_store.has_serial_events_async(serial)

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

        active_watchers = self.list_watchers(include_expired=False)
        return {
            "scripts": scripts_payload,
            "devices": devices_payload,
            "metric_by_serial": metric_by_serial,
            "latest_event_seq": self._event_store.latest_seq(),
            "skip_by_serial": {k: dict(v) for k, v in self._skip_stats.items()},
            "watchers": active_watchers,
            "active_watcher_count": len(active_watchers),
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
            safe_error = format_safe_exception(exc)
            rt.last_error = safe_error
            await self._event_store.append_async(
                serial=serial,
                source_id=script_id,
                source_kind="plugin",
                event_type="error",
                summary=safe_error,
                metric_text=rt.metric_text,
                details={"script_id": script_id},
                timestamp=ts,
            )
            self._emit_ws_update("event", serial=serial, source_id=script_id, event_type="error")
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
            ev_type = result.event_type or "action_executed"
            await self._event_store.append_async(
                serial=serial,
                source_id=script_id,
                source_kind="plugin",
                event_type=ev_type,
                summary=summary,
                metric_text=result.metric_text or rt.metric_text,
                details=result.event_details or {},
                timestamp=ts,
            )
            self._emit_ws_update("event", serial=serial, source_id=script_id, event_type=ev_type)
        return rt.to_dict(enabled=bool(self._enabled.get(serial, {}).get(script_id, False)))

    async def run_due_once(self, *, now: float | None = None) -> int:
        self._maybe_reload_state()
        ts = time.time() if now is None else float(now)

        # Prune expired watchers first and emit 'expired' events.
        expired_ids = [wid for wid, spec in self._watchers.items() if ts >= spec.expires_at]
        if expired_ids:
            for wid in expired_ids:
                spec = self._watchers.pop(wid, None)
                if spec is None:
                    continue
                for serial in spec.serials:
                    self._watcher_states.pop((wid, serial), None)
                    await self._event_store.append_async(
                        serial=serial,
                        source_id=wid,
                        source_kind="watcher",
                        event_type="expired",
                        summary=f"watcher {spec.name} expired",
                        details={"watcher_id": wid, "name": spec.name},
                        timestamp=ts,
                    )
                    self._emit_ws_update(
                        "event", serial=serial, source_id=wid, event_type="expired"
                    )
            self._save_state()
            self._emit_ws_update("watchers_changed")

        if not self._scripts and not self._watchers:
            return 0

        try:
            devices = await self._runtime.fleet.list_devices()
            active_serials = {str(d.serial) for d in devices if getattr(d, "serial", None)}
        except Exception as exc:
            logger.debug("Skipping automation tick (list_devices failed): %s", exc)
            return 0

        eligible: list[tuple[str, list[BaseAutomation], list[WatcherSpec]]] = []
        for serial in sorted(active_serials):
            due_scripts: list[BaseAutomation] = []
            for script in self._scripts:
                if not bool(self._enabled.get(serial, {}).get(script.id, False)):
                    continue
                rt = self._states.setdefault((serial, script.id), _ScriptRuntimeState())
                if rt.last_attempt_at > 0 and (ts - rt.last_attempt_at) < script.interval_sec:
                    continue
                due_scripts.append(script)

            due_watchers: list[WatcherSpec] = []
            for spec in list(self._watchers.values()):
                if serial not in spec.serials:
                    continue
                w_state = self._watcher_states.setdefault(
                    (spec.watcher_id, serial), WatcherRuntimeState()
                )
                if w_state.last_eval_ts > 0 and (ts - w_state.last_eval_ts) < spec.interval_sec:
                    continue
                due_watchers.append(spec)

            if not due_scripts and not due_watchers:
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
            eligible.append((serial, due_scripts, due_watchers))

        if not eligible:
            return 0

        sem = asyncio.Semaphore(self._max_concurrency)
        state_dirty = False

        async def _run_serial(
            serial: str, scripts: list[BaseAutomation], watchers: list[WatcherSpec]
        ) -> int:
            nonlocal state_dirty
            async with sem:
                count = 0
                for script in scripts:
                    await self.run_script_for_device(serial, script.id, now=ts)
                    count += 1
                for spec in watchers:
                    if spec.watcher_id not in self._watchers:
                        continue
                    w_state = self._watcher_states.setdefault(
                        (spec.watcher_id, serial), WatcherRuntimeState()
                    )
                    try:
                        eval_res = await evaluate_watcher_for_serial(
                            spec,
                            w_state,
                            serial=serial,
                            fleet=self._runtime.fleet,
                            load_image_fn=self._load_device_image,
                            tap_norm_fn=self._tap_norm,
                            is_interfered_fn=self._get_interference_reason,
                            now=ts,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Watcher %s failed on %s: %s", spec.watcher_id, serial, exc
                        )
                        await self._event_store.append_async(
                            serial=serial,
                            source_id=spec.watcher_id,
                            source_kind="watcher",
                            event_type="error",
                            summary=str(exc),
                            details={"watcher_id": spec.watcher_id},
                            timestamp=ts,
                        )
                        self._emit_ws_update(
                            "event",
                            serial=serial,
                            source_id=spec.watcher_id,
                            event_type="error",
                        )
                        continue
                    count += 1
                    if eval_res.get("fired"):
                        ev_type = str(eval_res.get("event_type") or "triggered")
                        await self._event_store.append_async(
                            serial=serial,
                            source_id=spec.watcher_id,
                            source_kind="watcher",
                            event_type=ev_type,
                            summary=str(eval_res.get("summary") or f"{spec.name} triggered"),
                            details=eval_res.get("details") or {},
                            timestamp=ts,
                            redact_numeric_codes=(spec.trigger["type"] == "notification"),
                        )
                        self._emit_ws_update(
                            "event",
                            serial=serial,
                            source_id=spec.watcher_id,
                            event_type=ev_type,
                        )
                        if spec.one_shot or w_state.fire_count >= spec.max_fires:
                            current_spec = self._watchers.get(spec.watcher_id)
                            if current_spec is not None and serial in current_spec.serials:
                                remaining = [s for s in current_spec.serials if s != serial]
                                self._watcher_states.pop((spec.watcher_id, serial), None)
                                if remaining:
                                    current_spec.serials = remaining
                                else:
                                    self._watchers.pop(spec.watcher_id, None)
                                state_dirty = True
                return count

        results = await asyncio.gather(
            *(_run_serial(serial, scripts, watchers) for serial, scripts, watchers in eligible),
            return_exceptions=True,
        )
        if state_dirty:
            self._save_state()
            self._emit_ws_update("watchers_changed")
        executed = 0
        for (serial, _, _), res in zip(eligible, results, strict=True):
            if isinstance(res, Exception):
                logger.warning("Automation serial task failed for %s: %s", serial, res)
            else:
                executed += int(res)
        return executed
