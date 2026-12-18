"""Playwright UI tests for Audit Bundle AbortController cancellation and busy states."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _open_qa_cockpit(page: Any, live_server_url: str) -> None:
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


def _install_audit_fetch_controller(page: Any) -> None:
    """Wrap window.fetch to hold POST /api/audit-bundle calls and observe AbortSignal."""
    page.evaluate(
        """() => {
            const origFetch = window.fetch.bind(window);
            const calls = [];
            window.__auditFetchControl = {
                calls,
                resolve(index, payload) {
                    const entry = calls[index];
                    if (!entry || entry.settled) return false;
                    entry.settled = true;
                    entry.resolve(
                        new Response(JSON.stringify(payload), {
                            status: 200,
                            headers: { 'Content-Type': 'application/json' },
                        })
                    );
                    return true;
                },
                restore() {
                    window.fetch = origFetch;
                },
            };
            window.fetch = (input, init = {}) => {
                const url = typeof input === 'string' ? input : input.url;
                const method = (init && init.method ? init.method : 'GET').toUpperCase();
                if (url && url.includes('/api/audit-bundle') && method === 'POST') {
                    let parsedBody = {};
                    try {
                        parsedBody = JSON.parse(init.body || '{}');
                    } catch {
                        parsedBody = {};
                    }
                    const entry = {
                        body: parsedBody,
                        aborted: false,
                        settled: false,
                        resolve: null,
                        reject: null,
                    };
                    calls.push(entry);
                    return new Promise((resolve, reject) => {
                        entry.resolve = resolve;
                        entry.reject = reject;
                        const sig = init && init.signal;
                        const onAbort = () => {
                            entry.aborted = true;
                            if (!entry.settled) {
                                entry.settled = true;
                                reject(new DOMException('Aborted', 'AbortError'));
                            }
                        };
                        if (sig) {
                            if (sig.aborted) {
                                onAbort();
                                return;
                            }
                            sig.addEventListener('abort', onAbort, { once: true });
                        }
                    });
                }
                return origFetch(input, init);
            };
        }"""
    )


def _make_bundle(
    bundle_id: str,
    *,
    scope: str = "issues",
    sheet_mode: str = "single",
    serials: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "bundle_id": bundle_id,
        "contact_sheet_files": [],
        "archive_filename": f"audit-bundle-{bundle_id}.zip",
        "fix_plan_md": f"# Fix Plan {bundle_id}\n- scope={scope}\n- sheet={sheet_mode}\n",
        "audit_json": {
            "schema": "devicelab.audit_bundle.v1",
            "bundleId": bundle_id,
            "targetUrl": "http://localhost:3000",
            "scope": scope,
            "sheetMode": sheet_mode,
            "serials": serials,
            "summary": {
                "totalDevices": 2,
                "failedDevices": 1,
                "passedDevices": 1,
            },
            "devices": [],
            "contactSheetFiles": [],
        },
    }


def test_secondary_audit_triggers_show_busy_state_while_in_flight(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#btnVisualQaAudit and #btnCompareAudit show disabled/.is-loading/aria-busy while running."""
    with browser_page(width=1280, height=800) as page:
        _open_qa_cockpit(page, live_server_url)
        _install_audit_fetch_controller(page)

        # 1. Inspector trigger: #btnVisualQaAudit
        visual_btn = page.locator("#btnVisualQaAudit")
        visual_btn.wait_for(state="visible", timeout=5_000)
        visual_btn.click()

        page.wait_for_function("() => window.__auditFetchControl.calls.length === 1", timeout=5_000)
        visual_busy = page.evaluate(
            """() => {
                const btn = document.getElementById('btnVisualQaAudit');
                return {
                    disabled: btn.disabled,
                    loading: btn.classList.contains('is-loading'),
                    ariaBusy: btn.getAttribute('aria-busy'),
                };
            }"""
        )
        assert visual_busy == {"disabled": True, "loading": True, "ariaBusy": "true"}

        page.evaluate(
            "(payload) => window.__auditFetchControl.resolve(0, payload)",
            _make_bundle("bundle-visual-01"),
        )
        page.wait_for_selector("#auditModal[open]", timeout=5_000)
        visual_idle = page.evaluate(
            """() => {
                const btn = document.getElementById('btnVisualQaAudit');
                return {
                    disabled: btn.disabled,
                    loading: btn.classList.contains('is-loading'),
                    ariaBusy: btn.getAttribute('aria-busy'),
                };
            }"""
        )
        assert visual_idle == {"disabled": False, "loading": False, "ariaBusy": None}

        page.click("#btnCloseAuditModal")
        page.wait_for_function(
            "() => !document.getElementById('auditModal').open",
            timeout=5_000,
        )

        # 2. Compare view trigger: #btnCompareAudit
        page.click('[data-view="compare"]')
        compare_btn = page.locator("#btnCompareAudit")
        compare_btn.wait_for(state="visible", timeout=5_000)
        compare_btn.click()

        page.wait_for_function("() => window.__auditFetchControl.calls.length === 2", timeout=5_000)
        compare_busy = page.evaluate(
            """() => {
                const btn = document.getElementById('btnCompareAudit');
                return {
                    disabled: btn.disabled,
                    loading: btn.classList.contains('is-loading'),
                    ariaBusy: btn.getAttribute('aria-busy'),
                };
            }"""
        )
        assert compare_busy == {"disabled": True, "loading": True, "ariaBusy": "true"}

        page.evaluate(
            "(payload) => window.__auditFetchControl.resolve(1, payload)",
            _make_bundle("bundle-compare-02"),
        )
        page.wait_for_selector("#auditModal[open]", timeout=5_000)
        compare_idle = page.evaluate(
            """() => {
                const btn = document.getElementById('btnCompareAudit');
                return {
                    disabled: btn.disabled,
                    loading: btn.classList.contains('is-loading'),
                    ariaBusy: btn.getAttribute('aria-busy'),
                };
            }"""
        )
        assert compare_idle == {"disabled": False, "loading": False, "ariaBusy": None}


def test_in_modal_option_switch_shows_busy_banner_and_keeps_controls_interactive(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """In-modal scope/sheet switch sets aria-busy, shows status banner, and disables exports."""
    with browser_page(width=1280, height=800) as page:
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)

        _install_audit_fetch_controller(page)

        # Trigger in-modal scope switch while holding request in flight
        page.click('#auditModal [data-scope="all"]')
        page.wait_for_function("() => window.__auditFetchControl.calls.length === 1", timeout=5_000)

        busy_state = page.evaluate(
            """() => {
                const modal = document.getElementById('auditModal');
                const body = document.getElementById('auditModalBody');
                const banner = document.getElementById('auditModalStatusBanner');
                const scopeBtns = [...document.querySelectorAll('#auditModal [data-scope]')];
                const sheetBtns = [...document.querySelectorAll('#auditModal [data-sheet]')];
                const closeBtn = document.getElementById('btnCloseAuditModal');
                const zipBtn = document.getElementById('btnDownloadZip');
                const copyBtn = document.getElementById('btnCopyMd');
                const moreBtn = document.getElementById('btnAuditMoreExports');
                return {
                    modalAriaBusy: modal.getAttribute('aria-busy'),
                    modalLoading: modal.classList.contains('is-loading'),
                    bodyAriaBusy: body.getAttribute('aria-busy'),
                    bodyLoading: body.classList.contains('is-loading'),
                    bannerHidden: banner.hidden,
                    bannerRole: banner.getAttribute('role'),
                    bannerAriaLive: banner.getAttribute('aria-live'),
                    bannerVisible: banner.getBoundingClientRect().height > 0,
                    scopeEnabled: scopeBtns.every((b) => !b.disabled),
                    sheetEnabled: sheetBtns.every((b) => !b.disabled),
                    closeEnabled: !closeBtn.disabled,
                    zipDisabled:
                        zipBtn.classList.contains('is-disabled') &&
                        zipBtn.getAttribute('aria-disabled') === 'true',
                    copyDisabled: copyBtn.disabled,
                    moreDisabled: moreBtn.disabled,
                };
            }"""
        )
        assert busy_state == {
            "modalAriaBusy": "true",
            "modalLoading": True,
            "bodyAriaBusy": "true",
            "bodyLoading": True,
            "bannerHidden": False,
            "bannerRole": "status",
            "bannerAriaLive": "polite",
            "bannerVisible": True,
            "scopeEnabled": True,
            "sheetEnabled": True,
            "closeEnabled": True,
            "zipDisabled": True,
            "copyDisabled": True,
            "moreDisabled": True,
        }

        # Settle request and verify busy state clears and exports re-enable
        page.evaluate(
            "(payload) => window.__auditFetchControl.resolve(0, payload)",
            _make_bundle("bundle-scope-all", scope="all"),
        )
        page.wait_for_function(
            "() => !document.getElementById('auditModalBody').classList.contains('is-loading')",
            timeout=5_000,
        )

        settled_state = page.evaluate(
            """() => {
                const modal = document.getElementById('auditModal');
                const body = document.getElementById('auditModalBody');
                const banner = document.getElementById('auditModalStatusBanner');
                const zipBtn = document.getElementById('btnDownloadZip');
                const copyBtn = document.getElementById('btnCopyMd');
                const moreBtn = document.getElementById('btnAuditMoreExports');
                return {
                    modalAriaBusy: modal.getAttribute('aria-busy'),
                    bodyAriaBusy: body.getAttribute('aria-busy'),
                    bannerHidden: banner.hidden,
                    zipDisabled: zipBtn.classList.contains('is-disabled'),
                    copyDisabled: copyBtn.disabled,
                    moreDisabled: moreBtn.disabled,
                };
            }"""
        )
        assert settled_state == {
            "modalAriaBusy": None,
            "bodyAriaBusy": None,
            "bannerHidden": True,
            "zipDisabled": False,
            "copyDisabled": False,
            "moreDisabled": False,
        }


def test_overlapping_audit_requests_abort_stale_without_error_toast(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Two overlapping requests abort the first cleanly and retain only the second bundle."""
    with browser_page(width=1280, height=800) as page:
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)

        # Switch to fix-plan.md tab so rendered body reflects bundle_id directly
        page.click("#auditTabMd")
        _install_audit_fetch_controller(page)

        # First in-modal request: scope=all
        page.click('#auditModal [data-scope="all"]')
        page.wait_for_function("() => window.__auditFetchControl.calls.length === 1", timeout=5_000)

        # Second overlapping request before first finishes: sheet=per_device
        page.click('#auditModal [data-sheet="per_device"]')
        page.wait_for_function("() => window.__auditFetchControl.calls.length === 2", timeout=5_000)

        first_aborted = page.evaluate("() => window.__auditFetchControl.calls[0].aborted")
        second_aborted = page.evaluate("() => window.__auditFetchControl.calls[1].aborted")
        assert first_aborted is True
        assert second_aborted is False

        # Resolve the second (latest) request
        page.evaluate(
            "(payload) => window.__auditFetchControl.resolve(1, payload)",
            _make_bundle("bundle-latest-02", scope="all", sheet_mode="per_device"),
        )
        page.wait_for_function(
            """() => {
                const body = document.getElementById('auditModalBody');
                return Boolean(body && body.textContent.includes('Fix Plan bundle-latest-02'));
            }""",
            timeout=5_000,
        )

        # Confirm modal content, download link (backed by state.lastBundle), and zero error toasts
        snapshot = page.evaluate(
            """() => ({
                zipHref: document.getElementById('btnDownloadZip')?.getAttribute('href') || '',
                bodyText: document.getElementById('auditModalBody')?.textContent || '',
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
                bodyBusy: document.getElementById('auditModalBody')?.getAttribute('aria-busy'),
                bannerHidden: document.getElementById('auditModalStatusBanner')?.hidden,
            })"""
        )
        assert "bundle-latest-02" in snapshot["zipHref"]
        assert "Fix Plan bundle-latest-02" in snapshot["bodyText"]
        assert snapshot["failToastCount"] == 0
        assert snapshot["bodyBusy"] is None
        assert snapshot["bannerHidden"] is True


def test_closing_audit_modal_aborts_in_flight_request_cleanly(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Closing #auditModal during an in-flight request aborts it without reopening or toasting."""
    with browser_page(width=1280, height=800) as page:
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)

        _install_audit_fetch_controller(page)

        page.click('#auditModal [data-scope="all"]')
        page.wait_for_function("() => window.__auditFetchControl.calls.length === 1", timeout=5_000)

        # Close modal while request is still in flight
        page.click("#btnCloseAuditModal")
        page.wait_for_function(
            """() =>
                !document.getElementById('auditModal').open &&
                window.__auditFetchControl.calls[0].aborted === true""",
            timeout=5_000,
        )

        result = page.evaluate(
            """() => ({
                aborted: window.__auditFetchControl.calls[0].aborted,
                modalOpen: document.getElementById('auditModal').open,
                modalBusy: document.getElementById('auditModal')?.getAttribute('aria-busy'),
                bodyBusy: document.getElementById('auditModalBody')?.getAttribute('aria-busy'),
                bannerHidden: document.getElementById('auditModalStatusBanner')?.hidden,
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
            })"""
        )
        assert result == {
            "aborted": True,
            "modalOpen": False,
            "modalBusy": None,
            "bodyBusy": None,
            "bannerHidden": True,
            "failToastCount": 0,
        }


def test_loading_history_bundle_aborts_in_flight_generation(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Selecting a saved history bundle aborts an in-flight generation without abort toast."""
    with browser_page(width=1280, height=800) as page:
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.click("#auditTabMd")

        # Stub a saved history bundle file response
        saved_id = "history-saved-01"
        saved_json = _make_bundle(saved_id, scope="issues", sheet_mode="single")["audit_json"]
        page.route(
            f"**/api/audit-bundle/{saved_id}/file/audit-bundle.json",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(saved_json),
            ),
        )
        page.route(
            f"**/api/audit-bundle/{saved_id}/file/fix-plan.md",
            lambda route: route.fulfill(
                status=200,
                content_type="text/plain; charset=utf-8",
                body="# Saved History Plan\n",
            ),
        )

        # Inject option into #auditHistorySelect
        page.evaluate(
            """(id) => {
                const select = document.getElementById('auditHistorySelect');
                const opt = document.createElement('option');
                opt.value = id;
                opt.textContent = id;
                select.appendChild(opt);
            }""",
            saved_id,
        )

        _install_audit_fetch_controller(page)

        # Start an in-modal generation request, then immediately pick history
        page.click('#auditModal [data-scope="all"]')
        page.wait_for_function("() => window.__auditFetchControl.calls.length === 1", timeout=5_000)

        page.select_option("#auditHistorySelect", saved_id)
        page.wait_for_function(
            """() => {
                const body = document.getElementById('auditModalBody');
                return Boolean(body && body.textContent.includes('Saved History Plan'));
            }""",
            timeout=5_000,
        )

        result = page.evaluate(
            """() => ({
                aborted: window.__auditFetchControl.calls[0].aborted,
                zipHref: document.getElementById('btnDownloadZip')?.getAttribute('href') || '',
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
                bodyBusy: document.getElementById('auditModalBody')?.getAttribute('aria-busy'),
                bannerHidden: document.getElementById('auditModalStatusBanner')?.hidden,
            })"""
        )
        assert result["aborted"] is True
        assert saved_id in result["zipHref"]
        assert result["failToastCount"] == 0
        assert result["bodyBusy"] is None
        assert result["bannerHidden"] is True
