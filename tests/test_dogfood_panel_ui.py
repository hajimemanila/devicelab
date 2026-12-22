"""Playwright UI contract tests for Inspector Dogfooding Read-Only module."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory
from tests.helpers import run_mock_server

pytestmark = [pytest.mark.ui, pytest.mark.ui_qa]


def _expect(target: Any) -> Any:
    return pytest.importorskip("playwright.sync_api").expect(target)


def test_dogfood_panel_lazy_rec_progress_download_copy_and_pulse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_page: BrowserPageFactory,
) -> None:
    dogfood_root = tmp_path / "dogfood"
    bundle_dir = dogfood_root / "20261222_010000_alarm_flow"
    bundle_dir.mkdir(parents=True)
    raw_serial = "MOCK-IOS-UDID-0001-AAAA"
    (bundle_dir / "recording.mp4").write_bytes(b"fake-mp4")
    (bundle_dir / "meta.json").write_text(
        json.dumps(
            {
                "task": "alarm_flow",
                "platform": "ios",
                "device_name": "TestPhone",
                "serial_masked": "...AAAA",
                "started_at": "2026-12-22T01:00:00+00:00",
                "ended_at": "2026-12-22T01:00:10+00:00",
                "video_bytes": 8,
                "video_duration_sec": 6.4,
                "action_history_count": 2,
                "action_history_failed_count": 0,
                "recording_started_at_epoch": 1000.0,
                "recording_started_at_source": "duration_backcalc",
            }
        ),
        encoding="utf-8",
    )
    (bundle_dir / "action_history.json").write_text(
        json.dumps(
            {
                "serial_masked": "...AAAA",
                "count": 2,
                "items": [{"seq": 1, "action": "open_app", "ok": True}],
            }
        ),
        encoding="utf-8",
    )
    (dogfood_root / ".active_capture.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "task": "live_alarm_rec",
                "platform": "ios",
                "device_name": "TestPhone",
                "serial": raw_serial,
                "serial_masked": "...AAAA",
                "started_at": "2026-12-22T01:05:00+00:00",
                "max_seconds": 180,
                "before_seq": 0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_root))

    with run_mock_server(tmp_path) as handle:
        store = handle.app.state.action_history_store
        store._enabled = True
        store.record(
            raw_serial,
            "tap_element",
            ok=True,
            elapsed_ms=33,
            caller="mcp",
            summary="tap save",
        )

        dogfood_requests: list[str] = []
        ws_clients: list[Any] = []
        with browser_page(1440, 900) as page:
            page.route_web_socket("**/ws/events*", lambda ws: ws_clients.append(ws))
            page.on(
                "request",
                lambda req: dogfood_requests.append(req.url)
                if "/api/dogfood/status" in req.url
                else None,
            )
            page.add_init_script(
                """
                window.__copiedText = null;
                Object.defineProperty(navigator, 'clipboard', {
                    configurable: true,
                    value: {
                        writeText: async (text) => { window.__copiedText = String(text); },
                    },
                });
                """
            )
            page.goto(handle.url, wait_until="networkidle")
            page.wait_for_selector('[data-accordion-toggle="dogfooding"]', timeout=10_000)

            # Collapsed by default: zero fetches
            assert dogfood_requests == []
            assert ws_clients
            ws_clients[-1].send(json.dumps({"type": "action_pulse", "serial": "mock-ios-01"}))
            page.wait_for_timeout(450)
            assert dogfood_requests == []

            # Expand Dogfooding accordion: shows REC, progress, and recent bundle
            page.click('[data-accordion-toggle="dogfooding"]')
            _expect(page.locator("#inspectorDogfoodStateBadge")).to_have_text("REC")
            _expect(page.locator("#inspectorDogfoodActiveWrap")).to_contain_text("live_alarm_rec")
            _expect(page.locator("#inspectorDogfoodActiveWrap")).to_contain_text("tap_element")
            _expect(page.locator("#inspectorDogfoodList")).to_contain_text("alarm_flow")
            _expect(page.locator("#inspectorDogfoodList")).to_contain_text("duration_backcalc")
            assert len(dogfood_requests) == 1

            # MP4 DL link attributes
            dl = page.locator(".inspector-dogfood-dl").first
            href = dl.get_attribute("href") or ""
            download_attr = dl.get_attribute("download") or ""
            assert href.endswith(
                "/api/dogfood/bundles/20261222_010000_alarm_flow/files/recording.mp4"
            )
            assert download_attr == "20261222_010000_alarm_flow_recording.mp4"

            # JSON copy button populates clipboard and shows toast without raw UDID
            page.click(".inspector-dogfood-copy")
            _expect(page.locator("#toastStack")).to_contain_text("Dogfood JSON をコピーしました")
            copied = page.evaluate("() => window.__copiedText")
            assert copied is not None
            assert raw_serial not in copied
            parsed = json.loads(copied)
            assert parsed["bundle_id"] == "20261222_010000_alarm_flow"

            # action_pulse while expanded triggers debounced refresh
            ws_clients[-1].send(json.dumps({"type": "action_pulse", "serial": "mock-ios-01"}))
            page.wait_for_timeout(500)
            assert len(dogfood_requests) >= 2

            # Sticky top gap stays <= 2px on 1440x900
            gap = page.evaluate(
                """() => {
                    const topBar = document.querySelector('.top-bar')
                        .getBoundingClientRect().bottom;
                    const drawer = document.getElementById('inspectorDrawer')
                        .getBoundingClientRect().top;
                    return drawer - topBar;
                }"""
            )
            assert abs(gap) <= 2, gap


def test_dogfood_panel_mobile_touch_targets_and_no_overflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser_page: BrowserPageFactory,
) -> None:
    dogfood_root = tmp_path / "dogfood"
    bundle_dir = dogfood_root / "20261222_020000_mobile_task"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "recording.mp4").write_bytes(b"mp4")
    (bundle_dir / "meta.json").write_text(
        json.dumps(
            {
                "task": "mobile_task_long_name_for_wrap_check",
                "platform": "android",
                "device_name": "TestDroid",
                "serial_masked": "...BBBB",
                "started_at": "2026-12-22T02:00:00+00:00",
                "video_bytes": 3,
                "video_duration_sec": 2.0,
                "action_history_count": 1,
                "action_history_failed_count": 0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_root))

    with run_mock_server(tmp_path) as handle, browser_page(390, 844) as page:
        page.goto(handle.url, wait_until="networkidle")
        drawer_btn = page.locator("#btnToggleDrawer")
        if drawer_btn.get_attribute("aria-expanded") == "false":
            drawer_btn.click()
        page.click('[data-accordion-toggle="dogfooding"]')
        _expect(
            page.locator("#inspectorDogfoodList .inspector-dogfood-bundle")
        ).to_have_count(1)

        metrics = page.evaluate(
            """() => {
                const refresh = document.getElementById('btnInspectorDogfoodRefresh')
                    .getBoundingClientRect();
                const dl = document.querySelector('.inspector-dogfood-dl')
                    .getBoundingClientRect();
                const copy = document.querySelector('.inspector-dogfood-copy')
                    .getBoundingClientRect();
                return {
                    scrollOverflowX: document.documentElement.scrollWidth - window.innerWidth,
                    refreshH: refresh.height,
                    dlH: dl.height,
                    copyH: copy.height,
                };
            }"""
        )
        assert metrics["scrollOverflowX"] <= 1, metrics
        assert metrics["refreshH"] >= 44, metrics
        assert metrics["dlH"] >= 44, metrics
        assert metrics["copyH"] >= 44, metrics
