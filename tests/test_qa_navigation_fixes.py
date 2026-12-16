"""Unit tests for iOS WDA open_url fallback and Android CDP tab reuse."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.wda_proxy import WdaUnavailableError

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_ios_falls_back_to_wda_when_webkit_inspector_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wda_client = SimpleNamespace(
        open_url=AsyncMock(return_value={"status": "ok", "action": "open_url"})
    )
    driver = IosWebKitDriver(wda_client=wda_client)
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", AsyncMock(return_value=None))
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_TINY_PNG))

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    result = asyncio.run(
        driver.web_open_and_inspect("mock-ios-01", "https://gist.github.com/example")
    )

    wda_client.open_url.assert_awaited_once_with("https://gist.github.com/example")
    dumped = result.model_dump()
    assert dumped["navigated"] is True
    assert dumped["navigation_method"] == "wda"
    assert dumped["navigation_error"] is None
    assert driver._current_urls["mock-ios-01"] == "https://gist.github.com/example"


def test_ios_reports_navigation_failure_when_both_inspector_and_wda_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wda_client = SimpleNamespace(
        open_url=AsyncMock(side_effect=WdaUnavailableError("WDA offline"))
    )
    driver = IosWebKitDriver(wda_client=wda_client)
    driver._current_urls["mock-ios-01"] = "https://previous.example/"
    monkeypatch.setattr(driver, "_resolve_debugger_ws_url", AsyncMock(return_value=None))
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_TINY_PNG))

    result = asyncio.run(
        driver.web_open_and_inspect("mock-ios-01", "https://gist.github.com/example")
    )

    wda_client.open_url.assert_awaited_once_with("https://gist.github.com/example")
    dumped = result.model_dump()
    assert dumped["navigated"] is False
    assert dumped["navigation_method"] == "none"
    assert dumped["navigation_error"] is not None
    assert "WDA open_url failed" in dumped["navigation_error"]
    assert dumped["latency_ms"] == 80
    assert dumped["lcp_sec"] == 1.1
    assert driver._current_urls["mock-ios-01"] == "https://previous.example/"


def _install_fake_playwright(monkeypatch: pytest.MonkeyPatch, context: object) -> SimpleNamespace:
    browser = SimpleNamespace(
        contexts=[context],
        new_context=AsyncMock(return_value=context),
        close=AsyncMock(),
    )
    chromium = SimpleNamespace(connect_over_cdp=AsyncMock(return_value=browser))
    playwright_obj = SimpleNamespace(chromium=chromium)

    class _FakeAsyncPlaywrightCtx:
        async def __aenter__(self) -> SimpleNamespace:
            return playwright_obj

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
            return False

    fake_module = SimpleNamespace(async_playwright=lambda: _FakeAsyncPlaywrightCtx())
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_module)
    return browser


def test_android_cdp_reuses_matching_tab_without_new_page_or_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver(adb_bin="adb")
    monkeypatch.setattr(driver, "_adb", AsyncMock(return_value=(0, "", "")))
    monkeypatch.setattr(driver, "_forward_cdp_port", AsyncMock(return_value=19222))
    monkeypatch.setattr(driver, "_wait_cdp_ready", AsyncMock())
    monkeypatch.setattr(
        "backend.core.drivers.android_adb.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    matching_page = SimpleNamespace(
        url="https://gist.github.com/example/",
        on=lambda *_args, **_kwargs: None,
        goto=AsyncMock(),
        wait_for_load_state=AsyncMock(),
        close=AsyncMock(),
    )
    context = SimpleNamespace(
        pages=[matching_page],
        new_page=AsyncMock(),
        clear_cookies=AsyncMock(),
    )
    browser = _install_fake_playwright(monkeypatch, context)

    async def _run() -> None:
        async with driver._cdp_page_session(
            "mock-android-01", "https://gist.github.com/example"
        ) as page:
            assert page is matching_page

    asyncio.run(_run())

    context.new_page.assert_not_awaited()
    matching_page.goto.assert_not_awaited()
    matching_page.close.assert_not_awaited()
    browser.close.assert_awaited_once()


def test_android_cdp_does_not_close_tab_after_navigation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver(adb_bin="adb")
    monkeypatch.setattr(driver, "_adb", AsyncMock(return_value=(0, "", "")))
    monkeypatch.setattr(driver, "_forward_cdp_port", AsyncMock(return_value=19222))
    monkeypatch.setattr(driver, "_wait_cdp_ready", AsyncMock())
    monkeypatch.setattr(
        "backend.core.drivers.android_adb.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    active_page = SimpleNamespace(
        url="https://www.google.com/",
        on=lambda *_args, **_kwargs: None,
        goto=AsyncMock(),
        wait_for_load_state=AsyncMock(),
        close=AsyncMock(),
    )
    context = SimpleNamespace(
        pages=[active_page],
        new_page=AsyncMock(),
        clear_cookies=AsyncMock(),
    )
    browser = _install_fake_playwright(monkeypatch, context)

    async def _run() -> None:
        async with driver._cdp_page_session(
            "mock-android-01", "https://gist.github.com/example"
        ) as page:
            assert page is active_page

    asyncio.run(_run())

    context.new_page.assert_not_awaited()
    active_page.goto.assert_awaited_once_with(
        "https://gist.github.com/example", wait_until="domcontentloaded", timeout=20000
    )
    active_page.close.assert_not_awaited()
    browser.close.assert_awaited_once()
