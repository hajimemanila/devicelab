"""Playwright UI tests for Batch B-2 Inspector Hardware Wi-Fi ADB toggle controls."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BrowserPageFactory

pytestmark = [pytest.mark.ui, pytest.mark.ui_core]


def test_hardware_accordion_wifi_enable_disable_toggle_and_ios_hidden(
    live_server_url: str,
    browser_page: BrowserPageFactory,
) -> None:
    """Android shows #btnEnableWifiAdb / #btnDisableWifiAdb by state; iOS hides both."""
    with browser_page(1440, 900) as page:
        wifi_state = {"connection_type": "usb", "wifi_target": None}

        def _override_devices(route: Any) -> None:
            resp = route.fetch()
            items = resp.json()
            for item in items:
                if item.get("serial") == "mock-android-01":
                    item["connection_type"] = wifi_state["connection_type"]
                    item["wifi_target"] = wifi_state["wifi_target"]
            route.fulfill(
                status=resp.status,
                headers=resp.headers,
                body=json.dumps(items),
            )

        page.route("**/api/devices", _override_devices)
        page.route(
            "**/api/devices/mock-android-01/wifi/enable",
            lambda route: (
                wifi_state.update(
                    {"connection_type": "usb", "wifi_target": "100.64.0.10:5555"}
                ),
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "status": "ok",
                            "serial": "mock-android-01",
                            "target": "100.64.0.10:5555",
                            "hardware_serial": "HW-MOCK-01",
                        }
                    ),
                ),
            )[-1],
        )
        page.route(
            "**/api/devices/mock-android-01/wifi/disable",
            lambda route: (
                wifi_state.update({"connection_type": "usb", "wifi_target": None}),
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "status": "ok",
                            "serial": "mock-android-01",
                            "removed_targets": ["100.64.0.10:5555"],
                        }
                    ),
                ),
            )[-1],
        )

        page.goto(live_server_url, wait_until="networkidle")
        page.wait_for_selector('.device-card[data-serial="mock-android-01"]', timeout=10_000)

        # Open Hardware accordion for USB Android device -> shows #btnEnableWifiAdb
        page.click('.device-card[data-serial="mock-android-01"]')
        page.click('[data-accordion-toggle="hardware"]')
        enable_btn = page.locator("#btnEnableWifiAdb")
        assert enable_btn.is_visible()
        assert enable_btn.get_attribute("onclick") is None
        assert page.locator("#btnDisableWifiAdb").count() == 0

        with page.expect_response(
            lambda r: r.request.method == "POST"
            and "/api/devices/mock-android-01/wifi/enable" in r.url
        ) as en_info:
            enable_btn.click()
        assert en_info.value.status == 200

        # After refresh, shows #btnDisableWifiAdb and the wifi_target label
        page.wait_for_selector("#btnDisableWifiAdb", state="visible", timeout=5_000)
        assert "100.64.0.10:5555" in page.locator("#inspectorBody").inner_text()

        with page.expect_response(
            lambda r: r.request.method == "POST"
            and "/api/devices/mock-android-01/wifi/disable" in r.url
        ) as dis_info:
            page.click("#btnDisableWifiAdb")
        assert dis_info.value.status == 200
        page.wait_for_selector("#btnEnableWifiAdb", state="visible", timeout=5_000)

        # Selecting iOS device hides both Wi-Fi ADB buttons
        page.click('.device-card[data-serial="mock-ios-01"]')
        page.wait_for_function(
            "() => !document.getElementById('btnEnableWifiAdb') && "
            "!document.getElementById('btnDisableWifiAdb')",
            timeout=5_000,
        )
