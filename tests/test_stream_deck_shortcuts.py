"""Playwright regression tests for Stream Deck global shortcuts, Live Touch switching,
and trusted postMessage hotkey bridging.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import dispatch_shortcut as _dispatch_shortcut
from tests.helpers import flush_animation_frames

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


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
        flush_animation_frames(page)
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
        flush_animation_frames(page)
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
        flush_animation_frames(page)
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


def test_ws_cockpit_focus_opens_switches_and_closes_live_touch(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """POST /api/cockpit/focus drives Live Touch, mode, and layout over WS /ws/events."""
    embed_html = (
        "<!doctype html><html><body>mock scrcpy"
        "<script>window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');</script>"
        "</body></html>"
    )

    with browser_page(1440, 900) as page:
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(status=200, content_type="text/html", body=embed_html),
        )
        proxied_sockets: list[Any] = []
        page.route_web_socket(
            "**/ws/events*",
            lambda ws: (ws.connect_to_server(), proxied_sockets.append(ws)),
        )
        with page.expect_websocket(lambda s: "/ws/events" in s.url, timeout=5_000):
            page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        assert len(proxied_sockets) == 1

        token = page.evaluate(
            "() => document.querySelector('meta[name=\"devicelab-token\"]')"
            "?.getAttribute('content') || ''"
        )
        assert token

        def _post_focus(body: dict[str, Any]) -> dict[str, Any]:
            return page.evaluate(
                """async ({ body, token }) => {
                    const res = await fetch('/api/cockpit/focus', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            Authorization: `Bearer ${token}`,
                        },
                        body: JSON.stringify(body),
                    });
                    return { status: res.status, data: await res.json() };
                }""",
                {"body": body, "token": token},
            )

        r1 = _post_focus({"action": "live_touch", "serial": "mock-android-01"})
        assert r1["status"] == 200
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        r2 = _post_focus({"action": "live_touch", "slot": 2})
        assert r2["status"] == 200
        page.wait_for_function(
            "() => (document.getElementById('liveTouchIframe')?.getAttribute('src') || '')"
            ".includes('mock-android-02')",
            timeout=5_000,
        )

        r3 = _post_focus({"action": "close_live_touch"})
        assert r3["status"] == 200
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        r4 = _post_focus({"action": "mode", "mode": "qa", "layout": "grid-2x2"})
        assert r4["status"] == 200
        page.wait_for_function(
            "() => document.body.dataset.cockpitMode === 'qa' && "
            "document.getElementById('gridView')?.getAttribute('data-layout') === 'grid-2x2'",
            timeout=5_000,
        )
        page.unroute_all(behavior="ignoreErrors")


def test_ws_reconnect_delivers_focus_and_overview_clears_qa_pollution(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """/ws/events reconnects after unexpected close and mode=overview clears Web QA overlays."""
    embed_html = (
        "<!doctype html><html><body>mock scrcpy"
        "<script>window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');</script>"
        "</body></html>"
    )
    console_errors: list[str] = []
    page_errors: list[str] = []
    proxied_sockets: list[Any] = []

    with browser_page(1440, 900) as page:
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(status=200, content_type="text/html", body=embed_html),
        )

        def _proxy_ws(ws: Any) -> None:
            ws.connect_to_server()
            proxied_sockets.append(ws)

        page.route_web_socket("**/ws/events*", _proxy_ws)

        with page.expect_websocket(lambda s: "/ws/events" in s.url, timeout=5_000):
            page.goto(fresh_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        assert len(proxied_sockets) == 1

        token = page.evaluate(
            "() => document.querySelector('meta[name=\"devicelab-token\"]')"
            "?.getAttribute('content') || ''"
        )
        assert token

        def _post_focus(body: dict[str, Any]) -> dict[str, Any]:
            return page.evaluate(
                """async ({ body, token }) => {
                    const res = await fetch('/api/cockpit/focus', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            Authorization: `Bearer ${token}`,
                        },
                        body: JSON.stringify(body),
                    });
                    return { status: res.status, data: await res.json() };
                }""",
                {"body": body, "token": token},
            )

        # Simulate an unexpected server-side WS drop and wait deterministically for reconnect
        # plus the post-reconnect refresh triggered by setupWebSocket().
        with (
            page.expect_websocket(lambda s: "/ws/events" in s.url, timeout=5_000),
            page.expect_response(
                lambda r: r.request.method == "GET" and "/api/devices" in r.url,
                timeout=5_000,
            ),
        ):
            proxied_sockets[0].close(code=1011, reason="simulated backend restart")
        assert len(proxied_sockets) == 2

        # Verify POST /api/cockpit/focus works over the replacement WebSocket connection
        r_open = _post_focus({"action": "live_touch", "serial": "mock-android-01"})
        assert r_open["status"] == 200
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        r_close = _post_focus({"action": "close_live_touch"})
        assert r_close["status"] == 200
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        # Enter qa mode, generate Visual QA overlays, switch to Compare view
        r_qa = _post_focus({"action": "mode", "mode": "qa", "layout": "grid-2x2"})
        assert r_qa["status"] == 200
        page.wait_for_function(
            "() => document.body.dataset.cockpitMode === 'qa'",
            timeout=5_000,
        )
        assert page.locator("#urlForm").is_visible()
        assert page.locator("#qaBar").is_visible()
        assert page.locator('[data-view="compare"]').is_visible()

        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        page.click("#btnVisualQa")
        page.wait_for_selector("#gridView .qa-bbox", timeout=10_000)
        assert page.locator("#gridView .qa-bbox").count() > 0

        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareView", state="visible", timeout=5_000)
        assert not page.locator("#gridView").is_visible()

        # Return to Core 1 overview over WS and verify full Web QA cleanup
        r_overview = _post_focus({"action": "mode", "mode": "overview"})
        assert r_overview["status"] == 200
        page.wait_for_function(
            "() => document.body.dataset.cockpitMode === 'overview' && "
            "document.querySelectorAll('#gridView .qa-bbox').length === 0",
            timeout=5_000,
        )
        assert page.locator("#gridView").is_visible()
        assert not page.locator("#urlForm").is_visible()
        assert not page.locator("#qaBar").is_visible()
        assert not page.locator('[data-view="compare"]').is_visible()
        assert not page.locator("#compareView").is_visible()
        assert page.locator("#gridView .qa-bbox").count() == 0
        live_touch_tab = page.locator('[data-tab="live-touch"]')
        assert "is-active" in (live_touch_tab.get_attribute("class") or "")
        assert live_touch_tab.get_attribute("aria-pressed") == "true"

        assert page_errors == []
        assert not any(
            "Content Security Policy" in msg or "Refused to" in msg for msg in console_errors
        ), json.dumps(console_errors)
        page.unroute_all(behavior="ignoreErrors")


def test_ws_close_1008_and_pagehide_cancel_reconnect(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Close code 1008 and pagehide unload must not schedule or keep a reconnect timer."""
    ws_spy_init_script = """
    (() => {
      const OrigWS = window.WebSocket;
      const origSetTimeout = window.setTimeout.bind(window);
      const origClearTimeout = window.clearTimeout.bind(window);
      const activeTimers = new Map();
      const sockets = [];
      let closeEvents = 0;

      window.__wsTestSpy = {
        getSocketCount: () => sockets.length,
        getCloseCount: () => closeEvents,
        getPendingReconnectTimers: () =>
          Array.from(activeTimers.values()).filter((d) => d === 500).length,
      };

      window.setTimeout = (fn, delay, ...args) => {
        const id = origSetTimeout(() => {
          activeTimers.delete(id);
          return typeof fn === 'function' ? fn(...args) : undefined;
        }, delay);
        activeTimers.set(id, delay);
        return id;
      };

      window.clearTimeout = (id) => {
        activeTimers.delete(id);
        return origClearTimeout(id);
      };

      window.WebSocket = function (...args) {
        const ws = new OrigWS(...args);
        sockets.push(ws);
        ws.addEventListener('close', () => {
          closeEvents += 1;
        });
        return ws;
      };
      window.WebSocket.prototype = OrigWS.prototype;
      window.WebSocket.CONNECTING = OrigWS.CONNECTING;
      window.WebSocket.OPEN = OrigWS.OPEN;
      window.WebSocket.CLOSING = OrigWS.CLOSING;
      window.WebSocket.CLOSED = OrigWS.CLOSED;
    })();
    """

    # 1. Close code 1008 (invalid/expired token) schedules no reconnect timer
    with browser_page(1440, 900) as page:
        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        intercepted_1008: list[Any] = []
        page.route_web_socket("**/ws/events*", lambda ws: intercepted_1008.append(ws))
        page.add_init_script(ws_spy_init_script)

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_function("() => window.__wsTestSpy.getSocketCount() === 1", timeout=5_000)
        assert len(intercepted_1008) == 1

        intercepted_1008[0].close(code=1008, reason="invalid token")
        page.wait_for_function("() => window.__wsTestSpy.getCloseCount() === 1", timeout=5_000)
        assert page.evaluate("() => window.__wsTestSpy.getPendingReconnectTimers()") == 0
        assert page.evaluate("() => window.__wsTestSpy.getSocketCount()") == 1
        assert page_errors == []
        assert not any(
            "Content Security Policy" in msg or "Refused to" in msg for msg in console_errors
        ), json.dumps(console_errors)
        page.unroute_all(behavior="ignoreErrors")

    # 2. pagehide cancels a pending reconnect timer scheduled after a transient close
    with browser_page(1440, 900) as page:
        console_errors = []
        page_errors = []
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        intercepted_unload: list[Any] = []
        page.route_web_socket("**/ws/events*", lambda ws: intercepted_unload.append(ws))
        page.add_init_script(ws_spy_init_script)

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_function("() => window.__wsTestSpy.getSocketCount() === 1", timeout=5_000)
        assert len(intercepted_unload) == 1

        intercepted_unload[0].close(code=1011, reason="transient drop")
        page.wait_for_function(
            "() => window.__wsTestSpy.getCloseCount() === 1 && "
            "window.__wsTestSpy.getPendingReconnectTimers() === 1",
            timeout=5_000,
        )
        page.evaluate("() => window.dispatchEvent(new Event('pagehide'))")
        assert page.evaluate("() => window.__wsTestSpy.getPendingReconnectTimers()") == 0
        assert page.evaluate("() => window.__wsTestSpy.getSocketCount()") == 1
        assert page_errors == []
        assert not any(
            "Content Security Policy" in msg or "Refused to" in msg for msg in console_errors
        ), json.dumps(console_errors)
        page.unroute_all(behavior="ignoreErrors")


def test_url_deep_link_focus_opens_live_touch_once(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """/?focus=<serial>&live_touch=1 and /?slot=1 open Live Touch once on initial load."""
    embed_html = (
        "<!doctype html><html><body>mock scrcpy"
        "<script>window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');</script>"
        "</body></html>"
    )

    with browser_page(1440, 900) as page:
        page.clock.install()
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(status=200, content_type="text/html", body=embed_html),
        )

        page.goto(
            f"{live_server_url}/?focus=mock-android-02&live_touch=1",
            wait_until="networkidle",
        )
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)
        assert "mock-android-02" in (page.get_attribute("#liveTouchIframe", "src") or "")

        # Closing modal must NOT re-open on subsequent Live Monitor ticks
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        page.clock.run_for(2_000)
        assert not page.locator("#liveTouchModal[open]").is_visible()

        # Deep-link via 1-indexed ?slot=1
        page.goto(f"{live_server_url}/?slot=1", wait_until="networkidle")
        page.wait_for_selector("#liveTouchModal[open]", timeout=10_000)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        # Edge cases on WS cockpit_focus handler via Playwright route_web_socket:
        # 1. Explicit stale serial with valid slot must NOT silently fall back to slot 1
        # 2. Boolean slot or unknown action must NOT open modal
        intercepted_ws: list[Any] = []
        page.route_web_socket("**/ws/events*", lambda ws: intercepted_ws.append(ws))

        # ?mode=QA normalizes case; ?focus=<serial>&live_touch=0 selects without opening modal
        page.goto(
            f"{live_server_url}/?mode=QA&focus=mock-android-02&live_touch=0",
            wait_until="networkidle",
        )
        page.wait_for_selector(
            '.device-card[data-serial="mock-android-02"].is-selected', timeout=5_000
        )
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "qa"
        assert not page.locator("#liveTouchModal[open]").is_visible()
        assert len(intercepted_ws) >= 1

        ws_route = intercepted_ws[-1]
        for payload in (
            {"action": "live_touch", "serial": "stale-device-99", "slot": 1},
            {"action": "live_touch", "slot": True},
            {"action": "unknown_action", "serial": "mock-android-01"},
        ):
            ws_route.send(json.dumps({"type": "cockpit_focus", "payload": payload}))
        page.clock.run_for(200)
        assert not page.locator("#liveTouchModal[open]").is_visible()
        page.unroute_all(behavior="ignoreErrors")


def test_stream_deck_shortcuts_blocked_by_modals_popovers_and_inputs(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Global Stream Deck shortcuts are ignored while dialogs, popovers, or inputs are active."""
    embed_html = (
        "<!doctype html><html><body>mock scrcpy"
        "<script>window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');</script>"
        "</body></html>"
    )
    console_errors: list[str] = []
    page_errors: list[str] = []

    with browser_page(1440, 900) as page:
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(status=200, content_type="text/html", body=embed_html),
        )

        page.goto(fresh_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        # 1. Switch to qa mode, open #auditModal: KeyO and Digit1 must be blocked
        _dispatch_shortcut(page, "KeyQ")
        page.wait_for_function(
            "() => document.body.dataset.cockpitMode === 'qa'",
            timeout=5_000,
        )
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)

        page.keyboard.press("Control+Alt+Shift+KeyO")
        page.keyboard.press("Control+Alt+Shift+Digit1")
        flush_animation_frames(page)
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "qa"
        assert page.evaluate("() => Boolean(document.getElementById('auditModal')?.open)")
        assert not page.evaluate("() => Boolean(document.getElementById('liveTouchModal')?.open)")

        page.keyboard.press("Escape")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

        # 2. Focus #targetUrlInput in qa mode: KeyD must be blocked
        page.locator("#targetUrlInput").focus()
        page.wait_for_function(
            "() => document.activeElement?.id === 'targetUrlInput'",
            timeout=5_000,
        )
        page.keyboard.press("Control+Alt+Shift+KeyD")
        flush_animation_frames(page)
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "qa"

        # Blur input and return to overview mode
        page.evaluate("() => document.activeElement?.blur?.()")
        _dispatch_shortcut(page, "KeyO")
        page.wait_for_function(
            "() => document.body.dataset.cockpitMode === 'overview'",
            timeout=5_000,
        )

        # 3. Open #notifyModal and focus #notifyQueryInput: KeyD and Digit1 must be blocked
        page.click("#btnOpenNotifications")
        page.wait_for_selector("#notifyModal[open]", timeout=5_000)
        page.locator("#notifyQueryInput").focus()
        page.wait_for_function(
            "() => document.activeElement?.id === 'notifyQueryInput'",
            timeout=5_000,
        )

        page.keyboard.press("Control+Alt+Shift+KeyD")
        page.keyboard.press("Control+Alt+Shift+Digit1")
        flush_animation_frames(page)
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "overview"
        assert page.evaluate("() => Boolean(document.getElementById('notifyModal')?.open)")
        assert not page.evaluate("() => Boolean(document.getElementById('liveTouchModal')?.open)")

        page.keyboard.press("Escape")
        page.wait_for_selector("#notifyModal", state="hidden", timeout=5_000)

        # 4. Open #liveTouchModal and #liveTouchTextPopover: KeyQ and Digit0 must be blocked
        _dispatch_shortcut(page, "Digit1")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        page.click('[data-lt-popover="text"]')
        page.wait_for_selector("#liveTouchTextPopover", state="visible", timeout=5_000)
        page.wait_for_function(
            "() => document.activeElement?.id === 'liveTouchTextInput'",
            timeout=5_000,
        )

        page.keyboard.press("Control+Alt+Shift+KeyQ")
        page.keyboard.press("Control+Alt+Shift+Digit0")
        flush_animation_frames(page)
        assert page.evaluate("() => document.body.dataset.cockpitMode") == "overview"
        assert page.evaluate("() => Boolean(document.getElementById('liveTouchModal')?.open)")
        assert page.locator("#liveTouchTextPopover").is_visible()

        assert page_errors == []
        assert not any(
            "Content Security Policy" in msg or "Refused to" in msg for msg in console_errors
        ), json.dumps(console_errors)


def test_stream_deck_postmessage_blocked_by_popover_and_modal_then_recovers(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Trusted devicelab:hotkey postMessage is ignored during popover/modal and works after."""
    embed_html = (
        "<!doctype html><html><body>mock scrcpy"
        "<script>window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');</script>"
        "</body></html>"
    )
    console_errors: list[str] = []
    page_errors: list[str] = []

    with browser_page(1440, 900) as page:
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(status=200, content_type="text/html", body=embed_html),
        )

        page.goto(fresh_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        _dispatch_shortcut(page, "Digit1")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        iframe_handle = page.locator("#liveTouchIframe").element_handle()
        assert iframe_handle is not None
        iframe_frame = iframe_handle.content_frame()
        assert iframe_frame is not None
        iframe_frame.wait_for_load_state("domcontentloaded")

        def _send_iframe_digit2() -> None:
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

        # 1. Blocked while #liveTouchTextPopover is open
        page.click('[data-lt-popover="text"]')
        page.wait_for_selector("#liveTouchTextPopover", state="visible", timeout=5_000)
        _send_iframe_digit2()
        flush_animation_frames(page)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        # Close popover via Escape
        page.keyboard.press("Escape")
        page.wait_for_selector("#liveTouchTextPopover", state="hidden", timeout=5_000)

        # 2. Blocked while #notifyModal is open over #liveTouchModal
        page.click('[data-lt-popover="shortcuts"]')
        page.wait_for_selector("#btnLiveTouchOpenNotifications", state="visible", timeout=5_000)
        page.click("#btnLiveTouchOpenNotifications")
        page.wait_for_selector("#notifyModal[open]", timeout=5_000)
        _send_iframe_digit2()
        flush_animation_frames(page)
        assert "mock-android-01" in (page.get_attribute("#liveTouchIframe", "src") or "")

        # Close #notifyModal -> Live Touch is unobstructed again
        page.keyboard.press("Escape")
        page.wait_for_selector("#notifyModal", state="hidden", timeout=5_000)
        page.evaluate("() => document.activeElement?.blur?.()")

        # 3. Unobstructed trusted postMessage switches to mock-android-02
        _send_iframe_digit2()
        page.wait_for_function(
            "() => (document.getElementById('liveTouchIframe')?.getAttribute('src') || '')"
            ".includes('mock-android-02')",
            timeout=5_000,
        )

        assert page_errors == []
        assert not any(
            "Content Security Policy" in msg or "Refused to" in msg for msg in console_errors
        ), json.dumps(console_errors)

