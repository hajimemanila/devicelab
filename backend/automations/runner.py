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
from backend.automations.registry import load_automations

logger = logging.getLogger(__name__)

DEFAULT_AUTOMATIONS_STATE_PATH = Path.home() / ".devicelab" / "automations_state.json"
AUTOMATION_TICK_INTERVAL_SEC = 5.0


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
    ) -> None:
        self._runtime = runtime
        self._preview_cache = preview_cache
        self._preview_cache_ttl_fn = preview_cache_ttl_fn
        self._is_ios_fn = is_ios_fn
        self._wda_resolver = wda_resolver
        self._state_path = state_path or DEFAULT_AUTOMATIONS_STATE_PATH
        self._scripts: list[BaseAutomation] = (
            list(scripts) if scripts is not None else load_automations(scripts_dir)
        )
        self._scripts_by_id: dict[str, BaseAutomation] = {s.id: s for s in self._scripts}
        self._tick_interval_sec = max(0.1, float(tick_interval_sec))
        self._enabled: dict[str, dict[str, bool]] = self._load_enabled_state()
        self._states: dict[tuple[str, str], _ScriptRuntimeState] = {}
        self._task: asyncio.Task[None] | None = None
        self._stopped = False

    @property
    def scripts(self) -> list[BaseAutomation]:
        return list(self._scripts)

    def _load_enabled_state(self) -> dict[str, dict[str, bool]]:
        try:
            if not self._state_path.is_file():
                return {}
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            enabled_map = raw.get("enabled") if isinstance(raw, dict) else None
            if not isinstance(enabled_map, dict):
                return {}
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
        except Exception as exc:
            logger.warning("Failed to load automations_state.json: %s", exc)
            return {}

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
        except Exception as exc:
            logger.warning("Failed to persist automations_state.json: %s", exc)

    def is_enabled(self, serial: str, script_id: str) -> bool:
        return bool(self._enabled.get(serial, {}).get(script_id, False))

    def set_enabled(self, serial: str, script_id: str, enabled: bool) -> dict[str, Any]:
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

    def snapshot(self) -> dict[str, Any]:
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
                enabled = self.is_enabled(serial, script.id)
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
            return rt.to_dict(enabled=self.is_enabled(serial, script_id))

        rt.last_run_at = ts
        rt.last_error = None
        if result.state is not None:
            rt.script_state = dict(result.state)
        if result.last_action:
            rt.last_action = result.last_action
        if result.metric_text:
            rt.metric_text = result.metric_text
        return rt.to_dict(enabled=self.is_enabled(serial, script_id))

    async def run_due_once(self, *, now: float | None = None) -> int:
        if not self._scripts:
            return 0
        ts = time.time() if now is None else now
        executed = 0

        try:
            devices = await self._runtime.fleet.list_devices()
            active_serials = {str(d.serial) for d in devices if getattr(d, "serial", None)}
        except Exception as exc:
            logger.debug("Skipping automation tick (list_devices failed): %s", exc)
            return 0

        for serial in sorted(active_serials):
            for script in self._scripts:
                if not self.is_enabled(serial, script.id):
                    continue
                rt = self._states.setdefault((serial, script.id), _ScriptRuntimeState())
                if rt.last_attempt_at > 0 and (ts - rt.last_attempt_at) < script.interval_sec:
                    continue
                await self.run_script_for_device(serial, script.id, now=ts)
                executed += 1
        return executed
