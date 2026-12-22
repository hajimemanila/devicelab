"""Playwright UI contract tests for Overview card quick actions (F5/PgUp/PgDn/Shot)."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import pause_live_monitor

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _card_selector(serial: str) -> str:
    return f'.device-card[data-serial="{serial}"]'


def _quick_btn_selector(serial: str, action: str) -> str:
    return f'{_card_selector(serial)} [data-card-quick-action="{action}"]'


def test_overview_replaces_qa_metrics_with_quick_actions_and_preserves_other_modes(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Overview hides QA metric pills and shows F5/PgUp/PgDn/Shot; qa/fleet stay unchanged."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card_selector("mock-android-01"), timeout=10_000)

        overview_state = page.evaluate(
            """() => {
                const card = document.querySelector('.device-card[data-serial="mock-android-01"]');
                const iosCard = document.querySelector('.device-card[data-serial="mock-ios-01"]');
                const metrics = card.querySelector('.card-metrics');
                const keys = Array.from(card.querySelectorAll('.metric-pill__k')).map(
                    (el) => el.textContent.trim()
                );
                const actions = Array.from(card.querySelectorAll('[data-card-quick-action]')).map(
                    (el) => ({ action: el.dataset.cardQuickAction, label: el.textContent.trim() })
                );
                const iosF5 = iosCard.querySelector('[data-card-quick-action="f5"]');
                const iosShot = iosCard.querySelector('[data-card-quick-action="shot"]');
                return {
                    hasActionsClass: metrics.classList.contains('card-metrics--overview-actions'),
                    metricKeys: keys,
                    actions,
                    iosF5AriaDisabled: iosF5?.getAttribute('aria-disabled'),
                    iosShotAriaDisabled: iosShot?.getAttribute('aria-disabled'),
                };
            }"""
        )
        assert overview_state["hasActionsClass"] is True
        assert overview_state["metricKeys"] == []
        assert overview_state["actions"] == [
            {"action": "f5", "label": "F5"},
            {"action": "page_up", "label": "PgUp"},
            {"action": "page_down", "label": "PgDn"},
            {"action": "shot", "label": "Shot"},
            {"action": "tap", "label": "Tap"},
        ]
        assert overview_state["iosF5AriaDisabled"] == "true"
        assert overview_state["iosShotAriaDisabled"] is None

        # Switching to Web QA mode restores QA metric pills and removes quick actions.
        page.click('[data-mode="qa"]')
        qa_state = page.evaluate(
            """() => {
                const card = document.querySelector('.device-card[data-serial="mock-android-01"]');
                return {
                    keys: Array.from(card.querySelectorAll('.metric-pill__k')).map(
                        (el) => el.textContent.trim()
                    ),
                    quickCount: card.querySelectorAll('[data-card-quick-action]').length,
                };
            }"""
        )
        assert qa_state["quickCount"] == 0
        assert {"ERR", "QA", "LCP"}.issubset(set(qa_state["keys"]))

        # Switching to Fleet mode shows Job/Layer/Prog/Lock and no quick actions.
        page.click('[data-mode="fleet"]')
        fleet_state = page.evaluate(
            """() => {
                const card = document.querySelector('.device-card[data-serial="mock-android-01"]');
                return {
                    keys: Array.from(card.querySelectorAll('.metric-pill__k')).map(
                        (el) => el.textContent.trim()
                    ),
                    quickCount: card.querySelectorAll('[data-card-quick-action]').length,
                };
            }"""
        )
        assert fleet_state["quickCount"] == 0
        assert fleet_state["keys"] == ["Job", "Layer", "Prog", "Lock"]


def test_overview_quick_actions_keyevents_client_shot_download_and_cooldown(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """F5/PgUp/PgDn send keyevents & refresh card; Shot downloads displayed Blob with 0 API."""
    android = "mock-android-01"
    ios = "mock-ios-01"
    keyevents: list[tuple[str, str]] = []
    shots: list[tuple[str, dict[str, list[str]]]] = []

    def _on_request(req: Any) -> None:
        url = req.url
        parts = urlsplit(url)
        if req.method == "POST" and parts.path.endswith("/keyevent"):
            serial = parts.path.split("/api/devices/")[1].split("/keyevent")[0]
            body = json.loads(req.post_data or "{}")
            keyevents.append((serial, body.get("keycode", "")))
        elif req.method == "GET" and "/screenshot" in parts.path:
            serial = parts.path.split("/api/devices/")[1].split("/screenshot")[0]
            shots.append((serial, parse_qs(parts.query)))

    with browser_page(1440, 900) as page:
        page.on("request", _on_request)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card_selector(android), timeout=10_000)

        # Wait until both Android and iOS cards have displayed blob: preview URLs.
        page.wait_for_function(
            """(serials) => serials.every((serial) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${serial}"] img[data-preview-serial]`
                );
                return img?.src?.startsWith('blob:');
            })""",
            arg=[android, ios],
            timeout=10_000,
        )
        pause_live_monitor(page)

        # Select a different device so we verify quick actions stopPropagation.
        page.click(_card_selector("mock-android-02"))
        assert page.get_attribute(_card_selector("mock-android-02"), "aria-current") == "true"

        for action, keycode in (
            ("f5", "KEYCODE_F5"),
            ("page_up", "KEYCODE_PAGE_UP"),
            ("page_down", "KEYCODE_PAGE_DOWN"),
        ):
            keyevents.clear()
            shots.clear()
            with (
                page.expect_response(
                    lambda r: r.request.method == "POST"
                    and r.url.endswith(f"/api/devices/{android}/keyevent")
                ) as key_resp,
                page.expect_response(
                    lambda r: r.request.method == "GET"
                    and f"/api/devices/{android}/screenshot" in r.url
                    and "fresh=1" in r.url
                ) as shot_resp,
            ):
                page.click(_quick_btn_selector(android, action))

            assert key_resp.value.status == 200
            assert shot_resp.value.status == 200
            assert keyevents == [(android, keycode)]
            assert len(shots) == 1
            assert shots[0][0] == android
            assert shots[0][1].get("fresh") == ["1"]
            assert page.get_attribute(_card_selector("mock-android-02"), "aria-current") == "true"
            if action == "f5":
                # Rapid second click on F5 within cooldown is suppressed.
                keyevents.clear()
                page.click(_quick_btn_selector(android, "f5"))
                assert keyevents == []

        # Capture anchor downloads without hitting /screenshot API.
        page.evaluate(
            """() => {
                window.__downloads = [];
                const origClick = HTMLAnchorElement.prototype.click;
                HTMLAnchorElement.prototype.click = function () {
                    if (this.hasAttribute('download')) {
                        window.__downloads.push({ href: this.href, download: this.download });
                        return;
                    }
                    return origClick.call(this);
                };
            }"""
        )
        shots.clear()
        page.click(_quick_btn_selector(android, "shot"))
        page.click(_quick_btn_selector(ios, "shot"))
        page.wait_for_function("() => window.__downloads.length === 2", timeout=5_000)
        downloads = page.evaluate("() => window.__downloads")
        assert shots == [], f"Shot must not re-fetch screenshot API: {shots}"
        assert len(downloads) == 2, downloads
        assert downloads[0]["href"].startswith("blob:")
        assert re.fullmatch(
            rf"{re.escape(android)}_\d{{8}}_\d{{6}}\.png",
            downloads[0]["download"],
        ), downloads[0]
        assert downloads[1]["href"].startswith("blob:")
        assert re.fullmatch(
            rf"{re.escape(ios)}_\d{{8}}_\d{{6}}\.png",
            downloads[1]["download"],
        ), downloads[1]
        assert "PNG で保存しました" in page.locator(".toast.is-pass").last.inner_text()


def test_overview_shot_converts_webp_to_png_and_falls_back_on_error(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """WebP preview converts to PNG Blob via canvas; toBlob failure falls back with warn toast."""
    android = "mock-android-01"
    ios = "mock-ios-01"
    with browser_page(1440, 900) as page:
        # Serve a real minimal WebP image for /screenshot responses so app stores image/webp.
        webp_bytes = page.evaluate(
            """async () => {
                const canvas = document.createElement('canvas');
                canvas.width = 24;
                canvas.height = 24;
                const ctx = canvas.getContext('2d');
                ctx.fillStyle = '#38bdf8';
                ctx.fillRect(0, 0, 24, 24);
                const blob = await new Promise((r) => canvas.toBlob(r, 'image/webp'));
                if (!blob || blob.type !== 'image/webp') {
                    throw new Error('Browser did not encode WebP');
                }
                return Array.from(new Uint8Array(await blob.arrayBuffer()));
            }"""
        )
        page.route(
            "**/api/devices/*/screenshot*",
            lambda route: route.fulfill(
                status=200,
                content_type="image/webp",
                body=bytes(webp_bytes),
            ),
        )
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_function(
            """(serials) => serials.every((serial) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${serial}"] img[data-preview-serial]`
                );
                return img?.complete && img.naturalWidth > 0 && img.src.startsWith('blob:');
            })""",
            arg=[android, ios],
            timeout=10_000,
        )

        page.evaluate(
            """() => {
                window.__downloads = [];
                window.__blobTypes = {};
                const origCreate = URL.createObjectURL.bind(URL);
                URL.createObjectURL = (blob) => {
                    const url = origCreate(blob);
                    window.__blobTypes[url] = blob?.type || '';
                    return url;
                };
                const origClick = HTMLAnchorElement.prototype.click;
                HTMLAnchorElement.prototype.click = function () {
                    if (this.hasAttribute('download')) {
                        window.__downloads.push({
                            href: this.href,
                            download: this.download,
                            type: window.__blobTypes[this.href] || null,
                        });
                        return;
                    }
                    return origClick.call(this);
                };
            }"""
        )

        # 1. Android WebP preview converts to real image/png Blob.
        page.click(_quick_btn_selector(android, "shot"))
        page.wait_for_function("() => window.__downloads.length === 1", timeout=5_000)
        first = page.evaluate("() => window.__downloads[0]")
        assert first["download"].endswith(".png"), first
        assert first["type"] == "image/png", first
        assert "PNG で保存しました" in page.locator(".toast.is-pass").last.inner_text()

        # 2. When canvas.toBlob returns null, iOS falls back to original .webp + warn toast.
        page.evaluate("() => { HTMLCanvasElement.prototype.toBlob = (cb) => cb(null); }")
        page.click(_quick_btn_selector(ios, "shot"))
        page.wait_for_function("() => window.__downloads.length === 2", timeout=5_000)
        second = page.evaluate("() => window.__downloads[1]")
        assert second["download"].endswith(".webp"), second
        assert second["type"] in (None, "image/webp"), second
        warn_toast = page.locator(".toast.is-warn").last
        warn_toast.wait_for(state="visible", timeout=5_000)
        assert "PNG変換に失敗" in warn_toast.inner_text()
        assert "WEBP" in warn_toast.inner_text()


def test_overview_shot_warns_when_no_preview_image(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Clicking Shot before any preview Blob is loaded shows warn toast and skips API calls."""
    android = "mock-android-01"
    shots: list[str] = []
    with browser_page(1440, 900) as page:
        page.route(
            f"**/api/devices/{android}/screenshot*",
            lambda route: (
                shots.append(route.request.url),
                route.fulfill(status=503, body="unavailable"),
            )[1],
        )
        page.goto(live_server_url, wait_until="domcontentloaded")
        page.wait_for_selector(_quick_btn_selector(android, "shot"), timeout=10_000)
        pause_live_monitor(page)
        page.evaluate(
            """(serial) => {
                const img = document.querySelector(
                    `.device-card[data-serial="${serial}"] img[data-preview-serial]`
                );
                if (img) img.removeAttribute('src');
            }""",
            android,
        )
        shots.clear()
        page.click(_quick_btn_selector(android, "shot"))
        warn_toast = page.locator(".toast.is-warn").last
        warn_toast.wait_for(state="visible", timeout=5_000)
        assert "表示中のプレビュー画像がありません" in warn_toast.inner_text()
        assert shots == []


def test_overview_ios_sends_keyevent_and_handles_skipped_unsupported_and_501(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Hybrid iOS sends F5/PgUp/PgDn; skipped_push_app, unsupported, and 501 show proper toasts."""
    android = "mock-android-01"
    ios = "mock-ios-01"
    ios_keys: list[str] = []

    with browser_page(1440, 900) as page:
        # Simulate live hybrid /api/devices response where iOS reports keyevent capability.
        def _rewrite_devices(route: Any) -> None:
            resp = route.fetch()
            devices = resp.json()
            for dev in devices:
                if dev.get("serial") == ios:
                    dev["platform"] = None
                    dev["os"] = "iOS 27.2.1"
                    dev["protocol"] = "WebKit Inspector"
                    dev["capabilities"] = [
                        "visual_qa",
                        "live_touch",
                        "swipe",
                        "keyevent",
                        "input_text",
                        "statusbar",
                        "rotation",
                        "wake",
                    ]
            route.fulfill(response=resp, json=devices)

        page.route("**/api/devices", _rewrite_devices)
        page.on(
            "request",
            lambda r: ios_keys.append(json.loads(r.post_data or "{}").get("keycode", ""))
            if r.method == "POST" and f"/{ios}/keyevent" in r.url
            else None,
        )
        page.route(
            f"**/api/devices/{ios}/keyevent",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "ok",
                        "serial": ios,
                        "keycode": json.loads(route.request.post_data or "{}").get("keycode"),
                        "mode": "wda_swipe",
                    }
                ),
            ),
        )
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(_card_selector(ios), timeout=10_000)
        pause_live_monitor(page)

        for action in ("f5", "page_up", "page_down"):
            assert page.get_attribute(_quick_btn_selector(ios, action), "aria-disabled") is None
            with (
                page.expect_response(
                    lambda r: r.request.method == "POST"
                    and r.url.endswith(f"/api/devices/{ios}/keyevent")
                ) as ios_resp,
                page.expect_response(
                    lambda r: r.request.method == "GET"
                    and f"/api/devices/{ios}/screenshot" in r.url
                    and "fresh=1" in r.url
                ) as ios_shot,
            ):
                page.click(_quick_btn_selector(ios, action))
            assert ios_resp.value.status == 200
            assert ios_shot.value.status == 200

        assert ios_keys == ["KEYCODE_F5", "KEYCODE_PAGE_UP", "KEYCODE_PAGE_DOWN"]
        assert "送信しました" in page.locator(".toast.is-pass").last.inner_text()

        # Discord F5 returns skipped_push_app -> info toast (no fail toast, no screenshot refresh).
        shots: list[str] = []
        page.on(
            "request",
            lambda r: shots.append(r.url)
            if r.method == "GET" and f"/{android}/screenshot" in r.url
            else None,
        )
        page.route(
            f"**/api/devices/{android}/keyevent",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "status": "skipped_push_app",
                        "serial": android,
                        "keycode": "KEYCODE_F5",
                        "package": "com.discord",
                        "reason": "push_update_app",
                    }
                ),
            ),
        )
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith(f"/api/devices/{android}/keyevent")
        ) as skip_resp:
            page.click(_quick_btn_selector(android, "f5"))
        assert skip_resp.value.status == 200
        info_toast = page.locator(".toast.is-info").last
        info_toast.wait_for(state="visible", timeout=5_000)
        assert "Discord" in info_toast.inner_text()
        assert "不要" in info_toast.inner_text()
        assert page.locator(".toast.is-fail").count() == 0
        assert shots == []

        # HTTP 501 still displays explicit fail toast (no pass toast).
        page.route(
            f"**/api/devices/{android}/keyevent",
            lambda route: route.fulfill(
                status=501,
                content_type="application/json",
                body=json.dumps(
                    {
                        "detail": (
                            "keyevent KEYCODE_PAGE_DOWN is not supported "
                            "(unsupported_tier2_keyevent)"
                        )
                    }
                ),
            ),
        )
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith(f"/api/devices/{android}/keyevent")
        ) as fail_resp:
            page.click(_quick_btn_selector(android, "page_down"))
        assert fail_resp.value.status == 501
        fail_toast = page.locator(".toast.is-fail").last
        fail_toast.wait_for(state="visible", timeout=5_000)
        assert "送信失敗" in fail_toast.inner_text()
