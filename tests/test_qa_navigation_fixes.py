"""Unit tests for iOS WDA open_url fallback and Android CDP tab reuse."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from typing import Any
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
        bring_to_front=AsyncMock(),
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
    matching_page.bring_to_front.assert_awaited_once()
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
        bring_to_front=AsyncMock(),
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
    assert active_page.bring_to_front.await_count >= 1
    active_page.close.assert_not_awaited()
    browser.close.assert_awaited_once()


def test_android_cdp_skips_non_http_tabs_and_uses_new_page_with_bring_to_front(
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

    native_tab = SimpleNamespace(
        url="chrome-native://newtab/",
        on=lambda *_args, **_kwargs: None,
        goto=AsyncMock(),
        wait_for_load_state=AsyncMock(),
        bring_to_front=AsyncMock(),
        close=AsyncMock(),
    )
    created_page = SimpleNamespace(
        url="about:blank",
        on=lambda *_args, **_kwargs: None,
        goto=AsyncMock(),
        wait_for_load_state=AsyncMock(),
        bring_to_front=AsyncMock(),
        close=AsyncMock(),
    )
    context = SimpleNamespace(
        pages=[native_tab],
        new_page=AsyncMock(return_value=created_page),
        clear_cookies=AsyncMock(),
    )
    browser = _install_fake_playwright(monkeypatch, context)

    async def _run() -> None:
        async with driver._cdp_page_session(
            "mock-android-01", "https://gist.github.com/example"
        ) as page:
            assert page is created_page

    asyncio.run(_run())

    context.new_page.assert_awaited_once()
    native_tab.goto.assert_not_awaited()
    created_page.goto.assert_awaited_once_with(
        "https://gist.github.com/example", wait_until="domcontentloaded", timeout=20000
    )
    assert created_page.bring_to_front.await_count >= 1
    created_page.close.assert_not_awaited()
    browser.close.assert_awaited_once()


def test_android_web_open_and_inspect_falls_back_to_take_screenshot_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = AndroidAdbDriver(adb_bin="adb")
    monkeypatch.setattr(driver, "_adb", AsyncMock(return_value=(0, "", "")))
    monkeypatch.setattr(driver, "_forward_cdp_port", AsyncMock(return_value=19222))
    monkeypatch.setattr(driver, "_wait_cdp_ready", AsyncMock())
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_TINY_PNG))
    monkeypatch.setattr(
        "backend.core.drivers.android_adb.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    stalled_page = SimpleNamespace(
        url="https://gist.github.com/example",
        on=lambda *_args, **_kwargs: None,
        evaluate=AsyncMock(side_effect=[True, []]),
        screenshot=AsyncMock(side_effect=TimeoutError("Page.screenshot: Timeout 8000ms exceeded.")),
        goto=AsyncMock(),
        wait_for_load_state=AsyncMock(),
        bring_to_front=AsyncMock(),
        close=AsyncMock(),
    )
    context = SimpleNamespace(
        pages=[stalled_page],
        new_page=AsyncMock(),
        clear_cookies=AsyncMock(),
    )
    _install_fake_playwright(monkeypatch, context)

    result = asyncio.run(
        driver.web_open_and_inspect("mock-android-01", "https://gist.github.com/example")
    )

    stalled_page.screenshot.assert_awaited_once_with(timeout=8000)
    driver.take_screenshot.assert_awaited_once_with("mock-android-01")
    assert result.serial == "mock-android-01"
    assert result.url == "https://gist.github.com/example"
    assert result.screenshot_b64 != ""


def test_ios_two_hop_iwdp_resolution_skips_non_http_tabs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver(proxy_port=9221)
    requested_endpoints: list[str] = []

    async def _fake_fetch_json_list(endpoint: str) -> list[dict[str, Any]]:
        requested_endpoints.append(endpoint)
        if endpoint == "http://127.0.0.1:9221/json":
            return [{"deviceId": "ios-udid-1", "url": "127.0.0.1:9222"}]
        if endpoint == "http://127.0.0.1:9222/json":
            return [
                {
                    "url": "data:text/html,",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/5",
                },
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/6",
                },
            ]
        return []

    monkeypatch.setattr(driver, "_fetch_json_list", _fake_fetch_json_list)

    ws_url = asyncio.run(
        driver._resolve_debugger_ws_url("ios-udid-1", target_url="https://other.example/")
    )
    assert ws_url == "ws://127.0.0.1:9222/devtools/page/6"
    assert requested_endpoints == [
        "http://127.0.0.1:9221/json",
        "http://127.0.0.1:9222/json",
    ]


def test_ios_two_hop_iwdp_isolates_multiple_devices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver(proxy_port=9221)

    async def _fake_fetch_json_list(endpoint: str) -> list[dict[str, Any]]:
        if endpoint == "http://127.0.0.1:9221/json":
            return [
                {"deviceId": "ios-udid-1", "url": "127.0.0.1:9222"},
                {"deviceId": "ios-udid-2", "url": "127.0.0.1:9223"},
            ]
        if endpoint == "http://127.0.0.1:9223/json":
            return [
                {
                    "url": "https://target.example/",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9223/devtools/page/2",
                }
            ]
        raise AssertionError(f"Unexpected endpoint queried: {endpoint}")

    monkeypatch.setattr(driver, "_fetch_json_list", _fake_fetch_json_list)

    ws_url = asyncio.run(driver._resolve_debugger_ws_url("ios-udid-2"))
    assert ws_url == "ws://127.0.0.1:9223/devtools/page/2"


def test_ios_run_visual_qa_executes_dom_inspection_via_two_hop_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver(proxy_port=9221)

    async def _fake_fetch_json_list(endpoint: str) -> list[dict[str, Any]]:
        if endpoint == "http://127.0.0.1:9221/json":
            return [{"deviceId": "ios-udid-1", "url": "127.0.0.1:9222"}]
        if endpoint == "http://127.0.0.1:9222/json":
            return [
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/6",
                }
            ]
        return []

    async def _fake_inspector_cmds(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        assert ws_url == "ws://127.0.0.1:9222/devtools/page/6"
        return [
            {"id": 1, "result": {}},
            {
                "id": 2,
                "result": {
                    "result": {
                        "value": {
                            "scrollWidth": 520,
                            "innerWidth": 390,
                            "lcpSec": 0.45,
                            "overflowSelector": ".wide-code",
                            "overflowBbox": {"left": 0, "top": 10, "width": 100, "height": 20},
                        }
                    }
                },
            },
        ]

    monkeypatch.setattr(driver, "_fetch_json_list", _fake_fetch_json_list)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_inspector_cmds)
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_TINY_PNG))

    issues = asyncio.run(driver.run_visual_qa("ios-udid-1", "https://gist.github.com/example"))
    assert len(issues) == 1
    assert issues[0].id == "ios-horizontal-overflow-1"
    assert issues[0].selector == ".wide-code"


def test_ios_foregrounds_safari_via_wda_open_url_even_when_bg_tab_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_order: list[str] = []

    async def _open_url(url: str) -> dict[str, str]:
        call_order.append(f"wda_open_url:{url}")
        return {"status": "ok", "action": "open_url", "url": url}

    wda_client = SimpleNamespace(
        activate_app=AsyncMock(),
        open_url=AsyncMock(side_effect=_open_url),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)

    async def _fake_fetch_json_list(endpoint: str) -> list[dict[str, Any]]:
        if endpoint == "http://127.0.0.1:9221/json":
            return [{"deviceId": "ios-udid-1", "url": "127.0.0.1:9222"}]
        if endpoint == "http://127.0.0.1:9222/json":
            return [
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/6",
                },
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/7",
                },
            ]
        return []

    async def _fake_inspector_cmds(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        call_order.append(f"ws:{ws_url}")
        return [
            {"id": 1, "result": {}},
            {
                "id": 2,
                "result": {
                    "result": {
                        "value": '{"readyState":"complete","lcpSec":0.4,"findings":[]}'
                    }
                },
            },
        ]

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(driver, "_fetch_json_list", _fake_fetch_json_list)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_inspector_cmds)
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_TINY_PNG))
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    result = asyncio.run(
        driver.web_open_and_inspect("ios-udid-1", "https://gist.github.com/example")
    )

    wda_client.open_url.assert_awaited_once_with("https://gist.github.com/example")
    assert call_order == [
        "wda_open_url:https://gist.github.com/example",
        "ws:ws://127.0.0.1:9222/devtools/page/7",
    ]
    dumped = result.model_dump()
    assert dumped["navigated"] is True
    assert dumped["navigation_method"] == "wda"


def test_ios_run_visual_qa_returns_five_check_issues_from_json_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wda_client = SimpleNamespace(
        activate_app=AsyncMock(return_value={"status": "ok"}),
        open_url=AsyncMock(return_value={"status": "ok"}),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)
    driver._current_urls["ios-udid-1"] = "https://gist.github.com/example"

    async def _fake_fetch_json_list(endpoint: str) -> list[dict[str, Any]]:
        if endpoint == "http://127.0.0.1:9221/json":
            return [{"deviceId": "ios-udid-1", "url": "127.0.0.1:9222"}]
        if endpoint == "http://127.0.0.1:9222/json":
            return [
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/6",
                },
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/7",
                },
            ]
        return []

    async def _fake_inspector_cmds(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        assert ws_url == "ws://127.0.0.1:9222/devtools/page/7"
        payload = (
            '{"readyState":"complete","lcpSec":0.4,'
            '"findings":['
            '{"kind":"text-clipping","severity":"warn","title":"Clipping",'
            '"selector":".title","bbox":{"left":0,"top":10,"width":50,"height":5},'
            '"suggestion":"fix"},'
            '{"kind":"small-tap-target","severity":"warn","title":"Small Tap",'
            '"selector":"button.x","bbox":{"left":10,"top":20,"width":8,"height":6},'
            '"suggestion":"enlarge"}'
            "]}"
        )
        return [{"id": 1, "result": {"result": {"value": payload}}}]

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(driver, "_fetch_json_list", _fake_fetch_json_list)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_inspector_cmds)
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_TINY_PNG))
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    issues = asyncio.run(driver.run_visual_qa("ios-udid-1", "https://gist.github.com/example"))
    assert [i.id for i in issues] == ["ios-text-clipping-1", "ios-small-tap-target-2"]
    wda_client.open_url.assert_not_awaited()


def test_ios_two_hop_picks_latest_matching_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = IosWebKitDriver(proxy_port=9221)

    async def _fake_fetch_json_list(endpoint: str) -> list[dict[str, Any]]:
        if endpoint == "http://127.0.0.1:9221/json":
            return [{"deviceId": "ios-udid-1", "url": "127.0.0.1:9222"}]
        if endpoint == "http://127.0.0.1:9222/json":
            return [
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/6",
                },
                {
                    "url": "https://gist.github.com/example/",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/7",
                },
            ]
        return []

    monkeypatch.setattr(driver, "_fetch_json_list", _fake_fetch_json_list)
    ws_url = asyncio.run(
        driver._resolve_debugger_ws_url("ios-udid-1", target_url="https://gist.github.com/example")
    )
    assert ws_url == "ws://127.0.0.1:9222/devtools/page/7"


def test_ios_target_multiplexing_recovers_from_32601_and_unwraps_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from contextlib import asynccontextmanager

    import backend.core.drivers.ios_webkit as ios_mod

    driver = IosWebKitDriver(proxy_port=9221)
    sent_messages: list[dict[str, Any]] = []

    class _TargetMuxWs:
        def __init__(self) -> None:
            self._queue: list[str] = []
            self._sent_target_event = False

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            sent_messages.append(msg)
            if msg["method"] == "Runtime.evaluate":
                # Simulate iOS Safari rejecting direct Runtime.evaluate with -32601,
                # followed by emitting Target.targetCreated.
                self._queue.append(
                    json.dumps(
                        {
                            "id": msg["id"],
                            "error": {"code": -32601, "message": "'Runtime' domain was not found"},
                        }
                    )
                )
                if not self._sent_target_event:
                    self._sent_target_event = True
                    self._queue.append(
                        json.dumps(
                            {
                                "method": "Target.targetCreated",
                                "params": {
                                    "targetInfo": {"targetId": "page-6", "type": "page"}
                                },
                            }
                        )
                    )
            elif msg["method"] == "Target.sendMessageToTarget":
                inner = json.loads(msg["params"]["message"])
                assert msg["params"]["targetId"] == "page-6"
                self._queue.append(json.dumps({"id": msg["id"], "result": {}}))
                self._queue.append(
                    json.dumps(
                        {
                            "method": "Target.dispatchMessageFromTarget",
                            "params": {
                                "targetId": "page-6",
                                "message": json.dumps(
                                    {
                                        "id": inner["id"],
                                        "result": {
                                            "result": {
                                                "value": '{"lcpSec":0.35,"findings":[]}'
                                            }
                                        },
                                    }
                                ),
                            },
                        }
                    )
                )

        async def recv(self) -> str:
            return self._queue.pop(0)

    @asynccontextmanager
    async def _fake_connect(ws_url: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        yield _TargetMuxWs()

    monkeypatch.setattr(ios_mod.websockets, "connect", _fake_connect)

    replies = asyncio.run(
        driver._send_inspector_commands(
            "ws://127.0.0.1:9222/devtools/page/6",
            [("Runtime.evaluate", {"expression": "1+1", "returnByValue": True})],
        )
    )

    assert [m["method"] for m in sent_messages] == [
        "Runtime.evaluate",
        "Target.sendMessageToTarget",
    ]
    assert len(replies) == 1
    assert replies[0]["result"]["result"]["value"] == '{"lcpSec":0.35,"findings":[]}'


def test_ios_direct_inspector_protocol_backward_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from contextlib import asynccontextmanager

    import backend.core.drivers.ios_webkit as ios_mod

    driver = IosWebKitDriver(proxy_port=9221)

    class _DirectWs:
        def __init__(self) -> None:
            self._queue: list[str] = []

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            self._queue.append(
                json.dumps(
                    {
                        "id": msg["id"],
                        "result": {"result": {"value": {"lcpSec": 0.5, "findings": []}}},
                    }
                )
            )

        async def recv(self) -> str:
            return self._queue.pop(0)

    @asynccontextmanager
    async def _fake_connect(ws_url: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        yield _DirectWs()

    monkeypatch.setattr(ios_mod.websockets, "connect", _fake_connect)

    replies = asyncio.run(
        driver._send_inspector_commands(
            "ws://127.0.0.1:9222/devtools/page/1",
            [("Runtime.evaluate", {"expression": "1+1", "returnByValue": True})],
        )
    )
    assert len(replies) == 1
    assert replies[0]["result"]["result"]["value"] == {"lcpSec": 0.5, "findings": []}


def test_ios_continues_ws_navigate_even_when_wda_foreground_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wda_client = SimpleNamespace(
        activate_app=AsyncMock(side_effect=WdaUnavailableError("WDA down")),
        open_url=AsyncMock(side_effect=WdaUnavailableError("WDA down")),
    )
    driver = IosWebKitDriver(proxy_port=9221, wda_client=wda_client)

    async def _fake_fetch_json_list(endpoint: str) -> list[dict[str, Any]]:
        if endpoint == "http://127.0.0.1:9221/json":
            return [{"deviceId": "ios-udid-1", "url": "127.0.0.1:9222"}]
        if endpoint == "http://127.0.0.1:9222/json":
            return [
                {
                    "url": "https://gist.github.com/example",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/6",
                }
            ]
        return []

    async def _fake_inspector_cmds(
        ws_url: str, commands: list[tuple[str, dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        return [
            {"id": 1, "result": {}},
            {
                "id": 2,
                "result": {
                    "result": {
                        "value": {
                            "scrollWidth": 390,
                            "innerWidth": 390,
                            "lcpSec": 0.4,
                        }
                    }
                },
            },
        ]

    monkeypatch.setattr(driver, "_fetch_json_list", _fake_fetch_json_list)
    monkeypatch.setattr(driver, "_send_inspector_commands", _fake_inspector_cmds)
    monkeypatch.setattr(driver, "take_screenshot", AsyncMock(return_value=_TINY_PNG))

    result = asyncio.run(
        driver.web_open_and_inspect("ios-udid-1", "https://gist.github.com/example")
    )

    wda_client.open_url.assert_awaited_once_with("https://gist.github.com/example")
    wda_client.activate_app.assert_awaited_once_with("com.apple.mobilesafari")
    dumped = result.model_dump()
    assert dumped["navigated"] is True
    assert dumped["navigation_method"] == "webkit_inspector"
    assert dumped["navigation_error"] is None
