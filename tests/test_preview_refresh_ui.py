"""Playwright tests for single-device on-demand preview refresh (Batch A-3)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def test_preview_refresh_busts_cache_revokes_blob_and_isolates_serial(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#btnRefreshTouchShot refreshes only target serial with fresh=1&t= and revokes old Blob."""
    with browser_page(1440, 900) as page:
        screenshot_requests: list[tuple[str, str, str | None]] = []

        def _on_request(req: object) -> None:
            url = getattr(req, "url", "")
            if "/api/devices/" in url and "/screenshot" in url:
                parts = urlsplit(url)
                serial = parts.path.split("/api/devices/")[1].split("/screenshot")[0]
                headers = getattr(req, "headers", {}) or {}
                screenshot_requests.append((serial, parts.query, headers.get("if-none-match")))

        page.on("request", _on_request)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.evaluate(
            """() => {
              window.__revokedBlobUrls = [];
              const origRevoke = URL.revokeObjectURL.bind(URL);
              URL.revokeObjectURL = (url) => {
                window.__revokedBlobUrls.push(String(url));
                return origRevoke(url);
              };
            }"""
        )

        # Ensure initial preview frame is loaded in the inspector Live Touch tab.
        page.click('.device-card[data-serial="mock-android-01"]')
        page.wait_for_selector("#btnRefreshTouchShot", timeout=5_000)
        page.wait_for_function(
            """() => {
              const img = document.getElementById('touchStageImg');
              const cardImg = document.querySelector(
                '.device-card[data-serial="mock-android-01"] img[data-preview-serial]'
              );
              return img?.src?.startsWith('blob:') && cardImg?.src === img.src;
            }""",
            timeout=10_000,
        )

        prev_url = page.evaluate("() => document.getElementById('touchStageImg').src")
        screenshot_requests.clear()

        with page.expect_response(
            lambda r: r.request.method == "GET"
            and "/api/devices/mock-android-01/screenshot" in r.url
        ) as resp_info:
            page.click("#btnRefreshTouchShot")

        resp = resp_info.value
        assert resp.status == 200
        query = parse_qs(urlsplit(resp.url).query)
        assert query.get("fresh") == ["1"]
        assert "t" in query and query["t"][0].isdigit()
        assert resp.request.headers.get("if-none-match") is None

        # Wait until new Blob URL replaces old URL in both Inspector & Grid card,
        # button re-enables, and previous Blob URL is revoked.
        page.wait_for_function(
            """(oldUrl) => {
              const img = document.getElementById('touchStageImg');
              const cardImg = document.querySelector(
                '.device-card[data-serial="mock-android-01"] img[data-preview-serial]'
              );
              const btn = document.getElementById('btnRefreshTouchShot');
              return img?.src?.startsWith('blob:') &&
                img.src !== oldUrl &&
                cardImg?.src === img.src &&
                btn && !btn.disabled && !btn.hasAttribute('aria-busy') &&
                window.__revokedBlobUrls.includes(oldUrl);
            }""",
            arg=prev_url,
            timeout=10_000,
        )

        # Strict isolation: no other device received a screenshot burst.
        assert [s for s, _, _ in screenshot_requests] == ["mock-android-01"]
