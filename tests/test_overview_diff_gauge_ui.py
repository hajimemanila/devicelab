"""Playwright UI contract tests for Overview diff gauge and localStorage persistence."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def _make_solid_png(page: Any, top_color: str, body_color: str) -> bytes:
    """Create a minimal 64x64 PNG via canvas (top 8% band + body) without external deps."""
    raw = page.evaluate(
        """async ([topColor, bodyColor]) => {
            const canvas = document.createElement('canvas');
            canvas.width = 64;
            canvas.height = 64;
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = bodyColor;
            ctx.fillRect(0, 0, 64, 64);
            // Top 5 rows = 7.8% (< 10% status-bar exclusion band).
            ctx.fillStyle = topColor;
            ctx.fillRect(0, 0, 64, 5);
            const blob = await new Promise((r) => canvas.toBlob(r, 'image/png'));
            return Array.from(new Uint8Array(await blob.arrayBuffer()));
        }""",
        [top_color, body_color],
    )
    return bytes(raw)


def test_overview_replaces_url_row_with_diff_gauge_and_preserves_other_modes(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Overview hides .card-log and shows .card-diff; qa and fleet keep .card-log."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        overview = page.evaluate(
            """() => {
                const card = document.querySelector('.device-card[data-serial="mock-android-01"]');
                return {
                    cardLogCount: card.querySelectorAll('.card-log').length,
                    hasDiff: !!card.querySelector('.card-diff'),
                    hasToggle: !!card.querySelector('[data-card-diff-toggle="mock-android-01"]'),
                    hasBar: !!card.querySelector('.card-diff__bar[role="progressbar"]'),
                    togglePressed: card
                        .querySelector('[data-card-diff-toggle="mock-android-01"]')
                        ?.getAttribute('aria-pressed'),
                };
            }"""
        )
        assert overview == {
            "cardLogCount": 0,
            "hasDiff": True,
            "hasToggle": True,
            "hasBar": True,
            "togglePressed": "true",
        }

        for mode in ("qa", "fleet"):
            page.click(f'[data-mode="{mode}"]')
            mode_state = page.evaluate(
                """() => {
                    const card = document.querySelector(
                        '.device-card[data-serial="mock-android-01"]'
                    );
                    return {
                        cardLogCount: card.querySelectorAll('.card-log').length,
                        cardDiffCount: card.querySelectorAll('.card-diff').length,
                    };
                }"""
            )
            assert mode_state == {"cardLogCount": 1, "cardDiffCount": 0}, (mode, mode_state)


def test_overview_diff_excludes_status_bar_detects_body_change_and_skips_when_off(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Top 10% changes yield 0%, body changes highlight gauge, OFF skips diff computation."""
    serial = "mock-android-01"
    with browser_page(1440, 900) as page:
        frame_a = _make_solid_png(page, "#000000", "#202020")
        frame_status_only = _make_solid_png(page, "#ffffff", "#202020")
        frame_body_changed = _make_solid_png(page, "#000000", "#e0e0e0")
        current_frame = {"bytes": frame_a}

        page.route(
            f"**/api/devices/{serial}/screenshot*",
            lambda route: route.fulfill(
                status=200,
                content_type="image/png",
                body=current_frame["bytes"],
            ),
        )
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_function(
            """(s) => {
                const el = document.querySelector(`.card-diff[data-diff-serial="${s}"]`);
                return el && el.querySelector('.card-diff__meta')?.textContent?.trim() === '0%';
            }""",
            arg=serial,
            timeout=10_000,
        )

        # 1. Change ONLY the top status bar band (< 10%) -> diff stays 0%, not highlighted.
        current_frame["bytes"] = frame_status_only
        with page.expect_response(
            lambda r: f"/api/devices/{serial}/screenshot" in r.url
        ):
            page.click(f'.device-card[data-serial="{serial}"] [data-card-quick-action="f5"]')
        page.wait_for_function(
            """(s) => {
                const el = document.querySelector(`.card-diff[data-diff-serial="${s}"]`);
                const bar = el?.querySelector('.card-diff__bar');
                return bar?.getAttribute('aria-valuenow') === '0'
                    && !el.classList.contains('is-changed');
            }""",
            arg=serial,
            timeout=5_000,
        )

        # 2. Change body -> diff > 2%, highlighted (.is-changed), meta shows たった今.
        current_frame["bytes"] = frame_body_changed
        # Wait past 600ms quick-action cooldown by triggering a live poll refresh via interval.
        page.evaluate(
            """(s) => {
                const el = document.querySelector(`.card-diff[data-diff-serial="${s}"]`);
                el.dataset.testPrevTs = '1';
            }""",
            serial,
        )
        with page.expect_response(
            lambda r: f"/api/devices/{serial}/screenshot" in r.url
        ):
            page.evaluate(
                """() => {
                    const sel = document.getElementById('liveIntervalSelect');
                    if (sel) {
                        sel.value = '1000';
                        sel.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }"""
            )
        page.wait_for_function(
            """(s) => {
                const el = document.querySelector(`.card-diff[data-diff-serial="${s}"]`);
                const val = Number(
                    el?.querySelector('.card-diff__bar')?.getAttribute('aria-valuenow') || '0'
                );
                return val >= 90 && el.classList.contains('is-changed');
            }""",
            arg=serial,
            timeout=10_000,
        )
        assert "たった今" in page.locator(f'.card-diff[data-diff-serial="{serial}"]').inner_text()

        # 3. Toggle OFF -> stops propagation, shows OFF, and persists across reload.
        page.click('.device-card[data-serial="mock-android-02"]')
        page.click(f'[data-card-diff-toggle="{serial}"]')
        assert (
            page.get_attribute('.device-card[data-serial="mock-android-02"]', "aria-current")
            == "true"
        )
        off_meta = page.locator(f'.card-diff[data-diff-serial="{serial}"] .card-diff__meta')
        assert off_meta.inner_text().strip() == "OFF"
        stored = page.evaluate(
            "() => JSON.parse("
            "localStorage.getItem('devicelab.overview.diffEnabledBySerial') || '{}'"
            ")"
        )
        assert stored.get(serial) is False

        # Set polling interval to 5000ms and reload to verify both localStorage keys persist.
        page.select_option("#liveIntervalSelect", "5000")
        page.reload(wait_until="networkidle")
        page.wait_for_selector(f'.card-diff[data-diff-serial="{serial}"]', timeout=10_000)

        reloaded = page.evaluate(
            """(s) => {
                const card = document.querySelector(`.card-diff[data-diff-serial="${s}"]`);
                return {
                    pressed: card.querySelector('[data-card-diff-toggle]')
                        ?.getAttribute('aria-pressed'),
                    meta: card.querySelector('.card-diff__meta')?.textContent?.trim(),
                    intervalVal: document.getElementById('liveIntervalSelect')?.value,
                    rawDiff: localStorage.getItem('devicelab.overview.diffEnabledBySerial'),
                    rawInterval: localStorage.getItem('devicelab.liveMonitorIntervalMs'),
                };
            }""",
            serial,
        )
        assert reloaded["pressed"] == "false"
        assert reloaded["meta"] == "OFF"
        assert reloaded["intervalVal"] == "5000"
        assert json.loads(reloaded["rawDiff"]).get(serial) is False
        assert reloaded["rawInterval"] == "5000"

        # 4. Shot PNG download still works alongside the diff gauge.
        page.evaluate(
            """() => {
                window.__downloads = [];
                const origClick = HTMLAnchorElement.prototype.click;
                HTMLAnchorElement.prototype.click = function () {
                    if (this.hasAttribute('download')) {
                        window.__downloads.push(this.download);
                        return;
                    }
                    return origClick.call(this);
                };
            }"""
        )
        page.click(f'.device-card[data-serial="{serial}"] [data-card-quick-action="shot"]')
        page.wait_for_function("() => window.__downloads.length === 1", timeout=5_000)
        dl_name = page.evaluate("() => window.__downloads[0]")
        assert re.fullmatch(rf"{re.escape(serial)}_\d{{8}}_\d{{6}}\.png", dl_name), dl_name
