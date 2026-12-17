"""Playwright tests for Fleet Job inspector job_id rendering and cancel guards."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _open_fleet_cockpit(page: Any, live_server_url: str) -> str:
    page.goto(f"{live_server_url}/?mode=fleet", wait_until="domcontentloaded")
    first_card = page.locator(".device-card").first
    first_card.wait_for(state="visible", timeout=10_000)
    btn = page.locator("#btnLiveMonitor")
    if btn.is_visible() and btn.get_attribute("aria-pressed") == "true":
        btn.click()
        page.wait_for_function(
            """() => {
                const el = document.getElementById('btnLiveMonitor');
                return Boolean(el && el.getAttribute('aria-pressed') === 'false');
            }""",
            timeout=5_000,
        )
    serial = first_card.get_attribute("data-serial")
    assert serial
    first_card.click()
    page.locator(".device-card.is-selected").first.wait_for(state="visible", timeout=5_000)
    trigger = page.locator("#accordion-trigger-fleet-job")
    trigger.wait_for(state="visible", timeout=5_000)
    if trigger.get_attribute("aria-expanded") != "true":
        trigger.click()
    page.locator("#accordion-panel-fleet-job .fleet-summary-table").wait_for(
        state="visible", timeout=5_000
    )
    return serial


def _trigger_jobs_refresh(page: Any) -> None:
    page.fill("#fleetInstruction", "Verify checkout layout")
    with page.expect_response(lambda r: "/api/jobs" in r.url and r.status == 200, timeout=5_000):
        page.locator("#fleetForm button[type='submit']").click()


def _job_id_value_locator(page: Any) -> Any:
    return page.locator(
        "#accordion-panel-fleet-job .fleet-summary-table .fleet-summary-row"
    ).first.locator(".fleet-summary-row__val")


def test_fleet_job_inspector_displays_job_id_and_updates_across_consecutive_jobs(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(width=1280, height=800) as page:
        current_jobs: list[dict[str, Any]] = []

        def _handle_jobs(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(current_jobs),
            )

        def _handle_dispatch(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(current_jobs),
            )

        page.route("**/api/jobs", _handle_jobs)
        page.route("**/api/fleet/dispatch", _handle_dispatch)

        serial = _open_fleet_cockpit(page, live_server_url)

        # 1. Standard backend payload with job_id (no id key)
        current_jobs[:] = [
            {
                "job_id": "job-1111aaaa",
                "serial": serial,
                "title": "Checkout QA",
                "instruction": "Verify checkout",
                "layer": "deterministic",
                "status": "running",
                "progress": 50,
                "logs": ["Running mock step"],
            }
        ]
        _trigger_jobs_refresh(page)
        page.wait_for_function(
            """(expected) => {
                const el = document.querySelector(
                    '#accordion-panel-fleet-job .fleet-summary-table .fleet-summary-row__val'
                );
                return Boolean(el && el.textContent.trim() === expected);
            }""",
            arg="job-1111aaaa",
            timeout=5_000,
        )
        assert _job_id_value_locator(page).inner_text().strip() == "job-1111aaaa"
        assert page.locator("#btnCancelJob").is_visible()

        # 2. Consecutive job with identical status/layer/progress/logs invalidates cache
        current_jobs[:] = [
            {
                "job_id": "job-2222bbbb",
                "serial": serial,
                "title": "Checkout QA",
                "instruction": "Verify checkout",
                "layer": "deterministic",
                "status": "running",
                "progress": 50,
                "logs": ["Running mock step"],
            }
        ]
        _trigger_jobs_refresh(page)
        page.wait_for_function(
            """(expected) => {
                const el = document.querySelector(
                    '#accordion-panel-fleet-job .fleet-summary-table .fleet-summary-row__val'
                );
                return Boolean(el && el.textContent.trim() === expected);
            }""",
            arg="job-2222bbbb",
            timeout=5_000,
        )
        assert _job_id_value_locator(page).inner_text().strip() == "job-2222bbbb"

        # 3. Legacy payload supplying id still renders via fallback
        current_jobs[:] = [
            {
                "id": "legacy-job-01",
                "serial": serial,
                "title": "Legacy Job",
                "instruction": "Verify checkout",
                "layer": "deterministic",
                "status": "completed",
                "progress": 100,
                "logs": ["Completed"],
            }
        ]
        _trigger_jobs_refresh(page)
        page.wait_for_function(
            """(expected) => {
                const el = document.querySelector(
                    '#accordion-panel-fleet-job .fleet-summary-table .fleet-summary-row__val'
                );
                return Boolean(el && el.textContent.trim() === expected);
            }""",
            arg="legacy-job-01",
            timeout=5_000,
        )
        assert page.locator("#btnCancelJob").count() == 0

        # 4. No active job keeps dash placeholder and hides #btnCancelJob
        current_jobs[:] = []
        _trigger_jobs_refresh(page)
        page.wait_for_function(
            """() => {
                const el = document.querySelector(
                    '#accordion-panel-fleet-job .fleet-summary-table .fleet-summary-row__val'
                );
                return Boolean(el && el.textContent.trim() === '—');
            }""",
            timeout=5_000,
        )
        assert page.locator("#btnCancelJob").count() == 0


def test_fleet_job_cancel_button_supports_running_and_queued_and_handles_errors(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(width=1280, height=800) as page:
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        current_jobs: list[dict[str, Any]] = []
        cancel_calls: list[str] = []
        cancel_response: dict[str, Any] = {"status": 200, "body": {}}

        def _handle_jobs(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(current_jobs),
            )

        def _handle_dispatch(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(current_jobs),
            )

        def _handle_cancel(route: Any) -> None:
            cancel_calls.append(route.request.url)
            if cancel_response["status"] == 200 and current_jobs:
                current_jobs[0]["status"] = "cancelled"
            route.fulfill(
                status=cancel_response["status"],
                content_type="application/json",
                body=json.dumps(cancel_response["body"]),
            )

        page.route("**/api/jobs", _handle_jobs)
        page.route("**/api/fleet/dispatch", _handle_dispatch)
        page.route("**/api/fleet/jobs/*/cancel", _handle_cancel)

        serial = _open_fleet_cockpit(page, live_server_url)

        # 1. Queued job shows #btnCancelJob and cancels cleanly
        current_jobs[:] = [
            {
                "job_id": "job-queued-01",
                "serial": serial,
                "title": "Queued QA",
                "instruction": "Wait in queue",
                "layer": "deterministic",
                "status": "queued",
                "progress": 0,
                "logs": ["Queued for Fleet Dispatch"],
            }
        ]
        cancel_response["status"] = 200
        cancel_response["body"] = {**current_jobs[0], "status": "cancelled"}
        _trigger_jobs_refresh(page)

        cancel_btn = page.locator("#btnCancelJob")
        cancel_btn.wait_for(state="visible", timeout=5_000)
        assert _job_id_value_locator(page).inner_text().strip() == "job-queued-01"

        cancel_btn.click()
        warn_toast = page.locator(".toast.is-warn").last
        warn_toast.wait_for(state="visible", timeout=5_000)
        assert "ジョブを停止しました" in warn_toast.inner_text()
        assert len(cancel_calls) == 1
        assert f"/api/fleet/jobs/{serial}/cancel" in cancel_calls[0]
        page.locator("#btnCancelJob").wait_for(state="detached", timeout=5_000)

        # 2. Running job without job_id or id hides #btnCancelJob
        current_jobs[:] = [
            {
                "serial": serial,
                "title": "Malformed Job",
                "instruction": "No ID",
                "layer": "deterministic",
                "status": "running",
                "progress": 10,
                "logs": ["Running"],
            }
        ]
        _trigger_jobs_refresh(page)
        page.wait_for_function(
            """() => {
                const el = document.querySelector(
                    '#accordion-panel-fleet-job .fleet-summary-table .fleet-summary-row__val'
                );
                return Boolean(el && el.textContent.trim() === '—');
            }""",
            timeout=5_000,
        )
        assert page.locator("#btnCancelJob").count() == 0

        # 3. Failed cancel request surfaces a fail toast without unhandled page errors
        current_jobs[:] = [
            {
                "job_id": "job-running-02",
                "serial": serial,
                "title": "Running QA",
                "instruction": "Run check",
                "layer": "deterministic",
                "status": "running",
                "progress": 40,
                "logs": ["Running"],
            }
        ]
        cancel_response["status"] = 500
        cancel_response["body"] = {"detail": "Cancel backend unavailable"}
        _trigger_jobs_refresh(page)

        cancel_btn.wait_for(state="visible", timeout=5_000)
        cancel_btn.click()
        fail_toast = page.locator(".toast.is-fail").last
        fail_toast.wait_for(state="visible", timeout=5_000)
        assert "Cancel backend unavailable" in fail_toast.inner_text()
        assert len(cancel_calls) == 2
        assert page_errors == []
