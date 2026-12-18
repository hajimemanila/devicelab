"""Playwright UI tests for the compact Audit Bundle More exports disclosure menu."""

from __future__ import annotations

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]

ALL_VIEWPORTS = [
    (360, 740, True),
    (390, 844, True),
    (667, 375, True),
    (768, 1024, True),
    (844, 390, True),
    (1024, 768, True),
    (1280, 800, False),
    (1440, 900, False),
]

SECONDARY_IDS = [
    "btnAuditReloadLatest",
    "btnDownloadPng",
    "btnDownloadJson",
    "btnSendMcp",
]

ALL_EXPORT_IDS = [
    "btnDownloadZip",
    "btnCopyMd",
    *SECONDARY_IDS,
]


def _open_audit_modal(page, live_server_url: str) -> None:
    page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
    page.wait_for_selector(".device-card", timeout=10_000)
    if page.locator("#btnToggleMobileChrome").is_visible():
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


@pytest.mark.parametrize("width,height,has_touch", ALL_VIEWPORTS)
def test_audit_modal_more_exports_layout_and_zero_overflow(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    has_touch: bool,
) -> None:
    """Verify zero horizontal overflow across all viewports and compact vs desktop layout."""
    with browser_page(width, height, has_touch=has_touch) as page:
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        _open_audit_modal(page, live_server_url)

        metrics = page.evaluate(
            """() => {
                const actions = document.querySelector('#auditModal .audit-modal__actions');
                const footer = document.querySelector('#auditModal .audit-modal__footer');
                const closeBtn = document.querySelector(
                    '#auditModal .audit-modal__footer form button[type="submit"]'
                );
                const toggle = document.getElementById('btnAuditMoreExports');
                const menu = document.getElementById('auditMoreExportsMenu');
                const body = document.getElementById('auditModalBody');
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
                const ids = [
                    'btnDownloadZip',
                    'btnCopyMd',
                    'btnAuditMoreExports',
                    'btnAuditReloadLatest',
                    'btnDownloadPng',
                    'btnDownloadJson',
                    'btnSendMcp',
                ];
                const rects = Object.fromEntries(
                    ids.map((id) => [id, rectOf(document.getElementById(id))])
                );
                return {
                    innerWidth: window.innerWidth,
                    innerHeight: window.innerHeight,
                    docScrollWidth: document.documentElement.scrollWidth,
                    actionsClientWidth: actions.clientWidth,
                    actionsScrollWidth: actions.scrollWidth,
                    footerRect: rectOf(footer),
                    bodyRect: rectOf(body),
                    closeBtnRect: rectOf(closeBtn),
                    toggleDisplay: getComputedStyle(toggle).display,
                    toggleExpanded: toggle.getAttribute('aria-expanded'),
                    menuDisplay: getComputedStyle(menu).display,
                    rects,
                };
            }"""
        )

        assert metrics["docScrollWidth"] <= metrics["innerWidth"], (width, height, metrics)
        assert metrics["actionsScrollWidth"] <= metrics["actionsClientWidth"], (
            width,
            height,
            metrics,
        )

        if width <= 1024:
            assert metrics["toggleDisplay"] != "none", (width, height, metrics)
            assert metrics["toggleExpanded"] == "false", (width, height, metrics)
            assert metrics["menuDisplay"] == "none", (width, height, metrics)

            row_rects = [
                metrics["rects"]["btnDownloadZip"],
                metrics["rects"]["btnCopyMd"],
                metrics["rects"]["btnAuditMoreExports"],
                metrics["closeBtnRect"],
            ]
            for r in row_rects:
                assert r is not None and r["width"] >= 44 and r["height"] >= 44, (
                    width,
                    height,
                    r,
                )
                assert r["left"] >= -1 and r["right"] <= width + 1, (width, height, r)
            # Single-row alignment: tops within 6px of each other
            tops = [r["top"] for r in row_rects]
            assert max(tops) - min(tops) <= 6, (width, height, tops)

            # Open More exports menu and verify upward anchoring, bounds, and no body shift
            body_top_before = metrics["bodyRect"]["top"]
            footer_top_before = metrics["footerRect"]["top"]
            page.click("#btnAuditMoreExports")

            open_metrics = page.evaluate(
                """() => {
                    const toggle = document.getElementById('btnAuditMoreExports');
                    const menu = document.getElementById('auditMoreExportsMenu');
                    const footer = document.querySelector('#auditModal .audit-modal__footer');
                    const body = document.getElementById('auditModalBody');
                    const rectOf = (el) => {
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
                    const itemIds = [
                        'btnAuditReloadLatest',
                        'btnDownloadPng',
                        'btnDownloadJson',
                        'btnSendMcp',
                    ];
                    return {
                        toggleExpanded: toggle.getAttribute('aria-expanded'),
                        menuDisplay: getComputedStyle(menu).display,
                        menuRect: rectOf(menu),
                        footerRect: rectOf(footer),
                        bodyRect: rectOf(body),
                        items: Object.fromEntries(
                            itemIds.map((id) => [id, rectOf(document.getElementById(id))])
                        ),
                    };
                }"""
            )
            assert open_metrics["toggleExpanded"] == "true", open_metrics
            assert open_metrics["menuDisplay"] != "none", open_metrics
            mr = open_metrics["menuRect"]
            assert mr["left"] >= -1 and mr["right"] <= width + 1, (width, height, mr)
            assert mr["top"] >= -1 and mr["bottom"] <= height + 1, (width, height, mr)
            assert mr["bottom"] <= open_metrics["footerRect"]["top"] + 1, (
                width,
                height,
                open_metrics,
            )
            assert abs(open_metrics["bodyRect"]["top"] - body_top_before) <= 1, open_metrics
            assert abs(open_metrics["footerRect"]["top"] - footer_top_before) <= 1, open_metrics

            for item_id, ir in open_metrics["items"].items():
                assert ir["width"] >= 44 and ir["height"] >= 44, (width, height, item_id, ir)
                assert ir["left"] >= -1 and ir["right"] <= width + 1, (width, height, item_id, ir)
        else:
            assert metrics["toggleDisplay"] == "none", (width, height, metrics)
            for export_id in ALL_EXPORT_IDS:
                er = metrics["rects"][export_id]
                assert er is not None and er["width"] > 0 and er["height"] > 0, (
                    width,
                    height,
                    export_id,
                    er,
                )

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors


@pytest.mark.parametrize(
    "width,height,has_touch",
    [
        (390, 844, True),
        (768, 1024, True),
    ],
)
def test_audit_modal_more_exports_keyboard_escape_and_actions(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    has_touch: bool,
) -> None:
    """Verify disclosure ARIA, keyboard trapping, arrow nav, focus restoration, and reset."""
    from playwright.sync_api import expect

    with browser_page(width, height, has_touch=has_touch) as page:
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        _open_audit_modal(page, live_server_url)

        toggle = page.locator("#btnAuditMoreExports")
        menu = page.locator("#auditMoreExportsMenu")

        # Disclosure ARIA semantics: no aria-haspopup="true" on toggle, group role on menu
        assert toggle.get_attribute("aria-haspopup") is None
        assert toggle.get_attribute("aria-controls") == "auditMoreExportsMenu"
        assert toggle.get_attribute("aria-expanded") == "false"
        assert menu.get_attribute("role") == "group"

        # Open with Enter and verify focus moves to first enabled item inside menu
        toggle.focus()
        page.keyboard.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        enabled_ids: list[str] = page.evaluate(
            """() => {
                const menuEl = document.getElementById('auditMoreExportsMenu');
                return Array.from(menuEl.querySelectorAll('button, a'))
                    .filter(
                        (el) =>
                            !el.matches(':disabled') &&
                            el.getAttribute('aria-disabled') !== 'true'
                    )
                    .map((el) => el.id);
            }"""
        )
        assert len(enabled_ids) >= 2, enabled_ids
        expect(page.locator(f"#{enabled_ids[0]}")).to_be_focused()

        # Tab and Shift+Tab wrap inside the open menu without escaping
        page.keyboard.press("Shift+Tab")
        expect(page.locator(f"#{enabled_ids[-1]}")).to_be_focused()
        page.keyboard.press("Tab")
        expect(page.locator(f"#{enabled_ids[0]}")).to_be_focused()
        for expected_id in enabled_ids[1:]:
            page.keyboard.press("Tab")
            expect(page.locator(f"#{expected_id}")).to_be_focused()
        page.keyboard.press("Tab")
        expect(page.locator(f"#{enabled_ids[0]}")).to_be_focused()

        # ArrowDown, ArrowUp, End, and Home navigate enabled items with wrap-around
        page.keyboard.press("ArrowDown")
        expect(page.locator(f"#{enabled_ids[1]}")).to_be_focused()
        page.keyboard.press("End")
        expect(page.locator(f"#{enabled_ids[-1]}")).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(page.locator(f"#{enabled_ids[0]}")).to_be_focused()
        page.keyboard.press("ArrowUp")
        expect(page.locator(f"#{enabled_ids[-1]}")).to_be_focused()
        page.keyboard.press("Home")
        expect(page.locator(f"#{enabled_ids[0]}")).to_be_focused()

        # Disabled controls are skipped by Tab and arrow navigation
        page.evaluate(
            """() => {
                const png = document.getElementById('btnDownloadPng');
                if (png) png.setAttribute('aria-disabled', 'true');
            }"""
        )
        try:
            page.keyboard.press("ArrowDown")
            assert page.evaluate("() => document.activeElement?.id") != "btnDownloadPng"
        finally:
            page.evaluate(
                """() => {
                    const png = document.getElementById('btnDownloadPng');
                    if (png) png.removeAttribute('aria-disabled');
                }"""
            )

        # Escape closes only the menu, restores focus to toggle, and keeps #auditModal open
        page.keyboard.press("Escape")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        assert page.evaluate("() => document.getElementById('auditModal').open") is True
        expect(toggle).to_be_focused()

        # Space re-opens the menu and moves focus inside
        page.keyboard.press("Space")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        assert page.evaluate(
            "() => document.getElementById('auditMoreExportsMenu').contains(document.activeElement)"
        )

        # Clicking outside closes the menu
        page.click("#auditModalTitle")
        expect(toggle).to_have_attribute("aria-expanded", "false")

        # Activating #btnSendMcp triggers it, closes menu, and restores focus to toggle
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        page.click("#btnSendMcp")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(toggle).to_be_focused()
        page.wait_for_selector(".toast", timeout=5_000)

        # Activating #btnDownloadJson triggers it, closes menu, and restores focus to toggle
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        page.click("#btnDownloadJson")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(toggle).to_be_focused()

        # Reload latest action triggers and auto-closes the menu
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        page.click("#btnAuditReloadLatest")
        expect(toggle).to_have_attribute("aria-expanded", "false")

        # Closing #auditModal resets menu state to closed
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        page.click("#btnCloseAuditModal")
        assert page.evaluate("() => document.getElementById('auditModal').open") is False
        expect(toggle).to_have_attribute("aria-expanded", "false")

        assert console_errors == [], console_errors
        assert page_errors == [], page_errors
