"""Playwright regression tests for iOS WDA Live Touch MJPEG backoff and offline gating."""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]

# Valid 1x1 dark PNG returned when simulating a recovered MJPEG frame.
_TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _open_ios_live_touch(page: Any, url: str) -> None:
    page.goto(url, wait_until="networkidle")
    page.wait_for_selector('.device-card[data-serial="mock-ios-01"]', timeout=10_000)
    page.click("#btnLiveMonitor")
    page.click('.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen')
    page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)


def test_wda_mjpeg_503_shows_error_pill_banner_and_recovers_on_backoff(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """MJPEG 503 marks status pill .is-error, shows retry banner, and recovers on backoff."""
    mjpeg_urls: list[str] = []

    with browser_page(1440, 900) as page:
        page.route(
            "**/api/devices/mock-ios-01/wda/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "serial": "mock-ios-01",
                        "ready": True,
                        "windowSize": {"width": 393, "height": 852},
                    }
                ),
            ),
        )

        def _handle_mjpeg(route: Any) -> None:
            mjpeg_urls.append(route.request.url)
            if len(mjpeg_urls) == 1:
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps({"detail": "WDA MJPEG unavailable"}),
                )
            else:
                route.fulfill(
                    status=200,
                    content_type="image/png",
                    body=_TINY_PNG_BYTES,
                )

        page.route("**/api/devices/mock-ios-01/wda/mjpeg*", _handle_mjpeg)

        _open_ios_live_touch(page, live_server_url)

        # Wait for the 1st 503 failure to surface error state and retry button.
        page.wait_for_selector("#liveTouchStatusPill.is-error", timeout=5_000)
        banner = page.locator("#liveTouchWdaReconnectBanner")
        banner.wait_for(state="visible", timeout=5_000)
        retry_btn = page.locator("#btnLiveTouchWdaStreamRetry")
        assert retry_btn.is_visible()
        assert retry_btn.inner_text().strip() == "再接続"
        assert "再接続中" in (page.locator("#liveTouchStatusPill").inner_text() or "")
        assert "(1/5)" in (banner.inner_text() or "")

        # All 17 sidebar buttons are enabled because WDA status is ready.
        assert page.locator("#liveTouchModal [data-lt-cap]").count() == 17
        assert page.locator("#liveTouchModal [data-lt-cap]:disabled").count() == 0

        # Wait for 1s automatic backoff retry to succeed and clear error state.
        page.wait_for_function(
            "() => !document.getElementById('liveTouchStatusPill')?.classList.contains('is-error')",
            timeout=5_000,
        )
        banner.wait_for(state="hidden", timeout=5_000)
        assert page.locator("#liveTouchStatusPill").inner_text().strip() == "iOS WDA · 393×852"
        assert len(mjpeg_urls) == 2

        ts_values = [int(parse_qs(urlparse(u).query)["t"][0]) for u in mjpeg_urls]
        assert ts_values[1] > ts_values[0]


def test_wda_mjpeg_backoff_exhaustion_and_manual_retry(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Backoff uses [1s,2s,4s,8s,15s], stops after 5 retries, and recovers on manual click."""
    mjpeg_urls: list[str] = []

    with browser_page(1440, 900) as page:
        page.add_init_script(
            """
            (() => {
              const recorded = [];
              window.__recordedWdaBackoffDelays = recorded;
              const origSetTimeout = window.setTimeout.bind(window);
              const backoffSet = new Set([1000, 2000, 4000, 8000, 15000]);
              window.setTimeout = (fn, delay, ...args) => {
                if (backoffSet.has(delay)) {
                  recorded.push(delay);
                  return origSetTimeout(fn, 15, ...args);
                }
                return origSetTimeout(fn, delay, ...args);
              };
            })();
            """
        )

        page.route(
            "**/api/devices/mock-ios-01/wda/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"serial": "mock-ios-01", "ready": True}),
            ),
        )

        def _handle_mjpeg(route: Any) -> None:
            mjpeg_urls.append(route.request.url)
            # Initial attempt + 5 automatic retries all fail; 7th (manual click) succeeds.
            if len(mjpeg_urls) <= 6:
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps({"detail": "WDA MJPEG unavailable"}),
                )
            else:
                route.fulfill(
                    status=200,
                    content_type="image/png",
                    body=_TINY_PNG_BYTES,
                )

        page.route("**/api/devices/mock-ios-01/wda/mjpeg*", _handle_mjpeg)

        _open_ios_live_touch(page, live_server_url)

        # Wait until automatic retries exhaust and error label appears.
        page.wait_for_function(
            "() => {"
            " const pill = document.getElementById('liveTouchStatusPill');"
            " return Boolean(pill && pill.classList.contains('is-error')"
            "  && pill.textContent.includes('映像エラー'));"
            "}",
            timeout=5_000,
        )
        recorded_delays = page.evaluate("() => window.__recordedWdaBackoffDelays")
        assert recorded_delays == [1000, 2000, 4000, 8000, 15000]
        assert len(mjpeg_urls) == 6

        banner = page.locator("#liveTouchWdaReconnectBanner")
        assert banner.is_visible()
        assert "再接続" in (banner.inner_text() or "")

        # Manual retry resets attempts and recovers on the 7th request.
        page.click("#btnLiveTouchWdaStreamRetry")
        page.wait_for_function(
            "() => !document.getElementById('liveTouchStatusPill')?.classList.contains('is-error')",
            timeout=5_000,
        )
        banner.wait_for(state="hidden", timeout=5_000)
        assert page.locator("#liveTouchStatusPill").inner_text().strip() == "iOS WDA · Live Touch"
        assert len(mjpeg_urls) == 7


def test_wda_offline_503_parses_json_detail_sets_error_pill_and_keeps_visual_qa_enabled(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """WDA 503 disables WDA-dependent buttons while keeping visual_qa enabled per capabilities."""
    with browser_page(1440, 900) as page:
        page.route(
            "**/api/devices/mock-ios-01/wda/status",
            lambda route: route.fulfill(
                status=503,
                content_type="application/json",
                body=json.dumps({"detail": "WDA unreachable"}),
            ),
        )

        _open_ios_live_touch(page, live_server_url)

        unavailable = page.locator("#liveTouchWdaUnavailable")
        unavailable.wait_for(state="visible", timeout=5_000)
        unavailable_text = unavailable.inner_text()
        assert "WDA unreachable" in unavailable_text
        assert "./scripts/start_wda.sh" in unavailable_text

        pill = page.locator("#liveTouchStatusPill")
        assert "is-error" in (pill.get_attribute("class") or "").split()
        assert pill.inner_text().strip() == "iOS WDA · 未接続"

        assert page.locator("#liveTouchModal [data-lt-cap]").count() == 17
        assert not page.locator('#liveTouchModal [data-lt-action="visual_qa"]').is_disabled()
        assert page.locator("#liveTouchModal [data-lt-cap]:disabled").count() == 16

        # Closing modal clears .is-error on status pill.
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        assert "is-error" not in (pill.get_attribute("class") or "").split()

    # If dev.capabilities omits visual_qa, visual_qa button falls back to disabled.
    with browser_page(1440, 900) as page:
        def _strip_visual_qa(route: Any) -> None:
            resp = route.fetch()
            devices = json.loads(resp.text())
            for dev in devices:
                if dev.get("serial") == "mock-ios-01":
                    dev["capabilities"] = []
            route.fulfill(
                response=resp,
                body=json.dumps(devices),
                content_type="application/json",
            )

        page.route("**/api/devices", _strip_visual_qa)
        page.route(
            "**/api/devices/mock-ios-01/wda/status",
            lambda route: route.fulfill(
                status=503,
                content_type="application/json",
                body=json.dumps({"detail": "WDA unreachable"}),
            ),
        )

        _open_ios_live_touch(page, live_server_url)
        page.wait_for_selector("#liveTouchWdaUnavailable", state="visible", timeout=5_000)
        assert page.locator('#liveTouchModal [data-lt-action="visual_qa"]').is_disabled()
        assert page.locator("#liveTouchModal [data-lt-cap]:disabled").count() == 17


def test_wda_modal_close_during_backoff_cancels_timers_and_stops_requests(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Closing Live Touch during MJPEG backoff clears timers and stops background requests."""
    mjpeg_urls: list[str] = []

    with browser_page(1440, 900) as page:
        page.route(
            "**/api/devices/mock-ios-01/wda/status",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"serial": "mock-ios-01", "ready": True}),
            ),
        )
        page.route(
            "**/api/devices/mock-ios-01/wda/mjpeg*",
            lambda route: (
                mjpeg_urls.append(route.request.url),
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps({"detail": "WDA MJPEG unavailable"}),
                ),
            ),
        )

        _open_ios_live_touch(page, live_server_url)
        page.wait_for_selector("#liveTouchStatusPill.is-error", timeout=5_000)
        page.wait_for_selector("#liveTouchWdaReconnectBanner", state="visible", timeout=5_000)

        # Close modal immediately while the 1000ms reconnect timer is pending.
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        count_at_close = len(mjpeg_urls)
        assert count_at_close >= 1

        pill_classes = (page.locator("#liveTouchStatusPill").get_attribute("class") or "").split()
        assert "is-error" not in pill_classes

        # Wait past the 1000ms backoff window and verify zero post-close requests fire.
        page.wait_for_timeout(1500)
        assert len(mjpeg_urls) == count_at_close
        pill_classes_after = (
            page.locator("#liveTouchStatusPill").get_attribute("class") or ""
        ).split()
        assert "is-error" not in pill_classes_after
