"""Playwright UI contract tests for explicit Notifications triage modal (Core non-polluting)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import expect

from tests.conftest import BrowserPageFactory
from tests.helpers import run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def test_overview_initial_load_keeps_notify_modal_closed_without_fetching(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Default overview keeps #notifyModal closed with zero automatic notification fetches."""
    notification_requests: list[str] = []

    with browser_page(1440, 900) as page:
        page.on(
            "request",
            lambda req: notification_requests.append(req.url)
            if "/notifications" in req.url
            else None,
        )
        page.goto(live_server_url, wait_until="networkidle")
        expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()
        expect(page.locator("#notifyModal")).to_be_hidden()
        assert notification_requests == []


def test_notify_modal_explicit_open_otp_filter_and_copy_feedback(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening Notifications fetches triage data, toggles otp_only, and copies OTP codes."""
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
                    },
                    {
                        "pkg": "com.example.shop",
                        "title": "Order Shipped",
                        "text": "Order #1024 has shipped.",
                    },
                ],
                "count": 2,
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _stub_notifications,
        )

        with browser_page(1440, 900) as page:
            page.context.grant_permissions(["clipboard-read", "clipboard-write"])
            page.goto(handle.url, wait_until="networkidle")
            expect(page.locator("#btnOpenNotifications")).to_be_visible()

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            expect(page.locator("#notifyModal")).to_be_visible()
            expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)
            expect(page.locator("#notifyModalBody")).to_contain_text("Order Shipped")
            otp_badge = page.locator("#notifyModalBody .notify-otp-badge").first
            expect(otp_badge).to_contain_text("482913")

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and "otp_only=true" in resp.url
                and resp.status == 200
            ):
                page.click("#btnNotifyOtpOnly")

            expect(page.locator("#btnNotifyOtpOnly")).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
            expect(page.locator("#notifyModalBody")).not_to_contain_text("Order Shipped")
            expect(page.locator("#notifyModalBody .notify-otp-badge").first).to_contain_text(
                "482913"
            )

            page.click("#notifyModalBody .notify-otp-badge")
            expect(page.locator("#notifyModalBody .notify-otp-badge").first).to_contain_text(
                "Copied"
            )


def test_notify_modal_close_and_responsive_zero_overflow(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Modal closes cleanly and maintains >=44x44 touch targets with zero horizontal overflow."""
    for width, height, has_touch in ((1440, 900, False), (390, 844, True)):
        with browser_page(width, height, has_touch=has_touch) as page:
            page.goto(live_server_url, wait_until="networkidle")
            expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()

            if page.locator("#btnToggleDrawer").get_attribute("aria-expanded") == "false":
                page.click("#btnToggleDrawer")
            expect(page.locator("#btnOpenNotifications")).to_be_visible()

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            expect(page.locator("#notifyModal")).to_be_visible()
            expect(page.locator("#notifyModalBody .notify-item").first).to_be_visible()

            layout_info = page.evaluate(
                """() => {
                    const modal = document.getElementById('notifyModal');
                    const doc = document.documentElement;
                    const targets = [
                        '#btnCloseNotifyModal',
                        '#btnNotifyOtpOnly',
                        '#btnNotifyRefresh',
                    ]
                        .map((sel) => {
                            const r = document.querySelector(sel)?.getBoundingClientRect();
                            return r ? { sel, width: r.width, height: r.height } : null;
                        });
                    return {
                        docOverflow: doc.scrollWidth <= doc.clientWidth,
                        modalOverflow: modal ? modal.scrollWidth <= modal.clientWidth + 1 : false,
                        targets,
                    };
                }"""
            )
            assert layout_info["docOverflow"] is True, (width, layout_info)
            assert layout_info["modalOverflow"] is True, (width, layout_info)
            for target in layout_info["targets"]:
                assert target is not None
                assert target["width"] >= 44, (width, target)
                assert target["height"] >= 44, (width, target)

            page.click("#btnCloseNotifyModal")
            expect(page.locator("#notifyModal")).to_be_hidden()
