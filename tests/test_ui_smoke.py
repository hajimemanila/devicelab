"""Headless Playwright UI smoke tests against an in-process mock uvicorn server."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import BrowserPageFactory, run_uvicorn_server

pytestmark = pytest.mark.ui


@pytest.mark.ui_qa
def test_grid_and_compare_visibility_toggle(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(1280, 800) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Grid view is visible initially; Compare view is hidden
        assert page.locator("#gridView").is_visible()
        assert not page.locator("#compareView").is_visible()

        # Switch to Compare View: .device-grid must be truly hidden (display: none)
        page.click('[data-view="compare"]')
        page.wait_for_selector(".compare-slot", timeout=5_000)

        assert page.locator("#compareView").is_visible()
        assert not page.locator("#gridView").is_visible()
        grid_display = page.evaluate(
            "getComputedStyle(document.getElementById('gridView')).display"
        )
        assert grid_display == "none"

        # Switch back to Grid View
        page.click('[data-view="grid"]')
        assert page.locator("#gridView").is_visible()
        assert not page.locator("#compareView").is_visible()


@pytest.mark.ui_core
def test_live_touch_tap_and_soft_keyboard_requests(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(1280, 800) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Open Live Touch inspector tab
        page.click('[data-tab="live-touch"]')
        page.wait_for_selector("#touchStageImg", timeout=5_000)
        page.wait_for_selector("#btnTestSoftKbd", timeout=5_000)

        # Clicking the touch stage sends POST /api/devices/{serial}/touch
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/touch" in r.url,
            timeout=5_000,
        ) as touch_info:
            page.click("#touchStageImg", position={"x": 20, "y": 40})
        touch_resp = touch_info.value
        assert touch_resp.status == 200
        assert touch_resp.json()["status"] == "ok"

        # Clicking #btnTestSoftKbd sends POST /api/devices/{serial}/soft-keyboard
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/soft-keyboard" in r.url,
            timeout=5_000,
        ) as kbd_on_info:
            page.click("#btnTestSoftKbd")
        kbd_on_resp = kbd_on_info.value
        assert kbd_on_resp.status == 200
        assert kbd_on_resp.json()["soft_keyboard_visible"] is True

        # Second click toggles soft keyboard back off
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/soft-keyboard" in r.url,
            timeout=5_000,
        ) as kbd_off_info:
            page.click("#btnTestSoftKbd")
        kbd_off_resp = kbd_off_info.value
        assert kbd_off_resp.status == 200
        assert kbd_off_resp.json()["soft_keyboard_visible"] is False


@pytest.mark.ui_qa
def test_compare_sync_scroll_and_audit_bundle_modal(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(1280, 800) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Switch to Compare View
        page.click('[data-view="compare"]')
        page.wait_for_selector(".compare-slot", timeout=5_000)

        # Adjust sync scroll slider and verify backend scroll requests + UI update
        scroll_responses: list[int] = []

        def _capture_scroll(resp: object) -> None:
            req = getattr(resp, "request", None)
            if req and req.method == "POST" and "/scroll" in resp.url:  # type: ignore[attr-defined]
                scroll_responses.append(resp.status)  # type: ignore[attr-defined]

        page.on("response", _capture_scroll)
        page.eval_on_selector(
            "#syncScrollSlider",
            """(el) => {
                el.value = '60';
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }""",
        )
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('.compare-slot'))"
            ".every((el) => el.innerText.includes('60%'))",
            timeout=5_000,
        )
        assert page.locator("#syncScrollValue").text_content() == "60%"
        assert len(scroll_responses) >= 3
        assert all(code == 200 for code in scroll_responses)

        # Open Compare-scoped Audit Bundle modal and verify sheet, markdown, and JSON previews
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ) as audit_info:
            page.click("#btnCompareAudit")
        assert audit_info.value.status == 200

        page.wait_for_selector("#auditModal[open]", timeout=5_000)
        assert page.locator("#auditFilterChip").is_visible()
        assert "比較フィルタ" in (page.locator("#auditFilterChipLabel").text_content() or "")
        assert page.locator(".audit-sheet-img").first.is_visible()

        # Switch preview tabs to fix-plan.md and audit-bundle.json
        page.click('[data-preview="md"]')
        md_text = page.locator("#auditModalBody pre").text_content() or ""
        assert "DeviceLab Audit Report" in md_text

        page.click('[data-preview="json"]')
        json_text = page.locator("#auditModalBody pre").text_content() or ""
        assert "devicelab.audit_bundle.v1" in json_text


@pytest.mark.ui_qa
def test_visual_qa_button_updates_views_and_refreshes_screenshots(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(1280, 800) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        screenshot_urls: list[str] = []

        def _capture_shot(resp: object) -> None:
            req = getattr(resp, "request", None)
            if req and req.method == "GET" and "/screenshot" in resp.url:  # type: ignore[attr-defined]
                screenshot_urls.append(resp.url)  # type: ignore[attr-defined]

        page.on("response", _capture_shot)

        # Click Visual QA on /checkout
        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ) as vqa_checkout:
            page.click("#btnVisualQa")
        assert vqa_checkout.value.status == 200

        # Grid View cards show QA bounding boxes and issue counts
        page.wait_for_selector(
            '.device-card[data-serial="mock-ios-01"] .qa-bbox[data-issue-id="ios-safe-area"]',
            timeout=5_000,
        )
        page.wait_for_selector(
            '.device-card[data-serial="mock-android-02"] '
            '.qa-bbox[data-issue-id="android-horizontal-overflow"]',
            timeout=5_000,
        )
        summary_text = page.locator("#summaryStrip").text_content() or ""
        assert "QA 2" in summary_text

        # Visual QA tab shows detected issue for selected mock-ios-01
        page.click('.device-card[data-serial="mock-ios-01"]')
        page.wait_for_selector(
            '#inspectorBody .issue-item[data-issue-id="ios-safe-area"]',
            timeout=5_000,
        )

        # Switch to /pricing and click Visual QA again
        screenshot_urls.clear()
        page.fill("#targetUrlInput", "http://localhost:3000/pricing")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ) as vqa_pricing:
            page.click("#btnVisualQa")
        assert vqa_pricing.value.status == 200

        # Updated /pricing issue replaces stale /checkout issues immediately
        page.wait_for_selector(
            '.device-card[data-serial="mock-ios-01"] .qa-bbox[data-issue-id="ios-table-clip"]',
            timeout=5_000,
        )
        page.wait_for_selector(
            '#inspectorBody .issue-item[data-issue-id="ios-table-clip"]',
            timeout=5_000,
        )
        # Completion toast appears only after refreshAll({ refreshShots: true }) finishes
        page.wait_for_function(
            "() => document.querySelectorAll('.toast').length >= 2",
            timeout=5_000,
        )
        assert (
            page.locator(
                '.device-card[data-serial="mock-android-02"] .qa-bbox'
            ).count()
            == 0
        )
        pricing_summary = page.locator("#summaryStrip").text_content() or ""
        assert "PASS 3" in pricing_summary
        assert "QA 1" in pricing_summary
        assert "ERR 0" in pricing_summary
        assert len(screenshot_urls) >= 4

        # Compare View reflects fresh /pricing issue as well
        page.click('[data-view="compare"]')
        page.wait_for_selector(
            '.compare-slot[data-serial="mock-ios-01"] '
            '.qa-bbox[data-issue-id="ios-table-clip"]',
            timeout=5_000,
        )


@pytest.mark.ui_qa
def test_audit_bundle_history_reload_syncs_controls_and_mcp_payload(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    import json

    from backend.api_server import create_app

    # Seed a legacy bundle on disk with no scope, no serials, and no contact sheets
    legacy_dir = tmp_path / "bundle-legacy-empty"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "audit-bundle.json").write_text(
        json.dumps(
            {
                "schema": "devicelab.audit_bundle.v1",
                "generatedAt": "2024-01-01T00:00:00+00:00",
                "targetUrl": "http://localhost:3000/legacy",
                "route": "/legacy",
                "sheetMode": "single",
                "contactSheetFiles": [],
                "devices": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (legacy_dir / "fix-plan.md").write_text("# Legacy Empty Audit\n", encoding="utf-8")

    app = create_app(driver_mode="mock", output_dir=tmp_path)
    with run_uvicorn_server(app) as base_url, browser_page(1280, 800) as page:
        # Intercept clipboard writes to inspect #btnSendMcp payloads deterministically
        page.add_init_script(
            """
                window.__copiedTexts = [];
                Object.defineProperty(navigator, 'clipboard', {
                  value: {
                    writeText: async (text) => {
                      window.__copiedTexts.push(text);
                    },
                  },
                  configurable: true,
                });
                """
        )
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # 1. Generate a Compare-filtered bundle with scope="all", sheet_mode="per_device"
        page.click('[data-view="compare"]')
        page.wait_for_selector(".compare-slot", timeout=5_000)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ) as first_resp:
            page.click("#btnCompareAudit")
        assert first_resp.value.status == 200
        page.wait_for_selector("#auditModal[open]", timeout=5_000)

        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ) as all_resp:
            page.click('[data-scope="all"]')
        assert all_resp.value.status == 200

        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ) as per_dev_resp:
            page.click('[data-sheet="per_device"]')
        assert per_dev_resp.value.status == 200
        filtered_bundle = per_dev_resp.value.json()
        forbidden_path_keys = ("bundle_dir", "json_path", "markdown_path", "archive_path")
        assert not any(key in filtered_bundle for key in forbidden_path_keys)
        filtered_id = filtered_bundle["bundle_id"]
        filtered_serials = filtered_bundle["audit_json"]["serials"]
        assert isinstance(filtered_serials, list) and len(filtered_serials) > 0

        bundles_resp = page.request.get(f"{base_url}/api/audit-bundles")
        assert bundles_resp.status == 200
        bundles_list = bundles_resp.json()
        assert bundles_list and all(
            not any(key in item for key in forbidden_path_keys) for item in bundles_list
        )

        # 2. Switch to legacy empty-sheet bundle from history dropdown
        page.select_option("#auditHistorySelect", "bundle-legacy-empty")
        page.wait_for_function(
            "() => document.getElementById('btnDownloadPng')"
            "?.getAttribute('aria-disabled') === 'true'",
            timeout=5_000,
        )

        assert not page.locator("#auditFilterChip").is_visible()
        assert page.locator('[data-scope="issues"]').get_attribute("aria-pressed") == "true"
        assert page.locator('[data-scope="all"]').get_attribute("aria-pressed") == "false"
        assert page.locator('[data-sheet="single"]').get_attribute("aria-pressed") == "true"
        assert (
            page.locator('[data-sheet="per_device"]').get_attribute("aria-pressed")
            == "false"
        )
        png_btn = page.locator("#btnDownloadPng")
        assert png_btn.get_attribute("href") is None
        assert png_btn.get_attribute("download") is None
        assert png_btn.get_attribute("aria-disabled") == "true"

        # Verify #btnSendMcp payload for legacy bundle
        page.click("#btnSendMcp")
        page.wait_for_function("() => window.__copiedTexts.length === 1", timeout=5_000)
        legacy_mcp = json.loads(page.evaluate("() => window.__copiedTexts[0]"))
        assert legacy_mcp["bundle_id"] == "bundle-legacy-empty"
        assert "bundle_dir" not in legacy_mcp
        assert legacy_mcp["scope"] == "issues"
        assert legacy_mcp["sheet_mode"] == "single"
        assert legacy_mcp["serials"] is None
        assert legacy_mcp["arguments"] == {
            "url": "http://localhost:3000/legacy",
            "scope": "issues",
            "sheet_mode": "single",
            "serials": None,
        }

        # 3. Reload the Compare-filtered historical bundle from dropdown
        page.select_option("#auditHistorySelect", filtered_id)
        page.wait_for_function(
            "() => document.getElementById('auditFilterChip')?.hidden === false",
            timeout=5_000,
        )

        assert page.locator("#auditFilterChip").is_visible()
        assert page.locator('[data-scope="all"]').get_attribute("aria-pressed") == "true"
        assert (
            page.locator('[data-scope="issues"]').get_attribute("aria-pressed") == "false"
        )
        assert (
            page.locator('[data-sheet="per_device"]').get_attribute("aria-pressed")
            == "true"
        )
        assert (
            page.locator('[data-sheet="single"]').get_attribute("aria-pressed") == "false"
        )
        assert png_btn.get_attribute("href") is not None
        assert png_btn.get_attribute("download") is not None
        assert png_btn.get_attribute("aria-disabled") is None

        # Verify #btnSendMcp payload for reloaded filtered historical bundle
        page.click("#btnSendMcp")
        page.wait_for_function("() => window.__copiedTexts.length === 2", timeout=5_000)
        filtered_mcp = json.loads(page.evaluate("() => window.__copiedTexts[1]"))
        assert filtered_mcp["bundle_id"] == filtered_id
        assert "bundle_dir" not in filtered_mcp
        assert filtered_mcp["scope"] == "all"
        assert filtered_mcp["sheet_mode"] == "per_device"
        assert filtered_mcp["serials"] == filtered_serials
        assert filtered_mcp["arguments"] == {
            "url": filtered_bundle["audit_json"]["targetUrl"],
            "scope": "all",
            "sheet_mode": "per_device",
            "serials": filtered_serials,
        }


@pytest.mark.ui_core
def test_right_side_inspector_accordions_quick_jump_and_collapse(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify 2-column desktop layout, multi-open accordions, badges, quick-jump, and collapse."""
    with browser_page(1440, 900) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        def expanded(key: str) -> str | None:
            return page.get_attribute(f'[data-accordion-toggle="{key}"]', "aria-expanded")

        # 1. Verify 2-column desktop layout: inspector is docked on the right of the grid
        layout = page.evaluate(
            """() => {
                const topBar = document.querySelector('.top-bar').getBoundingClientRect();
                const qaBar = document.getElementById('qaBar').getBoundingClientRect();
                const grid = document.getElementById('gridView').getBoundingClientRect();
                const drawer = document.getElementById('inspectorDrawer');
                const inspector = drawer.getBoundingClientRect();
                const gridCols = getComputedStyle(document.getElementById('gridView'))
                    .gridTemplateColumns.split(' ')
                    .filter(Boolean).length;
                return {
                    viewportWidth: window.innerWidth,
                    viewportHeight: window.innerHeight,
                    docScrollWidth: document.documentElement.scrollWidth,
                    topBarBottom: topBar.bottom,
                    modeBarBottom: qaBar.bottom,
                    gridRight: grid.right,
                    gridCols,
                    inspectorLeft: inspector.left,
                    inspectorRight: inspector.right,
                    inspectorTop: inspector.top,
                    inspectorBottom: inspector.bottom,
                    inspectorWidth: inspector.width,
                };
            }"""
        )
        assert layout["docScrollWidth"] <= layout["viewportWidth"], layout
        assert layout["gridCols"] == 2, layout
        assert layout["inspectorLeft"] >= layout["gridRight"] - 1, layout
        assert 350 <= layout["inspectorWidth"] <= 430, layout
        assert abs(layout["inspectorTop"] - layout["modeBarBottom"]) <= 4, layout
        assert abs(layout["inspectorBottom"] - layout["viewportHeight"]) <= 4, layout

        # 2. Default accordion state: Visual QA & Fleet Job open; others collapsed with badges
        assert expanded("visual-qa") == "true"
        assert expanded("fleet-job") == "true"
        assert expanded("console-net") == "false"
        assert expanded("live-touch") == "false"
        assert expanded("hardware") == "false"

        # Badges visible even when collapsed
        assert "PASS" in page.locator('[data-accordion-toggle="visual-qa"]').inner_text()
        assert "err" in page.locator('[data-accordion-toggle="console-net"]').inner_text()
        assert "%" in page.locator('[data-accordion-toggle="hardware"]').inner_text()

        # 3. Expand Hardware via header -> Visual QA & Fleet Job stay open (multi-open)
        page.click('[data-accordion-toggle="hardware"]')
        assert expanded("hardware") == "true"
        assert expanded("visual-qa") == "true"
        assert expanded("fleet-job") == "true"
        assert page.locator("#btnToggleCharge80").is_visible()

        # Collapse Fleet Job independently -> Visual QA and Hardware remain open
        page.click('[data-accordion-toggle="fleet-job"]')
        assert expanded("fleet-job") == "false"
        assert expanded("visual-qa") == "true"
        assert expanded("hardware") == "true"

        # 4. Quick-jump tab bar: clicking Console & Net expands it without closing others
        page.click('[data-tab="console-net"]')
        assert page.get_attribute('[data-tab="console-net"]', "aria-pressed") == "true"
        assert expanded("console-net") == "true"
        assert expanded("visual-qa") == "true"
        assert expanded("hardware") == "true"
        assert page.locator("#accordion-panel-console-net").is_visible()

        # 5. Panel collapse/expand via #btnToggleDrawer
        page.click("#btnToggleDrawer")
        assert page.get_attribute("#btnToggleDrawer", "aria-expanded") == "false"
        assert "is-collapsed" in (page.get_attribute("#inspectorDrawer", "class") or "")
        assert not page.locator("#inspectorBody").is_visible()
        page.wait_for_function(
            "() => document.getElementById('inspectorDrawer')"
            ".getBoundingClientRect().width <= 60",
            timeout=2_000,
        )

        # Expand back
        page.click("#btnToggleDrawer")
        assert page.get_attribute("#btnToggleDrawer", "aria-expanded") == "true"
        assert "is-collapsed" not in (page.get_attribute("#inspectorDrawer", "class") or "")
        assert page.locator("#inspectorBody").is_visible()

        # 6. Narrow viewport stacks inspector cleanly below workspace with zero overflow
        page.set_viewport_size({"width": 700, "height": 800})
        page.wait_for_function(
            "() => document.getElementById('inspectorDrawer')"
            ".getBoundingClientRect().width >= 650",
            timeout=2_000,
        )
        stacked = page.evaluate(
            """() => {
                const grid = document.getElementById('gridView').getBoundingClientRect();
                const drawer = document.getElementById('inspectorDrawer');
                const inspector = drawer.getBoundingClientRect();
                return {
                    viewportWidth: window.innerWidth,
                    docScrollWidth: document.documentElement.scrollWidth,
                    gridBottom: grid.bottom,
                    inspectorTop: inspector.top,
                    inspectorWidth: inspector.width,
                };
            }"""
        )
        assert stacked["docScrollWidth"] <= stacked["viewportWidth"], stacked
        assert stacked["inspectorTop"] >= stacked["gridBottom"] - 1, stacked
        assert stacked["inspectorWidth"] >= 650, stacked


@pytest.mark.ui_qa
def test_visual_qa_and_sync_persist_across_live_refreshes(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    with browser_page(1280, 800) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Ensure Live: ON is active and set the fastest interval (1000ms)
        if page.text_content("#btnLiveMonitor") != "Live: ON":
            page.click("#btnLiveMonitor")
        page.select_option("#liveIntervalSelect", "1000")

        # Run Visual QA on /checkout (mock-ios-01 & mock-android-02 have QA issues)
        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/api/qa/visual" in r.url,
            timeout=10_000,
        ):
            page.click("#btnVisualQa")

        # Select mock-android-02 which has both QA issues and console errors
        page.click('.device-card[data-serial="mock-android-02"]')
        page.wait_for_selector("#accordion-panel-visual-qa .issue-item", timeout=5_000)

        # Run 全端末リロード (Sync All) and open Console & Net accordion
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/api/qa/sync" in r.url,
            timeout=10_000,
        ):
            page.click("#btnReloadAll")

        page.click('[data-tab="console-net"]')
        page.wait_for_selector("#accordion-panel-console-net .log-row", timeout=5_000)

        # Wait across multiple Live: ON ticks (1000ms interval)
        for _ in range(3):
            with page.expect_response(
                lambda r: r.request.method == "GET" and "/screenshot" in r.url,
                timeout=5_000,
            ):
                pass

        # Verify Visual QA issues, Console & Net logs, and card badge did NOT disappear
        assert page.locator("#accordion-panel-visual-qa .issue-item").count() >= 1
        assert "0 issues detected" not in (
            page.text_content("#accordion-panel-visual-qa") or ""
        )
        assert page.locator("#accordion-panel-console-net .log-row").count() >= 1
        card_text = page.text_content('.device-card[data-serial="mock-android-02"]') or ""
        assert "0 issues" not in card_text


@pytest.mark.ui_core
def test_grid_layout_switcher_modes_persistence_overlay_and_inspector_tabs(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify 3-mode switcher, localStorage persistence, uniform cards, overlays, and tabs."""
    with browser_page(1440, 900) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. Default mode is fit-all (2x2 for 4 devices) with zero vertical scroll
        assert page.get_attribute("#gridView", "data-layout") == "fit-all"
        assert page.get_attribute('[data-grid-layout="fit-all"]', "aria-pressed") == "true"

        # Run Visual QA so bounding boxes appear on portrait phone & verify overlay bounds
        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ):
            page.click("#btnVisualQa")
        page.wait_for_selector(
            '.device-card[data-serial="mock-ios-01"] .qa-bbox[data-issue-id="ios-safe-area"]',
            timeout=5_000,
        )

        fit_metrics = page.evaluate(
            """() => {
                const grid = document.getElementById('gridView');
                const cards = [...grid.querySelectorAll('.device-card')].map((c) => {
                    const r = c.getBoundingClientRect();
                    return {
                        serial: c.dataset.serial,
                        w: Math.round(r.width),
                        h: Math.round(r.height),
                    };
                });
                const iosFrame = document.querySelector(
                    '.device-card[data-serial="mock-ios-01"] .preview-frame'
                );
                const iosImg = iosFrame.querySelector('img');
                const iosOverlay = iosFrame.querySelector('.preview-overlay-layer');
                const iosBbox = iosFrame.querySelector('.qa-bbox');
                const fr = iosFrame.getBoundingClientRect();
                const ov = iosOverlay.getBoundingClientRect();
                const bb = iosBbox.getBoundingClientRect();
                const natW = iosImg.naturalWidth || Number(iosImg.dataset.deviceWidth);
                const natH = iosImg.naturalHeight || Number(iosImg.dataset.deviceHeight);
                const expectedW = Math.min(fr.width, fr.height * (natW / natH));
                return {
                    scrollH: grid.scrollHeight,
                    clientH: grid.clientHeight,
                    cards,
                    frameW: fr.width,
                    overlayW: ov.width,
                    expectedW,
                    overlayInsideFrame: ov.left >= fr.left - 1 && ov.right <= fr.right + 1,
                    bboxInsideOverlay:
                        bb.left >= ov.left - 2
                        && bb.right <= ov.right + 2
                        && bb.top >= ov.top - 2
                        && bb.bottom <= ov.bottom + 2,
                };
            }"""
        )
        assert fit_metrics["scrollH"] <= fit_metrics["clientH"] + 1, fit_metrics
        widths = {c["w"] for c in fit_metrics["cards"]}
        heights = {c["h"] for c in fit_metrics["cards"]}
        assert len(widths) == 1, fit_metrics["cards"]
        assert len(heights) == 1, fit_metrics["cards"]
        assert fit_metrics["overlayInsideFrame"], fit_metrics
        assert fit_metrics["bboxInsideOverlay"], fit_metrics
        # Portrait phone overlay tracks rendered contain width, not full letterboxed container
        assert abs(fit_metrics["overlayW"] - fit_metrics["expectedW"]) <= 3, fit_metrics
        assert fit_metrics["overlayW"] < fit_metrics["frameW"] - 20, fit_metrics

        # 2. Switch to row-scroll (横1列): single horizontal row with uniform dimensions
        page.click('[data-grid-layout="row-scroll"]')
        assert page.get_attribute("#gridView", "data-layout") == "row-scroll"
        assert page.get_attribute('[data-grid-layout="row-scroll"]', "aria-pressed") == "true"
        assert page.evaluate("localStorage.getItem('devicelab.gridLayout')") == "row-scroll"

        row_metrics = page.evaluate(
            """() => {
                const grid = document.getElementById('gridView');
                const cards = [...grid.querySelectorAll('.device-card')].map((c) => {
                    const r = c.getBoundingClientRect();
                    return {
                        w: Math.round(r.width),
                        h: Math.round(r.height),
                        top: Math.round(r.top),
                    };
                });
                return {
                    docScrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: window.innerWidth,
                    scrollW: grid.scrollWidth,
                    clientW: grid.clientWidth,
                    cards,
                };
            }"""
        )
        assert row_metrics["docScrollWidth"] <= row_metrics["viewportWidth"], row_metrics
        assert row_metrics["scrollW"] > row_metrics["clientW"], row_metrics
        assert len({c["w"] for c in row_metrics["cards"]}) == 1, row_metrics
        assert len({c["h"] for c in row_metrics["cards"]}) == 1, row_metrics
        assert len({c["top"] for c in row_metrics["cards"]}) == 1, row_metrics

        # 3. Switch to grid-2x2 and verify localStorage persistence across reload
        page.click('[data-grid-layout="grid-2x2"]')
        assert page.get_attribute("#gridView", "data-layout") == "grid-2x2"
        assert page.evaluate("localStorage.getItem('devicelab.gridLayout')") == "grid-2x2"

        page.reload(wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        assert page.get_attribute("#gridView", "data-layout") == "grid-2x2"
        assert page.get_attribute('[data-grid-layout="grid-2x2"]', "aria-pressed") == "true"

        # 4. Right-side inspector top 5 tabs fit completely at 340px and 420px panel widths
        for panel_width in (340, 420):
            tab_metrics = page.evaluate(
                """(w) => {
                    const drawer = document.getElementById('inspectorDrawer');
                    drawer.style.transition = 'none';
                    drawer.style.flex = `0 0 ${w}px`;
                    drawer.style.width = `${w}px`;
                    void drawer.offsetWidth;
                    const wrap = document.querySelector('.inspector-tabs');
                    const wr = wrap.getBoundingClientRect();
                    const tabs = [...wrap.querySelectorAll('[data-tab]')].map((b) => {
                        const br = b.getBoundingClientRect();
                        return {
                            key: b.dataset.tab,
                            left: br.left,
                            right: br.right,
                            scrollW: b.scrollWidth,
                            clientW: b.clientWidth,
                        };
                    });
                    return {
                        panelWidth: Math.round(drawer.getBoundingClientRect().width),
                        wrapScrollW: wrap.scrollWidth,
                        wrapClientW: wrap.clientWidth,
                        wrapLeft: wr.left,
                        wrapRight: wr.right,
                        tabs,
                    };
                }""",
                panel_width,
            )
            assert tab_metrics["panelWidth"] == panel_width, tab_metrics
            assert tab_metrics["wrapScrollW"] <= tab_metrics["wrapClientW"] + 1, tab_metrics
            assert len(tab_metrics["tabs"]) == 5, tab_metrics
            for tab in tab_metrics["tabs"]:
                assert tab["left"] >= tab_metrics["wrapLeft"] - 1, (panel_width, tab)
                assert tab["right"] <= tab_metrics["wrapRight"] + 1, (panel_width, tab)
                assert tab["scrollW"] <= tab["clientW"] + 1, (panel_width, tab)


@pytest.mark.ui_core
def test_fit_all_3col_no_clipped_metrics_and_grid_2x2_scroll_with_8_devices(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """With 8 mixed devices, fit-all uses 3x3 with no clipped pills; grid-2x2 scrolls vertically."""
    from copy import deepcopy

    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=tmp_path)
    driver = app.state.runtime.fleet.driver
    templates = list(driver._devices.values())
    for idx in range(4):
        tpl = deepcopy(templates[idx % len(templates)])
        tpl.serial = f"mock-extra-{idx + 1:02d}"
        tpl.name = f"Extra {tpl.name.replace(' (Mock)', '')} #{idx + 1}"
        driver._devices[tpl.serial] = tpl

    with run_uvicorn_server(app) as base_url, browser_page(1280, 800) as page:
        page.goto(base_url, wait_until="networkidle")
        page.wait_for_function(
            "() => document.querySelectorAll('.device-card').length === 8",
            timeout=10_000,
        )
        page.click("#btnLiveMonitor")

        fit8 = page.evaluate(
            """() => {
                    const grid = document.getElementById('gridView');
                    const cards = [...grid.querySelectorAll('.device-card')];
                    const clipped = [];
                    for (const card of cards) {
                        const cr = card.getBoundingClientRect();
                        for (const pill of card.querySelectorAll('.metric-pill')) {
                            const pr = pill.getBoundingClientRect();
                            const rightClip = pr.right > cr.right - 6;
                            const textClip = pill.scrollWidth > pill.clientWidth + 1;
                            if (rightClip || textClip) {
                                clipped.push({
                                    serial: card.dataset.serial,
                                    text: pill.innerText,
                                });
                            }
                        }
                    }
                    const rects = cards.map((c) => c.getBoundingClientRect());
                    const widths = [...new Set(rects.map((r) => Math.round(r.width)))];
                    const heights = [...new Set(rects.map((r) => Math.round(r.height)))];
                    return {
                        scrollH: grid.scrollHeight,
                        clientH: grid.clientHeight,
                        cols: getComputedStyle(grid)
                            .gridTemplateColumns.split(' ')
                            .filter(Boolean).length,
                        rows: getComputedStyle(grid)
                            .gridTemplateRows.split(' ')
                            .filter(Boolean).length,
                        widths,
                        heights,
                        clipped,
                    };
                }"""
        )
        assert fit8["cols"] == 3, fit8
        assert fit8["rows"] == 3, fit8
        assert fit8["scrollH"] <= fit8["clientH"] + 1, fit8
        assert len(fit8["widths"]) == 1, fit8
        assert len(fit8["heights"]) == 1, fit8
        assert fit8["clipped"] == [], fit8

        # Switch to grid-2x2: 2 cols, first 4 fit 1 screen, 5th-8th scroll vertically
        page.click('[data-grid-layout="grid-2x2"]')
        g2x2 = page.evaluate(
            """() => {
                    const grid = document.getElementById('gridView');
                    return {
                        scrollH: grid.scrollHeight,
                        clientH: grid.clientHeight,
                        cols: getComputedStyle(grid)
                            .gridTemplateColumns.split(' ')
                            .filter(Boolean).length,
                    };
                }"""
        )
        assert g2x2["cols"] == 2, g2x2
        assert g2x2["scrollH"] > g2x2["clientH"] + 50, g2x2


@pytest.mark.ui_qa
def test_card_selection_uses_cache_only_inspect_and_explicit_actions_run_active_checks(
    tmp_path: Path,
    browser_page: BrowserPageFactory,
) -> None:
    """Card clicks send cache_only=1 (no forced navigation); explicit actions still sync/verify."""
    from urllib.parse import parse_qs, urlparse

    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=tmp_path)
    fleet = app.state.runtime.fleet
    sync_calls: list[tuple[list[str] | None, str, bool]] = []
    original_sync = fleet.web_sync_and_inspect

    async def spy_sync(
        serials: list[str] | None, url: str, *, clear_cache: bool = False
    ) -> list[object]:
        sync_calls.append((serials, url, clear_cache))
        return await original_sync(serials, url, clear_cache=clear_cache)

    fleet.web_sync_and_inspect = spy_sync  # type: ignore[method-assign]

    with run_uvicorn_server(app) as base_url, browser_page(1440, 900) as page:
        inspect_requests: list[str] = []

        def on_request(req: object) -> None:
            url_str = getattr(req, "url", "")
            if "/inspect" in url_str:
                inspect_requests.append(url_str)

        page.on("request", on_request)
        page.goto(f"{base_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Pause Live monitor to avoid background noise
        page.click("#btnLiveMonitor")

        # Click multiple device cards -> every inspect request must include cache_only=1
        for serial in ("mock-android-02", "mock-ios-01", "mock-ipad-01"):
            with page.expect_response(
                lambda r, s=serial: f"/api/devices/{s}/inspect" in r.url,
                timeout=5_000,
            ) as resp_info:
                page.click(f'.device-card[data-serial="{serial}"]')
            assert resp_info.value.status == 200
            assert resp_info.value.json()["cached"] is False

        assert len(inspect_requests) >= 4
        for req_url in inspect_requests:
            qs = parse_qs(urlparse(req_url).query)
            assert qs.get("cache_only") == ["1"], req_url

        # Zero forced web_sync_and_inspect calls from passive hydration / card clicks
        assert sync_calls == []

        # Explicit "Visual QA" triggers active visual scan
        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ) as vqa_resp:
            page.click("#btnVisualQa")
        assert vqa_resp.value.status == 200
        page.wait_for_selector(
            '.device-card[data-serial="mock-android-02"] .qa-bbox',
            timeout=5_000,
        )

        # Explicit "全端末リロード" triggers active web_sync_and_inspect
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
            timeout=5_000,
        ) as sync_resp:
            page.click("#btnReloadAll")
        assert sync_resp.value.status == 200
        assert len(sync_calls) == 1

        # Select mock-android-02 and verify explicit "修正を再検証" runs sync + visual QA
        page.click('.device-card[data-serial="mock-android-02"]')
        page.wait_for_selector("#btnReverifyDevice", timeout=5_000)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
            timeout=5_000,
        ) as rev_sync:
            page.click("#btnReverifyDevice")
        assert rev_sync.value.status == 200
        assert len(sync_calls) == 2
        assert sync_calls[-1][0] == ["mock-android-02"]
        assert sync_calls[-1][2] is True


@pytest.mark.ui_core
def test_live_touch_modal_responsive_aspect_fit_width(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Portrait phone opens compact vertical modal; landscape tablet opens wide modal."""
    with browser_page(1440, 900) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. Portrait phone (Pixel 8 Pro: 412x915)
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        phone_metrics = page.evaluate(
            """() => {
                const modal = document.getElementById('liveTouchModal');
                const header = modal.querySelector('.live-touch-modal__header');
                const stage = document.getElementById('liveTouchStage');
                const iframe = document.getElementById('liveTouchIframe');
                const rect = modal.getBoundingClientRect();
                const stageRect = stage.getBoundingClientRect();
                const iframeRect = iframe.getBoundingClientRect();
                const iframeStyle = getComputedStyle(iframe);
                return {
                    cssVar: modal.style.getPropertyValue('--live-touch-modal-width').trim(),
                    orientation: modal.dataset.orientation,
                    width: rect.width,
                    height: rect.height,
                    stageHeight: stageRect.height,
                    iframeHeight: iframeRect.height,
                    iframeWidth: iframeRect.width,
                    iframePadTop: parseFloat(iframeStyle.paddingTop) || 0,
                    iframePadBottom: parseFloat(iframeStyle.paddingBottom) || 0,
                    iframeMarginTop: parseFloat(iframeStyle.marginTop) || 0,
                    iframeMarginBottom: parseFloat(iframeStyle.marginBottom) || 0,
                    headerOverflow: header.scrollWidth > header.clientWidth + 1,
                };
            }"""
        )
        assert phone_metrics["cssVar"].startswith("clamp(260px,"), phone_metrics
        assert phone_metrics["orientation"] == "portrait", phone_metrics
        assert 340 <= phone_metrics["width"] <= 460, phone_metrics
        assert abs(phone_metrics["iframeHeight"] - phone_metrics["stageHeight"]) <= 1, (
            phone_metrics
        )
        expected_stream_w = max(1, phone_metrics["stageHeight"] - 32) * (412 / 915)
        assert abs(phone_metrics["iframeWidth"] - expected_stream_w) <= 3, phone_metrics
        assert phone_metrics["iframePadTop"] == 0 and phone_metrics["iframePadBottom"] == 0
        assert (
            phone_metrics["iframeMarginTop"] == 0 and phone_metrics["iframeMarginBottom"] == 0
        )
        assert not phone_metrics["headerOverflow"], phone_metrics

        # Resizing browser window recomputes --live-touch-modal-width for the open modal
        page.set_viewport_size({"width": 1440, "height": 720})
        page.wait_for_function(
            f"() => document.getElementById('liveTouchModal')"
            f".style.getPropertyValue('--live-touch-modal-width').trim()"
            f" !== {phone_metrics['cssVar']!r}",
            timeout=5_000,
        )
        resized_css_var = page.evaluate(
            "document.getElementById('liveTouchModal')"
            ".style.getPropertyValue('--live-touch-modal-width').trim()"
        )
        assert resized_css_var.startswith("clamp(260px,"), resized_css_var
        page.set_viewport_size({"width": 1440, "height": 900})

        # Close via button resets --live-touch-modal-width
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        reset_after_btn = page.evaluate(
            "document.getElementById('liveTouchModal')"
            ".style.getPropertyValue('--live-touch-modal-width')"
        )
        assert reset_after_btn == ""

        # 2. Landscape tablet (iPad Air 11: 1180x820)
        page.click('.device-card[data-serial="mock-ipad-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        tablet_metrics = page.evaluate(
            """() => {
                const modal = document.getElementById('liveTouchModal');
                const header = modal.querySelector('.live-touch-modal__header');
                const rect = modal.getBoundingClientRect();
                return {
                    cssVar: modal.style.getPropertyValue('--live-touch-modal-width').trim(),
                    orientation: modal.dataset.orientation,
                    width: rect.width,
                    height: rect.height,
                    headerOverflow: header.scrollWidth > header.clientWidth + 1,
                };
            }"""
        )
        assert tablet_metrics["cssVar"].startswith("clamp(260px,"), tablet_metrics
        assert tablet_metrics["orientation"] == "landscape", tablet_metrics
        assert tablet_metrics["cssVar"] != phone_metrics["cssVar"]
        assert tablet_metrics["width"] > phone_metrics["width"] + 400, (
            phone_metrics,
            tablet_metrics,
        )
        assert tablet_metrics["width"] >= 900, tablet_metrics
        assert tablet_metrics["width"] <= 1440 * 0.94 + 2, tablet_metrics
        assert not tablet_metrics["headerOverflow"], tablet_metrics

        # Close via Escape key also resets --live-touch-modal-width
        page.keyboard.press("Escape")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal')"
            ".style.getPropertyValue('--live-touch-modal-width') === ''",
            timeout=5_000,
        )


@pytest.mark.ui_core
def test_live_touch_toolbar_actions_capabilities_native_bar_and_hotkeys(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify Live Touch toolbar, popovers, OS capabilities, 詳細バー toggle, and hotkeys."""
    from urllib.parse import parse_qs, urlparse

    with browser_page(1440, 900) as page:
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(
                status=200,
                content_type="text/html",
                body="<!doctype html><html><body>mock scrcpy</body></html>",
            ),
        )
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        def post_stream_dimensions(width: int, height: int) -> None:
            iframe_frame = page.locator("#liveTouchIframe").element_handle().content_frame()
            assert iframe_frame is not None
            iframe_frame.wait_for_load_state("domcontentloaded")
            iframe_frame.evaluate(
                "([w, h]) => window.parent.postMessage("
                "{ type: 'devicelab:scrcpy-dimensions', width: w, height: h }, '*')",
                [width, height],
            )

        # 1. Open Live Touch modal for Mock Android device (mock-android-01)
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.locator(".live-touch-toolbar").is_visible()

        # Verify default 詳細バー is OFF -> toolbar=0 is present in iframe URL
        assert page.get_attribute("#btnLiveTouchNativeBar", "aria-pressed") == "false"
        iframe_src_off = page.get_attribute("#liveTouchIframe", "src") or ""
        qs_off = parse_qs(urlparse(iframe_src_off).query)
        assert qs_off.get("device") == ["mock-android-01"]
        assert qs_off.get("audio") == ["false"]
        assert qs_off.get("deviceKind") == ["phone"]
        assert qs_off.get("toolbar") == ["0"]
        width_off = page.evaluate(
            "document.getElementById('liveTouchModal').getBoundingClientRect().width"
        )

        # Toggle 詳細バー ON -> toolbar=0 omitted and modal widens by ~60px
        page.click("#btnLiveTouchNativeBar")
        assert page.get_attribute("#btnLiveTouchNativeBar", "aria-pressed") == "true"
        iframe_src_on = page.get_attribute("#liveTouchIframe", "src") or ""
        qs_on = parse_qs(urlparse(iframe_src_on).query)
        assert qs_on.get("device") == ["mock-android-01"]
        assert "toolbar" not in qs_on
        page.wait_for_function(
            f"() => {{"
            f" const modal = document.getElementById('liveTouchModal');"
            f" const w = modal.getBoundingClientRect().width;"
            f" const settled = modal.getAnimations().every("
            f"  (a) => a.transitionProperty !== 'width' || a.playState === 'finished'"
            f" );"
            f" return settled && Math.abs((w - {width_off}) - 60) <= 2;"
            f"}}",
            timeout=5_000,
        )
        width_on = page.evaluate(
            "document.getElementById('liveTouchModal').getBoundingClientRect().width"
        )
        assert abs((width_on - width_off) - 60) <= 5, (width_off, width_on)

        # Toggle 詳細バー back OFF via Alt+T hotkey -> width shrinks back accurately
        page.keyboard.press("Alt+t")
        assert page.get_attribute("#btnLiveTouchNativeBar", "aria-pressed") == "false"
        qs_off_again = parse_qs(
            urlparse(page.get_attribute("#liveTouchIframe", "src") or "").query
        )
        assert qs_off_again.get("toolbar") == ["0"]
        page.wait_for_function(
            f"() => {{"
            f" const modal = document.getElementById('liveTouchModal');"
            f" const w = modal.getBoundingClientRect().width;"
            f" const settled = modal.getAnimations().every("
            f"  (a) => a.transitionProperty !== 'width' || a.playState === 'finished'"
            f" );"
            f" return settled && Math.abs(w - {width_off}) <= 2;"
            f"}}",
            timeout=5_000,
        )

        # Rotate toggle (toolbar click) dispatches backend action without optimistic flip;
        # real stream dimensions from ws-scrcpy-web drive modal orientation & width.
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "portrait"
        iframe_src_before_rotate = page.get_attribute("#liveTouchIframe", "src") or ""
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/action"),
            timeout=5_000,
        ) as rotate_land_resp:
            page.click('[data-lt-action="rotate_toggle"]')
        assert rotate_land_resp.value.status == 200
        assert rotate_land_resp.value.request.post_data_json["action"] == "rotate_toggle"
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "portrait"
        assert (page.get_attribute("#liveTouchIframe", "src") or "") == iframe_src_before_rotate

        # Stream reports landscape dimensions -> modal expands to landscape width
        post_stream_dimensions(915, 412)
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal')"
            ".dataset.orientation === 'landscape'",
            timeout=5_000,
        )
        min_landscape_width = max(900, width_off + 400)
        page.wait_for_function(
            f"() => {{"
            f" const modal = document.getElementById('liveTouchModal');"
            f" const w = modal.getBoundingClientRect().width;"
            f" const settled = modal.getAnimations().every("
            f"  (a) => a.transitionProperty !== 'width' || a.playState === 'finished'"
            f" );"
            f" return settled && w >= {min_landscape_width};"
            f"}}",
            timeout=5_000,
        )
        width_landscape = page.evaluate(
            "document.getElementById('liveTouchModal').getBoundingClientRect().width"
        )
        assert width_landscape >= 900, (width_off, width_landscape)

        # Second rotate_toggle via Alt+O dispatches action; stream portrait dimensions shrink width
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/action"),
            timeout=5_000,
        ) as rotate_port_resp:
            page.keyboard.press("Alt+o")
        assert rotate_port_resp.value.status == 200
        assert rotate_port_resp.value.request.post_data_json["action"] == "rotate_toggle"
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "landscape"
        post_stream_dimensions(412, 915)
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal')"
            ".dataset.orientation === 'portrait'",
            timeout=5_000,
        )
        page.wait_for_function(
            f"() => {{"
            f" const modal = document.getElementById('liveTouchModal');"
            f" const w = modal.getBoundingClientRect().width;"
            f" const settled = modal.getAnimations().every("
            f"  (a) => a.transitionProperty !== 'width' || a.playState === 'finished'"
            f" );"
            f" return settled && Math.abs(w - {width_off}) <= 2;"
            f"}}",
            timeout=5_000,
        )

        # Android hardware/statusbar/input/Visual QA buttons are enabled
        for selector in (
            '[data-lt-action="nav_back"]',
            '[data-lt-action="open_notifications"]',
            '[data-lt-action="swipe_prev"]',
            '[data-lt-action="wake_or_power"]',
            '[data-lt-action="rotate_toggle"]',
            '[data-lt-popover="text"]',
            '[data-lt-action="visual_qa"]',
        ):
            assert not page.locator(selector).is_disabled(), selector

        # Clicking 戻る dispatches POST /api/devices/mock-android-01/action {action: "nav_back"}
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/action"),
            timeout=5_000,
        ) as back_resp:
            page.click('[data-lt-action="nav_back"]')
        assert back_resp.value.status == 200
        assert back_resp.value.request.post_data_json["action"] == "nav_back"

        # Clicking 通知ドロワー dispatches action: "open_notifications"
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/action"),
            timeout=5_000,
        ) as notif_resp:
            page.click('[data-lt-action="open_notifications"]')
        assert notif_resp.value.status == 200
        assert notif_resp.value.request.post_data_json["action"] == "open_notifications"

        # Open ⚡ ショートカット popover and click items
        page.click('[data-lt-popover="shortcuts"]')
        assert page.locator("#liveTouchShortcutsPopover").is_visible()

        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/action"),
            timeout=5_000,
        ) as vol_resp:
            page.click('#liveTouchShortcutsPopover [data-lt-action="volume_up"]')
        assert vol_resp.value.status == 200
        assert vol_resp.value.request.post_data_json["action"] == "volume_up"

        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/action"),
            timeout=5_000,
        ) as open_url_resp:
            page.click('#liveTouchShortcutsPopover [data-lt-action="open_url"]')
        assert open_url_resp.value.status == 200
        open_url_payload = open_url_resp.value.request.post_data_json
        assert open_url_payload["action"] == "open_url"
        assert open_url_payload["params"]["url"] == "http://localhost:3000"
        page.wait_for_selector("#liveTouchShortcutsPopover", state="hidden", timeout=5_000)

        # Text input popover submits POST /api/devices/mock-android-01/input-text
        page.click('[data-lt-popover="text"]')
        assert page.locator("#liveTouchTextPopover").is_visible()
        page.fill("#liveTouchTextInput", "SAVE20")
        page.check("#liveTouchTextClear")
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/input-text"),
            timeout=5_000,
        ) as text_resp:
            page.click("#btnLiveTouchSendText")
        assert text_resp.value.status == 200
        assert text_resp.value.request.post_data_json == {
            "text": "SAVE20",
            "clear_first": True,
        }
        page.wait_for_selector("#liveTouchTextPopover", state="hidden", timeout=5_000)

        # Visual QA button triggers POST /api/qa/visual for current device
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ) as vqa_resp:
            page.click('[data-lt-action="visual_qa"]')
        assert vqa_resp.value.status == 200
        assert vqa_resp.value.request.post_data_json["serials"] == ["mock-android-01"]

        # Hotkey Alt+H dispatches nav_home
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-01/action"),
            timeout=5_000,
        ) as home_resp:
            page.keyboard.press("Alt+h")
        assert home_resp.value.status == 200
        assert home_resp.value.request.post_data_json["action"] == "nav_home"

        # Escape closes an open popover FIRST before closing the modal
        page.click('[data-lt-popover="hotkeys"]')
        assert page.locator("#liveTouchHotkeysPopover").is_visible()
        page.keyboard.press("Escape")
        assert not page.locator("#liveTouchHotkeysPopover").is_visible()
        assert page.locator("#liveTouchModal[open]").is_visible()

        # Second Escape closes the modal
        page.keyboard.press("Escape")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        # 2. Open Live Touch modal for Mock iOS device (iPhone 15 Pro (Mock))
        page.click('.device-card[data-serial="mock-ios-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        for selector in (
            '[data-lt-action="nav_back"]',
            '[data-lt-action="nav_home"]',
            '[data-lt-action="open_notifications"]',
            '[data-lt-action="swipe_prev"]',
            '[data-lt-action="wake_or_power"]',
            '[data-lt-action="rotate_toggle"]',
            '[data-lt-popover="text"]',
        ):
            loc = page.locator(selector)
            assert loc.is_disabled(), selector
            assert "この端末では非対応" in (loc.get_attribute("title") or ""), selector

        # When WDA is offline, WDA-dependent [data-lt-cap] buttons are disabled
        # while Visual QA remains enabled if declared in dev.capabilities.
        assert not page.locator('[data-lt-action="visual_qa"]').is_disabled()
        assert page.locator("#liveTouchModal [data-lt-cap]").count() == 17
        assert page.locator("#liveTouchModal [data-lt-cap]:disabled").count() == 16

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)


@pytest.mark.ui_core
def test_live_touch_modal_stream_dimensions_sync_and_validation(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify initial orientation, postMessage security/validation, cache reset, and rotation."""
    import json

    with browser_page(1440, 900) as page:
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(
                status=200,
                content_type="text/html",
                body="<!doctype html><html><body>mock scrcpy</body></html>",
            ),
        )

        # Make mock-android-02 report landscape device dimensions (915x412) via /api/devices
        def _patch_devices_route(route) -> None:
            resp = route.fetch()
            devices = json.loads(resp.text())
            for dev in devices:
                if dev.get("serial") == "mock-android-02":
                    dev["width"] = 915
                    dev["height"] = 412
                    dev["viewport"] = "915x412 · 2.6x"
            route.fulfill(
                response=resp,
                body=json.dumps(devices),
                content_type="application/json",
            )

        page.route("**/api/devices", _patch_devices_route)
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        def post_from_live_iframe(payload: dict) -> None:
            iframe_frame = page.locator("#liveTouchIframe").element_handle().content_frame()
            assert iframe_frame is not None
            iframe_frame.wait_for_load_state("domcontentloaded")
            iframe_frame.evaluate(
                "(data) => window.parent.postMessage(data, '*')",
                payload,
            )

        # 1. Device already in landscape (mock-android-02: 915x412) opens as landscape immediately
        page.click('.device-card[data-serial="mock-android-02"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "landscape"
        landscape_initial_width = page.evaluate(
            "document.getElementById('liveTouchModal').getBoundingClientRect().width"
        )
        assert landscape_initial_width >= 900, landscape_initial_width

        # Pressing rotate_toggle on a screen that does NOT rotate must not flip out of phase
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.endswith("/api/devices/mock-android-02/action"),
            timeout=5_000,
        ) as noop_rot_resp:
            page.click('[data-lt-action="rotate_toggle"]')
        assert noop_rot_resp.value.status == 200
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "landscape"

        # Close landscape device
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        # 2. Portrait phone (mock-android-01: 412x915) opens as portrait
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "portrait"
        initial_portrait_css_var = page.evaluate(
            "document.getElementById('liveTouchModal')"
            ".style.getPropertyValue('--live-touch-modal-width').trim()"
        )

        # 3. Invalid messages (wrong source, wrong type, non-positive/non-finite/string dims)
        # must be strictly ignored
        page.evaluate(
            """() => {
                // Wrong source: parent window
                window.postMessage(
                    { type: 'devicelab:scrcpy-dimensions', width: 1920, height: 1080 },
                    '*'
                );
                // Wrong source: null
                window.dispatchEvent(
                    new MessageEvent('message', {
                        source: null,
                        data: { type: 'devicelab:scrcpy-dimensions', width: 1920, height: 1080 },
                    })
                );
                // Wrong source: separate decoy iframe
                const decoy = document.createElement('iframe');
                decoy.id = 'decoyTestIframe';
                document.body.appendChild(decoy);
                window.dispatchEvent(
                    new MessageEvent('message', {
                        source: decoy.contentWindow,
                        data: { type: 'devicelab:scrcpy-dimensions', width: 1920, height: 1080 },
                    })
                );
                decoy.remove();
            }"""
        )
        for bad_payload in (
            {"type": "other:dimensions", "width": 1920, "height": 1080},
            {"type": "devicelab:scrcpy-dimensions", "width": 0, "height": 1080},
            {"type": "devicelab:scrcpy-dimensions", "width": -1920, "height": 1080},
            {"type": "devicelab:scrcpy-dimensions", "width": 1920, "height": 0},
            {"type": "devicelab:scrcpy-dimensions", "width": "1920", "height": "1080"},
            {"type": "devicelab:scrcpy-dimensions", "width": None, "height": 1080},
        ):
            post_from_live_iframe(bad_payload)
        # Also test NaN and Infinity directly from the iframe
        iframe_frame = page.locator("#liveTouchIframe").element_handle().content_frame()
        assert iframe_frame is not None
        iframe_frame.wait_for_load_state("domcontentloaded")
        iframe_frame.evaluate(
            """() => {
                window.parent.postMessage(
                    { type: 'devicelab:scrcpy-dimensions', width: NaN, height: 1080 }, '*'
                );
                window.parent.postMessage(
                    { type: 'devicelab:scrcpy-dimensions', width: Infinity, height: 1080 }, '*'
                );
                window.parent.postMessage(
                    { type: 'devicelab:scrcpy-dimensions', width: 1920, height: -Infinity }, '*'
                );
            }"""
        )
        # Wait a tick for all postMessage tasks to drain and confirm state is unchanged
        page.evaluate("() => new Promise((r) => setTimeout(r, 50))")
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "portrait"
        assert (
            page.evaluate(
                "document.getElementById('liveTouchModal')"
                ".style.getPropertyValue('--live-touch-modal-width').trim()"
            )
            == initial_portrait_css_var
        )

        # 4. Valid landscape postMessage from iframe updates orientation & exact aspect width
        post_from_live_iframe(
            {"type": "devicelab:scrcpy-dimensions", "width": 1920, "height": 1080}
        )
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal').dataset.orientation === 'landscape'",
            timeout=5_000,
        )
        landscape_css_var = page.evaluate(
            "document.getElementById('liveTouchModal')"
            ".style.getPropertyValue('--live-touch-modal-width').trim()"
        )
        assert landscape_css_var != initial_portrait_css_var

        # Valid portrait postMessage with distinct aspect (1080x2400) updates back to portrait
        post_from_live_iframe(
            {"type": "devicelab:scrcpy-dimensions", "width": 1080, "height": 2400}
        )
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal').dataset.orientation === 'portrait'",
            timeout=5_000,
        )

        # Set landscape again before closing to verify reset on close
        post_from_live_iframe(
            {"type": "devicelab:scrcpy-dimensions", "width": 1920, "height": 1080}
        )
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal').dataset.orientation === 'landscape'",
            timeout=5_000,
        )

        # 5. Closing modal resets cached stream dimensions so reopening does not leak landscape
        page.keyboard.press("Escape")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)

        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        assert page.get_attribute("#liveTouchModal", "data-orientation") == "portrait"
        reopened_css_var = page.evaluate(
            "document.getElementById('liveTouchModal')"
            ".style.getPropertyValue('--live-touch-modal-width').trim()"
        )
        assert reopened_css_var == initial_portrait_css_var

        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)


@pytest.mark.ui_core
def test_live_touch_iframe_load_requests_dimensions(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify iframe load requests dimensions, syncs on response, and ignores close/about:blank."""
    mock_embed_html = """<!doctype html>
<html>
  <body>
    <script>
      window.__dimRequests = [];
      window.addEventListener('message', (event) => {
        if (event.data && event.data.type === 'devicelab:request-dimensions') {
          window.__dimRequests.push(event.data);
          window.parent.postMessage(
            { type: 'devicelab:scrcpy-dimensions', width: 1920, height: 1080 },
            '*'
          );
        }
      });
    </script>
    mock scrcpy embed
  </body>
</html>"""

    with browser_page(1440, 900) as page:
        page.route(
            "**/embed.html*",
            lambda route: route.fulfill(
                status=200,
                content_type="text/html",
                body=mock_embed_html,
            ),
        )

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # Track any postMessage attempts to about:blank when the iframe resets on modal close
        page.evaluate(
            """() => {
                window.__blankLoadCount = 0;
                window.__blankDimRequests = [];
                window.__blankPostMessageCalls = 0;
                const iframe = document.getElementById('liveTouchIframe');
                iframe.addEventListener(
                    'load',
                    () => {
                        const rawSrc = (iframe.getAttribute('src') || '').trim().toLowerCase();
                        const resolvedSrc = (iframe.src || '').trim().toLowerCase();
                        if (
                            rawSrc.startsWith('about:blank') ||
                            resolvedSrc.startsWith('about:blank')
                        ) {
                            window.__blankLoadCount += 1;
                            const win = iframe.contentWindow;
                            if (win) {
                                win.addEventListener('message', (ev) => {
                                    if (ev.data?.type === 'devicelab:request-dimensions') {
                                        window.__blankDimRequests.push(ev.data);
                                    }
                                });
                                const origPost = win.postMessage.bind(win);
                                win.postMessage = (msg, ...rest) => {
                                    if (msg?.type === 'devicelab:request-dimensions') {
                                        window.__blankPostMessageCalls += 1;
                                    }
                                    return origPost(msg, ...rest);
                                };
                            }
                        }
                    },
                    true
                );
            }"""
        )

        # 1. Open Live Touch modal on portrait device (mock-android-01: 412x915)
        page.click('.device-card[data-serial="mock-android-01"] .btn-open-fullscreen')
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        # 2. Iframe load triggers devicelab:request-dimensions and response syncs to landscape
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal').dataset.orientation === 'landscape'",
            timeout=5_000,
        )
        iframe_frame = page.locator("#liveTouchIframe").element_handle().content_frame()
        assert iframe_frame is not None
        received_requests = iframe_frame.evaluate("() => window.__dimRequests")
        assert received_requests == [{"type": "devicelab:request-dimensions"}], received_requests

        landscape_css_var = page.evaluate(
            "document.getElementById('liveTouchModal')"
            ".style.getPropertyValue('--live-touch-modal-width').trim()"
        )
        assert landscape_css_var
        page.wait_for_function(
            "() => document.getElementById('liveTouchModal').getBoundingClientRect().width >= 900",
            timeout=5_000,
        )

        # 3. Closing modal resets iframe to about:blank without sending request-dimensions
        page.click("#btnCloseLiveTouch")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        page.wait_for_function("() => window.__blankLoadCount >= 1", timeout=5_000)
        page.evaluate("() => new Promise((r) => setTimeout(r, 50))")
        assert page.evaluate("() => window.__blankDimRequests") == []
        assert page.evaluate("() => window.__blankPostMessageCalls") == 0


@pytest.mark.ui_qa
def test_url_history_bookmarks_and_two_tier_mode_bars(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify URL history/bookmark persistence in localStorage and 2-tier mode sub-bars."""
    import json

    with browser_page(1440, 900) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. Fresh state: default URL is http://localhost:3000 with no prototype routes
        assert page.input_value("#targetUrlInput") == "http://localhost:3000"
        preset_values = page.eval_on_selector_all(
            "#routePreset option", "opts => opts.map(o => o.value)"
        )
        for legacy_route in ("/checkout", "/pricing", "/dashboard", "/secure-pay"):
            assert not any(legacy_route in val for val in preset_values), preset_values

        # 2. Tier 2 in QA mode: #qaBar visible with QA actions; #fleetBar hidden
        assert page.locator("#qaBar").is_visible()
        assert not page.locator("#fleetBar").is_visible()
        assert page.locator("#qaBar #btnVisualQa").is_visible()
        assert page.locator("#qaBar #btnAuditBundle").is_visible()

        # 3. Sync a URL -> recorded in localStorage history; pin it via #btnPinUrl
        url_one = "http://localhost:3000/checkout"
        page.fill("#targetUrlInput", url_one)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
            timeout=5_000,
        ) as sync_one:
            page.click("#btnReloadAll")
        assert sync_one.value.status == 200
        page.wait_for_function(
            f"() => {{"
            f" const list = JSON.parse(localStorage.getItem('devicelab.urlHistory') || '[]');"
            f" return list[0] === {url_one!r};"
            f"}}",
            timeout=5_000,
        )

        page.click("#btnPinUrl")
        assert page.get_attribute("#btnPinUrl", "aria-pressed") == "true"

        # 4. Run Visual QA on a second URL -> prepended to history (newest first)
        url_two = "http://localhost:3000/pricing"
        page.fill("#targetUrlInput", url_two)
        assert page.get_attribute("#btnPinUrl", "aria-pressed") == "false"
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ) as vqa_two:
            page.click("#btnVisualQa")
        assert vqa_two.value.status == 200
        page.wait_for_function(
            f"() => {{"
            f" const list = JSON.parse(localStorage.getItem('devicelab.urlHistory') || '[]');"
            f" return list[0] === {url_two!r};"
            f"}}",
            timeout=5_000,
        )

        stored_history = json.loads(
            page.evaluate("localStorage.getItem('devicelab.urlHistory')") or "[]"
        )
        stored_pinned = json.loads(
            page.evaluate("localStorage.getItem('devicelab.pinnedUrls')") or "[]"
        )
        assert stored_history[:2] == [url_two, url_one]
        assert stored_pinned == [url_one]

        # 5. Reload page -> restores most recently used URL & bookmarks from localStorage
        page.reload(wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")
        assert page.input_value("#targetUrlInput") == url_two

        reloaded_options = page.eval_on_selector_all(
            "#routePreset option", "opts => opts.map(o => o.value)"
        )
        assert url_one in reloaded_options
        assert url_two in reloaded_options

        # 6. Selecting a URL from #routePreset populates #targetUrlInput & triggers sync
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
            timeout=5_000,
        ) as preset_sync:
            page.select_option("#routePreset", url_one)
        assert preset_sync.value.status == 200
        assert preset_sync.value.request.post_data_json["url"] == url_one
        assert page.input_value("#targetUrlInput") == url_one
        assert page.get_attribute("#btnPinUrl", "aria-pressed") == "true"

        # Unpin via #btnPinUrl persists to localStorage
        page.click("#btnPinUrl")
        assert page.get_attribute("#btnPinUrl", "aria-pressed") == "false"
        assert (
            json.loads(page.evaluate("localStorage.getItem('devicelab.pinnedUrls')") or "[]")
            == []
        )

        # 7. Switch to Fleet Dispatch -> #qaBar hidden, #fleetBar visible, URL-agnostic presets
        page.click('[data-mode="fleet"]')
        assert not page.locator("#qaBar").is_visible()
        assert page.locator("#fleetBar").is_visible()

        fleet_preset_vals = page.eval_on_selector_all(
            "#fleetPreset option", "opts => opts.map(o => o.value)"
        )
        expected_preset = (
            "現在の対象URLで全端末のレイアウト崩れ・tap領域・safe-areaを並列検証"
        )
        assert expected_preset in fleet_preset_vals
        assert not any("/checkout" in v or "/pricing" in v for v in fleet_preset_vals)

        page.select_option("#fleetPreset", expected_preset)
        assert page.input_value("#fleetInstruction") == expected_preset

        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/fleet/dispatch"),
            timeout=5_000,
        ) as dispatch_resp:
            page.click("#btnDispatchFleet")
        assert dispatch_resp.value.status == 200
        dispatch_payload = dispatch_resp.value.request.post_data_json
        assert dispatch_payload["instruction"] == expected_preset
        assert dispatch_payload["target_url"] == url_one


@pytest.mark.ui_qa
def test_compare_view_diff_strip_swap_sync_toggle_and_inspector_selection(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify Compare diff strip, Swap, Sync Scroll toggle, Compare Visual QA, and inspector."""
    with browser_page(1280, 800) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # Switch to Compare View
        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareSlots .compare-slot", timeout=5_000)
        page.wait_for_selector("#compareDiffStrip", timeout=5_000)

        # Set Slot 0 = mock-ios-01 (portrait phone), Slot 1 = mock-ipad-01 (landscape tablet)
        page.locator('.compare-select[data-slot="0"]').select_option("mock-ios-01")
        page.locator('.compare-select[data-slot="1"]').select_option("mock-ipad-01")
        slot2_serial = page.locator('.compare-select[data-slot="2"]').input_value()

        diff_text = page.locator("#compareDiffStrip").inner_text()
        assert "基準" in diff_text
        assert "iPhone 15 Pro" in diff_text
        assert "393×852" in diff_text
        assert "iPad Air" in diff_text
        assert "QA" in diff_text
        assert "ERR" in diff_text
        assert "LCP" in diff_text
        assert page.locator("#compareDiffStrip .compare-diff-target").count() == 2

        # Rotate (スロット回転) cycles [slot0, slot1, slot2] -> [slot1, slot2, slot0]
        assert page.locator("#btnCompareSwap").inner_text().strip() == "スロット回転"
        page.click("#btnCompareSwap")
        assert page.locator('.compare-select[data-slot="0"]').input_value() == "mock-ipad-01"
        assert page.locator('.compare-select[data-slot="1"]').input_value() == slot2_serial
        assert page.locator('.compare-select[data-slot="2"]').input_value() == "mock-ios-01"
        rotated_diff = page.locator("#compareDiffStrip").inner_text()
        assert (
            page.locator("#compareDiffStrip .compare-diff-baseline").get_attribute(
                "data-baseline-serial"
            )
            == "mock-ipad-01"
        )
        assert "1180×820" in rotated_diff

        # Clicking either Compare pane updates the right-side Device Inspector selection
        right_slot = page.locator('#compareSlots .compare-slot[data-slot="2"]')
        right_slot.click()
        assert "mock-ios-01" in page.locator("#inspectorDeviceMeta").inner_text()

        left_slot = page.locator('#compareSlots .compare-slot[data-slot="0"]')
        left_slot.click()
        assert "mock-ipad-01" in page.locator("#inspectorDeviceMeta").inner_text()

        # Sync Scroll toggle OFF scrolls only the selected device instead of all 3
        assert page.get_attribute("#btnCompareSyncScroll", "aria-pressed") == "true"
        page.click("#btnCompareSyncScroll")
        assert page.get_attribute("#btnCompareSyncScroll", "aria-pressed") == "false"

        scroll_urls: list[str] = []
        page.on(
            "request",
            lambda req: scroll_urls.append(req.url)
            if req.method == "POST" and "/scroll" in req.url
            else None,
        )
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/scroll" in r.url,
            timeout=5_000,
        ):
            page.click('[data-scroll-preset="50"]')
        page.wait_for_timeout(200)
        assert len(scroll_urls) == 1
        assert "mock-ipad-01" in scroll_urls[0]

        # Toggle Sync Scroll back ON
        page.click("#btnCompareSyncScroll")
        assert page.get_attribute("#btnCompareSyncScroll", "aria-pressed") == "true"

        # Compare Visual QA runs scoped to compared devices and aligns bboxes cleanly
        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ) as vqa_resp:
            page.click("#btnCompareVisualQa")
        assert vqa_resp.value.status == 200
        sent_serials = vqa_resp.value.request.post_data_json.get("serials")
        assert set(sent_serials) == {
            page.locator(f'.compare-select[data-slot="{i}"]').input_value() for i in range(3)
        }

        page.wait_for_selector(
            '.compare-slot[data-serial="mock-ios-01"] .qa-bbox[data-issue-id="ios-safe-area"]',
            timeout=5_000,
        )
        overlay_check = page.evaluate(
            """() => {
                const frame = document.querySelector(
                    '.compare-slot[data-serial="mock-ios-01"] .compare-shot-wrap'
                );
                const overlay = frame.querySelector('.preview-overlay-layer');
                const bbox = frame.querySelector('.qa-bbox');
                const fr = frame.getBoundingClientRect();
                const ov = overlay.getBoundingClientRect();
                const bb = bbox.getBoundingClientRect();
                return {
                    overlayInsideFrame:
                        ov.left >= fr.left - 2 && ov.right <= fr.right + 2
                        && ov.top >= fr.top - 2 && ov.bottom <= fr.bottom + 2,
                    bboxInsideOverlay:
                        bb.left >= ov.left - 2 && bb.right <= ov.right + 2
                        && bb.top >= ov.top - 2 && bb.bottom <= ov.bottom + 2,
                };
            }"""
        )
        assert overlay_check["overlayInsideFrame"], overlay_check
        assert overlay_check["bboxInsideOverlay"], overlay_check


@pytest.mark.ui_qa
def test_audit_bundle_modal_summary_breakdown_and_actions_mixed_os(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify Audit Bundle modal overview, mixed-OS breakdown, and one-click actions."""
    with browser_page(1280, 800) as page:
        page.add_init_script(
            """
            window.__copiedAuditTexts = [];
            Object.defineProperty(navigator, 'clipboard', {
              value: {
                writeText: async (text) => {
                  window.__copiedAuditTexts.push(text);
                },
              },
              configurable: true,
            });
            """
        )
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # Run Visual QA on /checkout so mixed Android + iOS devices have PASS/QA/ERR states
        page.fill("#targetUrlInput", "http://localhost:3000/checkout")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/visual"),
            timeout=5_000,
        ):
            page.click("#btnVisualQa")

        # Open Audit Bundle modal and switch scope to 'all' (2 Android + 2 Mock iOS)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ):
            page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=5_000)

        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ):
            page.click('[data-scope="all"]')

        page.wait_for_function(
            "() => document.querySelectorAll('#auditDeviceStrip .audit-device-chip')"
            ".length === 4",
            timeout=5_000,
        )

        # Summary bar shows URL, timestamp, device count, and PASS / QA / ERR badges
        summary_bar_text = page.locator("#auditSummaryBar").inner_text()
        assert "http://localhost:3000/checkout" in summary_bar_text
        assert "4台" in summary_bar_text
        badges_text = page.locator("#auditSummaryBadges").inner_text()
        assert "PASS 2" in badges_text
        assert "QA 1" in badges_text
        assert "ERR 1" in badges_text

        # Per-device strip renders mixed Android + Mock iOS (capabilities: ["visual_qa"])
        strip_text = page.locator("#auditDeviceStrip").inner_text()
        assert "Pixel 8 Pro" in strip_text
        assert "Xiaomi 15 HyperOS" in strip_text
        assert "iPhone 15 Pro" in strip_text
        assert "iPad Air 11" in strip_text
        assert "visual_qa" in strip_text

        # Switch to fix-plan.md tab: device breakdown remains visible alongside Markdown preview
        page.click('[data-preview="md"]')
        assert page.locator("#auditDeviceStrip").is_visible()
        md_text = page.locator("#auditModalBody pre").text_content() or ""
        assert "DeviceLab Audit Report" in md_text

        # Verify one-click actions: ZIP ダウンロード, Markdown コピー, 最新履歴から再表示
        zip_btn = page.locator("#btnDownloadZip")
        assert "ZIP" in zip_btn.inner_text()
        assert "/archive" in (zip_btn.get_attribute("href") or "")

        page.click("#btnCopyMd")
        page.wait_for_function("() => window.__copiedAuditTexts.length >= 1", timeout=5_000)
        copied_md = page.evaluate("() => window.__copiedAuditTexts[0]")
        assert "DeviceLab Audit Report" in copied_md

        with page.expect_response(
            lambda r: r.request.method == "GET" and "/api/audit-bundles" in r.url,
            timeout=5_000,
        ):
            page.click("#btnAuditReloadLatest")
        assert page.locator("#auditModal[open]").is_visible()
        assert page.locator("#auditDeviceStrip .audit-device-chip").count() == 4


@pytest.mark.ui_core
def test_wcag_landmarks_headings_tablists_accordions_and_labels(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify WCAG 2.2 landmarks, heading hierarchy, tablists, 5 accordions, and labels."""
    with browser_page(1280, 800) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. Landmarks & single h1 -> h2 -> h3 heading hierarchy
        structure = page.evaluate(
            """() => {
                const header = document.querySelector('header');
                const main = document.querySelector('main');
                const inspector = document.querySelector('aside#inspectorDrawer');
                const visibleHeadings = [...document.querySelectorAll('h1, h2, h3, h4, h5, h6')]
                    .filter((el) => !el.closest('dialog:not([open])'))
                    .map((el) => ({
                        level: Number(el.tagName[1]),
                        text: el.textContent.trim(),
                    }));
                const allH1s = [...document.querySelectorAll('h1')].length;
                return {
                    hasHeader: Boolean(header && header.getAttribute('aria-label')),
                    hasMain: Boolean(main && main.getAttribute('aria-label')),
                    hasInspector: Boolean(inspector && inspector.getAttribute('aria-label')),
                    allH1s,
                    visibleHeadings,
                };
            }"""
        )
        assert structure["hasHeader"]
        assert structure["hasMain"]
        assert structure["hasInspector"]
        assert structure["allH1s"] == 1
        levels = [h["level"] for h in structure["visibleHeadings"]]
        assert levels[0] == 1
        assert 2 in levels and 3 in levels
        for prev_lvl, curr_lvl in zip(levels, levels[1:], strict=False):
            assert curr_lvl <= prev_lvl + 1, structure["visibleHeadings"]

        # 2. Toggle-group / aria-pressed semantics on workspace mode & view switchers,
        #    plus toolbar/region roles on #gridToolbar & #compareDiffStrip
        mode_group = page.locator('[role="group"][aria-label="Workspace mode"]')
        assert mode_group.locator("button[data-mode]").count() == 3
        assert mode_group.locator('[role="tab"]').count() == 0
        assert page.get_attribute('[data-mode="overview"]', "aria-pressed") == "false"
        assert page.get_attribute('[data-mode="qa"]', "aria-pressed") == "true"
        assert page.get_attribute('[data-mode="fleet"]', "aria-pressed") == "false"
        assert page.get_attribute('[data-mode="qa"]', "aria-selected") is None
        assert page.get_attribute('[data-mode="qa"]', "aria-controls") is None

        # Keyboard Space/Enter activation switches mode & updates aria-pressed
        page.locator('[data-mode="fleet"]').focus()
        page.keyboard.press("Enter")
        assert page.get_attribute('[data-mode="fleet"]', "aria-pressed") == "true"
        assert page.get_attribute('[data-mode="qa"]', "aria-pressed") == "false"
        assert page.locator("#fleetBar").is_visible()
        page.locator('[data-mode="qa"]').focus()
        page.keyboard.press("Space")
        assert page.get_attribute('[data-mode="qa"]', "aria-pressed") == "true"
        assert page.get_attribute('[data-mode="fleet"]', "aria-pressed") == "false"

        view_group = page.locator('[role="group"][aria-label="View layout"]')
        assert view_group.locator("button[data-view]").count() == 2
        assert view_group.locator('[role="tab"]').count() == 0
        assert page.get_attribute('[data-view="grid"]', "aria-pressed") == "true"
        assert page.get_attribute('[data-view="compare"]', "aria-pressed") == "false"
        assert page.get_attribute('[data-view="grid"]', "aria-selected") is None
        assert page.get_attribute('[data-view="grid"]', "aria-controls") is None

        assert page.get_attribute("#gridToolbar", "role") == "toolbar"
        assert page.get_attribute("#gridToolbar", "aria-label") == "Grid Layout Controls"
        assert page.get_attribute("#compareDiffStrip", "role") == "region"
        assert page.get_attribute("#compareDiffStrip", "aria-live") == "polite"
        assert (
            page.get_attribute("#compareDiffStrip", "aria-label")
            == "Left vs Right comparison summary"
        )

        page.locator('[data-view="compare"]').focus()
        page.keyboard.press("Enter")
        assert page.get_attribute('[data-view="compare"]', "aria-pressed") == "true"
        assert page.get_attribute('[data-view="grid"]', "aria-pressed") == "false"
        assert page.locator("#compareView").is_visible()
        page.locator('[data-view="grid"]').focus()
        page.keyboard.press("Space")
        assert page.get_attribute('[data-view="grid"]', "aria-pressed") == "true"
        assert page.get_attribute('[data-view="compare"]', "aria-pressed") == "false"

        # 2b. Audit preview tablist, roving tabindex, and #auditModalBody tabpanel semantics
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        audit_tablist = page.locator('[role="tablist"][aria-label="Audit preview tab"]')
        assert audit_tablist.locator('[role="tab"]').count() == 4
        assert page.get_attribute("#auditTabSheet", "aria-selected") == "true"
        assert page.get_attribute("#auditTabSheet", "tabindex") == "0"
        assert page.get_attribute("#auditTabMd", "aria-selected") == "false"
        assert page.get_attribute("#auditTabMd", "tabindex") == "-1"
        assert page.get_attribute("#auditTabJson", "aria-selected") == "false"
        assert page.get_attribute("#auditTabJson", "tabindex") == "-1"
        assert page.get_attribute("#auditTabDiff", "aria-selected") == "false"
        assert page.get_attribute("#auditTabDiff", "tabindex") == "-1"
        assert page.get_attribute("#auditModalBody", "role") == "tabpanel"
        assert page.get_attribute("#auditModalBody", "tabindex") == "0"
        assert page.get_attribute("#auditModalBody", "aria-labelledby") == "auditTabSheet"

        page.locator("#auditTabSheet").focus()
        page.keyboard.press("ArrowRight")
        assert page.evaluate("document.activeElement?.id") == "auditTabMd"
        assert page.get_attribute("#auditTabMd", "aria-selected") == "true"
        assert page.get_attribute("#auditTabMd", "tabindex") == "0"
        assert page.get_attribute("#auditTabSheet", "tabindex") == "-1"
        assert page.get_attribute("#auditModalBody", "aria-labelledby") == "auditTabMd"

        page.keyboard.press("End")
        assert page.evaluate("document.activeElement?.id") == "auditTabDiff"
        assert page.get_attribute("#auditTabDiff", "aria-selected") == "true"
        assert page.get_attribute("#auditTabDiff", "tabindex") == "0"
        assert page.get_attribute("#auditTabMd", "tabindex") == "-1"
        assert page.get_attribute("#auditModalBody", "aria-labelledby") == "auditTabDiff"

        page.keyboard.press("ArrowLeft")
        assert page.evaluate("document.activeElement?.id") == "auditTabJson"
        assert page.get_attribute("#auditModalBody", "aria-labelledby") == "auditTabJson"

        page.keyboard.press("Home")
        assert page.evaluate("document.activeElement?.id") == "auditTabSheet"
        assert page.get_attribute("#auditTabSheet", "aria-selected") == "true"
        assert page.get_attribute("#auditTabSheet", "tabindex") == "0"
        assert page.get_attribute("#auditTabJson", "tabindex") == "-1"
        assert page.get_attribute("#auditModalBody", "aria-labelledby") == "auditTabSheet"

        page.click("#auditTabJson")
        assert page.get_attribute("#auditTabJson", "aria-selected") == "true"
        assert page.get_attribute("#auditTabJson", "tabindex") == "0"
        assert page.get_attribute("#auditModalBody", "aria-labelledby") == "auditTabJson"

        page.click("#auditTabSheet")
        assert page.get_attribute("#auditModalBody", "aria-labelledby") == "auditTabSheet"
        page.click("#btnCloseAuditModal")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

        # 3. All 5 right-side inspector accordions have aria-expanded & aria-controls
        accordion_keys = ["visual-qa", "fleet-job", "console-net", "live-touch", "hardware"]
        for key in accordion_keys:
            trigger = page.locator(f'[data-accordion-toggle="{key}"]')
            assert trigger.count() == 1
            assert trigger.get_attribute("aria-controls") == f"accordion-panel-{key}"
            assert trigger.get_attribute("aria-expanded") in {"true", "false"}
            panel = page.locator(f"#accordion-panel-{key}")
            assert panel.count() == 1
            assert panel.get_attribute("role") == "region"

        # Keyboard toggle on Hardware accordion updates aria-expanded & preserves focus
        hw_trigger = page.locator('[data-accordion-toggle="hardware"]')
        assert hw_trigger.get_attribute("aria-expanded") == "false"
        hw_trigger.focus()
        page.keyboard.press("Enter")
        assert (
            page.get_attribute('[data-accordion-toggle="hardware"]', "aria-expanded")
            == "true"
        )
        focused_toggle = page.evaluate(
            "document.activeElement?.getAttribute('data-accordion-toggle')"
        )
        assert focused_toggle == "hardware"

        # 4. Icon-only buttons in .live-touch-toolbar and modal headers have aria-label,
        #    and all decorative SVGs have aria-hidden="true"
        toolbar_audit = page.evaluate(
            """() => {
                const ltBtns = [
                    ...document.querySelectorAll('.live-touch-toolbar .lt-tool-btn'),
                ];
                const missingLabels = ltBtns
                    .filter((b) => !(b.getAttribute('aria-label') || '').trim())
                    .map((b) => b.outerHTML);
                const svgsWithoutHidden = [...document.querySelectorAll('svg')]
                    .filter((s) => s.getAttribute('aria-hidden') !== 'true')
                    .map((s) => s.outerHTML);
                const closeBtns = [
                    document.getElementById('btnCloseAuditModal'),
                    document.getElementById('btnCloseLiveTouch'),
                    ...document.querySelectorAll('[data-lt-close-popover]'),
                ];
                const missingCloseLabels = closeBtns
                    .filter((b) => !b || !(b.getAttribute('aria-label') || '').trim())
                    .length;
                return {
                    toolbarCount: ltBtns.length,
                    missingLabels,
                    svgsWithoutHidden,
                    missingCloseLabels,
                };
            }"""
        )
        assert toolbar_audit["toolbarCount"] >= 10
        assert toolbar_audit["missingLabels"] == []
        assert toolbar_audit["svgsWithoutHidden"] == []
        assert toolbar_audit["missingCloseLabels"] == 0

        # 5. Programmatic labels on key form inputs & selects
        labeled_controls = page.evaluate(
            """() => {
                const ids = [
                    'routePreset',
                    'targetUrlInput',
                    'liveIntervalSelect',
                    'fleetPreset',
                    'fleetInstruction',
                    'syncScrollSlider',
                    'auditHistorySelect',
                    'liveTouchTextInput',
                ];
                return ids.map((id) => {
                    const el = document.getElementById(id);
                    const hasLabel = Boolean(
                        el && (
                            document.querySelector(`label[for="${id}"]`) ||
                            (el.getAttribute('aria-label') || '').trim()
                        )
                    );
                    return { id, hasLabel };
                });
            }"""
        )
        assert all(item["hasLabel"] for item in labeled_controls), labeled_controls


@pytest.mark.ui_core
def test_wcag_keyboard_focus_visibility_navigation_and_restoration(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify :focus-visible rings, nested card keyboard activation, and dialog/popover focus."""
    with browser_page(1280, 800) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # 1. Keyboard Tab triggers visible :focus-visible outline on interactive controls
        page.locator("#targetUrlInput").focus()
        page.keyboard.press("Tab")
        focus_style = page.evaluate(
            """() => {
                const el = document.activeElement;
                const cs = getComputedStyle(el);
                return {
                    id: el.id,
                    matchesFocusVisible: el.matches(':focus-visible'),
                    outlineStyle: cs.outlineStyle,
                    outlineWidth: parseFloat(cs.outlineWidth) || 0,
                };
            }"""
        )
        assert focus_style["id"] == "btnPinUrl", focus_style
        assert focus_style["matchesFocusVisible"], focus_style
        assert focus_style["outlineStyle"] != "none", focus_style
        assert focus_style["outlineWidth"] >= 2.0, focus_style

        # 2. Device card keyboard selection preserves focus and shows :focus-visible ring
        second_card = page.locator('.device-card[data-serial="mock-android-02"]')
        second_card.focus()
        page.keyboard.press("Space")
        assert page.get_attribute(
            '.device-card[data-serial="mock-android-02"]', "aria-current"
        ) == "true"
        assert (
            page.evaluate("document.activeElement?.getAttribute('data-serial')")
            == "mock-android-02"
        )

        # 3. Pressing Enter on nested .btn-open-fullscreen opens #liveTouchModal
        #    without colliding with card selection
        first_fs_btn = page.locator(
            '.device-card[data-serial="mock-android-01"] .btn-open-fullscreen'
        )
        first_fs_btn.focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)

        # Selected device remains mock-android-02 (no card selection collision)
        assert (
            page.locator(".device-card.is-selected").get_attribute("data-serial")
            == "mock-android-02"
        )

        # Modal has dialog semantics & focus moved inside
        modal_a11y = page.evaluate(
            """() => {
                const m = document.getElementById('liveTouchModal');
                return {
                    role: m.getAttribute('role'),
                    ariaModal: m.getAttribute('aria-modal'),
                    ariaLabelledby: m.getAttribute('aria-labelledby'),
                    focusInside: m.contains(document.activeElement),
                };
            }"""
        )
        assert modal_a11y == {
            "role": "dialog",
            "ariaModal": "true",
            "ariaLabelledby": "liveTouchTitle",
            "focusInside": True,
        }, modal_a11y

        # 4. Open Live Touch shortcuts popover via keyboard, then Escape restores trigger focus
        shortcuts_btn = page.locator('[data-lt-popover="shortcuts"]')
        shortcuts_btn.focus()
        page.keyboard.press("Enter")
        page.wait_for_selector("#liveTouchShortcutsPopover:not([hidden])", timeout=5_000)
        page.wait_for_function(
            "() => document.getElementById('liveTouchShortcutsPopover')"
            ".contains(document.activeElement)",
            timeout=5_000,
        )
        assert shortcuts_btn.get_attribute("aria-expanded") == "true"

        page.keyboard.press("Escape")
        assert not page.locator("#liveTouchShortcutsPopover").is_visible()
        assert shortcuts_btn.get_attribute("aria-expanded") == "false"
        assert (
            page.evaluate("document.activeElement?.getAttribute('data-lt-popover')")
            == "shortcuts"
        )

        # 5. Second Escape closes #liveTouchModal and restores focus to .btn-open-fullscreen
        page.keyboard.press("Escape")
        page.wait_for_selector("#liveTouchModal", state="hidden", timeout=5_000)
        page.wait_for_function(
            "() => document.activeElement?.getAttribute('data-fullscreen-serial')"
            " === 'mock-android-01'",
            timeout=5_000,
        )

        # 6. #auditModal dialog semantics, tablist preview, and Escape focus restoration
        audit_btn = page.locator("#btnAuditBundle")
        audit_btn.focus()
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ):
            page.keyboard.press("Enter")
        page.wait_for_selector("#auditModal[open]", timeout=5_000)
        audit_a11y = page.evaluate(
            """() => {
                const m = document.getElementById('auditModal');
                return {
                    role: m.getAttribute('role'),
                    ariaModal: m.getAttribute('aria-modal'),
                    ariaLabelledby: m.getAttribute('aria-labelledby'),
                    focusInside: m.contains(document.activeElement),
                };
            }"""
        )
        assert audit_a11y == {
            "role": "dialog",
            "ariaModal": "true",
            "ariaLabelledby": "auditModalTitle",
            "focusInside": True,
        }, audit_a11y

        # Tab from active preview tab (#auditTabSheet) into scrollable #auditModalBody
        page.locator("#auditTabSheet").focus()
        page.keyboard.press("Tab")
        audit_body_focus = page.evaluate(
            """() => {
                const el = document.activeElement;
                const cs = getComputedStyle(el);
                const rootCs = getComputedStyle(document.documentElement);
                return {
                    id: el.id,
                    matchesFocusVisible: el.matches(':focus-visible'),
                    outlineStyle: cs.outlineStyle,
                    outlineWidth: parseFloat(cs.outlineWidth) || 0,
                    outlineColor: cs.outlineColor,
                    outlineOffset: cs.outlineOffset,
                    rootColorScheme: rootCs.colorScheme,
                };
            }"""
        )
        assert audit_body_focus["id"] == "auditModalBody", audit_body_focus
        assert audit_body_focus["matchesFocusVisible"], audit_body_focus
        assert audit_body_focus["outlineStyle"] == "solid", audit_body_focus
        assert audit_body_focus["outlineWidth"] >= 2.0, audit_body_focus
        assert audit_body_focus["outlineColor"] == "rgb(56, 189, 248)", audit_body_focus
        assert audit_body_focus["outlineOffset"] == "-2px", audit_body_focus
        assert audit_body_focus["rootColorScheme"] == "dark", audit_body_focus

        page.keyboard.press("Escape")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)
        page.wait_for_function(
            "() => document.activeElement?.id === 'btnAuditBundle'",
            timeout=5_000,
        )


@pytest.mark.ui_core
def test_wcag_1280px_zero_horizontal_overflow_across_modes_and_views(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify zero horizontal document overflow at 1280px across Overview/Web QA/Fleet and views."""
    with browser_page(1280, 800) as page:
        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        for mode, views in (
            ("overview", ("grid",)),
            ("qa", ("grid", "compare")),
            ("fleet", ("grid",)),
        ):
            page.click(f'[data-mode="{mode}"]')
            for view in views:
                page.click(f'[data-view="{view}"]')
                if view == "compare":
                    page.wait_for_selector("#compareSlots .compare-slot", timeout=5_000)
                else:
                    page.wait_for_selector("#gridView:not([hidden])", timeout=5_000)
                metrics = page.evaluate(
                    """() => ({
                        innerWidth: window.innerWidth,
                        scrollWidth: document.documentElement.scrollWidth,
                    })"""
                )
                assert metrics["scrollWidth"] <= metrics["innerWidth"], (mode, view, metrics)


@pytest.mark.ui_qa
def test_wcag_320px_reflow_grid_toolbar_and_audit_modal(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify WCAG 2.2 SC 1.4.10 reflow at 320x640 and desktop preservation at 1280x800."""
    with browser_page(320, 640) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnToggleMobileChrome")
        page.click("#btnLiveMonitor")

        grid_metrics = page.evaluate(
            """() => {
                const switcher = document.getElementById('gridLayoutSwitcher');
                const swRect = switcher.getBoundingClientRect();
                return {
                    innerWidth: window.innerWidth,
                    scrollWidth: document.documentElement.scrollWidth,
                    switcherRight: swRect.right,
                    switcherLeft: swRect.left,
                    buttonCount: switcher.querySelectorAll('.seg-btn').length,
                };
            }"""
        )
        assert grid_metrics["scrollWidth"] == grid_metrics["innerWidth"] == 320, grid_metrics
        assert grid_metrics["switcherLeft"] >= 0, grid_metrics
        assert grid_metrics["switcherRight"] <= 320.5, grid_metrics
        assert grid_metrics["buttonCount"] == 3, grid_metrics

        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_selector("#btnToggleAuditDevices", state="visible", timeout=10_000)
        assert (
            page.locator("#btnToggleAuditDevices").get_attribute("aria-expanded")
            == "false"
        )
        assert page.locator("#auditDeviceStrip").is_hidden()

        page.click("#btnToggleAuditDevices")
        assert (
            page.locator("#btnToggleAuditDevices").get_attribute("aria-expanded")
            == "true"
        )
        page.wait_for_selector(
            "#auditDeviceStrip .audit-device-chip", state="visible", timeout=10_000
        )

        modal_metrics = page.evaluate(
            """() => {
                const modal = document.getElementById('auditModal');
                const title = document.getElementById('auditModalTitle');
                const header = modal.querySelector('.audit-modal__header');
                const controls = modal.querySelector('.audit-modal__controls');
                const footer = modal.querySelector('.audit-modal__footer');
                const strip = document.getElementById('auditDeviceStrip');
                const chips = Array.from(strip.querySelectorAll('.audit-device-chip'));
                const mRect = modal.getBoundingClientRect();
                const tRect = title.getBoundingClientRect();
                const sRect = strip.getBoundingClientRect();
                return {
                    modalScrollLeft: modal.scrollLeft,
                    modalOverflow: modal.scrollWidth - modal.clientWidth,
                    headerOverflow: header.scrollWidth - header.clientWidth,
                    controlsOverflow: controls.scrollWidth - controls.clientWidth,
                    footerOverflow: footer.scrollWidth - footer.clientWidth,
                    stripOverflow: strip.scrollWidth - strip.clientWidth,
                    titleVisible: (
                        tRect.width > 0
                        && tRect.height > 0
                        && tRect.left >= mRect.left - 1
                        && tRect.right <= mRect.right + 1
                    ),
                    chipCount: chips.length,
                    chipTops: chips.map((c) => Math.round(c.getBoundingClientRect().top)),
                    chipsWithinStrip: chips.every((c) => {
                        const r = c.getBoundingClientRect();
                        return r.left >= sRect.left - 1 && r.right <= sRect.right + 1;
                    }),
                };
            }"""
        )
        assert modal_metrics["modalScrollLeft"] == 0, modal_metrics
        assert modal_metrics["titleVisible"], modal_metrics
        assert modal_metrics["modalOverflow"] <= 0, modal_metrics
        assert modal_metrics["headerOverflow"] <= 0, modal_metrics
        assert modal_metrics["controlsOverflow"] <= 0, modal_metrics
        assert modal_metrics["footerOverflow"] <= 0, modal_metrics
        assert modal_metrics["stripOverflow"] <= 0, modal_metrics
        assert modal_metrics["chipCount"] == 4, modal_metrics
        assert modal_metrics["chipsWithinStrip"], modal_metrics
        tops = modal_metrics["chipTops"]
        assert all(tops[i] < tops[i + 1] for i in range(len(tops) - 1)), modal_metrics

        page.set_viewport_size({"width": 1280, "height": 800})
        desktop_metrics = page.evaluate(
            """() => {
                const modal = document.getElementById('auditModal');
                const header = modal.querySelector('.audit-modal__header');
                const title = document.getElementById('auditModalTitle');
                const headerRight = modal.querySelector('.audit-modal__header-right');
                const strip = document.getElementById('auditDeviceStrip');
                const chips = Array.from(strip.querySelectorAll('.audit-device-chip'));
                const toolbar = document.getElementById('gridToolbar');
                const meta = document.getElementById('gridLayoutMeta');
                const tbRight = toolbar.querySelector('.grid-toolbar__right');
                const tRect = title.getBoundingClientRect();
                const hrRect = headerRight.getBoundingClientRect();
                const chipTops = chips.map((c) => Math.round(c.getBoundingClientRect().top));
                return {
                    docOverflow: (
                        document.documentElement.scrollWidth - window.innerWidth
                    ),
                    modalOverflow: modal.scrollWidth - modal.clientWidth,
                    headerOverflow: header.scrollWidth - header.clientWidth,
                    stripOverflow: strip.scrollWidth - strip.clientWidth,
                    headerSingleRow: Math.abs(tRect.top - hrRect.top) < 20,
                    toolbarSingleRow: (
                        Math.abs(
                            meta.getBoundingClientRect().top
                            - tbRight.getBoundingClientRect().top
                        ) < 20
                    ),
                    chipCount: chips.length,
                    uniqueChipRows: new Set(chipTops).size,
                };
            }"""
        )
        assert desktop_metrics["docOverflow"] <= 0, desktop_metrics
        assert desktop_metrics["modalOverflow"] <= 0, desktop_metrics
        assert desktop_metrics["headerOverflow"] <= 0, desktop_metrics
        assert desktop_metrics["stripOverflow"] <= 0, desktop_metrics
        assert desktop_metrics["headerSingleRow"], desktop_metrics
        assert desktop_metrics["toolbarSingleRow"], desktop_metrics
        assert desktop_metrics["chipCount"] == 4, desktop_metrics
        assert desktop_metrics["uniqueChipRows"] == 1, desktop_metrics


@pytest.mark.ui_qa
def test_mobile_audit_modal_scroll_collapsible_overview_and_footer(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify unified scroll, collapsible overview, and pinned footer on mobile viewports."""
    measure_modal_js = """() => {
        const modal = document.getElementById('auditModal');
        const content = modal.querySelector('.audit-modal__content');
        const body = document.getElementById('auditModalBody');
        const footer = modal.querySelector('.audit-modal__footer');
        const strip = document.getElementById('auditDeviceStrip');
        const toggle = document.getElementById('btnToggleAuditDevices');
        const zipBtn = document.getElementById('btnDownloadZip');
        const closeBtn = footer.querySelector('form button[type="submit"]');
        const mRect = modal.getBoundingClientRect();
        const bRect = body.getBoundingClientRect();
        const fRect = footer.getBoundingClientRect();
        const zRect = zipBtn.getBoundingClientRect();
        const cRect = closeBtn.getBoundingClientRect();
        return {
            innerWidth: window.innerWidth,
            innerHeight: window.innerHeight,
            docOverflow: document.documentElement.scrollWidth - window.innerWidth,
            modalOverflow: modal.scrollWidth - modal.clientWidth,
            footerOverflow: footer.scrollWidth - footer.clientWidth,
            bodyHeight: bRect.height,
            contentScrollable: content.scrollHeight > content.clientHeight,
            contentOverflowY: getComputedStyle(content).overflowY,
            toggleDisplay: getComputedStyle(toggle).display,
            toggleText: toggle.innerText.trim(),
            toggleExpanded: toggle.getAttribute('aria-expanded'),
            stripHidden: strip.hidden,
            footerHeight: fRect.height,
            footerInModal: (
                fRect.height > 0
                && fRect.top >= mRect.top - 1
                && fRect.bottom <= mRect.bottom + 1
            ),
            footerInViewport: (
                fRect.top >= 0 && fRect.bottom <= window.innerHeight + 1
            ),
            zipVisible: zRect.width > 0 && zRect.height > 0,
            closeVisible: (
                cRect.width > 0
                && cRect.height > 0
                && cRect.right <= fRect.right + 1
            ),
        };
    }"""

    # 1. Mobile portrait (390x844) + orientation change to landscape (844x390)
    with browser_page(390, 844) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnToggleMobileChrome")
        page.click("#btnLiveMonitor")
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_selector("#auditModalBody .audit-sheet-img", timeout=10_000)

        portrait = page.evaluate(measure_modal_js)
        assert portrait["docOverflow"] <= 0, portrait
        assert portrait["modalOverflow"] <= 0, portrait
        assert portrait["footerOverflow"] <= 0, portrait
        assert portrait["toggleDisplay"] in ("flex", "inline-flex"), portrait
        assert "端末一覧 (4台)" in portrait["toggleText"], portrait
        assert portrait["toggleExpanded"] == "false", portrait
        assert portrait["stripHidden"] is True, portrait
        assert portrait["bodyHeight"] >= 200, portrait
        assert portrait["contentOverflowY"] == "auto", portrait
        assert portrait["footerInModal"], portrait
        assert portrait["footerInViewport"], portrait
        assert portrait["zipVisible"], portrait
        assert portrait["closeVisible"], portrait

        # Tab switching keeps body readable and footer visible
        for tab_id, expected_selector in (
            ("#auditTabMd", "#auditModalBody pre"),
            ("#auditTabJson", "#auditModalBody pre"),
            ("#auditTabSheet", "#auditModalBody .audit-sheet-img"),
        ):
            page.click(tab_id)
            page.wait_for_selector(expected_selector, timeout=5_000)
            tab_metrics = page.evaluate(measure_modal_js)
            assert tab_metrics["bodyHeight"] >= 200, (tab_id, tab_metrics)
            assert tab_metrics["footerInViewport"], (tab_id, tab_metrics)
            assert tab_metrics["modalOverflow"] <= 0, (tab_id, tab_metrics)

        # Expand device list, verify unified scroll & pinned footer
        page.click("#btnToggleAuditDevices")
        page.wait_for_selector(
            "#auditDeviceStrip .audit-device-chip", state="visible", timeout=5_000
        )
        expanded = page.evaluate(measure_modal_js)
        assert expanded["toggleExpanded"] == "true", expanded
        assert expanded["stripHidden"] is False, expanded
        assert expanded["bodyHeight"] >= 200, expanded
        assert expanded["contentScrollable"] is True, expanded
        assert expanded["footerInModal"], expanded
        assert expanded["footerInViewport"], expanded

        # Rotate to landscape (844x390) while expanded
        page.set_viewport_size({"width": 844, "height": 390})
        rotated = page.evaluate(measure_modal_js)
        assert rotated["docOverflow"] <= 0, rotated
        assert rotated["modalOverflow"] <= 0, rotated
        assert rotated["footerOverflow"] <= 0, rotated
        assert rotated["toggleExpanded"] == "true", rotated
        assert rotated["stripHidden"] is False, rotated
        assert rotated["bodyHeight"] >= 200, rotated
        assert rotated["contentScrollable"] is True, rotated
        assert rotated["footerInModal"], rotated
        assert rotated["footerInViewport"], rotated

    # 2. Fresh open on mobile landscape (844x390), then resize to desktop (1280x800)
    with browser_page(844, 390) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnToggleMobileChrome")
        page.click("#btnLiveMonitor")
        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_selector("#auditModalBody .audit-sheet-img", timeout=10_000)

        landscape = page.evaluate(measure_modal_js)
        assert landscape["docOverflow"] <= 0, landscape
        assert landscape["modalOverflow"] <= 0, landscape
        assert landscape["footerOverflow"] <= 0, landscape
        assert landscape["toggleDisplay"] in ("flex", "inline-flex"), landscape
        assert landscape["toggleExpanded"] == "false", landscape
        assert landscape["stripHidden"] is True, landscape
        assert landscape["bodyHeight"] >= 200, landscape
        assert landscape["footerInModal"], landscape
        assert landscape["footerInViewport"], landscape
        assert landscape["zipVisible"], landscape
        assert landscape["closeVisible"], landscape

        page.click("#auditTabMd")
        page.wait_for_selector("#auditModalBody pre", timeout=5_000)
        landscape_md = page.evaluate(measure_modal_js)
        assert landscape_md["bodyHeight"] >= 200, landscape_md
        assert landscape_md["footerInViewport"], landscape_md

        # Resize from compact collapsed state to desktop reveals device strip
        page.set_viewport_size({"width": 1280, "height": 800})
        page.wait_for_selector(
            "#auditDeviceStrip .audit-device-chip", state="visible", timeout=5_000
        )
        desktop = page.evaluate(measure_modal_js)
        assert desktop["toggleDisplay"] == "none", desktop
        assert desktop["stripHidden"] is False, desktop
        assert desktop["docOverflow"] <= 0, desktop
        assert desktop["modalOverflow"] <= 0, desktop


@pytest.mark.ui_core
def test_wcag_focus_not_obscured_and_sticky_scroll_padding(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify WCAG 2.2 SC 2.4.11 focus visibility and sticky scroll-padding-top sync."""
    inspect_focus_js = """() => {
        const el = document.activeElement;
        if (!el || el === document.body || el === document.documentElement) {
            return { active: false };
        }
        const topBar = document.querySelector('.top-bar');
        const topBarStyle = getComputedStyle(topBar);
        const topBarRect = topBar.getBoundingClientRect();
        const rect = el.getBoundingClientRect();
        const inTopBar = topBar.contains(el);
        const effectiveTop = (
            !inTopBar && topBarStyle.position === 'sticky'
                ? Math.max(0, topBarRect.bottom)
                : 0
        );
        const visTop = Math.max(rect.top, effectiveTop);
        const visBottom = Math.min(rect.bottom, window.innerHeight);
        const visLeft = Math.max(rect.left, 0);
        const visRight = Math.min(rect.right, window.innerWidth);
        const unobscuredHeight = Math.max(0, visBottom - visTop);
        const visibleWidth = Math.max(0, visRight - visLeft);
        const cx = Math.min(Math.max((visLeft + visRight) / 2, 1), window.innerWidth - 1);
        const cy = Math.min(Math.max((visTop + visBottom) / 2, 1), window.innerHeight - 1);
        const hit = document.elementFromPoint(cx, cy);
        const coveredByTopBar = Boolean(
            !inTopBar && hit && topBar.contains(hit)
        );
        const isCardContainer = el.classList.contains('device-card');
        const fullyInViewport = (
            rect.width > 0
            && rect.height > 0
            && rect.top >= -1
            && rect.bottom <= window.innerHeight + 1
            && rect.left >= -1
            && rect.right <= window.innerWidth + 1
        );
        const obscuredByStickyHeader = Boolean(
            !inTopBar
            && topBarStyle.position === 'sticky'
            && rect.top < topBarRect.bottom - 1
        );
        return {
            active: true,
            tag: el.tagName,
            id: el.id || '',
            className: typeof el.className === 'string' ? el.className : '',
            dataTab: el.getAttribute('data-tab') || '',
            dataGridLayout: el.getAttribute('data-grid-layout') || '',
            inTopBar,
            isCardContainer,
            fullyInViewport,
            unobscuredHeight: Math.round(unobscuredHeight),
            visibleWidth: Math.round(visibleWidth),
            coveredByTopBar,
            obscuredByStickyHeader,
            topBarPosition: topBarStyle.position,
            rectTop: Math.round(rect.top),
            rectBottom: Math.round(rect.bottom),
            topBarBottom: Math.round(topBarRect.bottom),
            viewportHeight: window.innerHeight,
        };
    }"""

    def check_tab_traversal(
        page: object,
        key: str,
        stop_pred: object,
        max_steps: int = 60,
    ) -> list[dict[str, object]]:
        visited: list[dict[str, object]] = []
        for _ in range(max_steps):
            info = page.evaluate(inspect_focus_js)
            assert info["active"], info
            visited.append(info)
            assert int(info["unobscuredHeight"]) > 0, info
            assert int(info["visibleWidth"]) > 0, info
            if not info["isCardContainer"]:
                assert info["fullyInViewport"], info
            assert not info["coveredByTopBar"], info
            assert not info["obscuredByStickyHeader"], info
            if stop_pred(info):
                break
            page.keyboard.press(key)
        return visited

    with browser_page(320, 640) as page:
        # 1. 320x640 mobile viewport: static .top-bar, 0px overflow, zero obscured controls
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnToggleMobileChrome")
        page.click("#btnToggleDrawer")
        page.click("#btnLiveMonitor")

        mobile_state = page.evaluate(
            """() => {
                const topBar = document.querySelector('.top-bar');
                const rootStyle = document.documentElement.style;
                return {
                    position: getComputedStyle(topBar).position,
                    stickyOffset: rootStyle.getPropertyValue('--sticky-top-offset').trim(),
                    scrollWidth: document.documentElement.scrollWidth,
                    innerWidth: window.innerWidth,
                };
            }"""
        )
        assert mobile_state["position"] == "static", mobile_state
        assert mobile_state["stickyOffset"] == "0px", mobile_state
        assert mobile_state["scrollWidth"] == mobile_state["innerWidth"] == 320, mobile_state

        page.locator("#accordion-trigger-visual-qa").scroll_into_view_if_needed()
        page.locator("#accordion-trigger-visual-qa").focus()
        mobile_visited = check_tab_traversal(
            page,
            "Shift+Tab",
            lambda item: bool(item["inTopBar"]),
        )
        assert any(item["inTopBar"] for item in mobile_visited), mobile_visited
        assert any(item["id"] == "btnToggleDrawer" for item in mobile_visited), mobile_visited
        assert len({item["dataTab"] for item in mobile_visited if item["dataTab"]}) == 5, (
            mobile_visited
        )
        assert any(
            "btn-open-fullscreen" in str(item["className"]) for item in mobile_visited
        ), mobile_visited
        assert len(
            {item["dataGridLayout"] for item in mobile_visited if item["dataGridLayout"]}
        ) == 3, mobile_visited

        # Forward Tab back down to #btnToggleDrawer on 320x640
        mobile_forward = check_tab_traversal(
            page,
            "Tab",
            lambda item: item["id"] == "btnToggleDrawer",
        )
        assert any(item["id"] == "btnToggleDrawer" for item in mobile_forward), mobile_forward

        # 2. 1024x600 tablet viewport: static .top-bar, zero obscured controls
        page.set_viewport_size({"width": 1024, "height": 600})
        page.wait_for_function(
            """() => {
                const pos = getComputedStyle(document.querySelector('.top-bar')).position;
                const off = document.documentElement.style
                    .getPropertyValue('--sticky-top-offset')
                    .trim();
                return pos === 'static' && off === '0px';
            }""",
            timeout=5_000,
        )
        page.locator("#btnToggleDrawer").scroll_into_view_if_needed()
        page.locator("#btnToggleDrawer").focus()
        tablet_visited = check_tab_traversal(
            page,
            "Shift+Tab",
            lambda item: bool(item["inTopBar"]),
        )
        assert any(item["inTopBar"] for item in tablet_visited), tablet_visited
        assert any(
            "btn-open-fullscreen" in str(item["className"]) for item in tablet_visited
        ), tablet_visited
        assert len(
            {item["dataGridLayout"] for item in tablet_visited if item["dataGridLayout"]}
        ) == 3, tablet_visited

        # 3. 1280x800 and 1440x900 desktop: sticky .top-bar + synced scroll-padding-top
        for width, height in ((1280, 800), (1440, 900)):
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_function(
                """() => {
                    const topBar = document.querySelector('.top-bar');
                    const h = Math.ceil(topBar.getBoundingClientRect().height);
                    const expected = `${h + 8}px`;
                    const off = document.documentElement.style
                        .getPropertyValue('--sticky-top-offset')
                        .trim();
                    return getComputedStyle(topBar).position === 'sticky' && off === expected;
                }""",
                timeout=5_000,
            )
            desktop_state = page.evaluate(
                """() => {
                    const topBar = document.querySelector('.top-bar');
                    const h = Math.ceil(topBar.getBoundingClientRect().height);
                    const expected = `${h + 8}px`;
                    const root = document.documentElement;
                    return {
                        position: getComputedStyle(topBar).position,
                        expected,
                        stickyOffset: root.style.getPropertyValue('--sticky-top-offset').trim(),
                        scrollPaddingTop: getComputedStyle(root).scrollPaddingTop,
                    };
                }"""
            )
            assert desktop_state["position"] == "sticky", (width, height, desktop_state)
            assert desktop_state["stickyOffset"] == desktop_state["expected"], (
                width,
                height,
                desktop_state,
            )
            assert desktop_state["scrollPaddingTop"] == desktop_state["expected"], (
                width,
                height,
                desktop_state,
            )

        page.set_viewport_size({"width": 1280, "height": 800})
        page.locator("#accordion-trigger-visual-qa").focus()
        desktop_visited = check_tab_traversal(
            page,
            "Shift+Tab",
            lambda item: bool(item["inTopBar"]),
        )
        assert any(item["inTopBar"] for item in desktop_visited), desktop_visited


@pytest.mark.ui_core
def test_wcag_nontext_contrast_interactive_control_borders(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify WCAG 2.2 SC 1.4.11 (>= 3.0:1) border contrast across interactive controls."""
    audit_js = r"""
    () => {
      function parseColor(str) {
        if (!str || str === 'transparent' || str === 'none') return [0, 0, 0, 0];
        const m = str.match(/rgba?\(([^)]+)\)/);
        if (!m) return null;
        const parts = m[1].split(',').map((s) => parseFloat(s.trim()));
        return [parts[0], parts[1], parts[2], parts.length > 3 ? parts[3] : 1];
      }
      function composite(fg, bg) {
        const a = fg[3];
        return [
          fg[0] * a + bg[0] * (1 - a),
          fg[1] * a + bg[1] * (1 - a),
          fg[2] * a + bg[2] * (1 - a),
          1,
        ];
      }
      function luminance([r, g, b]) {
        const [rs, gs, bs] = [r, g, b].map((v) => {
          const c = v / 255;
          return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * rs + 0.7152 * gs + 0.0722 * bs;
      }
      function contrast(c1, c2) {
        const l1 = luminance(c1);
        const l2 = luminance(c2);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      }
      function getEffectiveBg(el, includeSelf) {
        const layers = [];
        let cur = includeSelf ? el : el.parentElement;
        while (cur && cur.nodeType === 1) {
          const bg = parseColor(getComputedStyle(cur).backgroundColor);
          if (bg && bg[3] > 0) {
            layers.push(bg);
            if (bg[3] >= 0.999) break;
          }
          cur = cur.parentElement;
        }
        let acc = [9, 13, 22, 1];
        for (let i = layers.length - 1; i >= 0; i--) {
          acc = composite(layers[i], acc);
        }
        return acc;
      }
      function isVisible(el) {
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) {
          return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
      }
      const selector = [
        '.seg-group',
        '.seg-btn.is-active',
        '.control-input',
        '.control-select',
        '.btn',
        '.audit-filter-chip',
        '.lt-shortcut-item',
        '.lt-tool-btn.is-active',
      ].join(', ');
      const items = [];
      for (const el of document.querySelectorAll(selector)) {
        if (!isVisible(el)) continue;
        if (
          el.disabled
          || el.getAttribute('aria-disabled') === 'true'
          || el.classList.contains('is-disabled')
        ) {
          continue;
        }
        const cs = getComputedStyle(el);
        const parentBg = getEffectiveBg(el, false);
        const selfBg = getEffectiveBg(el, true);
        let borderColor = parseColor(cs.borderTopColor);
        const bw = parseFloat(cs.borderTopWidth) || 0;
        if (el.classList.contains('seg-btn') && el.classList.contains('is-active')) {
          const bsMatch = cs.boxShadow.match(/rgba?\([^)]+\)/);
          if (bsMatch) borderColor = parseColor(bsMatch[0]);
        } else if (bw === 0) {
          continue;
        }
        if (!borderColor || borderColor[3] === 0) continue;
        const borderRatio = contrast(composite(borderColor, parentBg), parentBg);
        const textColor = parseColor(cs.color);
        const textRatio = textColor ? contrast(composite(textColor, selfBg), selfBg) : null;
        items.push({
          id: el.id || '',
          classes: el.className,
          borderContrast: Number(borderRatio.toFixed(2)),
          textContrast: textRatio ? Number(textRatio.toFixed(2)) : null,
        });
      }
      return items;
    }
    """
    with browser_page(1440, 900) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)

        # Verify non-interactive device card keeps subtle --border (#1f2b40)
        unselected_card_border = page.evaluate(
            """() => {
                const cards = Array.from(document.querySelectorAll('.device-card'));
                const card = cards.find((c) => !c.classList.contains('is-selected'));
                return card ? getComputedStyle(card).borderTopColor : null;
            }"""
        )
        assert unselected_card_border == "rgb(31, 43, 64)", unselected_card_border

        # Audit Web QA Grid (with Live ON)
        views_results: dict[str, list[dict[str, object]]] = {}
        views_results["web_qa_grid"] = page.evaluate(audit_js)

        # Toggle Pin ON and Live OFF to audit both states
        page.click("#btnPinUrl")
        page.click("#btnLiveMonitor")
        views_results["pinned_and_live_off"] = page.evaluate(audit_js)
        page.click("#btnPinUrl")

        # Fleet Dispatch Grid
        page.click('[data-mode="fleet"]')
        page.wait_for_selector("#fleetBar:not([hidden])", timeout=5_000)
        views_results["fleet_dispatch"] = page.evaluate(audit_js)
        page.click('[data-mode="qa"]')

        # Compare View
        page.click('[data-view="compare"]')
        page.wait_for_selector("#compareSlots .compare-slot", timeout=5_000)
        views_results["compare"] = page.evaluate(audit_js)
        page.click('[data-view="grid"]')
        page.wait_for_selector("#gridView:not([hidden])", timeout=5_000)

        # Inspector Hardware tab (includes .btn-danger)
        page.click('[data-tab="hardware"]')
        page.wait_for_selector("#accordion-panel-hardware:not([hidden])", timeout=5_000)
        views_results["inspector_hardware"] = page.evaluate(audit_js)

        # Audit Bundle Modal
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ):
            page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=5_000)
        views_results["audit_modal"] = page.evaluate(audit_js)
        page.keyboard.press("Escape")
        page.wait_for_selector("#auditModal", state="hidden", timeout=5_000)

        # Live Touch Modal + Shortcuts Popover
        page.locator(".btn-open-fullscreen").first.click()
        page.wait_for_selector("#liveTouchModal[open]", timeout=5_000)
        page.click('[data-lt-popover="shortcuts"]')
        page.wait_for_selector("#liveTouchShortcutsPopover:not([hidden])", timeout=5_000)
        views_results["live_touch_modal"] = page.evaluate(audit_js)

        total_checked = 0
        for view_name, items in views_results.items():
            assert items, f"No controls audited in {view_name}"
            for item in items:
                total_checked += 1
                assert float(item["borderContrast"]) >= 3.0, (view_name, item)
                if item["textContrast"] is not None:
                    assert float(item["textContrast"]) >= 4.5, (view_name, item)
        assert total_checked >= 47, f"Expected >= 47 controls audited, got {total_checked}"


@pytest.mark.ui_qa
def test_audit_modal_regression_diff_tab(tmp_path: Path, browser_page: BrowserPageFactory) -> None:
    """Verify baseline selector, overview delta summary, Diff tab, and clearing baseline."""
    import json

    from backend.api_server import create_app

    output_dir = tmp_path

    base_dir = output_dir / "bundle-diff-base"
    base_dir.mkdir(parents=True, exist_ok=True)
    base_payload = {
        "schema": "devicelab.audit_bundle.v1",
        "generatedAt": "2026-12-11T10:00:00+00:00",
        "targetUrl": "http://localhost:3000/checkout",
        "route": "/checkout",
        "scope": "all",
        "sheetMode": "single",
        "contactSheetFiles": [],
        "devices": [
            {
                "device": "iPhone 15 Pro (Mock)",
                "serial": "mock-ios-01",
                "os": "iOS 18.4",
                "browser": "Safari 18",
                "viewport": "393x852 · 3x",
                "status": "QA",
                "latencyMs": 100,
                "lcpSec": 1.3,
                "qaIssues": [
                    {
                        "id": "ios-safe-area",
                        "label": "QA-01",
                        "severity": "warn",
                        "selector": "footer.checkout-sticky-bar",
                        "title": "Safe-area bottom overflow on sticky checkout bar",
                        "suggestion": "Add env(safe-area-inset-bottom)",
                    }
                ],
                "consoleErrors": [],
                "failedRequests": [],
            },
            {
                "device": "Xiaomi 15 HyperOS (Mock)",
                "serial": "mock-android-02",
                "os": "Android 17 (SDK 37)",
                "browser": "Chrome 134",
                "viewport": "393x873 · 3x",
                "status": "PASS",
                "latencyMs": 80,
                "lcpSec": 0.9,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [],
            },
        ],
    }
    (base_dir / "audit-bundle.json").write_text(
        json.dumps(base_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (base_dir / "fix-plan.md").write_text("# Baseline Report\n", encoding="utf-8")

    target_dir = output_dir / "bundle-diff-target"
    target_dir.mkdir(parents=True, exist_ok=True)
    target_payload = {
        "schema": "devicelab.audit_bundle.v1",
        "generatedAt": "2026-12-11T10:05:00+00:00",
        "targetUrl": "http://localhost:3000/checkout",
        "route": "/checkout",
        "scope": "all",
        "sheetMode": "single",
        "contactSheetFiles": [],
        "devices": [
            {
                "device": "iPhone 15 Pro (Mock)",
                "serial": "mock-ios-01",
                "os": "iOS 18.4",
                "browser": "Safari 18",
                "viewport": "393x852 · 3x",
                "status": "PASS",
                "latencyMs": 85,
                "lcpSec": 1.1,
                "qaIssues": [],
                "consoleErrors": [],
                "failedRequests": [],
            },
            {
                "device": "Xiaomi 15 HyperOS (Mock)",
                "serial": "mock-android-02",
                "os": "Android 17 (SDK 37)",
                "browser": "Chrome 134",
                "viewport": "393x873 · 3x",
                "status": "ERR",
                "latencyMs": 130,
                "lcpSec": 1.3,
                "qaIssues": [],
                "consoleErrors": [
                    {
                        "level": "error",
                        "message": "Uncaught TypeError: Cannot read properties of undefined",
                        "source": "checkout.js:142",
                    }
                ],
                "failedRequests": [],
            },
        ],
    }
    (target_dir / "audit-bundle.json").write_text(
        json.dumps(target_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (target_dir / "fix-plan.md").write_text("# Target Report\n", encoding="utf-8")

    app = create_app(driver_mode="mock", output_dir=output_dir)
    with run_uvicorn_server(app) as server_url, browser_page(1280, 800) as page:
        page.add_init_script(
            """
                window.__copiedTexts = [];
                Object.defineProperty(navigator, 'clipboard', {
                  value: {
                    writeText: async (text) => {
                      window.__copiedTexts.push(text);
                    },
                  },
                  configurable: true,
                });
                """
        )
        page.goto(f"{server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector("#gridView .device-card", timeout=10_000)

        page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=10_000)
        page.wait_for_function(
            """() => {
                    const sel = document.getElementById('auditHistorySelect');
                    return sel && Array.from(sel.options).some(
                        (o) => o.value === 'bundle-diff-target'
                    );
                }""",
            timeout=10_000,
        )

        # Load target bundle from history
        page.select_option("#auditHistorySelect", "bundle-diff-target")
        page.wait_for_function(
            """() => {
                    const sel = document.getElementById('auditBaselineSelect');
                    return sel && Array.from(sel.options).some(
                        (o) => o.value === 'bundle-diff-base'
                    );
                }""",
            timeout=10_000,
        )
        assert page.locator("#auditDeltaSummary").count() == 0

        # Select baseline and wait for GET /api/audit-bundles/diff
        with page.expect_response(
            lambda r: (
                r.request.method == "GET"
                and "/api/audit-bundles/diff" in r.url
                and r.status == 200
            ),
            timeout=10_000,
        ):
            page.select_option("#auditBaselineSelect", "bundle-diff-base")

        page.wait_for_selector("#auditDeltaSummary", timeout=5_000)
        delta_text = page.locator("#auditDeltaSummary").text_content() or ""
        assert "解消 1" in delta_text
        assert "回帰 1" in delta_text
        assert "継続 0" in delta_text

        # Switch to Diff tab and verify per-device rows & copy button
        page.click("#auditTabDiff")
        page.wait_for_selector("#auditDiffPanel", timeout=5_000)
        diff_text = page.locator("#auditDiffPanel").text_content() or ""
        assert "bundle-diff-base → bundle-diff-target" in diff_text
        assert "QA → PASS" in diff_text
        assert "PASS → ERR" in diff_text
        assert "-0.2s" in diff_text
        assert "+0.4s" in diff_text
        assert "Uncaught TypeError" in diff_text
        assert page.locator("#btnCopyDiffMd").is_visible()

        page.click("#btnCopyDiffMd")
        page.wait_for_function(
            "() => Array.isArray(window.__copiedTexts) && window.__copiedTexts.length > 0",
            timeout=5_000,
        )
        copied_md = page.evaluate("window.__copiedTexts[window.__copiedTexts.length - 1]")
        assert "bundle-diff-base" in copied_md
        assert "bundle-diff-target" in copied_md

        # Clear baseline and verify single-run display with no stale diff state
        page.select_option("#auditBaselineSelect", "")
        page.wait_for_function(
            "() => !document.getElementById('auditDeltaSummary')",
            timeout=5_000,
        )
        assert page.locator("#auditDiffPanel").count() == 0
        assert page.locator(".audit-diff-empty").is_visible()


@pytest.mark.ui_qa
def test_audit_bundle_modal_hitl_and_viewport_tags(
    fresh_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Verify Audit Bundle modal shows HITL, Scroll, and KBD tags on /secure-pay."""
    with browser_page(1280, 800) as page:
        page.goto(f"{fresh_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.click("#btnLiveMonitor")

        # Set scroll=45% and soft keyboard open on mock-android-01 via API using session token
        token_resp = page.evaluate(
            """
            async () => {
              const meta = document.querySelector('meta[name="devicelab-token"]');
              const token = meta?.getAttribute('content') || '';
              const headers = {
                'Content-Type': 'application/json',
                Authorization: `Bearer ${token}`,
              };
              const r1 = await fetch('/api/devices/mock-android-01/scroll', {
                method: 'POST',
                headers,
                body: JSON.stringify({ percent: 45 }),
              });
              const r2 = await fetch('/api/devices/mock-android-01/soft-keyboard', {
                method: 'POST',
                headers,
                body: JSON.stringify({ visible: true }),
              });
              return r1.ok && r2.ok;
            }
            """
        )
        assert token_resp is True

        # Navigate fleet to /secure-pay (FLAG_SECURE black screen -> HITL_REQUIRED)
        page.fill("#targetUrlInput", "http://localhost:3000/secure-pay")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/qa/sync"),
            timeout=10_000,
        ):
            page.click("#btnReloadAll")

        # Open Audit Bundle modal
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/audit-bundle"),
            timeout=10_000,
        ):
            page.click("#btnAuditBundle")
        page.wait_for_selector("#auditModal[open]", timeout=5_000)
        page.wait_for_function(
            "() => document.querySelectorAll('#auditDeviceStrip .audit-device-chip')"
            ".length === 4",
            timeout=5_000,
        )

        badges_text = page.locator("#auditSummaryBadges").inner_text()
        assert "ERR 4" in badges_text

        pixel_chip = page.locator(
            '#auditDeviceStrip .audit-device-chip[data-audit-serial="mock-android-01"]'
        )
        assert "ERR" in pixel_chip.inner_text()
        assert pixel_chip.locator(".audit-hitl-tag").inner_text() == "HITL"
        vp_tags = pixel_chip.locator(".audit-vp-tag").all_inner_texts()
        assert "Scroll 45%" in vp_tags
        assert "KBD" in vp_tags

        ios_chip = page.locator(
            '#auditDeviceStrip .audit-device-chip[data-audit-serial="mock-ios-01"]'
        )
        assert ios_chip.locator(".audit-hitl-tag").inner_text() == "HITL"
        assert ios_chip.locator(".audit-cap-tag").inner_text() == "visual_qa"
        assert ios_chip.locator(".audit-vp-tag").count() == 0

        # Switch to fix-plan.md tab and verify HITL & viewport evidence
        page.click('[data-preview="md"]')
        md_text = page.locator("#auditModalBody pre").text_content() or ""
        assert "[HITL / FLAG_SECURE]" in md_text
        assert "scroll=45%" in md_text
        assert "keyboard=open" in md_text
        assert "Verify all viewports remain PASS." not in md_text

        # Switch to audit-bundle.json tab and verify serialized fields
        page.click('[data-preview="json"]')
        json_text = page.locator("#auditModalBody pre").text_content() or ""
        assert '"blackScreenDetected": true' in json_text
        assert '"scrollPercent": 45' in json_text
        assert '"softKeyboardVisible": true' in json_text


@pytest.mark.ui_core
def test_sticky_top_offset_sync_coalesced_and_memoized(
    live_server_url: str,
    browser_page,
):
    """Repeated renderAll triggers coalesce into one rAF sync and skip unchanged offset writes."""
    with browser_page(1280, 800) as page:
        page.goto(f"{live_server_url}/?mode=qa", wait_until="networkidle")
        page.wait_for_selector(".device-card", timeout=10_000)
        page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )

        # Install instrumentation on documentElement.style.setProperty and anchor bounding rect
        page.evaluate(
            """() => {
                window.__stickyOffsetWrites = [];
                const rootStyle = document.documentElement.style;
                const origSetProperty = rootStyle.setProperty.bind(rootStyle);
                rootStyle.setProperty = (prop, value, priority) => {
                    if (prop === '--sticky-top-offset') {
                        window.__stickyOffsetWrites.push(String(value));
                    }
                    return origSetProperty(prop, value, priority);
                };

                window.__stickyAnchorRectReads = 0;
                const topBar = document.querySelector('.top-bar');
                const shell = document.getElementById('commandChromeShell');
                const anchor =
                    getComputedStyle(topBar).display === 'contents' && shell ? shell : topBar;
                const origGetRect = anchor.getBoundingClientRect.bind(anchor);
                anchor.getBoundingClientRect = () => {
                    window.__stickyAnchorRectReads += 1;
                    return origGetRect();
                };
            }"""
        )

        # 1. Burst of repeated renderAll triggers via device card clicks in a single tick:
        #    - 0 synchronous rect reads / writes during the burst
        #    - coalesced into 1 rect read on the next animation frame
        #    - 0 --sticky-top-offset writes because the offset is unchanged
        card_burst = page.evaluate(
            """async () => {
                window.__stickyOffsetWrites = [];
                window.__stickyAnchorRectReads = 0;
                const cards = Array.from(document.querySelectorAll('.device-card'));
                for (let i = 0; i < Math.min(cards.length, 4); i++) {
                    cards[i].click();
                }
                const syncReads = window.__stickyAnchorRectReads;
                const syncWrites = window.__stickyOffsetWrites.length;
                await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                return {
                    cardCount: cards.length,
                    syncReads,
                    syncWrites,
                    afterReads: window.__stickyAnchorRectReads,
                    afterWrites: window.__stickyOffsetWrites.length,
                };
            }"""
        )
        assert card_burst["cardCount"] >= 2, card_burst
        assert card_burst["syncReads"] == 0, card_burst
        assert card_burst["syncWrites"] == 0, card_burst
        assert card_burst["afterReads"] == 1, card_burst
        assert card_burst["afterWrites"] == 0, card_burst

        # 2. Burst of mode switches (qa -> fleet -> qa -> fleet) in one tick:
        #    - 0 synchronous reads/writes
        #    - coalesced into 1 frame read
        #    - final --sticky-top-offset matches expected height after frame settles
        mode_burst = page.evaluate(
            """async () => {
                window.__stickyOffsetWrites = [];
                window.__stickyAnchorRectReads = 0;
                const fleetBtn = document.querySelector('[data-mode="fleet"]');
                const qaBtn = document.querySelector('[data-mode="qa"]');
                fleetBtn.click();
                qaBtn.click();
                fleetBtn.click();
                const syncReads = window.__stickyAnchorRectReads;
                const syncWrites = window.__stickyOffsetWrites.length;
                await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                const topBar = document.querySelector('.top-bar');
                const shell = document.getElementById('commandChromeShell');
                const anchor =
                    getComputedStyle(topBar).display === 'contents' && shell ? shell : topBar;
                const expected =
                    getComputedStyle(anchor).position === 'sticky'
                        ? `${Math.ceil(anchor.getBoundingClientRect().height) + 8}px`
                        : '0px';
                const actual = document.documentElement.style
                    .getPropertyValue('--sticky-top-offset')
                    .trim();
                return {
                    syncReads,
                    syncWrites,
                    afterReads: window.__stickyAnchorRectReads - 1,
                    expected,
                    actual,
                    scrollPaddingTop: getComputedStyle(document.documentElement).scrollPaddingTop,
                };
            }"""
        )
        assert mode_burst["syncReads"] == 0, mode_burst
        assert mode_burst["syncWrites"] == 0, mode_burst
        assert mode_burst["afterReads"] == 1, mode_burst
        assert mode_burst["actual"] == mode_burst["expected"], mode_burst
        assert mode_burst["scrollPaddingTop"] == mode_burst["expected"], mode_burst

        # 3. Viewport resize to compact (320x640) and back to desktop (1280x800):
        #    --sticky-top-offset updates to '0px' on compact and back to sticky height on desktop
        page.set_viewport_size({"width": 320, "height": 640})
        page.wait_for_function(
            """() =>
                document.documentElement.style
                    .getPropertyValue('--sticky-top-offset')
                    .trim() === '0px'""",
            timeout=5_000,
        )
        compact_writes = page.evaluate("() => window.__stickyOffsetWrites.slice()")
        assert "0px" in compact_writes, compact_writes

        page.set_viewport_size({"width": 1280, "height": 800})
        page.wait_for_function(
            """() => {
                const topBar = document.querySelector('.top-bar');
                const shell = document.getElementById('commandChromeShell');
                const anchor =
                    getComputedStyle(topBar).display === 'contents' && shell ? shell : topBar;
                const expected = `${Math.ceil(anchor.getBoundingClientRect().height) + 8}px`;
                const actual = document.documentElement.style
                    .getPropertyValue('--sticky-top-offset')
                    .trim();
                return getComputedStyle(anchor).position === 'sticky' && actual === expected;
            }""",
            timeout=5_000,
        )

