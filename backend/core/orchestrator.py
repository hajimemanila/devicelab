"""Natural-language task decomposition and non-blocking parallel Fleet Dispatch."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

from backend.core.fleet import Fleet
from backend.core.models import DeviceInfo, DeviceStatus, FleetJobState
from backend.core.security import validate_serial, validate_serials, validate_url


class FleetOrchestrator:
    """Plans and executes heterogeneous parallel jobs across the device fleet."""

    def __init__(self, fleet: Fleet) -> None:
        self.fleet = fleet
        self._jobs: dict[str, FleetJobState] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def plan_assignments(
        self,
        instruction: str,
        devices: list[DeviceInfo],
        assignments: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Decompose natural language or explicit assignments into per-device job plans."""
        if assignments:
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

    async def _run_job(self, job: FleetJobState, target_url: str) -> None:
        serial = job.serial
        job.status = "running"
        job.started_at = datetime.now(UTC).isoformat()
        job.progress = 15
        job.logs.append(f"[{job.layer}] Acquiring Fleet.session({serial})")
        self.fleet.mark_status(serial, DeviceStatus.RUNNING)
        self.fleet.set_active_job(serial, job.title)
        await self.fleet.broadcast("job_updated", job.model_dump())

        try:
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
                    job.status = "hitl_required"
                    job.progress = 75
                    job.logs.append("FLAG_SECURE black screen detected -> hitl_required")
                    self.fleet.mark_status(serial, DeviceStatus.HITL_REQUIRED)
                else:
                    job.progress = 80
                    await self.fleet.broadcast("job_updated", job.model_dump())
                    if job.layer == "vlm":
                        issues = await sess.run_visual_qa(target_url)
                        job.logs.append(f"Visual QA complete ({len(issues)} issue(s))")
                    else:
                        nodes = await sess.get_ui_tree()
                        job.logs.append(f"Deterministic tree check ({len(nodes)} nodes)")
                    job.progress = 100
                    job.status = "completed"
                    self.fleet.mark_status(serial, DeviceStatus.IDLE)
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.logs.append("Job cancelled by operator")
            self.fleet.mark_status(serial, DeviceStatus.IDLE)
        except Exception as exc:
            job.status = "failed"
            job.logs.append(f"Job failed: {exc}")
            self.fleet.mark_status(serial, DeviceStatus.ERROR)
        finally:
            job.finished_at = datetime.now(UTC).isoformat()
            self.fleet.set_active_job(serial, None)
            await self.fleet.broadcast("job_updated", job.model_dump())

    async def dispatch(
        self,
        instruction: str,
        assignments: dict[str, str] | None = None,
        target_url: str = "http://localhost:3000/checkout",
        wait: bool = False,
    ) -> list[FleetJobState]:
        clean_url = validate_url(target_url)
        if assignments is not None:
            if not isinstance(assignments, dict):
                raise ValueError(f"Invalid assignments: {assignments!r}")
            validate_serials(list(assignments.keys()))

        devices = await self.fleet.list_devices()
        plans = self.plan_assignments(instruction, devices, assignments=assignments)
        created: list[FleetJobState] = []

        prev_tasks: list[asyncio.Task[None]] = []
        for plan in plans:
            prev = self._tasks.get(plan["serial"])
            if prev and not prev.done():
                prev.cancel()
                prev_tasks.append(prev)
        if prev_tasks:
            await asyncio.gather(*prev_tasks, return_exceptions=True)

        for plan in plans:
            serial = plan["serial"]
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
            created.append(job)

        if wait and created:
            await asyncio.gather(
                *(self._tasks[j.serial] for j in created if j.serial in self._tasks),
                return_exceptions=True,
            )
        return [self._jobs[j.serial] for j in created]

    async def cancel(self, serial: str) -> FleetJobState | None:
        clean = validate_serial(serial)
        task = self._tasks.get(clean)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return self._jobs.get(clean)

    def list_jobs(self) -> list[FleetJobState]:
        return list(self._jobs.values())
