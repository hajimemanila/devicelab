"""Playwright multi-viewport regression tests for handheld touch-target uplift."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]

HANDHELD_VIEWPORTS = [
    (390, 844, True),
    (844, 390, True),
    (768, 1024, True),
    (1024, 768, False),
]


@contextmanager
def _open_touch_page(width: int, height: int, *, is_mobile: bool) -> Iterator[Any]:
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": width, "height": height},
            has_touch=True,
            is_mobile=is_mobile,
        )
        page = context.new_page()
        try:
            yield page
        finally:
            page.close()
            context.close()
            browser.close()


def _measure_touch_targets(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const rectOf = (el) => {
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return {
                    width: r.width,
                    height: r.height,
                    left: r.left,
                    right: r.right,
                    top: r.top,
                    bottom: r.bottom,
                };
            };

            const collect = (selector) =>
                Array.from(document.querySelectorAll(selector))
                    .filter((el) => {
                        const style = getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        return style.display !== 'none' && r.width > 0 && r.height > 0;
                    })
                    .map((el) => ({
                        id: el.id || null,
                        text: (el.textContent || '').trim().slice(0, 32),
                        ...rectOf(el),
                        scrollWidth: el.scrollWidth,
                        clientWidth: el.clientWidth,
                    }));

            const clearCacheInput = document.getElementById('qaClearCache');
            const clearCacheToggle = document.querySelector('.qa-bar__toggle');
            const pinBtn = document.getElementById('btnPinUrl');
            const firstCard = document.querySelector('#gridView .device-card');
            const firstCardLog = firstCard?.querySelector('.card-log');
            const inspectorTabs = document.querySelector('.inspector-tabs');

            return {
                innerWidth: window.innerWidth,
                scrollWidth: document.documentElement.scrollWidth,
                topBarPrimary: collect(
                    '.top-bar .btn, .top-bar .control-input, '
                    + '.top-bar .control-select, .top-bar .seg-btn'
                ),
                pinBtn: rectOf(pinBtn),
                qaBarPrimary: collect('#qaBar .btn, #qaBar .qa-bar__toggle'),
                qaClearCache: rectOf(clearCacheInput),
                qaClearCacheToggle: rectOf(clearCacheToggle),
                accordionHeaders: collect('.accordion-header'),
                gridSwitcherBtns: collect('#gridLayoutSwitcher .seg-btn'),
                fullscreenBtns: collect('.device-card__footer .btn-open-fullscreen'),
                inspectorTabBtns: collect('.inspector-tabs__group .seg-btn'),
                inspectorTabsOverflowOk: inspectorTabs
                    ? inspectorTabs.getBoundingClientRect().right <= window.innerWidth + 1
                    : true,
                firstCardLogOverflow: firstCardLog && firstCard
                    ? firstCardLog.getBoundingClientRect().right
                        <= firstCard.getBoundingClientRect().right + 1
                    : true,
            };
        }"""
    )


@pytest.mark.parametrize("width,height,is_mobile", HANDHELD_VIEWPORTS)
def test_handheld_touch_targets_and_zero_overflow(
    live_server_url: str,
    width: int,
    height: int,
    is_mobile: bool,
) -> None:
    """Verify primary (>=44px), compact (>=36px), checkbox (>=20px), and 0px overflow."""
    with _open_touch_page(width, height, is_mobile=is_mobile) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Collapsed Web QA mode has zero horizontal overflow
        collapsed_overflow = page.evaluate(
            "() => ({ w: window.innerWidth, s: document.documentElement.scrollWidth })"
        )
        assert collapsed_overflow["s"] <= collapsed_overflow["w"], collapsed_overflow

        # Expand mobile chrome drawer and stacked inspector so all handheld controls are visible
        if page.locator("#btnToggleMobileChrome").is_visible():
            page.click("#btnToggleMobileChrome")
        if page.get_attribute("#btnToggleDrawer", "aria-expanded") == "false":
            page.click("#btnToggleDrawer")
        page.wait_for_selector(".accordion-header", state="visible", timeout=5_000)

        qa_metrics = _measure_touch_targets(page)
        assert qa_metrics["scrollWidth"] <= qa_metrics["innerWidth"], qa_metrics

        # Primary controls >= 44px height
        assert len(qa_metrics["topBarPrimary"]) >= 8, qa_metrics["topBarPrimary"]
        for ctrl in qa_metrics["topBarPrimary"]:
            assert ctrl["height"] >= 44, (width, height, "topBar", ctrl)

        assert qa_metrics["pinBtn"] is not None
        assert qa_metrics["pinBtn"]["width"] >= 44, (width, height, qa_metrics["pinBtn"])
        assert qa_metrics["pinBtn"]["height"] >= 44, (width, height, qa_metrics["pinBtn"])

        assert len(qa_metrics["qaBarPrimary"]) >= 3, qa_metrics["qaBarPrimary"]
        for ctrl in qa_metrics["qaBarPrimary"]:
            assert ctrl["height"] >= 44, (width, height, "qaBar", ctrl)

        assert qa_metrics["qaClearCacheToggle"]["height"] >= 44, qa_metrics
        assert qa_metrics["qaClearCache"]["width"] >= 20, qa_metrics
        assert qa_metrics["qaClearCache"]["height"] >= 20, qa_metrics

        assert len(qa_metrics["accordionHeaders"]) == 5, qa_metrics["accordionHeaders"]
        for ctrl in qa_metrics["accordionHeaders"]:
            assert ctrl["height"] >= 44, (width, height, "accordion", ctrl)

        # Compact secondary controls >= 36px height
        assert len(qa_metrics["gridSwitcherBtns"]) == 3
        for ctrl in qa_metrics["gridSwitcherBtns"]:
            assert ctrl["height"] >= 36, (width, height, "gridSwitcher", ctrl)

        assert len(qa_metrics["fullscreenBtns"]) >= 1
        for ctrl in qa_metrics["fullscreenBtns"]:
            assert ctrl["height"] >= 36, (width, height, "fullscreen", ctrl)

        assert len(qa_metrics["inspectorTabBtns"]) == 5
        for ctrl in qa_metrics["inspectorTabBtns"]:
            assert ctrl["height"] >= 36, (width, height, "inspectorTab", ctrl)
            assert ctrl["scrollWidth"] <= ctrl["clientWidth"] + 1, (width, height, ctrl)

        assert qa_metrics["inspectorTabsOverflowOk"] is True
        assert qa_metrics["firstCardLogOverflow"] is True

        # Verify compact controls expose 44x44px ::after hit areas via elementFromPoint
        compact_hit_ok = page.evaluate(
            """() => {
                const probe = (selector) => {
                    const el = document.querySelector(selector);
                    if (!el) return null;
                    const after = getComputedStyle(el, '::after');
                    el.scrollIntoView({ block: 'center', inline: 'center' });
                    const r = el.getBoundingClientRect();
                    const cx = r.left + r.width / 2;
                    const topHit = document.elementFromPoint(cx, r.top - 2);
                    const botHit = document.elementFromPoint(cx, r.bottom + 2);
                    return {
                        minW: parseFloat(after.minWidth) || 0,
                        minH: parseFloat(after.minHeight) || 0,
                        topOk: topHit === el || el.contains(topHit),
                        botOk: botHit === el || el.contains(botHit),
                    };
                };
                return {
                    gridBtn: probe('#gridLayoutSwitcher .seg-btn'),
                    inspectorTab: probe('.inspector-tabs__group .seg-btn'),
                    fullscreenBtn: probe('.device-card__footer .btn-open-fullscreen'),
                };
            }"""
        )
        for key, res in compact_hit_ok.items():
            assert res is not None, (width, height, key)
            assert res["minW"] >= 44 and res["minH"] >= 44, (width, height, key, res)
            assert res["topOk"] and res["botOk"], (width, height, key, res)

        # Verify collapsed #btnToggleDrawer and .inspector-body .seg-btn >= 44x44px
        page.click("#btnToggleDrawer")
        collapsed_drawer_btn = page.evaluate(
            """() => {
                const r = document.getElementById('btnToggleDrawer').getBoundingClientRect();
                return { width: r.width, height: r.height };
            }"""
        )
        assert collapsed_drawer_btn["width"] >= 44 and collapsed_drawer_btn["height"] >= 44, (
            width,
            height,
            collapsed_drawer_btn,
        )
        page.click("#btnToggleDrawer")
        if page.locator('.accordion-header[data-accordion-tab="console-net"]').is_visible():
            page.click('.accordion-header[data-accordion-tab="console-net"]')
        else:
            page.click('.inspector-tabs__group .seg-btn[data-tab="console-net"]')
        inspector_filter_btns = page.evaluate(
            """() => Array.from(document.querySelectorAll('.inspector-body .seg-btn'))
                .map((el) => {
                    const r = el.getBoundingClientRect();
                    return { width: r.width, height: r.height };
                })
                .filter((r) => r.width > 0 || r.height > 0)"""
        )
        assert len(inspector_filter_btns) >= 2, (width, height, inspector_filter_btns)
        for btn in inspector_filter_btns:
            assert btn["width"] >= 44 and btn["height"] >= 44, (width, height, btn)

        # Switch to Compare view and verify compact scroll presets >= 36px & slider >= 44px
        page.click('[data-view="compare"]')
        if (
            page.locator("#btnToggleMobileChrome").is_visible()
            and page.get_attribute("#btnToggleMobileChrome", "aria-expanded") == "false"
        ):
            page.click("#btnToggleMobileChrome")
        page.wait_for_selector(".compare-scroll-presets .seg-btn", state="visible", timeout=5_000)
        compare_metrics = page.evaluate(
            """() => ({
                innerWidth: window.innerWidth,
                scrollWidth: document.documentElement.scrollWidth,
                sliderHeight: document.getElementById('syncScrollSlider')
                    ?.getBoundingClientRect().height || 0,
                presets: Array.from(
                    document.querySelectorAll('.compare-scroll-presets .seg-btn')
                ).map((el) => {
                    const r = el.getBoundingClientRect();
                    return { text: el.textContent.trim(), width: r.width, height: r.height };
                }),
            })"""
        )
        assert compare_metrics["scrollWidth"] <= compare_metrics["innerWidth"], compare_metrics
        assert compare_metrics["sliderHeight"] >= 44, (width, height, compare_metrics)
        assert len(compare_metrics["presets"]) == 3
        for preset in compare_metrics["presets"]:
            assert preset["height"] >= 36, (width, height, preset)

        # Switch back to Grid and verify Live Touch modal toolbar buttons >= 44x44px
        page.click('[data-view="grid"]')
        page.click(".device-card__footer .btn-open-fullscreen")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        lt_metrics = page.evaluate(
            """() => {
                const title = document.getElementById('liveTouchTitle');
                const closeBtn = document.getElementById('btnCloseLiveTouch');
                const closeRect = closeBtn ? closeBtn.getBoundingClientRect() : null;
                return {
                    titleClientWidth: title ? title.clientWidth : 0,
                    closeBtn: closeRect
                        ? { width: closeRect.width, height: closeRect.height }
                        : null,
                    toolbar: Array.from(document.querySelectorAll('#liveTouchToolbar .lt-tool-btn'))
                        .map((el) => {
                            const r = el.getBoundingClientRect();
                            return {
                                label: el.getAttribute('aria-label'),
                                width: r.width,
                                height: r.height,
                            };
                        }),
                };
            }"""
        )
        assert lt_metrics["titleClientWidth"] >= 100, (width, height, lt_metrics)
        assert lt_metrics["closeBtn"] is not None, (width, height, lt_metrics)
        assert (
            lt_metrics["closeBtn"]["width"] >= 44
            and lt_metrics["closeBtn"]["height"] >= 44
        ), (width, height, lt_metrics["closeBtn"])
        assert len(lt_metrics["toolbar"]) >= 10
        for btn in lt_metrics["toolbar"]:
            assert btn["width"] >= 44 and btn["height"] >= 44, (width, height, btn)
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        # Verify Audit Modal tabs and device toggle >= 44x44px
        if (
            page.locator("#btnToggleMobileChrome").is_visible()
            and page.get_attribute("#btnToggleMobileChrome", "aria-expanded") == "false"
        ):
            page.click("#btnToggleMobileChrome")
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        audit_btns = page.evaluate(
            """() => Array.from(
                document.querySelectorAll(
                    ".audit-modal__controls .seg-group[role='tablist'] .seg-btn, "
                    + "#btnToggleAuditDevices"
                )
            ).map((el) => {
                const r = el.getBoundingClientRect();
                return { id: el.id || null, width: r.width, height: r.height };
            })"""
        )
        assert len(audit_btns) >= 5, audit_btns
        for btn in audit_btns:
            assert btn["width"] >= 44 and btn["height"] >= 44, (width, height, btn)
        page.click("#btnCloseAuditModal")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

        # Verify Audit Modal tabs and device toggle >= 44x44px
        if (
            page.locator("#btnToggleMobileChrome").is_visible()
            and page.get_attribute("#btnToggleMobileChrome", "aria-expanded") == "false"
        ):
            page.click("#btnToggleMobileChrome")
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        audit_btns = page.evaluate(
            """() => Array.from(
                document.querySelectorAll(
                    ".audit-modal__controls .seg-group[role='tablist'] .seg-btn, "
                    + "#btnToggleAuditDevices"
                )
            ).map((el) => {
                const r = el.getBoundingClientRect();
                return { id: el.id || null, width: r.width, height: r.height };
            })"""
        )
        assert len(audit_btns) >= 5, audit_btns
        for btn in audit_btns:
            assert btn["width"] >= 44 and btn["height"] >= 44, (width, height, btn)
        page.click("#btnCloseAuditModal")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

        # Switch to Fleet Dispatch mode and verify primary controls >= 44px & zero overflow
        page.click('[data-mode="fleet"]')
        if (
            page.locator("#btnToggleMobileChrome").is_visible()
            and page.get_attribute("#btnToggleMobileChrome", "aria-expanded") == "false"
        ):
            page.click("#btnToggleMobileChrome")
        page.wait_for_selector("#fleetBar:not([hidden])", timeout=5_000)
        fleet_metrics = page.evaluate(
            """() => ({
                innerWidth: window.innerWidth,
                scrollWidth: document.documentElement.scrollWidth,
                controls: Array.from(
                    document.querySelectorAll(
                        '#fleetBar .control-select, #fleetBar .control-input, #fleetBar .btn'
                    )
                ).map((el) => {
                    const r = el.getBoundingClientRect();
                    return { id: el.id, width: r.width, height: r.height };
                }),
            })"""
        )
        assert fleet_metrics["scrollWidth"] <= fleet_metrics["innerWidth"], fleet_metrics
        assert len(fleet_metrics["controls"]) == 3, fleet_metrics
        for ctrl in fleet_metrics["controls"]:
            assert ctrl["height"] >= 44, (width, height, "fleetBar", ctrl)


def test_desktop_fine_pointer_preserves_compact_top_bar(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Desktop fine-pointer viewports (>= 1025px) keep compact single-line top bar."""
    with browser_page(1280, 800) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        metrics = page.evaluate(
            """() => {
                const topBar = document.querySelector('.top-bar');
                const reloadBtn = document.getElementById('btnReloadAll');
                const visualBtn = document.getElementById('btnVisualQa');
                const clearCache = document.getElementById('qaClearCache');
                return {
                    innerWidth: window.innerWidth,
                    scrollWidth: document.documentElement.scrollWidth,
                    topBarHeight: topBar.getBoundingClientRect().height,
                    reloadBtnHeight: reloadBtn.getBoundingClientRect().height,
                    visualBtnHeight: visualBtn.getBoundingClientRect().height,
                    clearCacheWidth: clearCache.getBoundingClientRect().width,
                };
            }"""
        )
        assert metrics["scrollWidth"] <= metrics["innerWidth"], metrics
        assert metrics["topBarHeight"] <= 60, metrics
        assert metrics["reloadBtnHeight"] < 40, metrics
        assert metrics["visualBtnHeight"] < 40, metrics
        assert metrics["clearCacheWidth"] < 20, metrics

        # Desktop Live Touch modal keeps compact single-row header and compact close button
        page.click(".device-card__footer .btn-open-fullscreen")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        lt_desktop = page.evaluate(
            """() => {
                const header = document.querySelector('.live-touch-modal__header');
                const title = document.getElementById('liveTouchTitle');
                const closeBtn = document.getElementById('btnCloseLiveTouch');
                return {
                    headerHeight: header ? header.getBoundingClientRect().height : 0,
                    titleClientWidth: title ? title.clientWidth : 0,
                    closeWidth: closeBtn ? closeBtn.getBoundingClientRect().width : 0,
                    closeHeight: closeBtn ? closeBtn.getBoundingClientRect().height : 0,
                };
            }"""
        )
        assert lt_desktop["headerHeight"] <= 64, lt_desktop
        assert lt_desktop["titleClientWidth"] >= 70, lt_desktop
        assert lt_desktop["closeWidth"] < 40 and lt_desktop["closeHeight"] < 40, lt_desktop
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
