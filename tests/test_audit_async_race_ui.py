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


def _install_history_diff_fetch_controller(page: Any, *, honor_abort: bool = True) -> None:
    """Wrap window.fetch to hold audit history file & diff GET calls and observe AbortSignal."""
    page.evaluate(
        """(honorAbort) => {
            const origFetch = window.fetch.bind(window);
            const calls = [];
            window.__auditHistoryDiffControl = {
                calls,
                resolveJson(index, payload, status = 200) {
                    const entry = calls[index];
                    if (!entry || entry.settled) return false;
                    entry.settled = true;
                    entry.resolve(
                        new Response(JSON.stringify(payload), {
                            status,
                            headers: { 'Content-Type': 'application/json' },
                        })
                    );
                    return true;
                },
                resolveText(index, text, status = 200) {
                    const entry = calls[index];
                    if (!entry || entry.settled) return false;
                    entry.settled = true;
                    entry.resolve(
                        new Response(text, {
                            status,
                            headers: { 'Content-Type': 'text/plain; charset=utf-8' },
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
                let kind = null;
                if (method === 'GET' && url) {
                    if (url.includes('/api/audit-bundles/diff?')) {
                        kind = 'diff';
                    } else if (url.includes('/file/audit-bundle.json')) {
                        kind = 'bundle_json';
                    } else if (url.includes('/file/fix-plan.md')) {
                        kind = 'fix_plan';
                    }
                }
                if (kind) {
                    const entry = {
                        url,
                        kind,
                        hasSignal: Boolean(init && init.signal),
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
                            if (honorAbort && !entry.settled) {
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
        }""",
        honor_abort,
    )


def _make_diff(
    baseline_id: str,
    target_id: str,
    *,
    resolved: int = 1,
    regressed: int = 0,
    persisting: int = 1,
) -> dict[str, Any]:
    return {
        "baseline": {"bundle_id": baseline_id},
        "target": {"bundle_id": target_id},
        "summary": {
            "resolvedCount": resolved,
            "regressedCount": regressed,
            "persistingCount": persisting,
        },
        "devices": [],
    }


def _stub_audit_history_list(page: Any, bundle_ids: list[str]) -> None:
    """Stub GET /api/audit-bundles so refreshAuditHistory populates state.auditHistory."""
    payload = [
        {
            "bundle_id": bid,
            "route": "/",
            "deviceCount": 2,
            "scope": "issues",
            "sheetMode": "single",
            "archiveFilename": f"audit-bundle-{bid}.zip",
        }
        for bid in bundle_ids
    ]
    page.route(
        "**/api/audit-bundles",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(payload),
        ),
    )


def test_rapid_history_switches_abort_stale_fetches_without_error_toast(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Rapid #auditHistorySelect switches abort 6/6 stale requests and render only the latest."""
    with browser_page(width=1280, height=800) as page:
        _stub_audit_history_list(page, ["hist-01", "hist-02", "hist-03", "base-00"])
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_function(
            """() =>
                [...document.getElementById('auditBaselineSelect').options].some(
                    (opt) => opt.value === 'base-00'
                )""",
            timeout=5_000,
        )
        page.click("#auditTabMd")

        current_bundle_id = page.evaluate(
            """() => {
                const href = document.getElementById('btnDownloadZip')?.getAttribute('href') || '';
                const m = href.match(/\\/api\\/audit-bundle\\/([^/]+)\\//);
                return m ? m[1] : '';
            }"""
        )
        assert current_bundle_id

        _install_history_diff_fetch_controller(page)

        # Select baseline first so each history switch launches diff + json + md (3 requests)
        page.select_option("#auditBaselineSelect", "base-00")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 1",
            timeout=5_000,
        )
        page.evaluate(
            "(payload) => window.__auditHistoryDiffControl.resolveJson(0, payload)",
            _make_diff("base-00", current_bundle_id),
        )
        page.wait_for_selector("#auditDeltaSummary", timeout=5_000)

        # Rapidly switch history across 3 items (9 requests total: 3 per history selection)
        page.select_option("#auditHistorySelect", "hist-01")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 4",
            timeout=5_000,
        )
        page.select_option("#auditHistorySelect", "hist-02")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 7",
            timeout=5_000,
        )
        page.select_option("#auditHistorySelect", "hist-03")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 10",
            timeout=5_000,
        )

        # All 6 requests from hist-01 (indices 1..3) and hist-02 (indices 4..6) must be aborted
        abort_snapshot = page.evaluate(
            """() => window.__auditHistoryDiffControl.calls.slice(1).map((c) => ({
                kind: c.kind,
                url: c.url,
                hasSignal: c.hasSignal,
                aborted: c.aborted,
            }))"""
        )
        stale_calls = abort_snapshot[:6]
        latest_calls = abort_snapshot[6:]
        assert all(c["hasSignal"] for c in abort_snapshot)
        assert sum(1 for c in stale_calls if c["aborted"]) == 6
        assert sum(1 for c in latest_calls if c["aborted"]) == 0

        # Resolve the latest (hist-03) requests (indices 7, 8, 9)
        hist3 = _make_bundle("hist-03")
        hist3_diff = _make_diff("base-00", "hist-03", resolved=3, regressed=0, persisting=0)
        page.evaluate(
            """([auditJson, fixPlanMd, diffPayload]) => {
                const ctrl = window.__auditHistoryDiffControl;
                for (let i = 7; i < ctrl.calls.length; i += 1) {
                    const c = ctrl.calls[i];
                    if (c.kind === 'bundle_json') ctrl.resolveJson(i, auditJson);
                    else if (c.kind === 'fix_plan') ctrl.resolveText(i, fixPlanMd);
                    else if (c.kind === 'diff') ctrl.resolveJson(i, diffPayload);
                }
            }""",
            [hist3["audit_json"], hist3["fix_plan_md"], hist3_diff],
        )
        page.wait_for_function(
            """() => {
                const body = document.getElementById('auditModalBody');
                return Boolean(body && body.textContent.includes('Fix Plan hist-03'));
            }""",
            timeout=5_000,
        )

        final_state = page.evaluate(
            """() => ({
                zipHref: document.getElementById('btnDownloadZip')?.getAttribute('href') || '',
                bodyText: document.getElementById('auditModalBody')?.textContent || '',
                deltaText: document.getElementById('auditDeltaSummary')?.textContent || '',
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
            })"""
        )
        assert "hist-03" in final_state["zipHref"]
        assert "Fix Plan hist-03" in final_state["bodyText"]
        assert "解消 3" in final_state["deltaText"]
        assert final_state["failToastCount"] == 0


def test_out_of_order_history_response_cannot_overwrite_latest_bundle(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Even if a stale history response resolves out of order, sequence guards discard it."""
    with browser_page(width=1280, height=800) as page:
        _stub_audit_history_list(page, ["hist-slow", "hist-fast"])
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_function(
            """() =>
                [...document.getElementById('auditHistorySelect').options].some(
                    (opt) => opt.value === 'hist-slow'
                )""",
            timeout=5_000,
        )
        page.click("#auditTabMd")

        _install_history_diff_fetch_controller(page, honor_abort=False)

        page.select_option("#auditHistorySelect", "hist-slow")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 2",
            timeout=5_000,
        )
        page.select_option("#auditHistorySelect", "hist-fast")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 4",
            timeout=5_000,
        )

        # Resolve hist-fast first (indices 2, 3)
        fast_bundle = _make_bundle("hist-fast")
        page.evaluate(
            """([auditJson, fixPlanMd]) => {
                const ctrl = window.__auditHistoryDiffControl;
                for (const i of [2, 3]) {
                    if (ctrl.calls[i].kind === 'bundle_json') ctrl.resolveJson(i, auditJson);
                    else ctrl.resolveText(i, fixPlanMd);
                }
            }""",
            [fast_bundle["audit_json"], fast_bundle["fix_plan_md"]],
        )
        page.wait_for_function(
            """() => {
                const body = document.getElementById('auditModalBody');
                return Boolean(body && body.textContent.includes('Fix Plan hist-fast'));
            }""",
            timeout=5_000,
        )

        # Now resolve stale hist-slow out of order (indices 0, 1)
        slow_bundle = _make_bundle("hist-slow")
        page.evaluate(
            """([auditJson, fixPlanMd]) => {
                const ctrl = window.__auditHistoryDiffControl;
                for (const i of [0, 1]) {
                    if (ctrl.calls[i].kind === 'bundle_json') ctrl.resolveJson(i, auditJson);
                    else ctrl.resolveText(i, fixPlanMd);
                }
            }""",
            [slow_bundle["audit_json"], slow_bundle["fix_plan_md"]],
        )
        page.wait_for_timeout(150)

        snapshot = page.evaluate(
            """() => ({
                zipHref: document.getElementById('btnDownloadZip')?.getAttribute('href') || '',
                bodyText: document.getElementById('auditModalBody')?.textContent || '',
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
                staleAborted: window.__auditHistoryDiffControl.calls
                    .slice(0, 2)
                    .every((c) => c.aborted),
            })"""
        )
        assert snapshot["staleAborted"] is True
        assert "hist-fast" in snapshot["zipHref"]
        assert "Fix Plan hist-fast" in snapshot["bodyText"]
        assert "Fix Plan hist-slow" not in snapshot["bodyText"]
        assert snapshot["failToastCount"] == 0


def test_rapid_baseline_switches_and_clear_abort_stale_diffs_without_toast(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Rapid #auditBaselineSelect switches abort 2/2 stale diffs, and clearing aborts in-flight."""
    with browser_page(width=1280, height=800) as page:
        _stub_audit_history_list(page, ["base-01", "base-02", "base-03"])
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_function(
            """() =>
                [...document.getElementById('auditBaselineSelect').options].some(
                    (opt) => opt.value === 'base-03'
                )""",
            timeout=5_000,
        )

        current_bundle_id = page.evaluate(
            """() => {
                const href = document.getElementById('btnDownloadZip')?.getAttribute('href') || '';
                const m = href.match(/\\/api\\/audit-bundle\\/([^/]+)\\//);
                return m ? m[1] : '';
            }"""
        )
        assert current_bundle_id

        _install_history_diff_fetch_controller(page)

        # Rapidly switch baseline 3 times
        page.select_option("#auditBaselineSelect", "base-01")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 1",
            timeout=5_000,
        )
        page.select_option("#auditBaselineSelect", "base-02")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 2",
            timeout=5_000,
        )
        page.select_option("#auditBaselineSelect", "base-03")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 3",
            timeout=5_000,
        )

        diff_states = page.evaluate(
            """() => window.__auditHistoryDiffControl.calls.map((c) => ({
                hasSignal: c.hasSignal,
                aborted: c.aborted,
            }))"""
        )
        assert all(c["hasSignal"] for c in diff_states)
        assert diff_states[0]["aborted"] is True
        assert diff_states[1]["aborted"] is True
        assert diff_states[2]["aborted"] is False

        # Resolve latest baseline diff (base-03)
        page.evaluate(
            "(payload) => window.__auditHistoryDiffControl.resolveJson(2, payload)",
            _make_diff("base-03", current_bundle_id, resolved=2, regressed=0, persisting=1),
        )
        page.wait_for_selector("#auditDeltaSummary", timeout=5_000)
        assert "解消 2" in (page.locator("#auditDeltaSummary").text_content() or "")

        # Start a new diff (base-01), then clear baseline selection while in flight
        page.select_option("#auditBaselineSelect", "base-01")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 4",
            timeout=5_000,
        )
        page.select_option("#auditBaselineSelect", "")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls[3].aborted === true",
            timeout=5_000,
        )

        after_clear = page.evaluate(
            """() => ({
                fourthAborted: window.__auditHistoryDiffControl.calls[3].aborted,
                hasDeltaSummary: Boolean(document.getElementById('auditDeltaSummary')),
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
            })"""
        )
        assert after_clear == {
            "fourthAborted": True,
            "hasDeltaSummary": False,
            "failToastCount": 0,
        }


def test_closing_audit_modal_aborts_in_flight_history_and_diff_fetches(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Closing #auditModal during a history + diff load aborts 3/3 in-flight requests cleanly."""
    with browser_page(width=1280, height=800) as page:
        _stub_audit_history_list(page, ["hist-midflight", "base-00"])
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_function(
            """() =>
                [...document.getElementById('auditBaselineSelect').options].some(
                    (opt) => opt.value === 'base-00'
                )""",
            timeout=5_000,
        )

        current_bundle_id = page.evaluate(
            """() => {
                const href = document.getElementById('btnDownloadZip')?.getAttribute('href') || '';
                const m = href.match(/\\/api\\/audit-bundle\\/([^/]+)\\//);
                return m ? m[1] : '';
            }"""
        )
        assert current_bundle_id

        _install_history_diff_fetch_controller(page)

        # Select baseline so history load launches 3 requests (diff + bundle_json + fix_plan)
        page.select_option("#auditBaselineSelect", "base-00")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 1",
            timeout=5_000,
        )
        page.evaluate(
            "(payload) => window.__auditHistoryDiffControl.resolveJson(0, payload)",
            _make_diff("base-00", current_bundle_id),
        )
        page.wait_for_selector("#auditDeltaSummary", timeout=5_000)

        page.select_option("#auditHistorySelect", "hist-midflight")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 4",
            timeout=5_000,
        )

        # Close modal mid-flight
        page.click("#btnCloseAuditModal")
        page.wait_for_function(
            """() =>
                !document.getElementById('auditModal').open &&
                window.__auditHistoryDiffControl.calls.slice(1).every((c) => c.aborted === true)""",
            timeout=5_000,
        )

        result = page.evaluate(
            """() => ({
                abortedCount: window.__auditHistoryDiffControl.calls
                    .slice(1)
                    .filter((c) => c.aborted).length,
                totalMidFlight: window.__auditHistoryDiffControl.calls.slice(1).length,
                modalOpen: document.getElementById('auditModal').open,
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
            })"""
        )
        assert result == {
            "abortedCount": 3,
            "totalMidFlight": 3,
            "modalOpen": False,
            "failToastCount": 0,
        }


def test_new_generation_aborts_in_flight_history_and_diff_fetches(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Starting a new audit generation aborts in-flight history and diff fetches cleanly."""
    with browser_page(width=1280, height=800) as page:
        _stub_audit_history_list(page, ["hist-superseded", "base-00"])
        _open_qa_cockpit(page, live_server_url)
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_function(
            """() =>
                [...document.getElementById('auditBaselineSelect').options].some(
                    (opt) => opt.value === 'base-00'
                )""",
            timeout=5_000,
        )

        current_bundle_id = page.evaluate(
            """() => {
                const href = document.getElementById('btnDownloadZip')?.getAttribute('href') || '';
                const m = href.match(/\\/api\\/audit-bundle\\/([^/]+)\\//);
                return m ? m[1] : '';
            }"""
        )
        assert current_bundle_id

        _install_history_diff_fetch_controller(page)

        page.select_option("#auditBaselineSelect", "base-00")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 1",
            timeout=5_000,
        )
        page.evaluate(
            "(payload) => window.__auditHistoryDiffControl.resolveJson(0, payload)",
            _make_diff("base-00", current_bundle_id),
        )
        page.wait_for_selector("#auditDeltaSummary", timeout=5_000)

        page.select_option("#auditHistorySelect", "hist-superseded")
        page.wait_for_function(
            "() => window.__auditHistoryDiffControl.calls.length === 4",
            timeout=5_000,
        )

        # Trigger a new generation while history + diff fetches are still in flight
        page.click('#auditModal [data-scope="all"]')
        page.wait_for_function(
            """() =>
                window.__auditHistoryDiffControl.calls
                    .slice(1, 4)
                    .every((c) => c.aborted === true)""",
            timeout=5_000,
        )

        result = page.evaluate(
            """() => ({
                abortedCount: window.__auditHistoryDiffControl.calls
                    .slice(1, 4)
                    .filter((c) => c.aborted).length,
                failToastCount: document.querySelectorAll('.toast.is-fail').length,
            })"""
        )
        assert result == {
            "abortedCount": 3,
            "failToastCount": 0,
        }

