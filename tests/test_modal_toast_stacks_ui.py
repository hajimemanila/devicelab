"""Deterministic Playwright UI tests for in-dialog toast stacks and active modal host resolution."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]

VIEWPORTS = [
    (1280, 720, False),
    (390, 844, True),
]


def _expect(target: Any) -> Any:
    return pytest.importorskip("playwright.sync_api").expect(target)


def _route_mock_embed(page: Any) -> None:
    page.route(
        "**/embed.html*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/html",
            body="<!doctype html><html><body>mock scrcpy embed</body></html>",
        ),
    )


def _ensure_mobile_chrome_expanded(page: Any) -> None:
    toggle = page.locator("#btnToggleMobileChrome")
    if toggle.is_visible() and toggle.get_attribute("aria-expanded") != "true":
        toggle.click()


def _assert_toast_visible_in_modal(
    page: Any,
    *,
    modal_id: str,
    stack_id: str,
    header_selector: str,
    close_btn_selector: str,
) -> dict[str, Any]:
    """Verify latest toast is inside dialog, hit-testable, clear of header, and overflow-free."""
    metrics = page.evaluate(
        """({ modalId, stackId, headerSelector, closeBtnSelector }) => {
          const modal = document.getElementById(modalId);
          const stack = document.getElementById(stackId);
          const header = modal?.querySelector(headerSelector);
          const closeBtn = modal?.querySelector(closeBtnSelector);
          const toasts = stack ? Array.from(stack.querySelectorAll('.toast')) : [];
          const toast = toasts[toasts.length - 1] || null;
          if (!modal || !stack || !toast) {
            return { found: false };
          }
          const stackStyle = getComputedStyle(stack);
          const modalRect = modal.getBoundingClientRect();
          const headerRect = header ? header.getBoundingClientRect() : null;
          const closeRect = closeBtn ? closeBtn.getBoundingClientRect() : null;
          const toastRect = toast.getBoundingClientRect();

          const cx = toastRect.left + toastRect.width / 2;
          const cy = toastRect.top + toastRect.height / 2;
          const prevPointerEvents = toast.style.pointerEvents;
          let hitMatchesToast = false;
          let hitTag = null;
          let hitInsideModal = false;
          try {
            toast.style.pointerEvents = 'auto';
            const hit = document.elementFromPoint(cx, cy);
            hitMatchesToast = Boolean(hit && (hit === toast || toast.contains(hit)));
            hitInsideModal = Boolean(hit && modal.contains(hit));
            hitTag = hit
              ? `${hit.tagName.toLowerCase()}#${hit.id || ''}.${hit.className || ''}`
              : null;
          } finally {
            toast.style.pointerEvents = prevPointerEvents;
          }

          const rectOf = (r) =>
            r
              ? {
                  left: r.left,
                  right: r.right,
                  top: r.top,
                  bottom: r.bottom,
                  width: r.width,
                  height: r.height,
                }
              : null;

          return {
            found: true,
            stackAttrs: {
              role: stack.getAttribute('role'),
              ariaLive: stack.getAttribute('aria-live'),
              ariaAtomic: stack.getAttribute('aria-atomic'),
            },
            stackStyle: {
              position: stackStyle.position,
              pointerEvents: stackStyle.pointerEvents,
              zIndex: stackStyle.zIndex,
            },
            toastText: toast.textContent || '',
            toastCount: toasts.length,
            hitMatchesToast,
            hitInsideModal,
            hitTag,
            modalRect: rectOf(modalRect),
            headerRect: rectOf(headerRect),
            closeRect: rectOf(closeRect),
            toastRect: rectOf(toastRect),
            modalScrollWidth: modal.scrollWidth,
            modalClientWidth: modal.clientWidth,
            docScrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
          };
        }""",
        {
            "modalId": modal_id,
            "stackId": stack_id,
            "headerSelector": header_selector,
            "closeBtnSelector": close_btn_selector,
        },
    )
    assert metrics["found"] is True, metrics
    assert metrics["stackAttrs"] == {
        "role": "status",
        "ariaLive": "polite",
        "ariaAtomic": "false",
    }, metrics
    assert metrics["stackStyle"] == {
        "position": "absolute",
        "pointerEvents": "none",
        "zIndex": "25",
    }, metrics
    assert metrics["hitMatchesToast"] is True, metrics
    assert metrics["hitInsideModal"] is True, metrics

    toast_rect = metrics["toastRect"]
    modal_rect = metrics["modalRect"]
    header_rect = metrics["headerRect"]
    close_rect = metrics["closeRect"]
    assert toast_rect["width"] > 0 and toast_rect["height"] > 0, metrics
    assert toast_rect["left"] >= modal_rect["left"] - 1, metrics
    assert toast_rect["right"] <= modal_rect["right"] + 1, metrics
    assert toast_rect["top"] >= modal_rect["top"] - 1, metrics
    assert toast_rect["bottom"] <= modal_rect["bottom"] + 1, metrics
    if header_rect is not None:
        assert toast_rect["top"] >= header_rect["bottom"] - 1, metrics
    if close_rect is not None:
        overlaps_close = not (
            toast_rect["right"] <= close_rect["left"]
            or toast_rect["left"] >= close_rect["right"]
            or toast_rect["bottom"] <= close_rect["top"]
            or toast_rect["top"] >= close_rect["bottom"]
        )
        assert overlaps_close is False, metrics

    assert metrics["modalScrollWidth"] <= metrics["modalClientWidth"] + 1, metrics
    assert metrics["docScrollWidth"] <= metrics["innerWidth"] + 1, metrics
    return metrics


@pytest.mark.parametrize("width,height,has_touch", VIEWPORTS)
def test_audit_modal_toast_stack_visibility_and_cleanup(
    live_server_url: str,
    browser_page: BrowserPageFactory,
    width: int,
    height: int,
    has_touch: bool,
) -> None:
    """Copy Markdown & Copy MCP inside #auditModal mount visible toasts in #auditToastStack."""
    with browser_page(width, height, has_touch=has_touch) as page:
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        _expect(page.locator(".device-card").first).to_be_visible()

        _ensure_mobile_chrome_expanded(page)
        page.click("#btnAuditBundle")
        _expect(page.locator("#auditModal")).to_be_visible()
        page.wait_for_function(
            """() => {
              const body = document.getElementById('auditModalBody');
              return Boolean(body && body.getBoundingClientRect().height > 0);
            }""",
            timeout=10_000,
        )

        # Copy Markdown mounts in #auditToastStack (not #toastStack)
        page.click("#btnCopyMd")
        _expect(page.locator("#auditToastStack .toast").first).to_be_visible()
        _expect(page.locator("#toastStack .toast")).to_have_count(0)
        _assert_toast_visible_in_modal(
            page,
            modal_id="auditModal",
            stack_id="auditToastStack",
            header_selector=".audit-modal__header",
            close_btn_selector="#btnCloseAuditModal",
        )

        # Copy MCP mounts in #auditToastStack (opening More exports menu on mobile)
        more_toggle = page.locator("#btnAuditMoreExports")
        if more_toggle.is_visible():
            more_toggle.click()
        _expect(page.locator("#btnSendMcp")).to_be_visible()
        prev_count = page.locator("#auditToastStack .toast").count()
        page.click("#btnSendMcp")
        _expect(page.locator("#auditToastStack .toast")).to_have_count(prev_count + 1)
        _expect(page.locator("#toastStack .toast")).to_have_count(0)
        _assert_toast_visible_in_modal(
            page,
            modal_id="auditModal",
            stack_id="auditToastStack",
            header_selector=".audit-modal__header",
            close_btn_selector="#btnCloseAuditModal",
        )

        # Closing #auditModal clears any active toasts in #auditToastStack
        page.click("#btnCloseAuditModal")
        _expect(page.locator("#auditModal")).to_be_hidden()
        _expect(page.locator("#auditToastStack .toast")).to_have_count(0)


@pytest.mark.parametrize("width,height,has_touch", VIEWPORTS)
def test_notify_modal_from_overview_toast_stack_visibility_and_cleanup(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    height: int,
    has_touch: bool,
) -> None:
    """OTP copy in #notifyModal opened from Overview mounts visible toast in #notifyToastStack."""
    with run_mock_server(tmp_path) as handle:

        async def _stub_notifications(serial: str, *, limit: int = 20) -> dict[str, Any]:
            del limit
            return {
                "serial": serial,
                "supported": True,
                "notifications": [
                    {
                        "pkg": "com.bank.auth",
                        "title": "認証コード",
                        "text": "Your verification code is 482913.",
                    }
                ],
                "count": 1,
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _stub_notifications,
        )

        with browser_page(width, height, has_touch=has_touch) as page:
            page.context.grant_permissions(["clipboard-read", "clipboard-write"])
            page.goto(handle.url, wait_until="networkidle")
            _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()

            drawer_toggle = page.locator("#btnToggleDrawer")
            if (
                drawer_toggle.is_visible()
                and drawer_toggle.get_attribute("aria-expanded") == "false"
            ):
                drawer_toggle.click()
            _expect(page.locator("#btnOpenNotifications")).to_be_visible()

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            _expect(page.locator("#notifyModal")).to_be_visible()
            otp_badge = page.locator("#notifyModalBody .notify-otp-badge").first
            _expect(otp_badge).to_be_visible()

            otp_badge.click()
            _expect(page.locator("#notifyToastStack .toast").first).to_be_visible()
            _expect(page.locator("#toastStack .toast")).to_have_count(0)
            _expect(page.locator("#liveTouchToastStack .toast")).to_have_count(0)
            metrics = _assert_toast_visible_in_modal(
                page,
                modal_id="notifyModal",
                stack_id="notifyToastStack",
                header_selector=".notify-modal__header",
                close_btn_selector="#btnCloseNotifyModal",
            )
            assert "482913" in metrics["toastText"], metrics

            page.click("#btnCloseNotifyModal")
            _expect(page.locator("#notifyModal")).to_be_hidden()
            _expect(page.locator("#notifyToastStack .toast")).to_have_count(0)


@pytest.mark.parametrize("width,height,has_touch", VIEWPORTS)
def test_notify_modal_from_live_touch_host_precedence_and_fallback(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    height: int,
    has_touch: bool,
) -> None:
    """#notifyModal opened over #liveTouchModal takes toast precedence, then falls back cleanly."""
    with run_mock_server(tmp_path) as handle:

        async def _stub_notifications(serial: str, *, limit: int = 20) -> dict[str, Any]:
            del limit
            return {
                "serial": serial,
                "supported": True,
                "notifications": [
                    {
                        "pkg": "com.bank.auth",
                        "title": "認証コード",
                        "text": "Your verification code is 739104.",
                    }
                ],
                "count": 1,
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _stub_notifications,
        )

        with browser_page(width, height, has_touch=has_touch) as page:
            page.context.grant_permissions(["clipboard-read", "clipboard-write"])
            _route_mock_embed(page)
            page.goto(f"{handle.url}/?mode=qa", wait_until="networkidle")
            fullscreen_btn = page.locator(
                '.btn-open-fullscreen[data-fullscreen-serial="mock-android-01"]'
            )
            _expect(fullscreen_btn).to_be_visible()
            fullscreen_btn.click()
            _expect(page.locator("#liveTouchModal")).to_be_visible()

            # Open #notifyModal while #liveTouchModal stays open
            page.locator('#liveTouchModal [data-lt-popover="shortcuts"]').click()
            open_notify_btn = page.locator("#btnLiveTouchOpenNotifications")
            _expect(open_notify_btn).to_be_visible()
            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                open_notify_btn.click()

            _expect(page.locator("#notifyModal")).to_be_visible()
            otp_badge = page.locator("#notifyModalBody .notify-otp-badge").first
            _expect(otp_badge).to_be_visible()
            otp_badge.click()

            # Toast mounts in #notifyToastStack, not #liveTouchToastStack or #toastStack
            _expect(page.locator("#notifyToastStack .toast").first).to_be_visible()
            _expect(page.locator("#liveTouchToastStack .toast")).to_have_count(0)
            _expect(page.locator("#toastStack .toast")).to_have_count(0)
            metrics = _assert_toast_visible_in_modal(
                page,
                modal_id="notifyModal",
                stack_id="notifyToastStack",
                header_selector=".notify-modal__header",
                close_btn_selector="#btnCloseNotifyModal",
            )
            assert "739104" in metrics["toastText"], metrics

            # Close #notifyModal: clears #notifyToastStack and restores #liveTouchToastStack routing
            page.click("#btnCloseNotifyModal")
            _expect(page.locator("#notifyModal")).to_be_hidden()
            _expect(page.locator("#notifyToastStack .toast")).to_have_count(0)
            _expect(page.locator("#liveTouchModal")).to_be_visible()

            page.click('#liveTouchModal [data-lt-popover="text"]')
            page.fill("#liveTouchTextInput", "hello")
            with page.expect_response("**/api/devices/mock-android-01/input-text"):
                page.click("#btnLiveTouchSendText")
            _expect(page.locator("#liveTouchToastStack .toast").first).to_be_visible()
            _expect(page.locator("#notifyToastStack .toast")).to_have_count(0)
            _expect(page.locator("#toastStack .toast")).to_have_count(0)

            # Close #liveTouchModal: clears #liveTouchToastStack and falls back to #toastStack
            page.click("#btnCloseLiveTouch")
            _expect(page.locator("#liveTouchModal")).to_be_hidden()
            _expect(page.locator("#liveTouchToastStack .toast")).to_have_count(0)

            _ensure_mobile_chrome_expanded(page)
            page.click("#btnPinUrl")
            _expect(page.locator("#toastStack .toast").first).to_be_visible()
            _expect(page.locator("#auditToastStack .toast")).to_have_count(0)
            _expect(page.locator("#notifyToastStack .toast")).to_have_count(0)
            _expect(page.locator("#liveTouchToastStack .toast")).to_have_count(0)
