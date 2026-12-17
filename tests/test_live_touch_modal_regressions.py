"""Playwright regression tests for Live Touch modal toasts, Safari dismiss,
scrcpy fallback, postMessage origin validation, and iOS copy/notices.
"""

from __future__ import annotations

import base64
import contextlib
import json
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]

_TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _route_mock_embed(page: Any, html: str | None = None) -> None:
    body = html or "<!doctype html><html><body>mock scrcpy embed</body></html>"
    page.route(
        "**/embed.html*",
        lambda route: route.fulfill(
            status=200,
            content_type="text/html",
            body=body,
        ),
    )


def _route_ios_wda_ready(
    page: Any,
    serial: str = "mock-ios-01",
    *,
    width: int = 393,
    height: int = 852,
) -> None:
    page.route(
        f"**/api/devices/{serial}/wda/status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "serial": serial,
                    "ready": True,
                    "windowSize": {"width": width, "height": height},
                }
            ),
        ),
    )
    page.route(
        f"**/api/devices/{serial}/wda/mjpeg*",
        lambda route: route.fulfill(
            status=200,
            content_type="image/png",
            body=_TINY_PNG_BYTES,
        ),
    )


def test_live_touch_toast_stack_anchored_inside_modal_clear_of_toolbar(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """#liveTouchToastStack uses absolute modal positioning clear of header and right toolbar."""
    with browser_page(1440, 900) as page:
        _route_mock_embed(page)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        styles = page.evaluate(
            """() => {
              const modalStack = document.getElementById('liveTouchToastStack');
              const globalStack = document.getElementById('toastStack');
              const ms = getComputedStyle(modalStack);
              const gs = getComputedStyle(globalStack);
              return {
                modal: {
                  position: ms.position,
                  top: ms.top,
                  right: ms.right,
                  zIndex: ms.zIndex,
                },
                global: {
                  position: gs.position,
                  zIndex: gs.zIndex,
                },
              };
            }"""
        )
        assert styles["modal"] == {
            "position": "absolute",
            "top": "56px",
            "right": "68px",
            "zIndex": "25",
        }, styles
        assert styles["global"]["position"] == "fixed", styles
        assert styles["global"]["zIndex"] == "50", styles

        # Trigger a modal toast via text send and verify it stays inside modal & left of toolbar.
        page.click('#liveTouchModal [data-lt-popover="text"]')
        page.fill("#liveTouchTextInput", "hello")
        with page.expect_response("**/api/devices/mock-android-01/input-text"):
            page.click("#btnLiveTouchSendText")
        page.wait_for_selector("#liveTouchToastStack .toast", timeout=5_000)

        geometry = page.evaluate(
            """() => {
              const modal = document.getElementById('liveTouchModal').getBoundingClientRect();
              const header = document.querySelector('.live-touch-modal__header')
                .getBoundingClientRect();
              const toolbar = document.getElementById('liveTouchToolbar').getBoundingClientRect();
              const toast = document.querySelector('#liveTouchToastStack .toast')
                .getBoundingClientRect();
              return { modal, header, toolbar, toast };
            }"""
        )
        assert geometry["toast"]["top"] >= geometry["header"]["bottom"] - 1, geometry
        assert geometry["toast"]["right"] <= geometry["toolbar"]["left"] + 1, geometry
        assert geometry["toast"]["left"] >= geometry["modal"]["left"], geometry


def test_live_touch_safari_closedby_fallback_dismiss_resets_state_and_resumes_polling(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Without closedBy (Safari), clicking outside #liveTouchModal closes it and resumes polling."""
    with browser_page(1440, 900) as page:
        page.add_init_script("delete HTMLDialogElement.prototype.closedBy;")
        _route_mock_embed(page)

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        # Open Live Touch modal while Live Monitor is active.
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        # Clicking inside the modal does not dismiss it.
        inside_box = page.locator("#liveTouchModal").bounding_box()
        assert inside_box is not None
        page.evaluate(
            """({ x, y }) => {
              const dialog = document.getElementById('liveTouchModal');
              dialog.dispatchEvent(new PointerEvent('pointerdown', {
                bubbles: true, clientX: x, clientY: y,
              }));
              dialog.dispatchEvent(new PointerEvent('pointerup', {
                bubbles: true, clientX: x, clientY: y,
              }));
            }""",
            {"x": inside_box["x"] + 20, "y": inside_box["y"] + 20},
        )
        assert page.evaluate("() => Boolean(document.getElementById('liveTouchModal')?.open)")

        # Clicking outside the modal (backdrop) triggers closeLiveTouchModal() and resumes polling.
        with page.expect_response(
            lambda r: r.request.method == "GET" and "/api/devices" in r.url,
            timeout=5_000,
        ):
            page.evaluate(
                """() => {
                  const dialog = document.getElementById('liveTouchModal');
                  dialog.dispatchEvent(new PointerEvent('pointerdown', {
                    bubbles: true, clientX: 4, clientY: 4,
                  }));
                  dialog.dispatchEvent(new PointerEvent('pointerup', {
                    bubbles: true, clientX: 4, clientY: 4,
                  }));
                }"""
            )
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        assert page.get_attribute("#liveTouchModal", "data-orientation") is None
        assert (page.get_attribute("#liveTouchIframe", "src") or "").startswith("about:blank")


def test_android_scrcpy_embed_timeout_fallback_retry_and_cleanup(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Android scrcpy embed shows loading overlay, times out to retry card, and cleans up."""
    attempt = {"count": 0}
    pending_routes: list[Any] = []

    with browser_page(1440, 900) as page:
        page.add_init_script(
            """
            (() => {
              window.__recordedEmbedTimeouts = [];
              const origSetTimeout = window.setTimeout.bind(window);
              window.setTimeout = (fn, delay, ...args) => {
                if (delay === 10000) {
                  window.__recordedEmbedTimeouts.push(delay);
                  return origSetTimeout(fn, 120, ...args);
                }
                return origSetTimeout(fn, delay, ...args);
              };
            })();
            """
        )

        def _handle_embed(route: Any) -> None:
            attempt["count"] += 1
            if attempt["count"] in (1, 3, 4):
                # Hold request open to trigger loading + timeout (or close/toggle cleanup).
                pending_routes.append(route)
            else:
                route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=(
                        "<!doctype html><html><body>recovered scrcpy"
                        "<script>"
                        "window.parent.postMessage({type:'ws-scrcpy-web:theme-ready'},'*');"
                        "</script></body></html>"
                    ),
                )

        page.route("**/embed.html*", _handle_embed)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. Initial open hangs -> loading overlay -> 10s timeout -> error fallback card.
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        page.wait_for_selector("#liveTouchStatusPill.is-error", timeout=5_000)
        assert page.locator("#liveTouchStatusPill").inner_text().strip() == (
            "ws-scrcpy-web · 接続失敗"
        )
        overlay = page.locator("#liveTouchEmbedOverlay.is-error")
        overlay.wait_for(state="visible", timeout=5_000)
        assert "ws-scrcpy-web に接続できません" in overlay.inner_text()
        assert page.locator("#btnLiveTouchEmbedRetry").is_visible()
        assert page.evaluate("() => window.__recordedEmbedTimeouts") == [10000]

        # 2. Clicking retry reloads embed and clears error state on load.
        page.click("#btnLiveTouchEmbedRetry")
        page.wait_for_function(
            "() => !document.getElementById('liveTouchEmbedOverlay')"
            " && !document.getElementById('liveTouchStatusPill')?.classList.contains('is-error')",
            timeout=5_000,
        )
        assert "127.0.0.1:8450" in (page.locator("#liveTouchStatusPill").inner_text() or "")

        # 3. Closing modal while a new embed load is pending cancels timer & cleans overlay.
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchEmbedOverlay.is-loading", timeout=5_000)
        assert (
            page.evaluate(
                "() => getComputedStyle(document.getElementById('liveTouchEmbedOverlay'))"
                ".pointerEvents"
            )
            == "none"
        )
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        page.wait_for_timeout(220)
        assert page.locator("#liveTouchEmbedOverlay").count() == 0
        assert (
            "is-error"
            not in (page.locator("#liveTouchStatusPill").get_attribute("class") or "").split()
        )

        # 4. Toggling native bar cancels stale timer from previous load attempt.
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchEmbedOverlay.is-loading", timeout=5_000)
        # Attempt 4 hangs; clicking native bar starts attempt 5 which succeeds immediately.
        page.click("#btnLiveTouchNativeBar")
        page.wait_for_function(
            "() => !document.getElementById('liveTouchEmbedOverlay')",
            timeout=5_000,
        )
        page.wait_for_timeout(200)
        assert page.locator("#liveTouchEmbedOverlay").count() == 0
        assert (
            "is-error"
            not in (page.locator("#liveTouchStatusPill").get_attribute("class") or "").split()
        )

        # Abort any still-pending mocked routes cleanly before closing page.
        for route in pending_routes:
            with contextlib.suppress(Exception):
                route.abort()


def test_live_touch_postmessage_origin_validation_and_malformed_embed_url(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Rejects untrusted postMessage origins and fails closed on malformed embed URLs."""
    embed_html = """<!doctype html>
<html>
  <body>
    <script>
      window.__receivedThemeMessages = [];
      window.addEventListener('message', (event) => {
        if (event.data && event.data.type === 'ws-scrcpy-web:theme') {
          window.__receivedThemeMessages.push(event.data);
        }
      });
    </script>
    mock scrcpy
  </body>
</html>"""

    with browser_page(1440, 900) as page:
        _route_mock_embed(page, embed_html)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        # Wait for iframe document load (loading overlay must stay visible until trusted message).
        iframe_frame = page.locator("#liveTouchIframe").element_handle().content_frame()
        assert iframe_frame is not None
        iframe_frame.wait_for_load_state("domcontentloaded")
        assert page.locator("#liveTouchEmbedOverlay.is-loading").is_visible()

        # Synthetic events with right source but untrusted origin must be ignored.
        page.evaluate(
            """() => {
              const iframe = document.getElementById('liveTouchIframe');
              window.dispatchEvent(new MessageEvent('message', {
                origin: 'https://untrusted.example',
                source: iframe.contentWindow,
                data: { type: 'ws-scrcpy-web:theme-ready' },
              }));
              window.dispatchEvent(new MessageEvent('message', {
                origin: 'https://untrusted.example',
                source: iframe.contentWindow,
                data: { type: 'devicelab:scrcpy-dimensions', width: 1920, height: 1080 },
              }));
            }"""
        )
        page.wait_for_timeout(80)
        assert page.locator("#liveTouchEmbedOverlay.is-loading").is_visible()
        assert iframe_frame.evaluate("() => window.__receivedThemeMessages") == []
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "portrait"

        # Real message from trusted embed origin clears loading overlay and receives theme reply.
        iframe_frame.evaluate(
            "() => window.parent.postMessage({ type: 'ws-scrcpy-web:theme-ready' }, '*')"
        )
        page.wait_for_function(
            "() => !document.getElementById('liveTouchEmbedOverlay')",
            timeout=5_000,
        )
        iframe_frame.wait_for_function(
            "() => window.__receivedThemeMessages.length === 1",
            timeout=5_000,
        )
        assert iframe_frame.evaluate("() => window.__receivedThemeMessages") == [
            {"type": "ws-scrcpy-web:theme", "theme": "dark"}
        ]

    # Malformed scrcpy_embed_base_url fails closed without throwing uncaught errors.
    with browser_page(1440, 900) as page:
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.route(
            "**/api/health",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "ok",
                        "driver": "mock",
                        "scrcpy_embed_base_url": "http://[::1",
                    }
                ),
            ),
        )
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        page.evaluate(
            """() => {
              const iframe = document.getElementById('liveTouchIframe');
              window.dispatchEvent(new MessageEvent('message', {
                origin: 'http://[::1',
                source: iframe.contentWindow,
                data: { type: 'devicelab:scrcpy-dimensions', width: 1920, height: 1080 },
              }));
            }"""
        )
        page.wait_for_timeout(80)
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "portrait"
        assert page_errors == []


def test_ios_https_notice_suppressed_and_popover_copy_adapted(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """iOS hides #liveTouchHttpsNotice on HTTP hosts and shows iOS-specific popover copy."""
    parsed = urlsplit(live_server_url)
    fake_origin = f"http://devicelab.local:{parsed.port}"

    with browser_page(1440, 900) as page:
        _route_mock_embed(page)
        _route_ios_wda_ready(page)

        def _proxy_fake_origin(route: Any) -> None:
            rel = route.request.url.removeprefix(fake_origin)
            target_url = f"{live_server_url}{rel}"
            resp = route.fetch(url=target_url)
            route.fulfill(response=resp)

        page.route(f"{fake_origin}/**", _proxy_fake_origin)
        page.goto(f"{fake_origin}/", wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-ios-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. On non-secure HTTP host, Android shows HTTPS notice and Android popover copy.
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.locator("#liveTouchHttpsNotice").is_visible()

        page.click('#liveTouchModal [data-lt-popover="shortcuts"]')
        assert (
            page.locator('#liveTouchShortcutsPopover [data-lt-action="open_url"]')
            .inner_text()
            .strip()
            == "対象 URL を Chrome で開く"
        )
        assert (
            page.locator('#liveTouchShortcutsPopover [data-lt-action="open_settings"]')
            .inner_text()
            .strip()
            == "Android 設定を開く"
        )
        page.click('#liveTouchModal [data-lt-popover="hotkeys"]')
        assert page.locator('#liveTouchHotkeysPopover [data-lt-platform="android"]').is_visible()

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        # 2. On iOS, HTTPS notice is hidden, shortcut labels switch to iOS, Android hotkey hides.
        page.click('.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.locator("#liveTouchHttpsNotice").is_hidden()

        page.click('#liveTouchModal [data-lt-popover="shortcuts"]')
        assert (
            page.locator('#liveTouchShortcutsPopover [data-lt-action="open_url"]')
            .inner_text()
            .strip()
            == "対象 URL を Safari で開く"
        )
        assert (
            page.locator('#liveTouchShortcutsPopover [data-lt-action="open_settings"]')
            .inner_text()
            .strip()
            == "iOS 設定を開く"
        )
        page.click('#liveTouchModal [data-lt-popover="hotkeys"]')
        assert page.locator('#liveTouchHotkeysPopover [data-lt-platform="android"]').is_hidden()

        # 3. Switching back to Android restores Chrome / Android labels and hotkey row.
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        page.click('#liveTouchModal [data-lt-popover="shortcuts"]')
        assert (
            page.locator('#liveTouchShortcutsPopover [data-lt-action="open_url"]')
            .inner_text()
            .strip()
            == "対象 URL を Chrome で開く"
        )
        assert (
            page.locator('#liveTouchShortcutsPopover [data-lt-action="open_settings"]')
            .inner_text()
            .strip()
            == "Android 設定を開く"
        )
        page.click('#liveTouchModal [data-lt-popover="hotkeys"]')
        assert page.locator('#liveTouchHotkeysPopover [data-lt-platform="android"]').is_visible()


def test_android_scrcpy_iframe_load_without_trusted_message_times_out_to_fallback(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """iframe.load on an error page (no trusted postMessage) still triggers fallback timeout."""
    attempt = {"count": 0}

    with browser_page(1440, 900) as page:
        page.add_init_script(
            """
            (() => {
              const origSetTimeout = window.setTimeout.bind(window);
              window.setTimeout = (fn, delay, ...args) => {
                if (delay === 10000) {
                  return origSetTimeout(fn, 140, ...args);
                }
                return origSetTimeout(fn, delay, ...args);
              };
            })();
            """
        )

        def _handle_embed(route: Any) -> None:
            attempt["count"] += 1
            if attempt["count"] == 1:
                # Simulate browser error page (connection refused / TLS error) firing iframe.load
                # without ever posting a trusted ws-scrcpy-web / devicelab message.
                route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<!doctype html><html><body>ERR_CONNECTION_REFUSED</body></html>",
                )
            else:
                route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=(
                        "<!doctype html><html><body>ok"
                        "<script>"
                        "window.addEventListener('message', (ev) => {"
                        "  if (ev.data && ev.data.type === 'devicelab:request-dimensions') {"
                        "    window.parent.postMessage({"
                        "      type: 'devicelab:scrcpy-dimensions', width: 412, height: 915"
                        "    }, '*');"
                        "  }"
                        "});"
                        "</script></body></html>"
                    ),
                )

        page.route("**/embed.html*", _handle_embed)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")

        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        # Even after iframe.load completes, loading overlay remains and transitions to fallback.
        iframe_frame = page.locator("#liveTouchIframe").element_handle().content_frame()
        assert iframe_frame is not None
        iframe_frame.wait_for_load_state("domcontentloaded")
        overlay_err = page.locator("#liveTouchEmbedOverlay.is-error")
        overlay_err.wait_for(state="visible", timeout=5_000)
        assert "ws-scrcpy-web に接続できません" in overlay_err.inner_text()
        assert page.locator("#btnLiveTouchEmbedRetry").is_visible()

        # Retrying with trusted dimensions postMessage clears overlay and cancels timeout timer.
        page.click("#btnLiveTouchEmbedRetry")
        page.wait_for_function(
            "() => !document.getElementById('liveTouchEmbedOverlay')"
            " && !document.getElementById('liveTouchStatusPill')?.classList.contains('is-error')",
            timeout=5_000,
        )
        page.wait_for_timeout(240)
        assert page.locator("#liveTouchEmbedOverlay").count() == 0
        assert (
            "is-error"
            not in (page.locator("#liveTouchStatusPill").get_attribute("class") or "").split()
        )


def _route_custom_android_phone_device(
    page: Any,
    *,
    serial: str = "mock-android-01",
    width: int = 1200,
    height: int = 2670,
) -> None:
    def _handle_devices(route: Any) -> None:
        resp = route.fetch()
        payload = resp.json()
        devices = payload.get("devices", []) if isinstance(payload, dict) else payload
        for dev in devices:
            if isinstance(dev, dict) and dev.get("serial") == serial:
                dev["width"] = width
                dev["height"] = height
                dev["viewport"] = f"{width}x{height} · 3x"
                dev["form_factor"] = "phone"
        route.fulfill(
            status=resp.status,
            content_type="application/json",
            body=json.dumps(payload),
        )

    page.route("**/api/devices", _handle_devices)


def _install_show_modal_probe(page: Any) -> None:
    page.add_init_script(
        """
        (() => {
          window.__showModalSnapshots = [];
          const origShowModal = HTMLDialogElement.prototype.showModal;
          HTMLDialogElement.prototype.showModal = function (...args) {
            if (this.id === 'liveTouchModal') {
              window.__showModalSnapshots.push({
                cssWidthVar: this.style.getPropertyValue('--live-touch-modal-width').trim(),
                formFactor: this.dataset.formFactor ?? null,
                orientation: this.dataset.orientation ?? null,
                transition: this.style.transition,
              });
            }
            return origShowModal.apply(this, args);
          };
        })();
        """
    )


def _measure_settled_live_touch_geometry(
    page: Any,
    aspect_ratio: float,
    *,
    status_bar_offset: int = 32,
) -> dict[str, Any]:
    return page.evaluate(
        """async ({ aspectRatio, statusBarOffset }) => {
          await new Promise((resolve) =>
            requestAnimationFrame(() => requestAnimationFrame(resolve))
          );
          const modal = document.getElementById('liveTouchModal');
          const stage = document.getElementById('liveTouchStage');
          const toolbar = document.getElementById('liveTouchToolbar');
          const notice = document.getElementById('liveTouchHttpsNotice');
          const modalRect = modal.getBoundingClientRect();
          const stageRect = stage.getBoundingClientRect();
          const stageStyle = getComputedStyle(stage);
          const padY =
            (parseFloat(stageStyle.paddingTop) || 0) +
            (parseFloat(stageStyle.paddingBottom) || 0);
          const stageHeight = Math.max(0, stageRect.height - padY);
          const toolbarWidth = toolbar ? toolbar.getBoundingClientRect().width : 48;
          const effectiveStreamHeight = Math.max(1, stageHeight - statusBarOffset);
          const expectedUnclamped = Math.round(
            effectiveStreamHeight * aspectRatio + toolbarWidth + 2
          );
          const maxWidth = window.innerWidth * 0.94;
          const expectedWidth = Math.max(260, Math.min(expectedUnclamped, maxWidth));
          return {
            modalWidth: modalRect.width,
            stageHeight,
            toolbarWidth,
            expectedWidth,
            cssWidthVar: modal.style.getPropertyValue('--live-touch-modal-width').trim(),
            inlineTransition: modal.style.transition,
            formFactor: modal.dataset.formFactor ?? null,
            orientation: modal.dataset.orientation ?? null,
            noticeHidden: notice ? notice.hidden : true,
            noticeHeight: notice ? notice.getBoundingClientRect().height : 0,
          };
        }""",
        {"aspectRatio": aspect_ratio, "statusBarOffset": status_bar_offset},
    )


def test_live_touch_preapplies_width_and_metadata_before_show_modal(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Fresh 1200x2670 Android phone open sets width and metadata before showModal()."""
    aspect_ratio = 1200 / 2670
    with browser_page(1440, 900) as page:
        _install_show_modal_probe(page)
        _route_mock_embed(page)
        _route_custom_android_phone_device(page, width=1200, height=2670)

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        snapshots = page.evaluate("() => window.__showModalSnapshots")
        assert len(snapshots) == 1, snapshots
        pre_show = snapshots[0]
        assert pre_show["cssWidthVar"].startswith("clamp(260px,"), pre_show
        assert pre_show["formFactor"] == "phone", pre_show
        assert pre_show["orientation"] == "portrait", pre_show
        assert pre_show["transition"] == "none", pre_show

        settled = _measure_settled_live_touch_geometry(page, aspect_ratio)
        assert settled["inlineTransition"] == "", settled
        assert settled["formFactor"] == "phone", settled
        assert settled["orientation"] == "portrait", settled
        assert abs(settled["modalWidth"] - settled["expectedWidth"]) <= 1.5, settled

        pre_show_px = float(pre_show["cssWidthVar"].split(",")[1].strip().removesuffix("px"))
        assert abs(pre_show_px - settled["modalWidth"]) <= 5.0, {
            "pre_show": pre_show,
            "settled": settled,
        }

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        assert page.get_attribute("#liveTouchModal", "data-form-factor") is None
        assert page.get_attribute("#liveTouchModal", "data-orientation") is None
        assert (
            page.evaluate(
                "() => document.getElementById('liveTouchModal')"
                ".style.getPropertyValue('--live-touch-modal-width')"
            )
            == ""
        )


def test_live_touch_tablet_to_phone_switch_refines_width_without_stale_offset(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Switching from a landscape tablet to a 1200x2670 phone settles to exact phone width."""
    phone_aspect = 1200 / 2670
    with browser_page(1440, 900) as page:
        _route_mock_embed(page)
        _route_ios_wda_ready(page, serial="mock-ipad-01", width=1180, height=820)
        _route_custom_android_phone_device(page, width=1200, height=2670)

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-ipad-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")

        # Open landscape tablet first.
        page.click('.device-card[data-serial="mock-ipad-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        tablet_geo = _measure_settled_live_touch_geometry(
            page, 1180 / 820, status_bar_offset=0
        )
        assert tablet_geo["formFactor"] == "tablet", tablet_geo
        assert tablet_geo["orientation"] == "landscape", tablet_geo

        # Switch directly to mock-android-01 via Stream Deck hotkey (switchLiveTouchDevice).
        page.keyboard.press("Control+Alt+Shift+Digit1")
        page.wait_for_function(
            "() => (document.getElementById('liveTouchTitle')?.textContent || '')"
            ".includes('Pixel 8 Pro')",
            timeout=5_000,
        )

        phone_geo = _measure_settled_live_touch_geometry(page, phone_aspect)
        assert phone_geo["formFactor"] == "phone", phone_geo
        assert phone_geo["orientation"] == "portrait", phone_geo
        assert phone_geo["inlineTransition"] == "", phone_geo
        assert phone_geo["modalWidth"] < tablet_geo["modalWidth"], {
            "tablet": tablet_geo,
            "phone": phone_geo,
        }
        assert abs(phone_geo["modalWidth"] - phone_geo["expectedWidth"]) <= 1.5, phone_geo


def test_live_touch_https_notice_wrap_reflow_refines_modal_width(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Visible #liveTouchHttpsNotice wrap reflows cleanly on both fresh open and tablet switch."""
    parsed = urlsplit(live_server_url)
    fake_origin = f"http://devicelab.local:{parsed.port}"
    phone_aspect = 1200 / 2670

    with browser_page(1440, 900) as page:
        _install_show_modal_probe(page)
        _route_mock_embed(page)
        _route_ios_wda_ready(page, serial="mock-ipad-01", width=1180, height=820)

        def _proxy_fake_origin(route: Any) -> None:
            rel = route.request.url.removeprefix(fake_origin)
            target_url = f"{live_server_url}{rel}"
            resp = route.fetch(url=target_url)
            if rel == "/api/devices":
                payload = resp.json()
                devices = payload.get("devices", []) if isinstance(payload, dict) else payload
                for dev in devices:
                    if isinstance(dev, dict) and dev.get("serial") == "mock-android-01":
                        dev["width"] = 1200
                        dev["height"] = 2670
                        dev["viewport"] = "1200x2670 · 3x"
                        dev["form_factor"] = "phone"
                route.fulfill(
                    status=resp.status,
                    content_type="application/json",
                    body=json.dumps(payload),
                )
                return
            route.fulfill(response=resp)

        page.route(f"{fake_origin}/**", _proxy_fake_origin)
        page.goto(f"{fake_origin}/", wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. Fresh open on non-secure host shows #liveTouchHttpsNotice and settles accurately.
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.locator("#liveTouchHttpsNotice").is_visible()

        snapshots = page.evaluate("() => window.__showModalSnapshots")
        assert len(snapshots) == 1, snapshots
        assert snapshots[0]["cssWidthVar"].startswith("clamp(260px,"), snapshots[0]

        fresh_geo = _measure_settled_live_touch_geometry(page, phone_aspect)
        assert not fresh_geo["noticeHidden"], fresh_geo
        assert fresh_geo["noticeHeight"] > 0, fresh_geo
        assert abs(fresh_geo["modalWidth"] - fresh_geo["expectedWidth"]) <= 1.5, fresh_geo

        # 2. Switch from landscape tablet (notice hidden) to Android phone (notice wraps).
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        page.click('.device-card[data-serial="mock-ipad-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.locator("#liveTouchHttpsNotice").is_hidden()

        page.keyboard.press("Control+Alt+Shift+Digit1")
        page.wait_for_function(
            "() => (document.getElementById('liveTouchTitle')?.textContent || '')"
            ".includes('Pixel 8 Pro')",
            timeout=5_000,
        )
        assert page.locator("#liveTouchHttpsNotice").is_visible()

        switched_geo = _measure_settled_live_touch_geometry(page, phone_aspect)
        assert not switched_geo["noticeHidden"], switched_geo
        assert switched_geo["noticeHeight"] > 0, switched_geo
        assert abs(switched_geo["modalWidth"] - switched_geo["expectedWidth"]) <= 1.5, (
            switched_geo
        )
        assert abs(switched_geo["modalWidth"] - fresh_geo["modalWidth"]) <= 1.5, {
            "fresh": fresh_geo,
            "switched": switched_geo,
        }


def test_android_live_touch_stage_has_zero_gap_and_tight_aspect_width(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """1200x2670 Android portrait aligns flush with toolbar without overflow or iOS regression."""
    android_aspect = 1200 / 2670
    ios_aspect = 393 / 852

    for viewport_w, viewport_h in ((1440, 900), (1280, 720), (375, 667)):
        with browser_page(viewport_w, viewport_h) as page:
            _route_mock_embed(page)
            _route_custom_android_phone_device(page, width=1200, height=2670)
            _route_ios_wda_ready(page, serial="mock-ios-01", width=393, height=852)

            page.goto(live_server_url, wait_until="networkidle")
            page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
            if viewport_w >= 1025:
                page.click("#btnLiveMonitor")

            # 1. Android 1200x2670 portrait: flush stage, tight iframe width, no header overflow.
            page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
            page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

            android_geo = page.evaluate(
                """async (aspectRatio) => {
                  await new Promise((resolve) =>
                    requestAnimationFrame(() => requestAnimationFrame(resolve))
                  );
                  const modal = document.getElementById('liveTouchModal');
                  const header = modal.querySelector('.live-touch-modal__header');
                  const stage = document.getElementById('liveTouchStage');
                  const iframe = document.getElementById('liveTouchIframe');
                  const toolbar = document.getElementById('liveTouchToolbar');
                  const nativeBarBtn = document.getElementById('btnLiveTouchNativeBar');
                  const externalLink = document.getElementById('liveTouchExternalLink');
                  const closeBtn = document.getElementById('btnCloseLiveTouch');
                  const modalRect = modal.getBoundingClientRect();
                  const headerRect = header.getBoundingClientRect();
                  const stageRect = stage.getBoundingClientRect();
                  const iframeRect = iframe.getBoundingClientRect();
                  const toolbarRect = toolbar.getBoundingClientRect();
                  const stageStyle = getComputedStyle(stage);
                  const toolbarStyle = getComputedStyle(toolbar);
                  const effectiveStreamHeight = Math.max(1, stageRect.height - 32);
                  const expectedIframeWidth = effectiveStreamHeight * aspectRatio;
                  const controls = [nativeBarBtn, externalLink, closeBtn].map((el) => {
                    const r = el.getBoundingClientRect();
                    return {
                      id: el.id,
                      hidden: el.hidden,
                      width: r.width,
                      height: r.height,
                      left: r.left,
                      right: r.right,
                      insideHeader:
                        r.left >= headerRect.left - 1 && r.right <= headerRect.right + 1,
                    };
                  });
                  return {
                    cssWidthVar: modal.style.getPropertyValue('--live-touch-modal-width').trim(),
                    modalWidth: modalRect.width,
                    stageHeight: stageRect.height,
                    stageGap: stageStyle.columnGap || stageStyle.gap,
                    toolbarBorderLeftWidth: toolbarStyle.borderLeftWidth,
                    iframeWidth: iframeRect.width,
                    expectedIframeWidth,
                    iframeToToolbarGap: toolbarRect.left - iframeRect.right,
                    headerOverflow: header.scrollWidth > header.clientWidth + 1,
                    controls,
                  };
                }""",
                android_aspect,
            )

            assert android_geo["cssWidthVar"].startswith("clamp(260px,"), (
                viewport_w,
                viewport_h,
                android_geo,
            )
            assert android_geo["stageGap"] in ("0px", "normal"), (
                viewport_w,
                viewport_h,
                android_geo,
            )
            assert abs(android_geo["iframeToToolbarGap"]) <= 1.0, (
                viewport_w,
                viewport_h,
                android_geo,
            )
            assert android_geo["toolbarBorderLeftWidth"] == "1px", (
                viewport_w,
                viewport_h,
                android_geo,
            )
            assert abs(android_geo["iframeWidth"] - android_geo["expectedIframeWidth"]) <= 2.0, (
                viewport_w,
                viewport_h,
                android_geo,
            )
            assert not android_geo["headerOverflow"], (viewport_w, viewport_h, android_geo)
            for ctrl in android_geo["controls"]:
                assert not ctrl["hidden"] and ctrl["width"] > 0 and ctrl["insideHeader"], (
                    viewport_w,
                    viewport_h,
                    ctrl,
                    android_geo,
                )

            if viewport_w == 1280 and viewport_h == 720:
                assert android_geo["modalWidth"] < 340, android_geo
            if viewport_w == 375 and viewport_h == 667:
                assert android_geo["modalWidth"] < 300, android_geo

            # On desktop, toggling native bar preserves NATIVE_BAR_WIDTH (+60px) and zero gap.
            if viewport_w == 1440 and viewport_h == 900:
                page.click("#btnLiveTouchNativeBar")
                page.wait_for_function(
                    "() => document.getElementById('btnLiveTouchNativeBar')"
                    ".getAttribute('aria-pressed') === 'true'",
                    timeout=5_000,
                )
                native_bar_geo = page.evaluate(
                    """async () => {
                      await new Promise((resolve) =>
                        requestAnimationFrame(() => requestAnimationFrame(resolve))
                      );
                      const modal = document.getElementById('liveTouchModal');
                      const iframe = document.getElementById('liveTouchIframe');
                      const toolbar = document.getElementById('liveTouchToolbar');
                      const cssVar = modal.style
                        .getPropertyValue('--live-touch-modal-width')
                        .trim();
                      return {
                        cssVar,
                        targetWidth: parseFloat(cssVar.split(',')[1].trim().replace('px', '')),
                        iframeToToolbarGap:
                          toolbar.getBoundingClientRect().left -
                          iframe.getBoundingClientRect().right,
                      };
                    }"""
                )
                base_target = float(
                    android_geo["cssWidthVar"].split(",")[1].strip().removesuffix("px")
                )
                assert abs((native_bar_geo["targetWidth"] - base_target) - 60) <= 2.0, {
                    "base": android_geo,
                    "native_bar": native_bar_geo,
                }
                assert abs(native_bar_geo["iframeToToolbarGap"]) <= 1.0, native_bar_geo

            page.click("#btnCloseLiveTouch")
            page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

            # 2. iOS WDA keeps zero status-bar offset, flush toolbar, and object-fit: contain.
            if viewport_w in (1440, 375):
                page.click('.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen')
                page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
                page.wait_for_selector(".live-touch-wda__img", timeout=5_000)

                ios_geo = page.evaluate(
                    """async (aspectRatio) => {
                      await new Promise((resolve) =>
                        requestAnimationFrame(() => requestAnimationFrame(resolve))
                      );
                      const stage = document.getElementById('liveTouchStage');
                      const wda = document.getElementById('liveTouchWdaContainer');
                      const img = document.querySelector('.live-touch-wda__img');
                      const toolbar = document.getElementById('liveTouchToolbar');
                      const header = document.querySelector('.live-touch-modal__header');
                      const stageRect = stage.getBoundingClientRect();
                      const wdaRect = wda.getBoundingClientRect();
                      const toolbarRect = toolbar.getBoundingClientRect();
                      return {
                        wdaWidth: wdaRect.width,
                        expectedWdaWidth: stageRect.height * aspectRatio,
                        wdaToToolbarGap: toolbarRect.left - wdaRect.right,
                        imgObjectFit: getComputedStyle(img).objectFit,
                        headerOverflow: header.scrollWidth > header.clientWidth + 1,
                      };
                    }""",
                    ios_aspect,
                )
                assert abs(ios_geo["wdaToToolbarGap"]) <= 1.0, (viewport_w, viewport_h, ios_geo)
                assert abs(ios_geo["wdaWidth"] - ios_geo["expectedWdaWidth"]) <= 2.0, (
                    viewport_w,
                    viewport_h,
                    ios_geo,
                )
                assert ios_geo["imgObjectFit"] == "contain", (viewport_w, viewport_h, ios_geo)
                assert not ios_geo["headerOverflow"], (viewport_w, viewport_h, ios_geo)


@pytest.mark.ui
@pytest.mark.ui_core
def test_android_live_touch_ignores_prestream_canvas_default_and_tracks_real_rotation(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Pre-stream 300x150 canvas defaults do not flash width; real stream & rotation work."""
    with browser_page(1440, 900) as page:
        _route_mock_embed(page)

        def _override_devices(route: Any) -> None:
            resp = route.fetch()
            items = resp.json()
            for item in items:
                if item.get("serial") == "mock-android-01":
                    item["width"] = 1200
                    item["height"] = 2670
                    item["viewport"] = "1200x2670"
                    item["form_factor"] = "phone"
            route.fulfill(
                status=resp.status,
                headers=resp.headers,
                body=json.dumps(items),
            )

        page.route("**/api/devices", _override_devices)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        iframe_frame = page.frame_locator("#liveTouchIframe").locator("body")
        iframe_frame.wait_for(state="visible", timeout=5_000)

        initial = page.evaluate(
            """() => {
              const modal = document.getElementById('liveTouchModal');
              return {
                orientation: modal.getAttribute('data-orientation'),
                cssWidth: modal.style.getPropertyValue('--live-touch-modal-width'),
                rectWidth: modal.getBoundingClientRect().width,
              };
            }"""
        )
        assert initial["orientation"] == "portrait"
        assert initial["rectWidth"] < 600, initial

        # Send pre-stream HTML5 <canvas> default (300x150) and disconnected payload.
        iframe_el = page.locator("#liveTouchIframe").element_handle()
        assert iframe_el is not None
        frame = iframe_el.content_frame()
        assert frame is not None
        frame.evaluate(
            """() => {
              window.parent.postMessage(
                { type: 'devicelab:scrcpy-dimensions', width: 300, height: 150 },
                '*'
              );
              window.parent.postMessage(
                { type: 'devicelab:scrcpy-dimensions', width: 800, height: 368, connected: false },
                '*'
              );
            }"""
        )
        # Round-trip a rAF tick via evaluate without fixed sleep, then verify width did not jump.
        after_prestream = page.evaluate(
            """async () => {
              await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
              const modal = document.getElementById('liveTouchModal');
              return {
                orientation: modal.getAttribute('data-orientation'),
                cssWidth: modal.style.getPropertyValue('--live-touch-modal-width'),
                rectWidth: modal.getBoundingClientRect().width,
              };
            }"""
        )
        assert after_prestream["orientation"] == "portrait"
        assert after_prestream["cssWidth"] == initial["cssWidth"]
        assert after_prestream["rectWidth"] < 600

        # Real portrait stream dimensions (368x800) are accepted.
        frame.evaluate(
            """() => {
              window.parent.postMessage(
                { type: 'devicelab:scrcpy-dimensions', width: 368, height: 800 },
                '*'
              );
            }"""
        )
        page.wait_for_function(
            """() => {
              const modal = document.getElementById('liveTouchModal');
              return modal?.getAttribute('data-orientation') === 'portrait' &&
                modal.getBoundingClientRect().width < 600;
            }""",
            timeout=5_000,
        )

        # Real landscape rotation (800x368) expands modal width accordingly.
        frame.evaluate(
            """() => {
              window.parent.postMessage(
                { type: 'devicelab:scrcpy-dimensions', width: 800, height: 368 },
                '*'
              );
            }"""
        )
        page.wait_for_function(
            """() => {
              const modal = document.getElementById('liveTouchModal');
              return modal?.getAttribute('data-orientation') === 'landscape' &&
                modal.getBoundingClientRect().width > 900;
            }""",
            timeout=5_000,
        )



