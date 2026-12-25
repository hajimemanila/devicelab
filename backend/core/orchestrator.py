"""Natural-language task decomposition and non-blocking parallel Fleet Dispatch."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal

from backend.core.fleet import Fleet
from backend.core.models import DeviceInfo, DeviceStatus, FleetJobState
from backend.core.security import (
    MAX_SERIALS_PER_REQUEST,
    validate_serial,
    validate_serials,
    validate_url,
)

_TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "hitl_required", "cancelled"})


class FleetOrchestrator:
    """Plans and executes heterogeneous parallel jobs across the device fleet."""

    def __init__(self, fleet: Fleet) -> None:
        self.fleet = fleet
        self._jobs: dict[str, FleetJobState] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._serial_locks: dict[str, asyncio.Lock] = {}
        self._serial_lock_waiters: dict[str, int] = {}

    @staticmethod
    def _validate_dispatch_inputs(
        instruction: str,
        assignments: dict[str, str] | None,
        *,
        validate_canonical_serials: bool = True,
    ) -> None:
        if not isinstance(instruction, str):
            raise ValueError(f"Invalid instruction: {instruction!r}")
        if assignments is not None:
            if not isinstance(assignments, dict):
                raise ValueError(f"Invalid assignments: {assignments!r}")
            if len(assignments) > MAX_SERIALS_PER_REQUEST:
                raise ValueError(
                    f"Too many serials: {len(assignments)} exceeds maximum of "
                    f"{MAX_SERIALS_PER_REQUEST}"
                )
            if validate_canonical_serials:
                validate_serials(list(assignments.keys()))
            for serial, task_text in assignments.items():
                if not isinstance(serial, str):
                    raise ValueError("Invalid device serial")
                if not isinstance(task_text, str):
                    raise ValueError(
                        f"Invalid assignment instruction for {serial!r}: {task_text!r}"
                    )

    @asynccontextmanager
    async def _serial_lock(self, serial: str) -> AsyncIterator[None]:
        lock = self._serial_locks.get(serial)
        if lock is None:
            lock = asyncio.Lock()
            self._serial_locks[serial] = lock
        self._serial_lock_waiters[serial] = self._serial_lock_waiters.get(serial, 0) + 1
        acquired = False
        try:
            await lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                lock.release()
            remaining = self._serial_lock_waiters.get(serial, 1) - 1
            if remaining <= 0:
                self._serial_lock_waiters.pop(serial, None)
            else:
                self._serial_lock_waiters[serial] = remaining
            if (
                not lock.locked()
                and self._serial_lock_waiters.get(serial, 0) == 0
                and self._serial_locks.get(serial) is lock
            ):
                self._serial_locks.pop(serial, None)

    def plan_assignments(
        self,
        instruction: str,
        devices: list[DeviceInfo],
        assignments: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Decompose natural language or explicit assignments into per-device job plans."""
        self._validate_dispatch_inputs(instruction, assignments)
        if assignments is not None:
            planned: list[dict[str, Any]] = []
            dev_map = {d.serial: d for d in devices}
            for serial, task_text in assignments.items():
                if serial not in dev_map:
                    continue
                layer = (
                    "vlm"
                    if any(k in task_text.lower() for k in ("visual", "qa", "崩れ", "vlm", "check"))
                    else "deterministic"
                )
                planned.append(
                    {
                        "serial": serial,
                        "title": task_text[:48],
                        "instruction": task_text,
                        "layer": layer,
                    }
                )
            return planned

        lower = instruction.lower()
        planned = []
        for idx, dev in enumerate(devices):
            if "チェックアウト" in instruction or "checkout" in lower:
                if idx == 0:
                    title = "Checkout CDP 導線テスト"
                    layer = "deterministic"
                elif idx == 1:
                    title = "Coupon 入力＆エラー監視"
                    layer = "deterministic"
                elif idx == 2:
                    title = "Safari safe-area Visual QA"
                    layer = "vlm"
                else:
                    title = "Tablet 2カラム比較検証"
                    layer = "vlm"
            elif "巡回" in instruction or "monitor" in lower or "crawl" in lower:
                title = f"定常巡回ヘルスチェック ({dev.browser})"
                layer = "deterministic"
            else:
                title = (instruction.strip() or "並列デバイス検証")[:42]
                layer = "vlm" if dev.form_factor == "tablet" or "qa" in lower else "deterministic"

            planned.append(
                {
                    "serial": dev.serial,
                    "title": title,
                    "instruction": instruction,
                    "layer": layer,
                }
            )
        return planned

    def _mark_owned_status(
        self,
        serial: str,
        job: FleetJobState,
        status: DeviceStatus,
    ) -> None:
        if self._jobs.get(serial) is job:
            self.fleet.mark_status(serial, status)

    def _set_owned_active_job(
        self,
        serial: str,
        job: FleetJobState,
        title: str | None,
    ) -> None:
        if self._jobs.get(serial) is job:
            self.fleet.set_active_job(serial, title)

    def _transition_job(
        self,
        job: FleetJobState,
        *,
        status: Literal[
            "queued",
            "running",
            "completed",
            "hitl_required",
            "failed",
            "cancelled",
        ],
        device_status: DeviceStatus,
        log_message: str,
        progress: int | None = None,
    ) -> None:
        job.status = status
        if progress is not None:
            job.progress = progress
        job.logs.append(log_message)
        self._mark_owned_status(job.serial, job, device_status)

    async def _finalize_cancelled_job(
        self,
        serial: str,
        job: FleetJobState,
        task: asyncio.Task[None] | None = None,
    ) -> None:
        if task is not None and self._tasks.get(serial) is task:
            self._tasks.pop(serial, None)
        if job.status in _TERMINAL_JOB_STATUSES:
            return
        job.status = "cancelled"
        job.finished_at = datetime.now(UTC).isoformat()
        job.logs.append("Job cancelled by operator")
        self._mark_owned_status(serial, job, DeviceStatus.IDLE)
        self._set_owned_active_job(serial, job, None)
        await self.fleet.broadcast("job_updated", job.model_dump())

    async def _cancel_task_and_finalize(
        self,
        serial: str,
        job: FleetJobState | None,
        task: asyncio.Task[None] | None,
    ) -> None:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if job is not None:
            await self._finalize_cancelled_job(serial, job, task)

    async def _run_job(self, job: FleetJobState, target_url: str) -> None:
        serial = job.serial
        current_task = asyncio.current_task()
        try:
            job.status = "running"
            job.started_at = datetime.now(UTC).isoformat()
            job.progress = 15
            job.logs.append(f"[{job.layer}] Acquiring Fleet.session({serial})")
            self._mark_owned_status(serial, job, DeviceStatus.RUNNING)
            self._set_owned_active_job(serial, job, job.title)
            await self.fleet.broadcast("job_updated", job.model_dump())

            async with self.fleet.session(serial, f"fleet_job:{job.job_id}") as sess:
                job.progress = 45
                job.logs.append(f"Inspecting {target_url}")
                await self.fleet.broadcast("job_updated", job.model_dump())

                inspect_res = await sess.web_open_and_inspect(target_url)
                console_errs = sum(1 for c in inspect_res.console_logs if c.level == "error")
                job.logs.append(
                    f"Inspected {inspect_res.url} ({inspect_res.latency_ms}ms, "
                    f"{len(inspect_res.qa_issues)} QA issue(s), {console_errs} console err)"
                )
                if inspect_res.black_screen_detected:
                    self._transition_job(
                        job,
                        status="hitl_required",
                        device_status=DeviceStatus.HITL_REQUIRED,
                        log_message="FLAG_SECURE black screen detected -> hitl_required",
                        progress=75,
                    )
                else:
                    job.progress = 80
                    await self.fleet.broadcast("job_updated", job.model_dump())
                    if job.layer == "vlm":
                        issues = await sess.run_visual_qa(target_url)
                        vqa_state = self.fleet.get_visual_qa_state(serial)
                        hitl_detected = (
                            vqa_state is not None and vqa_state.black_screen_detected
                        ) or self.fleet.get_status_override(serial) == DeviceStatus.HITL_REQUIRED
                        if hitl_detected:
                            self._transition_job(
                                job,
                                status="hitl_required",
                                device_status=DeviceStatus.HITL_REQUIRED,
                                log_message=(
                                    "FLAG_SECURE black screen detected during Visual QA "
                                    "-> hitl_required"
                                ),
                                progress=75,
                            )
                        else:
                            self._transition_job(
                                job,
                                status="completed",
                                device_status=DeviceStatus.IDLE,
                                log_message=f"Visual QA complete ({len(issues)} issue(s))",
                                progress=100,
                            )
                    else:
                        nodes = await sess.get_ui_tree()
                        self._transition_job(
                            job,
                            status="completed",
                            device_status=DeviceStatus.IDLE,
                            log_message=f"Deterministic tree check ({len(nodes)} nodes)",
                            progress=100,
                        )
        except asyncio.CancelledError:
            self._transition_job(
                job,
                status="cancelled",
                device_status=DeviceStatus.IDLE,
                log_message="Job cancelled by operator",
            )
        except Exception as exc:
            self._transition_job(
                job,
                status="failed",
                device_status=DeviceStatus.ERROR,
                log_message=f"Job failed: {exc}",
            )
        finally:
            job.finished_at = datetime.now(UTC).isoformat()
            self._set_owned_active_job(serial, job, None)
            if current_task is not None and self._tasks.get(serial) is current_task:
                self._tasks.pop(serial, None)
            await self.fleet.broadcast("job_updated", job.model_dump())

    async def _dispatch_single(
        self,
        plan: dict[str, Any],
        clean_url: str,
    ) -> tuple[FleetJobState, asyncio.Task[None]]:
        serial = plan["serial"]
        async with self._serial_lock(serial):
            prev = self._tasks.get(serial)
            if prev and not prev.done():
                prev_job = self._jobs.get(serial)
                await self._cancel_task_and_finalize(serial, prev_job, prev)

            job = FleetJobState(
                job_id=f"job-{uuid.uuid4().hex[:8]}",
                serial=serial,
                title=plan["title"],
                instruction=plan["instruction"],
                layer=plan["layer"],
                status="queued",
                progress=0,
                logs=["Queued for Fleet Dispatch"],
            )
            self._jobs[serial] = job
            await self.fleet.broadcast("job_updated", job.model_dump())
            task = asyncio.create_task(self._run_job(job, clean_url))
            self._tasks[serial] = task
            return job, task

    async def dispatch(
        self,
        instruction: str,
        assignments: dict[str, str] | None = None,
        target_url: str = "http://localhost:3000/checkout",
        wait: bool = False,
    ) -> list[FleetJobState]:
        clean_url = validate_url(target_url)
        self._validate_dispatch_inputs(
            instruction,
            assignments,
            validate_canonical_serials=False,
        )
        resolved_assignments: dict[str, str] | None = None
        if assignments is not None:
            if not assignments:
                return []
            resolved_assignments = {}
            for raw_key, task_text in assignments.items():
                canonical = await self.fleet.resolve_serial(raw_key)
                if canonical in resolved_assignments:
                    raise ValueError(
                        f"Duplicate assignment target: multiple keys resolve to {canonical}"
                    )
                resolved_assignments[canonical] = task_text

        devices = await self.fleet.list_devices()
        plans = self.plan_assignments(instruction, devices, assignments=resolved_assignments)
        if not plans:
            return []

        if len(plans) == 1:
            pairs = [await self._dispatch_single(plans[0], clean_url)]
        else:
            pairs = list(
                await asyncio.gather(*(self._dispatch_single(plan, clean_url) for plan in plans))
            )
        created = [job for job, _ in pairs]
        created_tasks = [task for _, task in pairs]

        if wait and created_tasks:
            await asyncio.gather(*created_tasks, return_exceptions=True)
        return created

    async def cancel(self, serial: str) -> FleetJobState | None:
        clean = validate_serial(serial)
        has_lock = clean in self._serial_locks
        existing_task = self._tasks.get(clean)
        existing_job = self._jobs.get(clean)
        has_active_work = (existing_task is not None and not existing_task.done()) or (
            existing_job is not None and existing_job.status not in _TERMINAL_JOB_STATUSES
        )
        if not has_lock and not has_active_work:
            return existing_job

        async with self._serial_lock(clean):
            job = self._jobs.get(clean)
            if job is None:
                return None
            if job.status in _TERMINAL_JOB_STATUSES:
                return job

            task = self._tasks.get(clean)
            await self._cancel_task_and_finalize(clean, job, task)
            return job

    def list_jobs(self) -> list[FleetJobState]:
        return list(self._jobs.values())
