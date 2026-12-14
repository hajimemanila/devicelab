"""Multi-viewport Playwright smoke tests for Grid mode, modals, and standalone PWA."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = pytest.mark.ui

STANDALONE_SAFE_AREA_INSETS: dict[str, int] = {
    "top": 47,
    "right": 0,
    "bottom": 34,
    "left": 0,
}


@dataclass(frozen=True)
class ViewportCase:
    name: str
    width: int
    height: int
    has_touch: bool = True
    standalone: bool = False
    safe_area_insets: dict[str, int] | None = None


VIEWPORT_CASES: tuple[ViewportCase, ...] = (
    ViewportCase(name="mobile-portrait", width=390, height=844, has_touch=True),
    ViewportCase(name="mobile-landscape", width=844, height=390, has_touch=True),
    ViewportCase(name="tablet-portrait", width=768, height=1024, has_touch=True),
    ViewportCase(name="tablet-landscape", width=1024, height=768, has_touch=True),
    ViewportCase(
        name="standalone-pwa",
        width=390,
        height=844,
        has_touch=True,
        standalone=True,
        safe_area_insets=STANDALONE_SAFE_AREA_INSETS,
    ),
)


def _set_mobile_chrome_expanded(page: Any, *, expanded: bool) -> None:
    """Expand or collapse #btnToggleMobileChrome if it is visible at this viewport."""
    toggle = page.locator("#btnToggleMobileChrome")
    if not toggle.is_visible():
        return
    is_expanded = toggle.get_attribute("aria-expanded") == "true"
    if is_expanded != expanded:
        toggle.click()
        expected = "true" if expanded else "false"
        page.wait_for_function(
            """(expected) => {
                const el = document.getElementById('btnToggleMobileChrome');
                return Boolean(el && el.getAttribute('aria-expanded') === expected);
            }""",
            arg=expected,
            timeout=5_000,
        )


def _pause_live_monitor(page: Any) -> None:
    """Pause live auto-polling so DOM layout measurements stay deterministic."""
    live_btn = page.locator("#btnLiveMonitor")
    if not live_btn.is_visible():
        _set_mobile_chrome_expanded(page, expanded=True)
    if live_btn.is_visible() and live_btn.get_attribute("aria-pressed") == "true":
        live_btn.click()
        page.wait_for_function(
            """() => {
                const el = document.getElementById('btnLiveMonitor');
                return Boolean(el && el.getAttribute('aria-pressed') === 'false');
            }""",
            timeout=5_000,
        )


def _measure_grid_cockpit(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const rectOf = (el) => {
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {
                    left: r.left,
                    right: r.right,
                    top: r.top,
                    bottom: r.bottom,
                    width: r.width,
                    height: r.height,
                };
            };
            const isVisible = (el) => {
                if (!el || el.hidden) return false;
                const style = getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden') return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            };

            const topBar = document.querySelector('.top-bar');
            const gridView = document.getElementById('gridView');
            const firstCard = document.querySelector('#gridView .device-card');
            const qaBtn = document.querySelector('[data-mode="qa"]');
            const fleetBtn = document.querySelector('[data-mode="fleet"]');
            const qaBar = document.getElementById('qaBar');
            const fleetBar = document.getElementById('fleetBar');
            const visualQaBtn = document.getElementById('btnVisualQa');
            const auditBundleBtn = document.getElementById('btnAuditBundle');
            const fleetInstruction = document.getElementById('fleetInstruction');
            const dispatchFleetBtn = document.getElementById('btnDispatchFleet');

            return {
                viewportWidth: window.innerWidth,
                viewportHeight: window.innerHeight,
                docScrollWidth: document.documentElement.scrollWidth,
                topBarRect: rectOf(topBar),
                gridVisible: isVisible(gridView),
                gridRect: rectOf(gridView),
                firstCardVisible: isVisible(firstCard),
                firstCardRect: rectOf(firstCard),
                qaBtnVisible: isVisible(qaBtn),
                qaBtnRect: rectOf(qaBtn),
                fleetBtnVisible: isVisible(fleetBtn),
                fleetBtnRect: rectOf(fleetBtn),
                qaBarHidden: Boolean(qaBar?.hidden),
                qaBarVisible: isVisible(qaBar),
                qaBarRect: rectOf(qaBar),
                qaBarScrollWidth: qaBar ? qaBar.scrollWidth : 0,
                qaBarClientWidth: qaBar ? qaBar.clientWidth : 0,
                visualQaRect: rectOf(visualQaBtn),
                auditBundleRect: rectOf(auditBundleBtn),
                fleetBarHidden: Boolean(fleetBar?.hidden),
                fleetBarVisible: isVisible(fleetBar),
                fleetBarRect: rectOf(fleetBar),
                fleetBarScrollWidth: fleetBar ? fleetBar.scrollWidth : 0,
                fleetBarClientWidth: fleetBar ? fleetBar.clientWidth : 0,
                fleetInstructionRect: rectOf(fleetInstruction),
                dispatchFleetRect: rectOf(dispatchFleetBtn),
            };
        }"""
    )


def _assert_within_horizontal_viewport(
    rect: dict[str, float] | None,
    viewport_width: float,
    label: str,
    context: dict[str, Any],
) -> None:
    assert rect is not None, (label, context)
    assert rect["width"] > 0 and rect["height"] > 0, (label, rect, context)
    assert rect["left"] >= -0.5, (label, rect, context)
    assert rect["right"] <= viewport_width + 0.5, (label, rect, context)


def _assert_first_card_above_fold(metrics: dict[str, Any]) -> None:
    rect = metrics["firstCardRect"]
    assert metrics["gridVisible"] is True, metrics
    assert metrics["firstCardVisible"] is True, metrics
    _assert_within_horizontal_viewport(rect, metrics["viewportWidth"], "firstCard", metrics)
    assert rect["top"] >= 0, metrics
    assert rect["top"] < metrics["viewportHeight"], metrics
    visible_height = min(rect["bottom"], metrics["viewportHeight"]) - rect["top"]
    assert visible_height >= 80, (visible_height, metrics)


@pytest.mark.parametrize("case", VIEWPORT_CASES, ids=lambda c: c.name)
def test_grid_mode_web_qa_and_fleet_dispatch_responsive_layout(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    case: ViewportCase,
) -> None:
    """Grid mode stays overflow-free with above-the-fold first card in Web QA and Fleet Dispatch."""
    with browser_page(
        case.width,
        case.height,
        has_touch=case.has_touch,
        standalone=case.standalone,
        safe_area_insets=case.safe_area_insets,
    ) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # 1. Default initial Web QA view in #gridView
        initial = _measure_grid_cockpit(page)
        assert initial["docScrollWidth"] <= initial["viewportWidth"], initial
        _assert_within_horizontal_viewport(
            initial["topBarRect"], initial["viewportWidth"], "topBar", initial
        )
        _assert_within_horizontal_viewport(
            initial["gridRect"], initial["viewportWidth"], "gridView", initial
        )
        assert initial["qaBtnVisible"] is True, initial
        assert initial["fleetBtnVisible"] is True, initial
        _assert_within_horizontal_viewport(
            initial["qaBtnRect"], initial["viewportWidth"], "qaBtn", initial
        )
        _assert_within_horizontal_viewport(
            initial["fleetBtnRect"], initial["viewportWidth"], "fleetBtn", initial
        )
        _assert_first_card_above_fold(initial)

        # 2. Reveal #qaBar (expanding compact mobile chrome if present) and verify controls
        _set_mobile_chrome_expanded(page, expanded=True)
        qa_metrics = _measure_grid_cockpit(page)
        assert qa_metrics["docScrollWidth"] <= qa_metrics["viewportWidth"], qa_metrics
        assert qa_metrics["qaBarHidden"] is False, qa_metrics
        assert qa_metrics["qaBarVisible"] is True, qa_metrics
        assert qa_metrics["fleetBarHidden"] is True, qa_metrics
        assert qa_metrics["qaBarScrollWidth"] <= qa_metrics["qaBarClientWidth"] + 1, qa_metrics
        _assert_within_horizontal_viewport(
            qa_metrics["visualQaRect"], qa_metrics["viewportWidth"], "btnVisualQa", qa_metrics
        )
        _assert_within_horizontal_viewport(
            qa_metrics["auditBundleRect"],
            qa_metrics["viewportWidth"],
            "btnAuditBundle",
            qa_metrics,
        )

        # 3. Switch to Fleet Dispatch mode and verify #fleetBar + Grid card visibility
        _set_mobile_chrome_expanded(page, expanded=False)
        page.click('[data-mode="fleet"]')
        page.wait_for_selector("#fleetBar:not([hidden])", timeout=5_000)
        fleet_metrics = _measure_grid_cockpit(page)
        assert fleet_metrics["docScrollWidth"] <= fleet_metrics["viewportWidth"], fleet_metrics
        assert fleet_metrics["qaBarHidden"] is True, fleet_metrics
        assert fleet_metrics["fleetBarHidden"] is False, fleet_metrics
        assert fleet_metrics["fleetBarVisible"] is True, fleet_metrics
        assert fleet_metrics["fleetBarScrollWidth"] <= fleet_metrics["fleetBarClientWidth"] + 1, (
            fleet_metrics
        )
        _assert_within_horizontal_viewport(
            fleet_metrics["fleetInstructionRect"],
            fleet_metrics["viewportWidth"],
            "fleetInstruction",
            fleet_metrics,
        )
        _assert_within_horizontal_viewport(
            fleet_metrics["dispatchFleetRect"],
            fleet_metrics["viewportWidth"],
            "btnDispatchFleet",
            fleet_metrics,
        )
        _assert_first_card_above_fold(fleet_metrics)

        # 4. Return to Web QA mode cleanly
        page.click('[data-mode="qa"]')
        page.wait_for_function(
            """() => {
                const qaBar = document.getElementById('qaBar');
                const fleetBar = document.getElementById('fleetBar');
                return Boolean(qaBar && !qaBar.hidden && fleetBar && fleetBar.hidden);
            }""",
            timeout=5_000,
        )
        returned = _measure_grid_cockpit(page)
        assert returned["qaBarHidden"] is False, returned
        assert returned["fleetBarHidden"] is True, returned
        assert returned["docScrollWidth"] <= returned["viewportWidth"], returned


@pytest.mark.parametrize("case", VIEWPORT_CASES, ids=lambda c: c.name)
def test_grid_modals_usability_and_dismissal_across_viewports(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    case: ViewportCase,
) -> None:
    """#auditModal and #liveTouchModal stay within viewport, show header/body, and close cleanly."""
    with browser_page(
        case.width,
        case.height,
        has_touch=case.has_touch,
        standalone=case.standalone,
        safe_area_insets=case.safe_area_insets,
    ) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        _pause_live_monitor(page)

        # 1. Open #auditModal via #btnAuditBundle
        if not page.locator("#btnAuditBundle").is_visible():
            _set_mobile_chrome_expanded(page, expanded=True)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ):
            page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_function(
            """() => {
                const body = document.getElementById('auditModalBody');
                return Boolean(body && body.getBoundingClientRect().height > 0);
            }""",
            timeout=10_000,
        )

        audit_metrics = page.evaluate(
            """() => {
                const rectOf = (el) => {
                    if (!el) return null;
                    const r = el.getBoundingClientRect();
                    return {
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                    };
                };
                const modal = document.getElementById('auditModal');
                const header = modal?.querySelector('.audit-modal__header');
                const body = document.getElementById('auditModalBody');
                const closeBtn = document.getElementById('btnCloseAuditModal');
                return {
                    viewportWidth: window.innerWidth,
                    viewportHeight: window.innerHeight,
                    docScrollWidth: document.documentElement.scrollWidth,
                    modalOpen: Boolean(modal?.open),
                    modalRect: rectOf(modal),
                    modalScrollWidth: modal ? modal.scrollWidth : 0,
                    modalClientWidth: modal ? modal.clientWidth : 0,
                    headerRect: rectOf(header),
                    bodyRect: rectOf(body),
                    closeBtnRect: rectOf(closeBtn),
                };
            }"""
        )

        assert audit_metrics["modalOpen"] is True, audit_metrics
        assert audit_metrics["docScrollWidth"] <= audit_metrics["viewportWidth"], audit_metrics
        assert audit_metrics["modalScrollWidth"] <= audit_metrics["modalClientWidth"] + 1, (
            audit_metrics
        )
        _assert_within_horizontal_viewport(
            audit_metrics["modalRect"],
            audit_metrics["viewportWidth"],
            "auditModal",
            audit_metrics,
        )
        _assert_within_horizontal_viewport(
            audit_metrics["headerRect"],
            audit_metrics["viewportWidth"],
            "auditModalHeader",
            audit_metrics,
        )
        _assert_within_horizontal_viewport(
            audit_metrics["bodyRect"],
            audit_metrics["viewportWidth"],
            "auditModalBody",
            audit_metrics,
        )
        _assert_within_horizontal_viewport(
            audit_metrics["closeBtnRect"],
            audit_metrics["viewportWidth"],
            "btnCloseAuditModal",
            audit_metrics,
        )

        # Close #auditModal cleanly
        page.click("#btnCloseAuditModal")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)
        assert page.evaluate("() => Boolean(document.getElementById('auditModal')?.open)") is False

        # Collapse mobile chrome before opening #liveTouchModal from a device card
        _set_mobile_chrome_expanded(page, expanded=False)

        # 2. Open #liveTouchModal from the first .device-card
        page.locator(".device-card .btn-open-fullscreen").first.click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)

        lt_metrics = page.evaluate(
            """() => {
                const rectOf = (el) => {
                    if (!el) return null;
                    const r = el.getBoundingClientRect();
                    return {
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                    };
                };
                const modal = document.getElementById('liveTouchModal');
                const header = modal?.querySelector('.live-touch-modal__header');
                const stage = document.getElementById('liveTouchStage');
                const closeBtn = document.getElementById('btnCloseLiveTouch');
                return {
                    viewportWidth: window.innerWidth,
                    viewportHeight: window.innerHeight,
                    docScrollWidth: document.documentElement.scrollWidth,
                    modalOpen: Boolean(modal?.open),
                    modalRect: rectOf(modal),
                    modalScrollWidth: modal ? modal.scrollWidth : 0,
                    modalClientWidth: modal ? modal.clientWidth : 0,
                    headerRect: rectOf(header),
                    stageRect: rectOf(stage),
                    closeBtnRect: rectOf(closeBtn),
                };
            }"""
        )

        assert lt_metrics["modalOpen"] is True, lt_metrics
        assert lt_metrics["docScrollWidth"] <= lt_metrics["viewportWidth"], lt_metrics
        assert lt_metrics["modalScrollWidth"] <= lt_metrics["modalClientWidth"] + 1, lt_metrics
        _assert_within_horizontal_viewport(
            lt_metrics["modalRect"],
            lt_metrics["viewportWidth"],
            "liveTouchModal",
            lt_metrics,
        )
        _assert_within_horizontal_viewport(
            lt_metrics["headerRect"],
            lt_metrics["viewportWidth"],
            "liveTouchHeader",
            lt_metrics,
        )
        _assert_within_horizontal_viewport(
            lt_metrics["stageRect"],
            lt_metrics["viewportWidth"],
            "liveTouchStage",
            lt_metrics,
        )
        _assert_within_horizontal_viewport(
            lt_metrics["closeBtnRect"],
            lt_metrics["viewportWidth"],
            "btnCloseLiveTouch",
            lt_metrics,
        )

        # Close #liveTouchModal cleanly
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        assert (
            page.evaluate("() => Boolean(document.getElementById('liveTouchModal')?.open)")
            is False
        )


def test_standalone_pwa_display_mode_and_safe_area_bounds(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Standalone PWA emulation matches display-mode query and keeps safe-area bounds."""
    with browser_page(
        390,
        844,
        has_touch=True,
        standalone=True,
        safe_area_insets=STANDALONE_SAFE_AREA_INSETS,
    ) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        pwa_state = page.evaluate(
            """() => {
                const topBar = document.querySelector('.top-bar');
                const gridView = document.getElementById('gridView');
                const firstCard = document.querySelector('#gridView .device-card');
                const rectOf = (el) => {
                    if (!el) return null;
                    const r = el.getBoundingClientRect();
                    return {
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                    };
                };
                return {
                    standaloneMatch: window.matchMedia('(display-mode: standalone)').matches,
                    navigatorStandalone: Boolean(window.navigator.standalone),
                    browserMatch: window.matchMedia('(display-mode: browser)').matches,
                    viewportWidth: window.innerWidth,
                    viewportHeight: window.innerHeight,
                    docScrollWidth: document.documentElement.scrollWidth,
                    topBarRect: rectOf(topBar),
                    gridRect: rectOf(gridView),
                    firstCardRect: rectOf(firstCard),
                };
            }"""
        )

        assert pwa_state["standaloneMatch"] is True, pwa_state
        assert pwa_state["navigatorStandalone"] is True, pwa_state
        assert pwa_state["docScrollWidth"] <= pwa_state["viewportWidth"], pwa_state
        _assert_within_horizontal_viewport(
            pwa_state["topBarRect"], pwa_state["viewportWidth"], "topBar", pwa_state
        )
        _assert_within_horizontal_viewport(
            pwa_state["gridRect"], pwa_state["viewportWidth"], "gridView", pwa_state
        )
        assert pwa_state["topBarRect"]["top"] >= 0, pwa_state
        assert pwa_state["gridRect"]["top"] >= 0, pwa_state
        assert pwa_state["firstCardRect"] is not None, pwa_state
        assert pwa_state["firstCardRect"]["top"] < pwa_state["viewportHeight"], pwa_state

    # Verify default open_browser_page preserves non-standalone behavior
    with browser_page(390, 844) as default_page:
        default_page.goto(live_server_url, wait_until="networkidle")
        default_page.wait_for_selector(".device-card", timeout=10_000)
        default_standalone = default_page.evaluate(
            "() => window.matchMedia('(display-mode: standalone)').matches"
        )
        assert default_standalone is False


def test_live_touch_modal_guards_ios_from_scrcpy(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """iOS devices show a fallback notice in Live Touch instead of loading ws-scrcpy-web."""
    with browser_page(1280, 800) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-ios-01"]', timeout=10_000)

        page.locator(
            '.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen'
        ).click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)

        ios_state = page.evaluate(
            """() => {
                const iframe = document.getElementById('liveTouchIframe');
                const notice = document.getElementById('liveTouchUnsupportedNotice');
                const pill = document.getElementById('liveTouchStatusPill');
                const ext = document.getElementById('liveTouchExternalLink');
                return {
                    iframeSrc: iframe?.getAttribute('src') || '',
                    iframeHidden: Boolean(iframe?.hidden),
                    noticeHidden: notice ? Boolean(notice.hidden) : true,
                    noticeText: notice?.textContent || '',
                    pillText: pill?.textContent || '',
                    extHidden: Boolean(ext?.hidden),
                };
            }"""
        )
        assert "embed.html" not in ios_state["iframeSrc"], ios_state
        assert ios_state["iframeHidden"] is True, ios_state
        assert ios_state["noticeHidden"] is False, ios_state
        assert "ws-scrcpy-web" in ios_state["noticeText"], ios_state
        assert "iOS" in ios_state["pillText"], ios_state
        assert ios_state["extHidden"] is True, ios_state

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        # Android device still loads ws-scrcpy-web embed.html and hides the notice
        page.locator(
            '.device-card[data-serial="mock-android-01"] .btn-open-fullscreen'
        ).click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)

        android_state = page.evaluate(
            """() => {
                const iframe = document.getElementById('liveTouchIframe');
                const notice = document.getElementById('liveTouchUnsupportedNotice');
                return {
                    iframeSrc: iframe?.getAttribute('src') || '',
                    iframeHidden: Boolean(iframe?.hidden),
                    noticeHidden: notice ? Boolean(notice.hidden) : true,
                };
            }"""
        )
        assert "embed.html" in android_state["iframeSrc"], android_state
        assert android_state["iframeHidden"] is False, android_state
        assert android_state["noticeHidden"] is True, android_state

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
