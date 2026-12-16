"""Playwright tests for apiPost timeout guards and partial /api/qa/sync error surfacing."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _open_cockpit(page: Any, live_server_url: str) -> None:
    page.goto(f"{live_server_url}/?mode=qa", wait_until="domcontentloaded")
    page.locator(".device-card").first.wait_for(state="visible", timeout=10_000)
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


def test_sync_all_surfaces_partial_navigation_failure(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(width=1280, height=800) as page:
        _open_cockpit(page, live_server_url)

        first_card = page.locator(".device-card").first
        first_serial = first_card.get_attribute("data-serial")
        assert first_serial
        first_name = first_card.locator(".device-name").inner_text().strip()

        def _handle_sync(route: Any) -> None:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    [
                        {
                            "serial": first_serial,
                            "url": "https://gist.github.com/example",
                            "latency_ms": 120,
                            "lcp_sec": 0.4,
                            "screenshot_b64": "",
                            "black_screen_detected": False,
                            "qa_issues": [],
                            "navigated": False,
                            "navigation_method": "none",
                            "navigation_error": (
                                "WebKit Inspector target unavailable; WDA open_url failed"
                            ),
                        }
                    ]
                ),
            )

        page.route("**/api/qa/sync", _handle_sync)
        page.fill("#targetUrlInput", "https://gist.github.com/example")
        page.click("#btnReloadAll")

        warn_toast = page.locator(".toast.is-warn").last
        warn_toast.wait_for(state="visible", timeout=5_000)
        toast_text = warn_toast.inner_text()
        assert "一部端末で" in toast_text
        assert first_name in toast_text
        assert "WDA open_url failed" in toast_text
        assert page.locator(".toast.is-pass").count() == 0

        btn_state = page.evaluate(
            """() => {
                const btn = document.getElementById('btnReloadAll');
                return {
                    disabled: btn.disabled,
                    loading: btn.classList.contains('is-loading'),
                    busy: btn.getAttribute('aria-busy'),
                };
            }"""
        )
        assert btn_state == {"disabled": False, "loading": False, "busy": None}


def test_visual_qa_timeout_releases_loader_and_in_flight_guard(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(width=1280, height=800) as page:
        _open_cockpit(page, live_server_url)

        page.evaluate(
            """() => {
                window.__DEVICELAB_API_POST_TIMEOUT_MS = 150;
                window.__origFetch = window.fetch.bind(window);
                window.fetch = (input, init = {}) => {
                    const url = typeof input === 'string' ? input : input.url;
                    if (url && url.includes('/api/qa/visual')) {
                        return new Promise((_resolve, reject) => {
                            const sig = init && init.signal;
                            if (sig && sig.aborted) {
                                reject(new DOMException('Aborted', 'AbortError'));
                                return;
                            }
                            sig?.addEventListener(
                                'abort',
                                () => reject(new DOMException('Aborted', 'AbortError')),
                                { once: true }
                            );
                        });
                    }
                    return window.__origFetch(input, init);
                };
            }"""
        )

        page.click("#btnVisualQa")

        fail_toast = page.locator(".toast.is-fail").last
        fail_toast.wait_for(state="visible", timeout=5_000)
        assert "Visual QA failed: Request timed out" in fail_toast.inner_text()

        btn_state = page.evaluate(
            """() => {
                const btn = document.getElementById('btnVisualQa');
                return {
                    disabled: btn.disabled,
                    loading: btn.classList.contains('is-loading'),
                    busy: btn.getAttribute('aria-busy'),
                };
            }"""
        )
        assert btn_state == {"disabled": False, "loading": False, "busy": None}

        # Verify button can be re-triggered immediately after timeout recovery.
        page.evaluate("() => { window.fetch = window.__origFetch; }")
        page.route(
            "**/api/qa/visual",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({}),
            ),
        )
        page.click("#btnVisualQa")
        warn_toast = page.locator(".toast.is-warn").last
        warn_toast.wait_for(state="visible", timeout=5_000)
        assert "Visual QA スキャン完了" in warn_toast.inner_text()


def test_audit_bundle_timeout_releases_loader_and_shows_error(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(width=1280, height=800) as page:
        _open_cockpit(page, live_server_url)

        page.evaluate(
            """() => {
                window.__DEVICELAB_API_POST_TIMEOUT_MS = 150;
                const origFetch = window.fetch.bind(window);
                window.fetch = (input, init = {}) => {
                    const url = typeof input === 'string' ? input : input.url;
                    if (url && url.includes('/api/audit-bundle')) {
                        return new Promise((_resolve, reject) => {
                            const sig = init && init.signal;
                            if (sig && sig.aborted) {
                                reject(new DOMException('Aborted', 'AbortError'));
                                return;
                            }
                            sig?.addEventListener(
                                'abort',
                                () => reject(new DOMException('Aborted', 'AbortError')),
                                { once: true }
                            );
                        });
                    }
                    return origFetch(input, init);
                };
            }"""
        )

        page.click("#btnAuditBundle")

        fail_toast = page.locator(".toast.is-fail").last
        fail_toast.wait_for(state="visible", timeout=5_000)
        assert "監査バンドル生成失敗: Request timed out" in fail_toast.inner_text()

        state_snapshot = page.evaluate(
            """() => {
                const btn = document.getElementById('btnAuditBundle');
                const modal = document.getElementById('auditModal');
                return {
                    disabled: btn.disabled,
                    loading: btn.classList.contains('is-loading'),
                    busy: btn.getAttribute('aria-busy'),
                    modalOpen: Boolean(modal && modal.open),
                };
            }"""
        )
        assert state_snapshot == {
            "disabled": False,
            "loading": False,
            "busy": None,
            "modalOpen": False,
        }
