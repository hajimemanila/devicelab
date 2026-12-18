"""Playwright UI tests for inline Fleet target URL chip, submit guard, and pill tooltips."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _pause_live_monitor(page: Any) -> None:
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


def _open_fleet_mode(page: Any, live_server_url: str) -> None:
    page.goto(f"{live_server_url}/?mode=fleet", wait_until="domcontentloaded")
    page.locator(".device-card").first.wait_for(state="visible", timeout=10_000)
    page.locator("#fleetBar").wait_for(state="visible", timeout=5_000)
    _pause_live_monitor(page)


def test_fleet_target_url_chip_sync_inline_edit_escape_and_dispatch(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Fleet mode keeps #urlForm hidden while syncing and editing target URL inline."""
    dispatched_payloads: list[dict[str, Any]] = []

    with browser_page(width=1280, height=720) as page:
        def _handle_dispatch(route: Any) -> None:
            body = route.request.post_data_json or {}
            dispatched_payloads.append(body)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps([]),
            )

        page.route("**/api/fleet/dispatch", _handle_dispatch)

        # Start in Web QA, set a custom URL, and switch to Fleet mode
        page.goto(f"{live_server_url}/?mode=qa", wait_until="domcontentloaded")
        page.locator(".device-card").first.wait_for(state="visible", timeout=10_000)
        _pause_live_monitor(page)

        page.fill("#targetUrlInput", "http://localhost:4173/checkout")
        page.click('[data-mode="fleet"]')
        page.locator("#fleetBar").wait_for(state="visible", timeout=5_000)

        # #urlForm stays hidden while #btnFleetTargetUrl reflects #targetUrlInput
        assert not page.locator("#urlForm").is_visible()
        assert page.locator("#btnFleetTargetUrl").is_visible()
        assert (
            page.locator("#fleetTargetUrlValue").inner_text().strip()
            == "http://localhost:4173/checkout"
        )

        # Click chip -> inline URL input opens in place; Escape cancels and restores focus
        page.click("#btnFleetTargetUrl")
        url_input = page.locator("#fleetTargetUrlInput")
        url_input.wait_for(state="visible", timeout=5_000)
        assert not page.locator("#btnFleetTargetUrl").is_visible()

        url_input.fill("http://localhost:9999/should-cancel")
        url_input.press("Escape")

        page.locator("#btnFleetTargetUrl").wait_for(state="visible", timeout=5_000)
        assert not url_input.is_visible()
        assert (
            page.locator("#fleetTargetUrlValue").inner_text().strip()
            == "http://localhost:4173/checkout"
        )
        assert (
            page.evaluate("() => document.getElementById('targetUrlInput').value")
            == "http://localhost:4173/checkout"
        )
        assert page.evaluate("() => document.activeElement?.id") == "btnFleetTargetUrl"

        # Edit inline and commit with Enter (should NOT submit #fleetForm)
        page.click("#btnFleetTargetUrl")
        url_input.wait_for(state="visible", timeout=5_000)
        url_input.fill("http://localhost:5173/settings")
        url_input.press("Enter")

        page.locator("#btnFleetTargetUrl").wait_for(state="visible", timeout=5_000)
        assert not dispatched_payloads
        assert (
            page.locator("#fleetTargetUrlValue").inner_text().strip()
            == "http://localhost:5173/settings"
        )
        assert (
            page.evaluate("() => document.getElementById('targetUrlInput').value")
            == "http://localhost:5173/settings"
        )
        assert page.evaluate("() => document.activeElement?.id") == "btnFleetTargetUrl"

        # Edit inline and commit via blur (moving focus to #fleetInstruction)
        page.click("#btnFleetTargetUrl")
        url_input.wait_for(state="visible", timeout=5_000)
        url_input.fill("http://localhost:5173/pricing")
        page.locator("#fleetInstruction").focus()

        page.locator("#btnFleetTargetUrl").wait_for(state="visible", timeout=5_000)
        assert (
            page.locator("#fleetTargetUrlValue").inner_text().strip()
            == "http://localhost:5173/pricing"
        )
        assert (
            page.evaluate("() => document.getElementById('targetUrlInput').value")
            == "http://localhost:5173/pricing"
        )

        # Dispatch sends the updated target_url
        page.fill("#fleetInstruction", "Verify pricing cards across fleet")
        with page.expect_response(
            lambda r: "/api/jobs" in r.url and r.status == 200,
            timeout=5_000,
        ):
            page.click("#btnDispatchFleet")

        assert len(dispatched_payloads) == 1
        assert dispatched_payloads[0]["target_url"] == "http://localhost:5173/pricing"
        assert dispatched_payloads[0]["instruction"] == "Verify pricing cards across fleet"


def test_fleet_dispatch_single_flight_guard_and_busy_state_reset(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#btnDispatchFleet locks while POST /api/fleet/dispatch is in flight and resets on finish."""
    with browser_page(width=1280, height=720) as page:
        pending_routes: list[Any] = []
        request_count = 0

        def _handle_dispatch(route: Any) -> None:
            nonlocal request_count
            request_count += 1
            pending_routes.append(route)

        page.route("**/api/fleet/dispatch", _handle_dispatch)
        _open_fleet_mode(page, live_server_url)

        page.fill("#fleetInstruction", "Run fleet health check")
        # Trigger first submit without waiting for response
        page.evaluate("() => document.getElementById('fleetForm').requestSubmit()")

        # Verify busy state on #btnDispatchFleet while dispatch is in flight
        page.wait_for_function(
            """() => {
                const btn = document.getElementById('btnDispatchFleet');
                return Boolean(
                    btn &&
                    btn.disabled &&
                    btn.getAttribute('aria-busy') === 'true' &&
                    btn.classList.contains('is-loading')
                );
            }""",
            timeout=5_000,
        )
        assert request_count == 1
        assert len(pending_routes) == 1

        # Attempt duplicate submits while in flight (form submit event + button click)
        page.evaluate(
            """() => {
                const form = document.getElementById('fleetForm');
                form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                document.getElementById('btnDispatchFleet').click();
            }"""
        )
        assert request_count == 1

        # Fulfill first request (success) and verify busy state clears
        pending_routes.pop(0).fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps([]),
        )
        page.wait_for_function(
            """() => {
                const btn = document.getElementById('btnDispatchFleet');
                return Boolean(
                    btn &&
                    !btn.disabled &&
                    btn.getAttribute('aria-busy') === null &&
                    !btn.classList.contains('is-loading')
                );
            }""",
            timeout=5_000,
        )
        assert request_count == 1

        # Verify busy state also clears when dispatch fails (HTTP 500)
        page.evaluate("() => document.getElementById('fleetForm').requestSubmit()")
        page.wait_for_function(
            """() => {
                const btn = document.getElementById('btnDispatchFleet');
                return Boolean(btn && btn.disabled && btn.getAttribute('aria-busy') === 'true');
            }""",
            timeout=5_000,
        )
        assert request_count == 2
        assert len(pending_routes) == 1
        pending_routes.pop(0).fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"detail": "Simulated dispatch error"}),
        )
        page.wait_for_function(
            """() => {
                const btn = document.getElementById('btnDispatchFleet');
                return Boolean(
                    btn &&
                    !btn.disabled &&
                    btn.getAttribute('aria-busy') === null &&
                    !btn.classList.contains('is-loading')
                );
            }""",
            timeout=5_000,
        )
        assert request_count == 2


@pytest.mark.parametrize(
    ("width", "height"),
    [(1280, 720), (768, 1024), (390, 844)],
    ids=["desktop-1280x720", "tablet-768x1024", "mobile-390x844"],
)
def test_fleet_metric_pills_expose_title_tooltips_across_viewports(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
) -> None:
    """Every Fleet .metric-pill__v span exposes its full unclipped text in title."""
    long_title = (
        "現在の対象URLで全端末のレイアウト崩れ・tap領域・safe-areaを並列検証 "
        "(Checkout & Responsive Audit Pass)"
    )

    with browser_page(width=width, height=height) as page:
        mock_jobs: list[dict[str, Any]] = []

        def _handle_jobs(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(mock_jobs),
            )

        def _handle_dispatch(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(mock_jobs),
            )

        page.route("**/api/jobs", _handle_jobs)
        page.route("**/api/fleet/dispatch", _handle_dispatch)

        _open_fleet_mode(page, live_server_url)
        first_serial = page.locator(".device-card").first.get_attribute("data-serial")
        assert first_serial

        mock_jobs[:] = [
            {
                "job_id": "job-tooltip-01",
                "serial": first_serial,
                "title": long_title,
                "instruction": long_title,
                "layer": "deterministic",
                "status": "running",
                "progress": 65,
                "logs": ["Running tooltip check"],
            }
        ]

        page.fill("#fleetInstruction", long_title)
        with page.expect_response(
            lambda r: "/api/jobs" in r.url and r.status == 200,
            timeout=5_000,
        ):
            page.click("#btnDispatchFleet")

        page.wait_for_function(
            """(expected) => {
                const pills = document.querySelectorAll('.card-metrics--fleet .metric-pill__v');
                return Array.from(pills).some((el) => el.getAttribute('title') === expected);
            }""",
            arg=long_title,
            timeout=5_000,
        )

        metrics = page.evaluate(
            """() => {
                const pills = Array.from(
                    document.querySelectorAll('.card-metrics--fleet .metric-pill__v')
                ).map((el) => ({
                    text: el.textContent.trim(),
                    title: el.getAttribute('title'),
                }));
                return {
                    pills,
                    docScrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: window.innerWidth,
                };
            }"""
        )

        assert metrics["pills"], "Expected Fleet metric pills to be rendered"
        for pill in metrics["pills"]:
            assert pill["title"] == pill["text"], pill
        assert any(pill["title"] == long_title for pill in metrics["pills"]), metrics["pills"]
        assert metrics["docScrollWidth"] <= metrics["viewportWidth"], metrics
