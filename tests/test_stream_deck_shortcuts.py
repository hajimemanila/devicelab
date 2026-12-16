"""Playwright regression tests for Stream Deck global shortcuts, Live Touch switching,
and trusted postMessage hotkey bridging.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _dispatch_shortcut(page: Any, code: str, *, is_composing: bool = False) -> None:
    page.evaluate(
        """({ code, isComposing }) => {
            const ev = new KeyboardEvent('keydown', {
                code,
                key: code,
                ctrlKey: true,
                altKey: true,
                shiftKey: true,
                metaKey: false,
                bubbles: true,
                cancelable: true,
                isComposing,
            });
            document.dispatchEvent(ev);
        }""",
        {"code": code, "isComposing": is_composing},
    )


def test_stream_deck_live_touch_switch_close_and_no_redundant_reload(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Digit1->Digit2 switches directly without Grid polling; repeat is no-op; Digit0 closes."""
    embed_requests: list[str] = []
    screenshot_requests_while_open: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    embed_html = (
        "<!doctype html><html><body>mock scrcpy"
        "<script>window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');</script>"
        "</body></html>"
    )

    with browser_page(1440, 900) as page:
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        def _track_embed(route: Any) -> None:
            embed_requests.append(route.request.url)
            route.fulfill(status=200, content_type="text/html", body=embed_html)

        page.route("**/embed.html*", _track_embed)
        page.route(
            "**/api/devices/*/screenshot*",
            lambda route: (
                screenshot_requests_while_open.append(route.request.url)
                if page.evaluate("() => Boolean(document.getElementById('liveTouchModal')?.open)")
                else None,
                route.continue_(),
            ),
        )

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        # 1. Digit1 opens 1st device (mock-android-01)
        _dispatch_shortcut(page, "Digit1")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")
        assert len(embed_requests) == 1

        # Out-of-range Digit9 is a safe no-op
        _dispatch_shortcut(page, "Digit9")
        page.wait_for_timeout(80)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")
        assert len(embed_requests) == 1

        # 2. Digit2 switches directly to 2nd device (mock-android-02) without resuming Grid polling
        screenshot_requests_while_open.clear()
        _dispatch_shortcut(page, "Digit2")
        page.wait_for_function(
            "() => (document.getElementById('liveTouchIframe')?.getAttribute('src') || '')"
            ".includes('mock-android-02')",
            timeout=5_000,
        )
        assert len(embed_requests) == 2
        assert screenshot_requests_while_open == []

        # 3. Repeating Digit2 on the same device does NOT trigger a redundant reload
        _dispatch_shortcut(page, "Digit2")
        page.wait_for_timeout(120)
        assert len(embed_requests) == 2
        assert "mock-android-02" in (page.get_attribute("#liveTouchIframe", "src") or "")

        # 4. Digit0 closes Live Touch modal and resumes Grid polling
        with page.expect_response(
            lambda r: r.request.method == "GET" and "/api/devices" in r.url,
            timeout=5_000,
        ):
            _dispatch_shortcut(page, "Digit0")
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        assert page_errors == []
        assert not any("Content Security Policy" in msg for msg in console_errors), console_errors


def test_stream_deck_layout_cycle_direct_keys_and_view_toggle(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """KeyL cycles layouts; KeyF/KeyG/KeyR set specific layouts; KeyM toggles Grid/Compare."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        # Default layout is fit-all -> KeyL cycles fit-all -> grid-2x2 -> row-scroll -> fit-all
        assert page.get_attribute("#gridView", "data-layout") == "fit-all"
        _dispatch_shortcut(page, "KeyL")
        assert page.get_attribute("#gridView", "data-layout") == "grid-2x2"
        _dispatch_shortcut(page, "KeyL")
        assert page.get_attribute("#gridView", "data-layout") == "row-scroll"
        _dispatch_shortcut(page, "KeyL")
        assert page.get_attribute("#gridView", "data-layout") == "fit-all"

        # Direct layout shortcuts
        _dispatch_shortcut(page, "KeyG")
        assert page.get_attribute("#gridView", "data-layout") == "grid-2x2"
        _dispatch_shortcut(page, "KeyR")
        assert page.get_attribute("#gridView", "data-layout") == "row-scroll"
        _dispatch_shortcut(page, "KeyF")
        assert page.get_attribute("#gridView", "data-layout") == "fit-all"

        # Composing events must be suppressed
        _dispatch_shortcut(page, "KeyG", is_composing=True)
        assert page.get_attribute("#gridView", "data-layout") == "fit-all"

        # KeyM toggles Grid <-> Compare
        assert page.locator("#gridView").is_visible()
        _dispatch_shortcut(page, "KeyM")
        assert page.locator("#compareView").is_visible()
        assert not page.locator("#gridView").is_visible()
        _dispatch_shortcut(page, "KeyM")
        assert page.locator("#gridView").is_visible()


def test_stream_deck_postmessage_bridge_origin_validation(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Trusted embed iframe postMessage switches devices; untrusted origins are ignored."""
    embed_html = (
        "<!doctype html><html><body>mock scrcpy"
        "<script>window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');</script>"
        "</body></html>"
    )
    console_errors: list[str] = []

    with browser_page(1440, 900) as page:
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(status=200, content_type="text/html", body=embed_html),
        )
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        # Open 1st device
        _dispatch_shortcut(page, "Digit1")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        # Untrusted origin with matching source must be ignored
        page.evaluate(
            """() => {
                const iframe = document.getElementById('liveTouchIframe');
                window.dispatchEvent(new MessageEvent('message', {
                    origin: 'https://evil.example',
                    source: iframe.contentWindow,
                    data: {
                        type: 'devicelab:hotkey',
                        code: 'Digit2',
                        ctrlKey: true,
                        altKey: true,
                        shiftKey: true,
                        metaKey: false,
                    },
                }));
            }"""
        )
        page.wait_for_timeout(100)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        # Trusted iframe origin switches to 2nd device (mock-android-02)
        iframe_frame = page.locator("#liveTouchIframe").element_handle().content_frame()
        assert iframe_frame is not None
        iframe_frame.wait_for_load_state("domcontentloaded")
        iframe_frame.evaluate(
            """() => {
                window.parent.postMessage({
                    type: 'devicelab:hotkey',
                    code: 'Digit2',
                    ctrlKey: true,
                    altKey: true,
                    shiftKey: true,
                    metaKey: false,
                }, '*');
            }"""
        )
        page.wait_for_function(
            "() => (document.getElementById('liveTouchIframe')?.getAttribute('src') || '')"
            ".includes('mock-android-02')",
            timeout=5_000,
        )

        # Verify zero CSP errors
        assert not any(
            "Content Security Policy" in msg or "Refused to" in msg
            for msg in console_errors
        ), json.dumps(console_errors)
