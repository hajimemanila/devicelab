"""Playwright multi-viewport regression tests for handheld touch-target uplift."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import route_ios_wda, route_mock_embed, set_mobile_chrome_expanded

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]

HANDHELD_VIEWPORTS = [
    (390, 844, True),
    (844, 390, True),
    (768, 1024, True),
    (1024, 768, False),
]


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
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    is_mobile: bool,
) -> None:
    """Verify primary (>=44px), compact (>=36px), checkbox (>=20px), and 0px overflow."""
    with browser_page(width, height, has_touch=True, is_mobile=is_mobile) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Collapsed Web QA mode has zero horizontal overflow
        collapsed_overflow = page.evaluate(
            "() => ({ w: window.innerWidth, s: document.documentElement.scrollWidth })"
        )
        assert collapsed_overflow["s"] <= collapsed_overflow["w"], collapsed_overflow

        # Expand mobile chrome drawer and stacked inspector so all handheld controls are visible
        set_mobile_chrome_expanded(page)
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

        assert len(qa_metrics["accordionHeaders"]) == 6, qa_metrics["accordionHeaders"]
        for ctrl in qa_metrics["accordionHeaders"]:
            assert ctrl["height"] >= 44, (width, height, "accordion", ctrl)

        # Compact secondary controls >= 36px height
        assert len(qa_metrics["gridSwitcherBtns"]) == 3
        for ctrl in qa_metrics["gridSwitcherBtns"]:
            assert ctrl["height"] >= 36, (width, height, "gridSwitcher", ctrl)

        assert len(qa_metrics["fullscreenBtns"]) >= 1
        for ctrl in qa_metrics["fullscreenBtns"]:
            assert ctrl["height"] >= 36, (width, height, "fullscreen", ctrl)

        assert len(qa_metrics["inspectorTabBtns"]) == 6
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
        set_mobile_chrome_expanded(page)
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
        set_mobile_chrome_expanded(page)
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
        set_mobile_chrome_expanded(page)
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

        # Desktop Live Touch modal keeps compact header, 48px toolbar/overlay, and popovers
        page.click(".device-card__footer .btn-open-fullscreen")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        page.click('#liveTouchModal [data-lt-popover="shortcuts"]')
        page.wait_for_selector("#liveTouchShortcutsPopover", state="visible", timeout=5_000)
        lt_desktop = page.evaluate(
            """() => {
                const header = document.querySelector('.live-touch-modal__header');
                const title = document.getElementById('liveTouchTitle');
                const closeBtn = document.getElementById('btnCloseLiveTouch');
                const toolbar = document.getElementById('liveTouchToolbar');
                const overlay = document.getElementById('liveTouchEmbedOverlay');
                const popClose = document.querySelector(
                    '#liveTouchShortcutsPopover .lt-popover__close'
                );
                const shortcutItem = document.querySelector(
                    '#liveTouchShortcutsPopover .lt-shortcut-item:not(.notify-touch-target)'
                );
                return {
                    headerHeight: header ? header.getBoundingClientRect().height : 0,
                    titleClientWidth: title ? title.clientWidth : 0,
                    closeWidth: closeBtn ? closeBtn.getBoundingClientRect().width : 0,
                    closeHeight: closeBtn ? closeBtn.getBoundingClientRect().height : 0,
                    toolbarWidth: toolbar ? toolbar.getBoundingClientRect().width : 0,
                    overlayRight: overlay ? getComputedStyle(overlay).right : null,
                    popCloseHeight: popClose ? popClose.getBoundingClientRect().height : 0,
                    shortcutItemHeight: shortcutItem
                        ? shortcutItem.getBoundingClientRect().height
                        : 0,
                };
            }"""
        )
        assert lt_desktop["headerHeight"] <= 64, lt_desktop
        assert lt_desktop["titleClientWidth"] >= 70, lt_desktop
        assert lt_desktop["closeWidth"] < 40 and lt_desktop["closeHeight"] < 40, lt_desktop
        assert abs(lt_desktop["toolbarWidth"] - 48) <= 1, lt_desktop
        if lt_desktop["overlayRight"] is not None:
            assert lt_desktop["overlayRight"] == "48px", lt_desktop
        assert lt_desktop["popCloseHeight"] < 40, lt_desktop
        assert lt_desktop["shortcutItemHeight"] < 40, lt_desktop
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)


@pytest.mark.parametrize(
    "width,height,expected_toolbar_px",
    [
        (390, 844, 56),
        (844, 390, 148),
    ],
)
def test_live_touch_mobile_overlay_targets_and_fade_clearance(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    expected_toolbar_px: int,
) -> None:
    """Verify Live Touch overlay alignment, 44x44px targets, and portrait fade clearance."""
    with browser_page(width, height, has_touch=True, is_mobile=True) as page:
        page.add_init_script(
            """
            (() => {
              const origSetTimeout = window.setTimeout.bind(window);
              window.setTimeout = (fn, delay, ...args) => {
                if (delay === 10000) {
                  return origSetTimeout(fn, 120, ...args);
                }
                return origSetTimeout(fn, delay, ...args);
              };
            })();
            """
        )
        # Fulfill embed without trusted postMessage so #liveTouchEmbedOverlay reaches .is-error
        route_mock_embed(page)
        route_ios_wda(page, status_code=503)

        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        page.wait_for_selector("#liveTouchEmbedOverlay.is-error", state="visible", timeout=5_000)

        # 1. Overlay aligns flush with toolbar and does not intercept taps on toolbar buttons
        overlay_metrics = page.evaluate(
            """() => {
                const overlay = document.getElementById('liveTouchEmbedOverlay');
                const toolbar = document.getElementById('liveTouchToolbar');
                const firstBtn = toolbar?.querySelector('.lt-tool-btn');
                const oRect = overlay.getBoundingClientRect();
                const tRect = toolbar.getBoundingClientRect();
                const bRect = firstBtn.getBoundingClientRect();
                const hit = document.elementFromPoint(
                    bRect.left + bRect.width / 2,
                    bRect.top + bRect.height / 2
                );
                return {
                    overlayRightCss: getComputedStyle(overlay).right,
                    overlayRight: oRect.right,
                    toolbarLeft: tRect.left,
                    toolbarWidth: tRect.width,
                    firstBtnHitsToolbar: hit === firstBtn || firstBtn.contains(hit),
                };
            }"""
        )
        assert overlay_metrics["overlayRightCss"] == f"{expected_toolbar_px}px", overlay_metrics
        assert abs(overlay_metrics["toolbarWidth"] - expected_toolbar_px) <= 1, overlay_metrics
        assert overlay_metrics["overlayRight"] <= overlay_metrics["toolbarLeft"] + 1, (
            overlay_metrics
        )
        assert overlay_metrics["firstBtnHitsToolbar"] is True, overlay_metrics

        # 2. Header nav controls meet >= 44x44px in both portrait and landscape
        header_btns = page.evaluate(
            """() => ['#btnLiveTouchNativeBar', '#liveTouchExternalLink', '#btnCloseLiveTouch']
                .map((sel) => {
                    const el = document.querySelector(sel);
                    const r = el.getBoundingClientRect();
                    return { sel, width: r.width, height: r.height };
                })"""
        )
        for btn in header_btns:
            assert btn["width"] >= 44 and btn["height"] >= 44, (width, height, btn)

        # 3. Portrait toolbar bottom padding clears the 18px scroll-fade mask for Hotkeys button
        if height > 500:
            fade_metrics = page.evaluate(
                """() => {
                    const toolbar = document.getElementById('liveTouchToolbar');
                    toolbar.scrollTop = toolbar.scrollHeight;
                    const hotkeysBtn = toolbar.querySelector('[data-lt-popover="hotkeys"]');
                    const tRect = toolbar.getBoundingClientRect();
                    const hRect = hotkeysBtn.getBoundingClientRect();
                    return {
                        paddingBottom: parseFloat(getComputedStyle(toolbar).paddingBottom) || 0,
                        toolbarBottom: tRect.bottom,
                        hotkeysBottom: hRect.bottom,
                    };
                }"""
            )
            assert fade_metrics["paddingBottom"] >= 24, fade_metrics
            assert fade_metrics["hotkeysBottom"] <= fade_metrics["toolbarBottom"] - 18 + 1, (
                fade_metrics
            )

        # 4. Text popover controls meet >= 44x44px (checkbox >= 20x20px)
        page.click('#liveTouchModal [data-lt-popover="text"]')
        page.wait_for_selector("#liveTouchTextPopover", state="visible", timeout=5_000)
        text_pop = page.evaluate(
            """() => {
                const rectOf = (sel) => {
                    const r = document.querySelector(sel).getBoundingClientRect();
                    return { width: r.width, height: r.height };
                };
                return {
                    closeBtn: rectOf('#liveTouchTextPopover .lt-popover__close'),
                    checkboxRow: rectOf('#liveTouchTextPopover .lt-checkbox-row'),
                    checkbox: rectOf('#liveTouchTextClear'),
                    sendBtn: rectOf('#btnLiveTouchSendText'),
                };
            }"""
        )
        assert text_pop["closeBtn"]["width"] >= 44 and text_pop["closeBtn"]["height"] >= 44, (
            width,
            height,
            text_pop,
        )
        assert text_pop["checkboxRow"]["height"] >= 44, (width, height, text_pop)
        assert text_pop["checkbox"]["width"] >= 20 and text_pop["checkbox"]["height"] >= 20, (
            width,
            height,
            text_pop,
        )
        assert text_pop["sendBtn"]["width"] >= 44 and text_pop["sendBtn"]["height"] >= 44, (
            width,
            height,
            text_pop,
        )

        # 5. Shortcuts popover controls meet >= 44x44px and volume row has zero horizontal overflow
        page.click('#liveTouchModal [data-lt-popover="shortcuts"]')
        page.wait_for_selector("#liveTouchShortcutsPopover", state="visible", timeout=5_000)
        shortcuts_pop = page.evaluate(
            """() => {
                const pop = document.getElementById('liveTouchShortcutsPopover');
                const popRect = pop.getBoundingClientRect();
                const closeRect = pop.querySelector('.lt-popover__close').getBoundingClientRect();
                const row = pop.querySelector('.lt-shortcut-row');
                const items = Array.from(pop.querySelectorAll('.lt-shortcut-item')).map((el) => {
                    const r = el.getBoundingClientRect();
                    return {
                        text: el.textContent.trim(),
                        width: r.width,
                        height: r.height,
                        right: r.right,
                        scrollWidth: el.scrollWidth,
                        clientWidth: el.clientWidth,
                    };
                });
                return {
                    popRight: popRect.right,
                    closeBtn: { width: closeRect.width, height: closeRect.height },
                    rowScrollWidth: row.scrollWidth,
                    rowClientWidth: row.clientWidth,
                    items,
                };
            }"""
        )
        assert (
            shortcuts_pop["closeBtn"]["width"] >= 44 and shortcuts_pop["closeBtn"]["height"] >= 44
        ), (width, height, shortcuts_pop)
        assert len(shortcuts_pop["items"]) == 6, shortcuts_pop
        assert shortcuts_pop["rowScrollWidth"] <= shortcuts_pop["rowClientWidth"] + 1, (
            width,
            height,
            shortcuts_pop,
        )
        for item in shortcuts_pop["items"]:
            assert item["width"] >= 44 and item["height"] >= 44, (width, height, item)
            assert item["right"] <= shortcuts_pop["popRight"] + 1, (width, height, item)
            assert item["scrollWidth"] <= item["clientWidth"] + 1, (width, height, item)

        # 6. Hotkeys popover close button >= 44x44px and landscape body still overflows/scrolls
        page.click('#liveTouchModal [data-lt-popover="hotkeys"]')
        page.wait_for_selector("#liveTouchHotkeysPopover", state="visible", timeout=5_000)
        hotkeys_pop = page.evaluate(
            """() => {
                const closeRect = document.querySelector(
                    '#liveTouchHotkeysPopover .lt-popover__close'
                ).getBoundingClientRect();
                const body = document.querySelector('#liveTouchHotkeysPopover .lt-popover__body');
                return {
                    closeBtn: { width: closeRect.width, height: closeRect.height },
                    scrollHeight: body.scrollHeight,
                    clientHeight: body.clientHeight,
                };
            }"""
        )
        assert hotkeys_pop["closeBtn"]["width"] >= 44 and hotkeys_pop["closeBtn"]["height"] >= 44, (
            width,
            height,
            hotkeys_pop,
        )
        if height <= 500:
            assert hotkeys_pop["scrollHeight"] > hotkeys_pop["clientHeight"], hotkeys_pop

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        # 7. iOS WDA retry button meets >= 44x44px
        page.click('.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        page.wait_for_selector("#btnLiveTouchWdaRetry", state="visible", timeout=5_000)
        wda_retry = page.evaluate(
            """() => {
                const r = document.getElementById('btnLiveTouchWdaRetry').getBoundingClientRect();
                return { width: r.width, height: r.height };
            }"""
        )
        assert wda_retry["width"] >= 44 and wda_retry["height"] >= 44, (width, height, wda_retry)
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
