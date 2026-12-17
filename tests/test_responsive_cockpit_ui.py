"""Multi-viewport Playwright smoke tests for Grid mode, modals, and standalone PWA."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import (
    assert_first_card_above_fold as _assert_first_card_above_fold,
)
from tests.helpers import (
    assert_within_horizontal_viewport as _assert_within_horizontal_viewport,
)

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]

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
    ViewportCase(name="mobile-compact-portrait", width=360, height=740, has_touch=True),
    ViewportCase(name="mobile-portrait", width=390, height=844, has_touch=True),
    ViewportCase(name="mobile-compact-landscape", width=667, height=375, has_touch=True),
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
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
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
        if case.width <= 844:
            url_form_hidden = page.evaluate(
                "() => getComputedStyle(document.getElementById('urlForm')).display === 'none'"
            )
            assert url_form_hidden is True, (case.name, fleet_metrics)
            assert (
                fleet_metrics["firstCardRect"]["top"]
                <= fleet_metrics["viewportHeight"] * 0.25
            ), (case.name, fleet_metrics)
        if case.height <= 500:
            assert (
                fleet_metrics["firstCardRect"]["bottom"]
                <= fleet_metrics["viewportHeight"] + 1
            ), (case.name, fleet_metrics)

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
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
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
                const optToggle = document.getElementById('btnToggleAuditOptions');
                const footer = modal?.querySelector('.audit-modal__footer');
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
                    optToggleExpanded: optToggle?.getAttribute('aria-expanded'),
                    footerRect: rectOf(footer),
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
        if case.width <= 1024:
            assert audit_metrics["optToggleExpanded"] == "false", audit_metrics
            assert audit_metrics["modalRect"]["width"] >= case.width * 0.95, audit_metrics
            assert audit_metrics["bodyRect"]["height"] >= 140, audit_metrics
            assert audit_metrics["footerRect"]["height"] > 0, audit_metrics
            assert (
                audit_metrics["footerRect"]["bottom"]
                <= audit_metrics["modalRect"]["bottom"] + 1
            ), audit_metrics
            assert (
                audit_metrics["footerRect"]["top"]
                >= audit_metrics["headerRect"]["bottom"] - 1
            ), audit_metrics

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
                const title = document.getElementById('liveTouchTitle');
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
                    titleClientWidth: title ? title.clientWidth : 0,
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
        assert lt_metrics["titleClientWidth"] >= 100, lt_metrics
        assert (
            lt_metrics["closeBtnRect"]["width"] >= 44
            and lt_metrics["closeBtnRect"]["height"] >= 44
        ), lt_metrics["closeBtnRect"]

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


@pytest.mark.parametrize(
    ("width", "height", "safe_area", "min_stage_height"),
    [
        (390, 844, STANDALONE_SAFE_AREA_INSETS, 400),
        (844, 390, {"top": 0, "right": 47, "bottom": 21, "left": 47}, 250),
    ],
)
def test_live_touch_header_standalone_pwa_and_toast_bounds(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    safe_area: dict[str, int],
    min_stage_height: int,
) -> None:
    """Standalone PWA Live Touch header keeps title readable, close 44px, and toast below."""
    with browser_page(
        width,
        height,
        has_touch=True,
        standalone=True,
        safe_area_insets=safe_area,
    ) as page:
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        page.locator(".device-card .btn-open-fullscreen").first.click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)

        # Trigger a toast inside Live Touch modal via text send
        page.click('#liveTouchModal [data-lt-popover="text"]')
        page.fill("#liveTouchTextInput", "hello")
        with page.expect_response("**/api/devices/*/input-text"):
            page.click("#btnLiveTouchSendText")
        page.wait_for_selector("#liveTouchToastStack .toast", timeout=5_000)

        metrics = page.evaluate(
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
                const title = document.getElementById('liveTouchTitle');
                const closeBtn = document.getElementById('btnCloseLiveTouch');
                const stage = document.getElementById('liveTouchStage');
                const toast = document.querySelector('#liveTouchToastStack .toast');
                return {
                    viewportWidth: window.innerWidth,
                    viewportHeight: window.innerHeight,
                    modalRect: rectOf(modal),
                    headerRect: rectOf(header),
                    titleClientWidth: title ? title.clientWidth : 0,
                    closeBtnRect: rectOf(closeBtn),
                    stageRect: rectOf(stage),
                    toastRect: rectOf(toast),
                };
            }"""
        )

        assert metrics["titleClientWidth"] >= 100, metrics
        assert (
            metrics["closeBtnRect"]["width"] >= 44
            and metrics["closeBtnRect"]["height"] >= 44
        ), metrics["closeBtnRect"]
        assert metrics["headerRect"]["top"] >= metrics["modalRect"]["top"] - 1, metrics
        assert metrics["stageRect"]["top"] >= metrics["headerRect"]["bottom"] - 1, metrics
        assert metrics["stageRect"]["height"] >= min_stage_height, metrics
        assert metrics["modalRect"]["left"] >= safe_area["left"] - 1, metrics
        assert (
            metrics["modalRect"]["right"]
            <= metrics["viewportWidth"] - safe_area["right"] + 1
        ), metrics
        assert metrics["modalRect"]["top"] >= safe_area["top"] - 1, metrics
        assert (
            metrics["modalRect"]["bottom"]
            <= metrics["viewportHeight"] - safe_area["bottom"] + 1
        ), metrics
        assert metrics["toastRect"]["top"] >= metrics["headerRect"]["bottom"] - 1, metrics
        assert metrics["toastRect"]["left"] >= metrics["modalRect"]["left"] - 1, metrics
        assert console_errors == [], console_errors
        assert page_errors == [], page_errors


@pytest.mark.parametrize(
    ("width", "height", "standalone", "safe_area"),
    [
        (667, 375, False, None),
        (844, 390, False, None),
        (844, 390, True, {"top": 0, "right": 47, "bottom": 21, "left": 47}),
    ],
)
def test_live_touch_landscape_3col_toolbar_and_popover_clearance(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    standalone: bool,
    safe_area: dict[str, int] | None,
) -> None:
    """Landscape Live Touch renders all 14 toolbar buttons in a 3-col grid with no clipping."""
    with browser_page(
        width,
        height,
        has_touch=True,
        standalone=standalone,
        safe_area_insets=safe_area,
    ) as page:
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg, errs=console_errors: (
                errs.append(msg.text) if msg.type == "error" else None
            ),
        )
        page.on("pageerror", lambda exc, errs=page_errors: errs.append(str(exc)))

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.locator(".device-card .btn-open-fullscreen").first.click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)

        m = page.evaluate(
            """() => {
                const header = document.querySelector('.live-touch-modal__header');
                const title = document.getElementById('liveTouchTitle');
                const closeBtn = document.getElementById('btnCloseLiveTouch');
                const stage = document.getElementById('liveTouchStage');
                const toolbar = document.getElementById('liveTouchToolbar');
                const btns = Array.from(toolbar.querySelectorAll('.lt-tool-btn')).map((el) => {
                    const r = el.getBoundingClientRect();
                    return {
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                    };
                });
                return {
                    headerH: header.getBoundingClientRect().height,
                    titleW: title.clientWidth,
                    closeR: closeBtn.getBoundingClientRect(),
                    stageR: stage.getBoundingClientRect(),
                    toolbarDisplay: getComputedStyle(toolbar).display,
                    toolbarW: toolbar.getBoundingClientRect().width,
                    btns,
                };
            }"""
        )

        assert m["headerH"] > 0, m
        assert m["stageR"]["height"] >= height * 0.55, m
        assert m["titleW"] >= 100, m
        assert m["closeR"]["width"] >= 44 and m["closeR"]["height"] >= 44, m["closeR"]
        assert m["toolbarDisplay"] == "grid", m
        assert m["toolbarW"] >= 140, m
        assert len(m["btns"]) >= 14, len(m["btns"])
        for b in m["btns"]:
            assert b["width"] >= 44 and b["height"] >= 44, b
            assert b["top"] >= m["stageR"]["top"] - 1, b
            assert b["bottom"] <= m["stageR"]["bottom"] + 1, b

        # Popover stays left of the 3-column toolbar
        page.click('#liveTouchModal [data-lt-popover="text"]')
        pop = page.evaluate(
            """() => ({
                popR: document.getElementById('liveTouchTextPopover').getBoundingClientRect(),
                tbR: document.getElementById('liveTouchToolbar').getBoundingClientRect(),
            })"""
        )
        assert pop["popR"]["right"] <= pop["tbR"]["left"] + 1, pop
        assert console_errors == [], console_errors
        assert page_errors == [], page_errors


def test_audit_modal_handheld_sheet_and_desktop_regression(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Audit modal converts to full-bleed sheet <= 1024px and stays centered on desktop."""
    cases = [
        (667, 375, False, None, 140),
        (844, 390, True, {"top": 0, "right": 47, "bottom": 21, "left": 47}, 160),
        (768, 1024, False, None, 300),
    ]
    for width, height, standalone, safe_area, min_body_h in cases:
        with browser_page(
            width,
            height,
            has_touch=True,
            standalone=standalone,
            safe_area_insets=safe_area,
        ) as page:
            console_errors: list[str] = []
            page_errors: list[str] = []
            page.on(
                "console",
                lambda msg, errs=console_errors: (
                    errs.append(msg.text) if msg.type == "error" else None
                ),
            )
            page.on(
                "pageerror",
                lambda exc, errs=page_errors: errs.append(str(exc)),
            )

            page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)
            page.click("#btnToggleMobileChrome")
            page.click("#btnAuditBundle")
            page.wait_for_selector("#auditModal[open]", timeout=10_000)
            page.wait_for_function(
                """() => {
                    const body = document.getElementById('auditModalBody');
                    return Boolean(body && body.getBoundingClientRect().height > 0);
                }""",
                timeout=10_000,
            )

            m = page.evaluate(
                """() => {
                    const modal = document.getElementById('auditModal');
                    const header = modal.querySelector('.audit-modal__header');
                    const footer = modal.querySelector('.audit-modal__footer');
                    const body = document.getElementById('auditModalBody');
                    const optBtn = document.getElementById('btnToggleAuditOptions');
                    const optRow = document.getElementById('auditModalControlsOptions');
                    const devStrip = document.getElementById('auditDeviceStrip');
                    const mr = modal.getBoundingClientRect();
                    const hr = header.getBoundingClientRect();
                    const fr = footer.getBoundingClientRect();
                    const br = body.getBoundingClientRect();
                    return {
                        innerWidth: window.innerWidth,
                        scrollWidth: document.documentElement.scrollWidth,
                        modalW: mr.width,
                        modalH: mr.height,
                        headerBottom: hr.bottom,
                        footerTop: fr.top,
                        footerH: fr.height,
                        bodyH: br.height,
                        bodyVisibleH: Math.min(br.bottom, fr.top) - Math.max(br.top, hr.bottom),
                        optExpanded: optBtn.getAttribute('aria-expanded'),
                        optRowDisplay: getComputedStyle(optRow).display,
                        devStripHidden: devStrip.hidden,
                    };
                }"""
            )
            assert m["scrollWidth"] <= m["innerWidth"], (width, height, m)
            assert m["modalW"] >= width * 0.95, (width, height, m)
            assert m["modalH"] >= height * 0.95, (width, height, m)
            assert m["bodyVisibleH"] >= min_body_h, (width, height, m)
            assert m["footerH"] > 0, (width, height, m)
            assert m["footerTop"] >= m["headerBottom"] - 1, (width, height, m)
            assert m["optExpanded"] == "false", (width, height, m)
            assert m["optRowDisplay"] == "none", (width, height, m)
            assert m["devStripHidden"] is True, (width, height, m)

            # Toggle secondary options open and closed
            page.click("#btnToggleAuditOptions")
            expanded_state = page.evaluate(
                """() => ({
                    expanded: document.getElementById('btnToggleAuditOptions')
                        .getAttribute('aria-expanded'),
                    optRowDisplay: getComputedStyle(
                        document.getElementById('auditModalControlsOptions')
                    ).display,
                    headerSelectsDisplay: getComputedStyle(
                        document.getElementById('auditHeaderSelects')
                    ).display,
                })"""
            )
            assert expanded_state["expanded"] == "true", expanded_state
            assert expanded_state["optRowDisplay"] != "none", expanded_state
            assert expanded_state["headerSelectsDisplay"] != "none", expanded_state

            page.click("#btnToggleAuditOptions")
            assert (
                page.get_attribute("#btnToggleAuditOptions", "aria-expanded") == "false"
            )
            assert console_errors == [], console_errors
            assert page_errors == [], page_errors

    # Desktop 1280x800 regression: centered dialog, options toggle hidden, controls expanded
    with browser_page(1280, 800) as desktop_page:
        desktop_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        desktop_page.wait_for_selector(".device-card", timeout=10_000)
        desktop_page.click("#btnAuditBundle")
        desktop_page.wait_for_selector("#auditModal[open]", timeout=10_000)
        dm = desktop_page.evaluate(
            """() => ({
                modalW: document.getElementById('auditModal').getBoundingClientRect().width,
                optBtnDisplay: getComputedStyle(
                    document.getElementById('btnToggleAuditOptions')
                ).display,
                optRowDisplay: getComputedStyle(
                    document.getElementById('auditModalControlsOptions')
                ).display,
                devStripHidden: document.getElementById('auditDeviceStrip').hidden,
            })"""
        )
        assert dm["modalW"] < 1000, dm
        assert dm["optBtnDisplay"] == "none", dm
        assert dm["optRowDisplay"] != "none", dm
        assert dm["devStripHidden"] is False, dm


def test_live_touch_modal_guards_ios_from_scrcpy(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """iOS devices connect to WDA Live Touch (or show guidance) without loading ws-scrcpy-web."""
    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02"
        b"\x08\x02\x00\x00\x00\xfd\xd4\x9as\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
        b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    wda_mode = {"ready": False}
    action_posts: list[tuple[str, dict]] = []

    with browser_page(1280, 800) as page:

        def _handle_wda(route):
            req = route.request
            url = req.url
            if "/wda/status" in url:
                if not wda_mode["ready"]:
                    route.fulfill(
                        status=503,
                        content_type="application/json",
                        body='{"detail":"WDA unreachable"}',
                    )
                else:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body='{"serial":"mock-ios-01","ready":true,"has_session":true,"windowSize":{"width":390,"height":844}}',
                    )
                return
            if "/wda/mjpeg" in url:
                route.fulfill(status=200, content_type="image/png", body=tiny_png)
                return
            if url.endswith("/action") or url.endswith("/input-text") or url.endswith("/wda/swipe"):
                payload = req.post_data_json or {}
                action_posts.append((url, payload))
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"status":"ok"}',
                )
                return
            route.continue_()

        page.route("**/api/devices/mock-ios-01/**", _handle_wda)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-ios-01"]', timeout=10_000)

        # 1. WDA unavailable (503) -> shows notice, retry button, sidebar disabled
        page.locator(
            '.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen'
        ).click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)
        page.wait_for_selector("#liveTouchWdaUnavailable", timeout=10_000)

        offline_state = page.evaluate(
            """() => {
                const iframe = document.getElementById('liveTouchIframe');
                const unavail = document.getElementById('liveTouchWdaUnavailable');
                const pill = document.getElementById('liveTouchStatusPill');
                const retryBtn = document.getElementById('btnLiveTouchWdaRetry');
                const navHome = document.querySelector('[data-lt-action="nav_home"]');
                return {
                    iframeSrc: iframe?.getAttribute('src') || '',
                    iframeHidden: Boolean(iframe?.hidden),
                    unavailText: unavail?.textContent || '',
                    pillText: pill?.textContent || '',
                    hasRetry: Boolean(retryBtn),
                    navHomeDisabled: Boolean(navHome?.disabled),
                };
            }"""
        )
        assert "embed.html" not in offline_state["iframeSrc"], offline_state
        assert offline_state["iframeHidden"] is True, offline_state
        assert "start_wda.sh" in offline_state["unavailText"], offline_state
        assert "iOS WDA" in offline_state["pillText"], offline_state
        assert offline_state["hasRetry"] is True, offline_state
        assert offline_state["navHomeDisabled"] is True, offline_state

        # 2. Switch WDA mock to ready and click Retry -> mounts MJPEG img & unlocks full sidebar
        wda_mode["ready"] = True
        page.click("#btnLiveTouchWdaRetry")
        page.wait_for_selector("#liveTouchWdaImg", timeout=10_000)

        ready_state = page.evaluate(
            """() => {
                const iframe = document.getElementById('liveTouchIframe');
                const img = document.getElementById('liveTouchWdaImg');
                const pill = document.getElementById('liveTouchStatusPill');
                const dupHome = document.getElementById('btnLiveTouchWdaHome');
                const dupInput = document.getElementById('liveTouchWdaKeysInput');
                const sidebarSelectors = [
                    '[data-lt-action="nav_back"]',
                    '[data-lt-action="nav_home"]',
                    '[data-lt-action="nav_recents"]',
                    '[data-lt-action="open_notifications"]',
                    '[data-lt-action="open_quick_settings"]',
                    '#liveTouchToolbar [data-lt-action="close_statusbar"]',
                    '[data-lt-action="swipe_prev"]',
                    '[data-lt-action="swipe_next"]',
                    '[data-lt-action="wake_or_power"]',
                    '[data-lt-action="rotate_toggle"]',
                    '[data-lt-popover="text"]',
                    '[data-lt-action="visual_qa"]',
                ];
                const disabledButtons = sidebarSelectors.filter(
                    (sel) => Boolean(document.querySelector(sel)?.disabled)
                );
                return {
                    iframeSrc: iframe?.getAttribute('src') || '',
                    iframeHidden: Boolean(iframe?.hidden),
                    imgSrc: img?.getAttribute('src') || '',
                    pillText: pill?.textContent || '',
                    hasDupControls: Boolean(dupHome || dupInput),
                    disabledButtons,
                };
            }"""
        )
        assert "embed.html" not in ready_state["iframeSrc"], ready_state
        assert ready_state["iframeHidden"] is True, ready_state
        assert "/api/devices/mock-ios-01/wda/mjpeg" in ready_state["imgSrc"], ready_state
        assert "390×844" in ready_state["pillText"], ready_state
        assert ready_state["hasDupControls"] is False, ready_state
        assert ready_state["disabledButtons"] == [], ready_state

        # Unified sidebar triggers /action and /input-text for iOS
        page.click('[data-lt-action="nav_home"]')
        page.click('[data-lt-popover="text"]')
        page.wait_for_selector("#liveTouchTextInput", state="visible", timeout=5_000)
        page.fill("#liveTouchTextInput", "hello")
        page.click("#btnLiveTouchSendText")
        page.wait_for_timeout(150)

        assert any(
            url.endswith("/mock-ios-01/action") and body.get("action") == "nav_home"
            for url, body in action_posts
        ), action_posts
        assert any(
            url.endswith("/mock-ios-01/input-text") and body.get("text") == "hello"
            for url, body in action_posts
        ), action_posts

        # Mouse wheel (vertical & horizontal) converts into debounced WDA swipes
        v_prevented = page.evaluate(
            """() => {
                const img = document.getElementById('liveTouchWdaImg');
                const r = img.getBoundingClientRect();
                const ev = new WheelEvent('wheel', {
                    deltaY: 120,
                    clientX: r.left + r.width / 2,
                    clientY: r.top + r.height / 2,
                    bubbles: true,
                    cancelable: true,
                });
                img.dispatchEvent(ev);
                return ev.defaultPrevented;
            }"""
        )
        assert v_prevented is True
        page.wait_for_timeout(240)
        v_swipes = [
            body for url, body in action_posts if url.endswith("/mock-ios-01/wda/swipe")
        ]
        assert len(v_swipes) == 1, action_posts
        assert v_swipes[0]["to_y"] < v_swipes[0]["from_y"], v_swipes[0]
        assert 0.15 <= v_swipes[0]["from_x"] <= 0.85, v_swipes[0]
        assert 0.15 <= v_swipes[0]["from_y"] <= 0.85, v_swipes[0]
        assert 0.08 <= v_swipes[0]["to_y"] <= 0.92, v_swipes[0]
        assert v_swipes[0]["duration"] == 0.15, v_swipes[0]

        h_prevented = page.evaluate(
            """() => {
                const img = document.getElementById('liveTouchWdaImg');
                const r = img.getBoundingClientRect();
                const ev = new WheelEvent('wheel', {
                    deltaX: 160,
                    deltaY: 0,
                    clientX: r.left + r.width / 2,
                    clientY: r.top + r.height / 2,
                    bubbles: true,
                    cancelable: true,
                });
                img.dispatchEvent(ev);
                return ev.defaultPrevented;
            }"""
        )
        assert h_prevented is True
        page.wait_for_timeout(240)
        h_swipes = [
            body for url, body in action_posts if url.endswith("/mock-ios-01/wda/swipe")
        ]
        assert len(h_swipes) == 2, action_posts
        assert h_swipes[1]["to_x"] < h_swipes[1]["from_x"], h_swipes[1]
        assert h_swipes[1]["duration"] == 0.15, h_swipes[1]

        # Closing modal removes WDA container & MJPEG img cleanly
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        assert (
            page.evaluate("() => document.getElementById('liveTouchWdaContainer') === null")
            is True
        )

        # 3. Android device still loads ws-scrcpy-web embed.html without WDA container
        page.locator(
            '.device-card[data-serial="mock-android-01"] .btn-open-fullscreen'
        ).click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)

        android_state = page.evaluate(
            """() => {
                const iframe = document.getElementById('liveTouchIframe');
                const wda = document.getElementById('liveTouchWdaContainer');
                return {
                    iframeSrc: iframe?.getAttribute('src') || '',
                    iframeHidden: Boolean(iframe?.hidden),
                    hasWda: Boolean(wda),
                };
            }"""
        )
        assert "embed.html" in android_state["iframeSrc"], android_state
        assert android_state["iframeHidden"] is False, android_state
        assert android_state["hasWda"] is False, android_state

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)


LANDSCAPE_NOTCH_SAFE_AREA_INSETS: dict[str, int] = {
    "top": 0,
    "right": 59,
    "bottom": 21,
    "left": 59,
}


def _open_notify_modal(page: Any) -> bool:
    """Open #notifyModal deterministically; returns True if opened via #liveTouchModal."""
    open_btn = page.locator("#btnOpenNotifications")
    if open_btn.is_visible():
        with page.expect_response(
            lambda resp: "/api/devices/" in resp.url
            and "/notifications" in resp.url
            and resp.status == 200,
            timeout=10_000,
        ):
            open_btn.click()
        page.wait_for_selector("#notifyModal[open]", timeout=10_000)
        page.wait_for_function(
            """() => {
                const modal = document.getElementById('notifyModal');
                return Boolean(modal && modal.open && modal.getBoundingClientRect().height > 0);
            }""",
            timeout=10_000,
        )
        return False

    page.locator('.btn-open-fullscreen[data-fullscreen-serial="mock-android-01"]').click()
    page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)
    page.locator('#liveTouchModal [data-lt-popover="shortcuts"]').click()
    page.wait_for_selector("#btnLiveTouchOpenNotifications", state="visible", timeout=5_000)
    with page.expect_response(
        lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
        and resp.status == 200,
        timeout=10_000,
    ):
        page.click("#btnLiveTouchOpenNotifications")
    page.wait_for_selector("#notifyModal[open]", timeout=10_000)
    page.wait_for_function(
        """() => {
            const modal = document.getElementById('notifyModal');
            return Boolean(modal && modal.open && modal.getBoundingClientRect().height > 0);
        }""",
        timeout=10_000,
    )
    return True


def test_notify_modal_safe_area_bounds_and_desktop_regression(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#notifyModal respects safe-area insets on landscape/portrait phones and desktop."""
    handheld_cases = [
        (844, 390, True, LANDSCAPE_NOTCH_SAFE_AREA_INSETS),
        (390, 844, True, STANDALONE_SAFE_AREA_INSETS),
    ]
    for width, height, standalone, safe_area in handheld_cases:
        with browser_page(
            width,
            height,
            has_touch=True,
            standalone=standalone,
            safe_area_insets=safe_area,
        ) as page:
            page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)
            _pause_live_monitor(page)
            _open_notify_modal(page)

            metrics = page.evaluate(
                """() => {
                    const modal = document.getElementById('notifyModal');
                    const r = modal.getBoundingClientRect();
                    return {
                        viewportWidth: window.innerWidth,
                        viewportHeight: window.innerHeight,
                        docScrollWidth: document.documentElement.scrollWidth,
                        modalScrollWidth: modal.scrollWidth,
                        modalClientWidth: modal.clientWidth,
                        rect: {
                            left: r.left,
                            right: r.right,
                            top: r.top,
                            bottom: r.bottom,
                            width: r.width,
                            height: r.height,
                        },
                    };
                }"""
            )
            rect = metrics["rect"]
            assert metrics["docScrollWidth"] <= metrics["viewportWidth"], (
                width,
                height,
                metrics,
            )
            assert metrics["modalScrollWidth"] <= metrics["modalClientWidth"] + 1, (
                width,
                height,
                metrics,
            )
            assert rect["left"] >= safe_area["left"], (width, height, safe_area, metrics)
            assert rect["right"] <= metrics["viewportWidth"] - safe_area["right"], (
                width,
                height,
                safe_area,
                metrics,
            )
            assert rect["top"] >= safe_area["top"], (width, height, safe_area, metrics)
            assert rect["bottom"] <= metrics["viewportHeight"] - safe_area["bottom"], (
                width,
                height,
                safe_area,
                metrics,
            )

            page.click("#btnCloseNotifyModal")
            page.wait_for_selector("#notifyModal", state="hidden", timeout=5_000)

    # Desktop 1280x800 regression: retains default 760px width and centered framing
    with browser_page(1280, 800) as desktop_page:
        desktop_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        desktop_page.wait_for_selector(".device-card", timeout=10_000)
        _open_notify_modal(desktop_page)
        dm = desktop_page.evaluate(
            """() => {
                const modal = document.getElementById('notifyModal');
                const r = modal.getBoundingClientRect();
                return {
                    viewportWidth: window.innerWidth,
                    docScrollWidth: document.documentElement.scrollWidth,
                    left: r.left,
                    right: r.right,
                    width: r.width,
                };
            }"""
        )
        assert dm["docScrollWidth"] <= dm["viewportWidth"], dm
        assert abs(dm["width"] - 760) <= 2, dm
        assert abs(dm["left"] - (dm["viewportWidth"] - dm["right"])) <= 2, dm
        desktop_page.click("#btnCloseNotifyModal")
        desktop_page.wait_for_selector("#notifyModal", state="hidden", timeout=5_000)


def test_audit_modal_safe_area_strip_padding_and_desktop_regression(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#auditModal controls and overview strips match header safe-area padding on handhelds."""
    handheld_cases = [
        (844, 390, True, LANDSCAPE_NOTCH_SAFE_AREA_INSETS),
        (390, 844, True, STANDALONE_SAFE_AREA_INSETS),
    ]
    for width, height, standalone, safe_area in handheld_cases:
        with browser_page(
            width,
            height,
            has_touch=True,
            standalone=standalone,
            safe_area_insets=safe_area,
        ) as page:
            page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
            page.wait_for_selector(".device-card", timeout=10_000)
            _pause_live_monitor(page)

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

            metrics = page.evaluate(
                """() => {
                    const modal = document.getElementById('auditModal');
                    const pads = (sel) => {
                        const el = modal.querySelector(sel);
                        const cs = getComputedStyle(el);
                        return {
                            left: parseFloat(cs.paddingLeft),
                            right: parseFloat(cs.paddingRight),
                        };
                    };
                    return {
                        viewportWidth: window.innerWidth,
                        docScrollWidth: document.documentElement.scrollWidth,
                        modalScrollWidth: modal.scrollWidth,
                        modalClientWidth: modal.clientWidth,
                        header: pads('.audit-modal__header'),
                        controls: pads('.audit-modal__controls'),
                        overview: pads('.audit-modal__overview'),
                    };
                }"""
            )
            assert metrics["docScrollWidth"] <= metrics["viewportWidth"], (
                width,
                height,
                metrics,
            )
            assert metrics["modalScrollWidth"] <= metrics["modalClientWidth"] + 1, (
                width,
                height,
                metrics,
            )
            expected_left = 12 + safe_area["left"]
            expected_right = 12 + safe_area["right"]
            for section in ("header", "controls", "overview"):
                assert metrics[section]["left"] == pytest.approx(expected_left, abs=0.5), (
                    width,
                    height,
                    section,
                    metrics,
                )
                assert metrics[section]["right"] == pytest.approx(expected_right, abs=0.5), (
                    width,
                    height,
                    section,
                    metrics,
                )
            assert metrics["controls"] == metrics["header"], (width, height, metrics)
            assert metrics["overview"] == metrics["header"], (width, height, metrics)

            page.click("#btnCloseAuditModal")
            page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

    # Desktop 1280x800 regression: centered dialog with unchanged desktop width
    with browser_page(1280, 800) as desktop_page:
        desktop_page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        desktop_page.wait_for_selector(".device-card", timeout=10_000)
        with desktop_page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ):
            desktop_page.click("#btnAuditBundle")
        desktop_page.wait_for_selector("#auditModal[open]", timeout=10_000)
        dm = desktop_page.evaluate(
            """() => {
                const modal = document.getElementById('auditModal');
                const r = modal.getBoundingClientRect();
                return {
                    viewportWidth: window.innerWidth,
                    docScrollWidth: document.documentElement.scrollWidth,
                    left: r.left,
                    right: r.right,
                    width: r.width,
                };
            }"""
        )
        assert dm["docScrollWidth"] <= dm["viewportWidth"], dm
        assert dm["width"] < 1000, dm
        assert abs(dm["left"] - (dm["viewportWidth"] - dm["right"])) <= 2, dm
        desktop_page.click("#btnCloseAuditModal")
        desktop_page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)
