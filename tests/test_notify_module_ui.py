"""Playwright UI contract tests for explicit Notifications triage modal (Core non-polluting)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _expect(target: Any) -> Any:
    return pytest.importorskip("playwright.sync_api").expect(target)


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
        _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()
        _expect(page.locator("#notifyModal")).to_be_hidden()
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
            notification_requests: list[str] = []
            page.on(
                "request",
                lambda req: notification_requests.append(req.url)
                if "/api/devices/mock-android-01/notifications" in req.url
                else None,
            )
            page.context.grant_permissions(["clipboard-read", "clipboard-write"])
            page.goto(handle.url, wait_until="networkidle")
            _expect(page.locator("#btnOpenNotifications")).to_be_visible()

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and "otp_only=false" in resp.url
                and "limit=100" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            _expect(page.locator("#notifyModal")).to_be_visible()
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("2/2 matched · 1 OTP")
            _expect(page.locator("#notifyModalBody")).to_contain_text("Order Shipped")
            otp_badge = page.locator("#notifyModalBody .notify-otp-badge").first
            _expect(otp_badge).to_contain_text("482913")
            assert len(notification_requests) == 1

            # Toggling OTP only filters the cached snapshot locally with 0 additional requests
            page.click("#btnNotifyOtpOnly")

            _expect(page.locator("#btnNotifyOtpOnly")).to_have_attribute("aria-pressed", "true")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("1/2 matched · 1 OTP")
            _expect(page.locator("#notifyModalBody")).not_to_contain_text("Order Shipped")
            _expect(page.locator("#notifyModalBody .notify-otp-badge").first).to_contain_text(
                "482913"
            )
            assert len(notification_requests) == 1

            # Toggling OTP off, searching via Enter, and clearing search all filter locally
            page.click("#btnNotifyOtpOnly")
            _expect(page.locator("#btnNotifyOtpOnly")).to_have_attribute("aria-pressed", "false")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)

            page.fill("#notifyQueryInput", "shipped")
            page.locator("#notifyQueryInput").press("Enter")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("1/2 matched · 0 OTP")
            _expect(page.locator("#notifyModalBody")).to_contain_text("Order Shipped")

            page.fill("#notifyQueryInput", "")
            page.locator("#notifyQueryInput").press("Enter")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("2/2 matched · 1 OTP")
            assert len(notification_requests) == 1

            page.click("#notifyModalBody .notify-otp-badge")
            _expect(page.locator("#notifyModalBody .notify-otp-badge").first).to_contain_text(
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
            _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()

            if page.locator("#btnToggleDrawer").get_attribute("aria-expanded") == "false":
                page.click("#btnToggleDrawer")
            _expect(page.locator("#btnOpenNotifications")).to_be_visible()

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            _expect(page.locator("#notifyModal")).to_be_visible()
            _expect(page.locator("#notifyModalBody .notify-item").first).to_be_visible()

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
            _expect(page.locator("#notifyModal")).to_be_hidden()


@pytest.mark.parametrize(
    ("width", "height", "has_touch"),
    [
        (390, 844, True),
        (844, 390, True),
        (768, 1024, True),
        (1280, 800, False),
    ],
    ids=["portrait-390x844", "landscape-844x390", "tablet-768x1024", "desktop-1280x800"],
)
def test_notify_modal_from_live_touch_focus_hotkeys_and_long_pill_truncation(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    height: int,
    has_touch: bool,
) -> None:
    """Live Touch entry preserves focus return, isolates Alt+T, and truncates long package pills."""
    long_pkg = "com.enterprise.banking.authentication.superlong.package.name.production"

    with run_mock_server(tmp_path) as handle:

        async def _stub_notifications(serial: str, *, limit: int = 20) -> dict[str, Any]:
            del limit
            return {
                "serial": serial,
                "supported": True,
                "notifications": [
                    {
                        "pkg": long_pkg,
                        "title": "Security Verification",
                        "text": "Your one-time code is 918273.",
                    },
                ],
                "count": 1,
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _stub_notifications,
        )

        with browser_page(width, height, has_touch=has_touch) as page:
            page.goto(handle.url, wait_until="networkidle")
            fullscreen_btn = page.locator(
                '.btn-open-fullscreen[data-fullscreen-serial="mock-android-01"]'
            )
            _expect(fullscreen_btn).to_be_visible()
            fullscreen_btn.click()

            _expect(page.locator("#liveTouchModal")).to_be_visible()
            shortcuts_btn = page.locator('#liveTouchModal [data-lt-popover="shortcuts"]')
            _expect(shortcuts_btn).to_be_visible()

            def _open_notify_from_live_touch() -> None:
                shortcuts_btn.click()
                open_btn = page.locator("#btnLiveTouchOpenNotifications")
                _expect(open_btn).to_be_visible()
                with page.expect_response(
                    lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                    and resp.status == 200
                ):
                    open_btn.click()
                _expect(page.locator("#notifyModal")).to_be_visible()
                _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)

            _open_notify_from_live_touch()

            # Verify zero overflow on body and header, pill truncation + title, and >=44x44 targets
            metrics = page.evaluate(
                """() => {
                    const doc = document.documentElement;
                    const modal = document.getElementById('notifyModal');
                    const body = document.getElementById('notifyModalBody');
                    const head = document.querySelector('#notifyModalBody .notify-item__head');
                    const pill = head ? head.querySelector('.port-pill') : null;
                    const pillStyle = pill ? getComputedStyle(pill) : null;
                    const targets = [
                        '#btnCloseNotifyModal',
                        '#btnNotifyOtpOnly',
                        '#btnNotifyRefresh',
                        '#notifyQueryInput',
                        '#notifyModalBody .notify-otp-badge',
                    ].map((sel) => {
                        const r = document.querySelector(sel)?.getBoundingClientRect();
                        return r ? { sel, width: r.width, height: r.height } : null;
                    });
                    return {
                        docOverflow: doc.scrollWidth <= doc.clientWidth,
                        modalOverflow: modal ? modal.scrollWidth <= modal.clientWidth + 1 : false,
                        bodyOverflow: body ? body.scrollWidth <= body.clientWidth + 1 : false,
                        headOverflow: head ? head.scrollWidth <= head.clientWidth + 1 : false,
                        pillTitle: pill ? pill.getAttribute('title') : null,
                        pillOverflow: pillStyle ? pillStyle.overflow : null,
                        pillTextOverflow: pillStyle ? pillStyle.textOverflow : null,
                        targets,
                    };
                }"""
            )
            assert metrics["docOverflow"] is True, (width, height, metrics)
            assert metrics["modalOverflow"] is True, (width, height, metrics)
            assert metrics["bodyOverflow"] is True, (width, height, metrics)
            assert metrics["headOverflow"] is True, (width, height, metrics)
            assert metrics["pillTitle"] == long_pkg, (width, height, metrics)
            assert metrics["pillOverflow"] == "hidden", (width, height, metrics)
            assert metrics["pillTextOverflow"] == "ellipsis", (width, height, metrics)
            for target in metrics["targets"]:
                assert target is not None, (width, height, metrics)
                assert target["width"] >= 44, (width, height, target)
                assert target["height"] >= 44, (width, height, target)

            # Verify Alt+T is blocked while #notifyModal is open
            native_bar_btn = page.locator("#btnLiveTouchNativeBar")
            native_bar_before = native_bar_btn.get_attribute("aria-pressed")
            page.keyboard.press("Alt+t")
            assert native_bar_btn.get_attribute("aria-pressed") == native_bar_before

            # Close via Escape and assert focus returns inside #liveTouchModal to shortcuts trigger
            page.keyboard.press("Escape")
            _expect(page.locator("#notifyModal")).to_be_hidden()
            _expect(page.locator("#liveTouchModal")).to_be_visible()
            _expect(shortcuts_btn).to_be_focused()

            # Verify Alt+T works again once #notifyModal is closed
            page.keyboard.press("Alt+t")
            assert native_bar_btn.get_attribute("aria-pressed") != native_bar_before

            # Re-open from Live Touch and close via backdrop click; focus must return inside modal
            _open_notify_from_live_touch()
            page.mouse.click(4, 4)
            _expect(page.locator("#notifyModal")).to_be_hidden()
            _expect(shortcuts_btn).to_be_focused()

            # Edge case: disabled shortcuts trigger falls back to #btnCloseLiveTouch
            _open_notify_from_live_touch()
            page.evaluate(
                """() => {
                    const sel = '#liveTouchModal [data-lt-popover="shortcuts"]';
                    const btn = document.querySelector(sel);
                    if (btn) btn.disabled = true;
                }"""
            )
            page.keyboard.press("Escape")
            _expect(page.locator("#notifyModal")).to_be_hidden()
            _expect(page.locator("#btnCloseLiveTouch")).to_be_focused()


def test_notify_modal_explicit_refresh_refetches_and_preserves_local_filters(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clicking #btnNotifyRefresh fetches a fresh snapshot and reapplies active local filters."""
    call_count = 0

    with run_mock_server(tmp_path) as handle:

        async def _stub_notifications(serial: str, *, limit: int = 20) -> dict[str, Any]:
            nonlocal call_count
            del limit
            call_count += 1
            items = [
                {
                    "pkg": "com.bank.auth",
                    "title": "Login OTP",
                    "text": "Your code is 111222.",
                },
                {
                    "pkg": "com.example.news",
                    "title": "Daily Digest",
                    "text": "Top headlines for today.",
                },
            ]
            if call_count >= 2:
                items.insert(
                    0,
                    {
                        "pkg": "com.bank.auth",
                        "title": "New Login OTP",
                        "text": "Your new code is 654321.",
                    },
                )
            return {
                "serial": serial,
                "supported": True,
                "notifications": items,
                "count": len(items),
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _stub_notifications,
        )

        with browser_page(1440, 900) as page:
            notification_requests: list[str] = []
            page.on(
                "request",
                lambda req: notification_requests.append(req.url)
                if "/api/devices/mock-android-01/notifications" in req.url
                else None,
            )
            page.goto(handle.url, wait_until="networkidle")

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)
            assert len(notification_requests) == 1

            # Enable OTP-only filter locally before refreshing
            page.click("#btnNotifyOtpOnly")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("1/2 matched · 1 OTP")
            assert len(notification_requests) == 1

            # Explicit Refresh triggers a new unfiltered snapshot fetch and reapplies OTP filter
            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and "otp_only=false" in resp.url
                and "limit=100" in resp.url
                and resp.status == 200
            ):
                page.click("#btnNotifyRefresh")

            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("2/3 matched · 2 OTP")
            _expect(page.locator("#notifyModalBody")).to_contain_text("654321")
            _expect(page.locator("#notifyModalBody")).not_to_contain_text("Daily Digest")
            assert len(notification_requests) == 2


def test_notify_modal_aborts_in_flight_requests_on_close_and_rapid_refresh(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing #notifyModal or superseding an in-flight fetch aborts the request cleanly."""
    with run_mock_server(tmp_path) as handle:

        async def _slow_notifications(serial: str, *, limit: int = 20) -> dict[str, Any]:
            del limit
            await asyncio.sleep(0.35)
            return {
                "serial": serial,
                "supported": True,
                "notifications": [
                    {
                        "pkg": "com.bank.auth",
                        "title": "Slow OTP",
                        "text": "Verification code 777888.",
                    }
                ],
                "count": 1,
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _slow_notifications,
        )

        with browser_page(1440, 900) as page:
            started: list[str] = []
            failed: list[str] = []
            completed_after_close: list[str] = []
            modal_closed = False

            def _on_request(req: Any) -> None:
                if "/api/devices/mock-android-01/notifications" in req.url:
                    started.append(req.url)

            def _on_request_failed(req: Any) -> None:
                if "/api/devices/mock-android-01/notifications" in req.url:
                    failed.append(req.url)

            def _on_response(resp: Any) -> None:
                if "/api/devices/mock-android-01/notifications" in resp.url and modal_closed:
                    completed_after_close.append(resp.url)

            page.on("request", _on_request)
            page.on("requestfailed", _on_request_failed)
            page.on("response", _on_response)

            page.goto(handle.url, wait_until="networkidle")
            _expect(page.locator("#btnOpenNotifications")).to_be_visible()

            # 1) Open modal and close immediately while fetch is in flight -> must abort
            with page.expect_request(
                lambda req: "/api/devices/mock-android-01/notifications" in req.url
            ):
                page.click("#btnOpenNotifications")
            _expect(page.locator("#notifyModal")).to_be_visible()

            modal_closed = True
            page.click("#btnCloseNotifyModal")
            _expect(page.locator("#notifyModal")).to_be_hidden()

            # Wait past the 350ms server delay to ensure no late response completes
            page.wait_for_timeout(450)
            assert len(started) == 1
            assert len(failed) == 1
            assert completed_after_close == []
            assert page.locator("#btnNotifyRefresh").is_disabled() is False

            # 2) Rapid superseded refreshes abort prior in-flight requests and settle cleanly
            modal_closed = False
            failed_before_rapid = len(failed)

            with page.expect_request(
                lambda req: "/api/devices/mock-android-01/notifications" in req.url
            ):
                page.click("#btnOpenNotifications")
            _expect(page.locator("#notifyModal")).to_be_visible()

            # Trigger a superseded refresh via form submitter while first request is in flight
            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.evaluate(
                    """() => {
                        const btn = document.getElementById('btnNotifyRefresh');
                        const form = document.getElementById('notifyFilterForm');
                        if (btn && form) {
                            btn.disabled = false;
                            form.requestSubmit(btn);
                        }
                    }"""
                )

            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
            _expect(page.locator("#notifyModalBody .is-error")).to_have_count(0)
            _expect(page.locator("#notifyModalBody")).to_contain_text("777888")
            assert len(failed) == failed_before_rapid + 1


def test_notify_modal_unsupported_ios_skips_follow_up_requests(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Unsupported iOS devices fire 1 initial request on open and 0 follow-up requests."""
    with browser_page(1440, 900) as page:
        ios_requests: list[str] = []
        page.on(
            "request",
            lambda req: ios_requests.append(req.url)
            if "/api/devices/mock-ios-01/notifications" in req.url
            else None,
        )
        page.goto(live_server_url, wait_until="networkidle")

        ios_card = page.locator('.device-card[data-serial="mock-ios-01"]')
        _expect(ios_card).to_be_visible()
        ios_card.click()
        _expect(page.locator("#btnOpenNotifications")).to_be_visible()

        with page.expect_response(
            lambda resp: "/api/devices/mock-ios-01/notifications" in resp.url
            and resp.status == 200
        ):
            page.click("#btnOpenNotifications")

        _expect(page.locator("#notifyModal")).to_be_visible()
        _expect(page.locator("#notifyMetaSummary")).to_have_text("Unsupported OS")
        assert len(ios_requests) == 1

        # OTP toggle, search submit, and refresh click must not fire follow-up requests
        page.click("#btnNotifyOtpOnly")
        page.fill("#notifyQueryInput", "otp")
        page.locator("#notifyQueryInput").press("Enter")
        page.click("#btnNotifyRefresh")
        page.wait_for_timeout(150)

        _expect(page.locator("#notifyMetaSummary")).to_have_text("Unsupported OS")
        assert len(ios_requests) == 1


def test_notify_modal_package_matching_live_typing_and_native_search_clear(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Package queries, live typing without Enter, and native search clear filter locally."""
    with run_mock_server(tmp_path) as handle:

        async def _stub_notifications(serial: str, *, limit: int = 20) -> dict[str, Any]:
            del limit
            return {
                "serial": serial,
                "supported": True,
                "notifications": [
                    {
                        "pkg": "com.devicelab.app",
                        "title": "Build Complete",
                        "text": "Preview build 42 is ready for QA",
                    },
                    {
                        "pkg": "com.example.shop",
                        "title": "Order Confirmed",
                        "text": "Your test order #1024 has been placed",
                    },
                    {
                        "pkg": "com.android.chrome",
                        "title": "Download finished",
                        "text": "checkout-report.pdf",
                    },
                    {
                        "pkg": "com.slack",
                        "title": "Release channel",
                        "text": "QA sign-off requested",
                    },
                ],
                "count": 4,
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _stub_notifications,
        )

        with browser_page(1440, 900) as page:
            notification_requests: list[str] = []
            page.on(
                "request",
                lambda req: notification_requests.append(req.url)
                if "/api/devices/mock-android-01/notifications" in req.url
                else None,
            )
            page.goto(handle.url, wait_until="networkidle")
            _expect(page.locator("#btnOpenNotifications")).to_be_visible()

            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            _expect(page.locator("#notifyModal")).to_be_visible()
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(4)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("4/4 matched · 0 OTP")
            assert len(notification_requests) == 1

            query_input = page.locator("#notifyQueryInput")

            # 1) Package-name matching without pressing Enter
            for pkg_query, expected_pkg, expected_title in (
                ("com.android.chrome", "com.android.chrome", "Download finished"),
                ("devicelab", "com.devicelab.app", "Build Complete"),
                ("com.slack", "com.slack", "Release channel"),
            ):
                query_input.fill(pkg_query)
                _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
                _expect(page.locator("#notifyMetaSummary")).to_have_text("1/4 matched · 0 OTP")
                _expect(page.locator("#notifyModalBody .port-pill")).to_have_text(expected_pkg)
                _expect(page.locator("#notifyModalBody")).to_contain_text(expected_title)
            assert len(notification_requests) == 1

            # 2) Live typing without pressing Enter updates results immediately
            query_input.fill("")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(4)
            query_input.press_sequentially("Order")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("1/4 matched · 0 OTP")
            _expect(page.locator("#notifyModalBody")).to_contain_text("Order Confirmed")
            assert len(notification_requests) == 1

            # 3) Native type="search" clear event restores full cached list with 0 extra requests
            page.evaluate(
                """() => {
                    const input = document.getElementById('notifyQueryInput');
                    if (input) {
                        input.value = '';
                        input.dispatchEvent(new Event('search', { bubbles: true }));
                    }
                }"""
            )
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(4)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("4/4 matched · 0 OTP")
            assert len(notification_requests) == 1

            # 4) Explicit Refresh button still fetches fresh notifications from backend
            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnNotifyRefresh")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(4)
            assert len(notification_requests) == 2


def test_notify_modal_resets_query_and_otp_filter_when_switching_devices(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching from mock-android-01 to mock-android-02 clears active query and OTP-only filter."""
    with run_mock_server(tmp_path) as handle:

        async def _stub_notifications(serial: str, *, limit: int = 20) -> dict[str, Any]:
            del limit
            if serial == "mock-android-01":
                items = [
                    {
                        "pkg": "com.bank.auth",
                        "title": "Auth OTP",
                        "text": "Verification code 482913",
                    },
                    {
                        "pkg": "com.example.shop",
                        "title": "Order Shipped",
                        "text": "Package dispatched",
                    },
                ]
            else:
                items = [
                    {
                        "pkg": "com.slack",
                        "title": "Standup Reminder",
                        "text": "Daily sync starts in 5 minutes",
                    },
                    {
                        "pkg": "com.android.chrome",
                        "title": "Download finished",
                        "text": "release-notes.pdf",
                    },
                ]
            return {
                "serial": serial,
                "supported": True,
                "notifications": items,
                "count": len(items),
            }

        monkeypatch.setattr(
            handle.app.state.runtime.fleet.driver,
            "get_notifications",
            _stub_notifications,
        )

        with browser_page(1440, 900) as page:
            page.goto(handle.url, wait_until="networkidle")
            _expect(page.locator('.device-card[data-serial="mock-android-01"]')).to_be_visible()
            _expect(page.locator('.device-card[data-serial="mock-android-02"]')).to_be_visible()

            # Open #notifyModal for mock-android-01 and activate both query and OTP-only filters
            with page.expect_response(
                lambda resp: "/api/devices/mock-android-01/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            _expect(page.locator("#notifyModal")).to_be_visible()
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)

            page.fill("#notifyQueryInput", "com.bank.auth")
            page.click("#btnNotifyOtpOnly")
            _expect(page.locator("#notifyQueryInput")).to_have_value("com.bank.auth")
            _expect(page.locator("#btnNotifyOtpOnly")).to_have_attribute("aria-pressed", "true")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(1)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("1/2 matched · 1 OTP")

            # Close modal, select mock-android-02, and reopen #notifyModal
            page.click("#btnCloseNotifyModal")
            _expect(page.locator("#notifyModal")).to_be_hidden()

            page.locator('.device-card[data-serial="mock-android-02"]').click()
            with page.expect_response(
                lambda resp: "/api/devices/mock-android-02/notifications" in resp.url
                and resp.status == 200
            ):
                page.click("#btnOpenNotifications")

            _expect(page.locator("#notifyModal")).to_be_visible()
            _expect(page.locator("#notifyDeviceBadge")).to_contain_text("mock-android-02")
            _expect(page.locator("#notifyQueryInput")).to_have_value("")
            _expect(page.locator("#btnNotifyOtpOnly")).to_have_attribute("aria-pressed", "false")
            _expect(page.locator("#notifyModalBody .notify-item")).to_have_count(2)
            _expect(page.locator("#notifyMetaSummary")).to_have_text("2/2 matched · 0 OTP")
            _expect(page.locator("#notifyModalBody")).to_contain_text("Standup Reminder")
            _expect(page.locator("#notifyModalBody")).to_contain_text("Download finished")


