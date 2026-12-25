"""Contract tests for FastMCP tools and tag filtering using MockFleetDriver."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

import backend.mcp_server as mcp_server_module
from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.errors import (
    ErrorCode,
    recovery_from_exception,
    sanitize_error_message,
)
from backend.core.security import MAX_SERIALS_PER_REQUEST
from backend.mcp_server import (
    TOOL_TAGS,
    BearerAuthMiddleware,
    create_mcp_http_app,
)
from tests.conftest import find_free_port, run_asgi_server
from tests.helpers import make_mcp_stack


def _unwrap_mcp_error(payload: dict[str, Any]) -> dict[str, Any]:
    if "ok" not in payload and isinstance(payload.get("result"), dict):
        return payload["result"]
    return payload


def _assert_structured_mcp_error(
    payload: dict[str, Any],
    *,
    error_code: str,
    retryable: bool,
    error_contains: str | None = None,
) -> dict[str, Any]:
    err = _unwrap_mcp_error(payload)
    assert err["ok"] is False
    assert err["error_code"] == error_code
    assert err["retryable"] is retryable
    assert isinstance(err["recovery_hint"], str) and err["recovery_hint"].strip()
    assert isinstance(err["error"], str) and err["error"].strip()
    if error_contains is not None:
        assert error_contains in err["error"]
    return err


@pytest.mark.parametrize(
    "include_tags",
    [
        pytest.param({"qa"}, id="qa"),
        pytest.param({"fleet"}, id="fleet"),
        pytest.param({"qa", "fleet"}, id="qa-fleet"),
        pytest.param({"hardware"}, id="hardware"),
        pytest.param({"notify"}, id="notify"),
        pytest.param({"native"}, id="native"),
        pytest.param({"vision"}, id="vision"),
        pytest.param({"automation"}, id="automation"),
        pytest.param({"core"}, id="core"),
        pytest.param({"unknown"}, id="unknown"),
        pytest.param(None, id="none"),
        pytest.param(set(), id="empty-set"),
    ],
)
async def test_mcp_tag_filtering(
    tmp_path: Path, include_tags: set[str] | None
) -> None:
    _, _, mcp = make_mcp_stack(tmp_path, include_tags=include_tags)
    tools = {t.name: t for t in await mcp.list_tools()}

    if not include_tags:
        expected_names = set(TOOL_TAGS)
    else:
        expected_names = {
            name for name, tag in TOOL_TAGS.items() if tag == "core" or tag in include_tags
        }

    assert set(tools) == expected_names
    for name, tool in tools.items():
        assert (tool.meta or {}).get("tags") == [TOOL_TAGS[name]]


async def test_mcp_vision_tag_isolation(tmp_path: Path) -> None:
    vision_tools = {
        "get_semantic_view",
        "get_screen_delta",
        "wait_for_screen_settled",
        "tap_ocr_text",
        "scroll_to_ocr_anchor",
    }

    _, _, qa_fleet_mcp = make_mcp_stack(tmp_path, include_tags={"qa", "fleet"})
    qa_fleet_names = {t.name for t in await qa_fleet_mcp.list_tools()}
    assert qa_fleet_names.isdisjoint(vision_tools)

    _, _, vision_mcp = make_mcp_stack(tmp_path, include_tags={"vision"})
    vision_names = {t.name for t in await vision_mcp.list_tools()}
    assert vision_names == {"list_devices"} | vision_tools

    _, _, native_mcp = make_mcp_stack(tmp_path, include_tags={"native"})
    native_names = {t.name for t in await native_mcp.list_tools()}
    assert native_names == {"list_devices", "run_native_workflow", "open_deep_link"}
    assert "open_deep_link" not in qa_fleet_names

    automation_tools = {
        "list_automations",
        "set_automation_enabled",
        "run_automation_once",
        "arm_watcher",
        "disarm_watcher",
        "poll_automation_events",
    }
    assert qa_fleet_names.isdisjoint(automation_tools)
    _, _, auto_mcp = make_mcp_stack(tmp_path, include_tags={"automation"})
    auto_names = {t.name for t in await auto_mcp.list_tools()}
    assert auto_names == {"list_devices"} | automation_tools


@pytest.mark.parametrize(
    ("include_tags", "tool_name", "arguments"),
    [
        pytest.param(
            {"qa"},
            "hardware_vbus_cycle",
            {"serial": "mock-android-01", "delay_sec": 3},
            id="qa-excludes-hardware_vbus_cycle",
        ),
        pytest.param(
            {"fleet"},
            "hardware_vbus_cycle",
            {"serial": "mock-android-01", "delay_sec": 3},
            id="fleet-excludes-hardware_vbus_cycle",
        ),
        pytest.param(
            {"qa"},
            "batch_actions",
            {"serial": "mock-android-01", "steps": [{"action": "wait", "seconds": 0.01}]},
            id="qa-excludes-batch_actions",
        ),
        pytest.param(
            {"fleet"},
            "web_sync_and_inspect",
            {"serials": ["mock-ios-01"], "url": "http://localhost:3000/checkout"},
            id="fleet-excludes-web_sync_and_inspect",
        ),
    ],
)
async def test_mcp_excluded_tool_call_raises_tool_error(
    tmp_path: Path,
    include_tags: set[str],
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    _, _, mcp = make_mcp_stack(tmp_path, include_tags=include_tags)
    with pytest.raises(ToolError, match="Unknown tool"):
        await mcp.call_tool(tool_name, arguments)


@pytest.mark.parametrize(
    ("argv", "expected_tags"),
    [
        pytest.param(["--include-tags", " qa , fleet "], {"qa", "fleet"}, id="csv-trimmed"),
        pytest.param(["--include-tags", ""], None, id="empty-flag"),
        pytest.param(["--include-tags", "  ,   "], None, id="whitespace-only-flag"),
        pytest.param([], None, id="default-omitted"),
    ],
)
def test_mcp_main_include_tags_parsing(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    expected_tags: set[str] | None,
) -> None:
    fake_runtime = SimpleNamespace(
        fleet=object(),
        orchestrator=object(),
        bundle_gen=object(),
    )
    captured_tags: list[set[str] | None] = []
    stdio_calls: list[str] = []

    monkeypatch.setattr(
        mcp_server_module,
        "create_fleet_runtime",
        lambda driver_mode=None: fake_runtime,
    )

    def _fake_create_mcp_server(
        fleet: Any,
        orchestrator: Any,
        bundle_gen: Any,
        *,
        include_tags: set[str] | None = None,
        host: str = "127.0.0.1",
        port: int = 8802,
        automation_runner: Any | None = None,
    ) -> mcp_server_module.FastMCP:
        assert fleet is fake_runtime.fleet
        assert orchestrator is fake_runtime.orchestrator
        assert bundle_gen is fake_runtime.bundle_gen
        captured_tags.append(include_tags)
        return mcp_server_module.FastMCP("devicelab", host=host, port=port)

    monkeypatch.setattr(mcp_server_module, "create_mcp_server", _fake_create_mcp_server)
    monkeypatch.setattr(
        mcp_server_module.FastMCP,
        "run",
        lambda self, transport="stdio", mount_path=None: stdio_calls.append(transport),
    )

    mcp_server_module.main(argv)

    assert captured_tags == [expected_tags]
    assert stdio_calls == ["stdio"]


async def test_mcp_tools_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, mcp = make_mcp_stack(tmp_path)

    _, devices = await mcp.call_tool("list_devices", {})
    assert len(devices["result"]) == 4

    _, inspect = await mcp.call_tool(
        "web_sync_and_inspect",
        {"serials": ["mock-ios-01"], "url": "http://localhost:3000/checkout"},
    )
    assert inspect["result"][0]["qa_issues"][0]["label"] == "QA-01"

    _, vqa = await mcp.call_tool(
        "run_visual_qa",
        {"serials": ["mock-android-02"], "url": "http://localhost:3000/checkout"},
    )
    assert vqa["mock-android-02"][0]["id"] == "android-horizontal-overflow"

    _, bundle = await mcp.call_tool(
        "export_audit_bundle",
        {"scope": "issues", "sheet_mode": "single", "url": "http://localhost:3000/checkout"},
    )
    assert bundle["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
    assert bundle["audit_json"]["scope"] == "issues"
    assert bundle["audit_json"]["serials"] is None

    _, filtered_bundle = await mcp.call_tool(
        "export_audit_bundle",
        {
            "scope": "all",
            "sheet_mode": "single",
            "url": "http://localhost:3000/checkout",
            "serials": ["mock-ios-01"],
        },
    )
    filtered_serials = [d["serial"] for d in filtered_bundle["audit_json"]["devices"]]
    assert filtered_serials == ["mock-ios-01"]
    assert filtered_bundle["audit_json"]["scope"] == "all"
    assert filtered_bundle["audit_json"]["serials"] == ["mock-ios-01"]
    persisted_json = json.loads(Path(filtered_bundle["json_path"]).read_text(encoding="utf-8"))
    assert persisted_json["scope"] == "all"
    assert persisted_json["serials"] == ["mock-ios-01"]

    _, bad_serial_res = await mcp.call_tool(
        "export_audit_bundle",
        {"serials": ["../bad;serial"], "url": "http://localhost:3000/checkout"},
    )
    _assert_structured_mcp_error(
        bad_serial_res,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="Invalid device serial",
    )

    _, tree = await mcp.call_tool("get_ui_tree", {"serial": "mock-android-01"})
    classes = {n["class"] for n in tree["result"]}
    assert "android.widget.EditText" in classes

    _, bad_xpath_res = await mcp.call_tool(
        "get_ui_tree", {"serial": "mock-android-01", "xpath": "["}
    )
    _assert_structured_mcp_error(
        bad_xpath_res,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="Invalid XPath expression",
    )
    _, long_xpath_res = await mcp.call_tool(
        "get_ui_tree",
        {"serial": "mock-android-01", "xpath": ("./" * 1000) + "node"},
    )
    _assert_structured_mcp_error(
        long_xpath_res,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="Invalid XPath expression",
    )

    _, tap_res = await mcp.call_tool(
        "tap_element", {"serial": "mock-android-01", "text": "Pay Now"}
    )
    assert tap_res["status"] == "ok"

    _, input_res = await mcp.call_tool(
        "input_text_safe",
        {
            "serial": "mock-android-01",
            "text": "DEVICELAB",
            "resource_id": "com.devicelab.app:id/coupon_input",
        },
    )
    assert input_res["value"] == "DEVICELAB"

    _, batch_res = await mcp.call_tool(
        "batch_actions",
        {
            "serial": "mock-android-01",
            "steps": [{"action": "scroll", "percent": 50}, {"action": "wait", "seconds": 0.01}],
        },
    )
    assert batch_res["executed"] == 2

    _, jobs = await mcp.call_tool(
        "dispatch_fleet_jobs",
        {"instruction": "全端末で /checkout の導線を並列検証"},
    )
    assert len(jobs["result"]) == 4

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    _, vbus_denied = await mcp.call_tool(
        "hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3}
    )
    _assert_structured_mcp_error(
        vbus_denied,
        error_code=ErrorCode.PERMISSION_DENIED,
        retryable=False,
        error_contains="DEVICELAB_ALLOW_WRITE",
    )

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    _, vbus_res = await mcp.call_tool(
        "hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3}
    )
    assert json.loads(json.dumps(vbus_res))["status"] == "ok"


@pytest.mark.parametrize(
    ("env_value", "should_allow"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("true", False),
        ("True", False),
        ("yes", False),
        ("on", False),
        ("2", False),
        ("1", True),
    ],
)
async def test_mcp_hardware_vbus_cycle_write_gate_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    should_allow: bool,
) -> None:
    if env_value is None:
        monkeypatch.delenv("DEVICELAB_ALLOW_WRITE", raising=False)
    else:
        monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", env_value)

    _, fleet, mcp = make_mcp_stack(tmp_path)
    if should_allow:
        _, vbus_res = await mcp.call_tool(
            "hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3}
        )
        assert vbus_res["status"] == "ok"
    else:
        _, vbus_denied = await mcp.call_tool(
            "hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3}
        )
        _assert_structured_mcp_error(
            vbus_denied,
            error_code=ErrorCode.PERMISSION_DENIED,
            retryable=False,
            error_contains="DEVICELAB_ALLOW_WRITE",
        )
        # Direct Fleet Python callers still receive PermissionError with recovery metadata.
        with pytest.raises(PermissionError, match="DEVICELAB_ALLOW_WRITE") as exc_info:
            await fleet.hardware_vbus_cycle("mock-android-01", delay_sec=3)
        assert getattr(exc_info.value, "error_code", None) == ErrorCode.PERMISSION_DENIED
        assert getattr(exc_info.value, "retryable", None) is False
        assert bool(str(getattr(exc_info.value, "recovery_hint", "")).strip())


async def test_mcp_web_sync_and_inspect_omits_screenshot_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path)
    url = "http://localhost:3000/checkout"

    tools = {t.name: t for t in await mcp.list_tools()}
    ws_tool = tools["web_sync_and_inspect"]
    assert "include_screenshot" in (ws_tool.description or "")
    include_prop = ws_tool.inputSchema["properties"]["include_screenshot"]
    assert include_prop["type"] == "boolean"
    assert include_prop["default"] is False

    # 1. Default web_sync_and_inspect omits screenshot_b64 and stays below 10 KiB across 4 devices
    _, default_res = await mcp.call_tool(
        "web_sync_and_inspect",
        {"serials": None, "url": url},
    )
    default_items = default_res["result"]
    assert len(default_items) == 4
    assert all("screenshot_b64" not in item for item in default_items)
    default_bytes = len(json.dumps(default_items, separators=(",", ":")).encode("utf-8"))
    assert default_bytes < 10 * 1024

    # 2. Fleet._inspect_cache still holds full screenshots for downstream tools
    for item in default_items:
        cached = fleet.get_cached_inspect(item["serial"])
        assert cached is not None
        assert cached.screenshot_b64

    # export_audit_bundle consumes cached screenshots without extra web_sync_and_inspect captures
    async def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("export_audit_bundle should reuse cached inspections")

    monkeypatch.setattr(fleet, "web_sync_and_inspect", _fail_if_called)
    _, bundle = await mcp.call_tool(
        "export_audit_bundle",
        {"scope": "all", "sheet_mode": "single", "url": url},
    )
    assert bundle["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
    assert len(bundle["audit_json"]["devices"]) == 4
    assert bundle["contact_sheet_files"]
    sheet_path = Path(bundle["bundle_dir"]) / bundle["contact_sheet_files"][0]
    assert sheet_path.exists() and sheet_path.stat().st_size > 0
    monkeypatch.undo()

    # 3. clear_cache=True with default include_screenshot=False still omits screenshot_b64
    #    while refreshing Fleet._inspect_cache with screenshots
    _, refreshed_res = await mcp.call_tool(
        "web_sync_and_inspect",
        {"serials": None, "url": url, "clear_cache": True},
    )
    refreshed_items = refreshed_res["result"]
    assert len(refreshed_items) == 4
    assert all("screenshot_b64" not in item for item in refreshed_items)
    for item in refreshed_items:
        cached = fleet.get_cached_inspect(item["serial"])
        assert cached is not None
        assert cached.screenshot_b64

    # 4. Opt-in include_screenshot=True returns non-empty screenshot_b64
    _, opt_in_res = await mcp.call_tool(
        "web_sync_and_inspect",
        {"serials": None, "url": url, "include_screenshot": True},
    )
    opt_in_items = opt_in_res["result"]
    assert len(opt_in_items) == 4
    assert all(item.get("screenshot_b64") for item in opt_in_items)
    opt_in_bytes = len(json.dumps(opt_in_items, separators=(",", ":")).encode("utf-8"))
    assert opt_in_bytes > default_bytes

    # 5. Empty device list serializes cleanly when screenshot_b64 is excluded
    async def _no_devices() -> list[Any]:
        return []

    monkeypatch.setattr(fleet, "list_devices", _no_devices)
    _, empty_res = await mcp.call_tool(
        "web_sync_and_inspect",
        {"serials": None, "url": url},
    )
    assert empty_res["result"] == []


async def test_mcp_export_audit_bundle_does_not_block_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, mcp = make_mcp_stack(tmp_path)

    started = threading.Event()
    release = threading.Event()
    unblocked_by_concurrent_task = False
    original_generate = AuditBundleGenerator.generate

    def blocking_generate(
        self: AuditBundleGenerator, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        nonlocal unblocked_by_concurrent_task
        started.set()
        unblocked_by_concurrent_task = release.wait(timeout=2.0)
        return original_generate(self, *args, **kwargs)

    monkeypatch.setattr(AuditBundleGenerator, "generate", blocking_generate)

    export_task = asyncio.create_task(
        mcp.call_tool(
            "export_audit_bundle",
            {
                "scope": "issues",
                "sheet_mode": "single",
                "url": "http://localhost:3000/checkout",
            },
        )
    )
    try:
        deadline = time.monotonic() + 2.0
        while not started.is_set():
            assert time.monotonic() < deadline, "AuditBundleGenerator.generate did not start"
            await asyncio.sleep(0.01)

        assert not export_task.done(), (
            "export_audit_bundle blocked the event loop instead of offloading to a thread"
        )
        _, devices = await mcp.call_tool("list_devices", {})
        assert len(devices["result"]) == 4
        assert not export_task.done()
    finally:
        release.set()

    _, bundle = await export_task
    assert bundle["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
    assert unblocked_by_concurrent_task is True


def _parse_mcp_http_response(resp: httpx.Response) -> dict[str, Any]:
    content_type = resp.headers.get("content-type", "")
    if "application/json" in content_type:
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            payload = line.removeprefix("data:").strip()
            if payload:
                return json.loads(payload)
    raise AssertionError(f"Could not parse MCP response: {resp.text!r}")


async def test_mcp_streamable_http_bearer_auth(tmp_path: Path) -> None:
    token = "test-mcp-http-secret-token"
    port = find_free_port(min_port=8801)
    _, _, mcp = make_mcp_stack(tmp_path, host="127.0.0.1", port=port)
    app = create_mcp_http_app(mcp, transport="streamable-http", api_token=token)

    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }
    list_payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    call_payload = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "list_devices", "arguments": {}},
    }
    base_headers = {"Accept": "application/json, text/event-stream"}

    async with run_asgi_server(app, port) as base_url, httpx.AsyncClient(
        base_url=base_url, timeout=5.0
    ) as client:
        # Missing token rejected across initialize, tools/list, and tools/call
        for payload in (init_payload, list_payload, call_payload):
            unauth = await client.post("/mcp", json=payload, headers=base_headers)
            assert unauth.status_code == 401
            assert unauth.headers.get("www-authenticate") == "Bearer"
            assert "detail" in unauth.json()

        # Malformed and wrong tokens rejected
        for bad_auth in ("Basic dXNlcjpwYXNz", "Bearer", "Bearer wrong-token"):
            resp = await client.post(
                "/mcp",
                json=init_payload,
                headers={**base_headers, "Authorization": bad_auth},
            )
            assert resp.status_code == 401
            assert resp.headers.get("www-authenticate") == "Bearer"

        # Valid Bearer token completes initialize, tools/list, and tools/call
        auth_headers = {**base_headers, "Authorization": f"Bearer {token}"}
        init_resp = await client.post("/mcp", json=init_payload, headers=auth_headers)
        assert init_resp.status_code == 200
        init_data = _parse_mcp_http_response(init_resp)
        assert init_data["id"] == 1
        assert "result" in init_data

        session_id = init_resp.headers.get("mcp-session-id")
        if session_id:
            auth_headers["mcp-session-id"] = session_id

        notif_resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=auth_headers,
        )
        assert notif_resp.status_code in (200, 202)

        list_resp = await client.post("/mcp", json=list_payload, headers=auth_headers)
        assert list_resp.status_code == 200
        list_data = _parse_mcp_http_response(list_resp)
        tool_names = {t["name"] for t in list_data["result"]["tools"]}
        assert len(tool_names) == 32
        assert "list_devices" in tool_names

        call_resp = await client.post("/mcp", json=call_payload, headers=auth_headers)
        assert call_resp.status_code == 200
        call_data = _parse_mcp_http_response(call_resp)
        assert call_data["result"]["isError"] is False
        assert len(call_data["result"]["structuredContent"]["result"]) == 4


async def test_mcp_sse_bearer_auth(tmp_path: Path) -> None:
    token = "test-mcp-sse-secret-token"
    port = find_free_port(min_port=8801)
    _, _, mcp = make_mcp_stack(tmp_path, host="127.0.0.1", port=port)
    app = create_mcp_http_app(mcp, transport="sse", api_token=token)

    async with run_asgi_server(app, port) as base_url, httpx.AsyncClient(
        base_url=base_url, timeout=5.0
    ) as client:
        # Missing and wrong tokens rejected on /sse and /messages/
        for method, path in (("GET", "/sse"), ("POST", "/messages/")):
            unauth = await client.request(method, path)
            assert unauth.status_code == 401
            assert unauth.headers.get("www-authenticate") == "Bearer"
            assert "detail" in unauth.json()

            wrong = await client.request(
                method, path, headers={"Authorization": "Bearer wrong-token"}
            )
            assert wrong.status_code == 401
            assert wrong.headers.get("www-authenticate") == "Bearer"

        # Authenticated SSE session completes initialize, tools/list, and tools/call
        auth_headers = {"Authorization": f"Bearer {token}"}
        async with client.stream("GET", "/sse", headers=auth_headers) as sse_resp:
            assert sse_resp.status_code == 200
            lines = sse_resp.aiter_lines()

            async def _next_event() -> tuple[str, str]:
                event_name = ""
                data_lines: list[str] = []
                async for line in lines:
                    if line.startswith("event:"):
                        event_name = line.removeprefix("event:").strip()
                    elif line.startswith("data:"):
                        data_lines.append(line.removeprefix("data:").strip())
                    elif line == "" and (event_name or data_lines):
                        return event_name, "\n".join(data_lines)
                raise AssertionError("SSE stream closed before yielding next event")

            event_name, endpoint_path = await asyncio.wait_for(_next_event(), timeout=3.0)
            assert event_name == "endpoint"
            assert endpoint_path.startswith("/messages/")

            # Even with a valid session_id, unauthenticated POST to /messages/ must be rejected
            unauth_msg = await client.post(
                endpoint_path,
                json={"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}},
            )
            assert unauth_msg.status_code == 401

            init_post = await client.post(
                endpoint_path,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest-sse", "version": "1.0"},
                    },
                },
                headers=auth_headers,
            )
            assert init_post.status_code == 202
            ev, data = await asyncio.wait_for(_next_event(), timeout=3.0)
            assert ev == "message"
            init_msg = json.loads(data)
            assert init_msg["id"] == 1
            assert "result" in init_msg

            notif_post = await client.post(
                endpoint_path,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=auth_headers,
            )
            assert notif_post.status_code == 202

            list_post = await client.post(
                endpoint_path,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers=auth_headers,
            )
            assert list_post.status_code == 202
            ev, data = await asyncio.wait_for(_next_event(), timeout=3.0)
            assert ev == "message"
            list_msg = json.loads(data)
            assert len(list_msg["result"]["tools"]) == 32

            call_post = await client.post(
                endpoint_path,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "list_devices", "arguments": {}},
                },
                headers=auth_headers,
            )
            assert call_post.status_code == 202
            ev, data = await asyncio.wait_for(_next_event(), timeout=3.0)
            assert ev == "message"
            call_msg = json.loads(data)
            assert call_msg["result"]["isError"] is False
            assert len(call_msg["result"]["structuredContent"]["result"]) == 4


def test_mcp_main_transport_dispatch_and_safe_logging(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stdio_calls: list[str] = []
    uvicorn_calls: list[tuple[Any, str, int]] = []

    monkeypatch.setattr(
        mcp_server_module.FastMCP,
        "run",
        lambda self, transport="stdio", mount_path=None: stdio_calls.append(transport),
    )
    monkeypatch.setattr(
        mcp_server_module.uvicorn,
        "run",
        lambda app, host, port: uvicorn_calls.append((app, host, port)),
    )

    mcp_server_module.main(["--transport", "stdio", "--driver", "mock"])
    assert stdio_calls == ["stdio"]
    assert uvicorn_calls == []

    secret_token = "super-secret-devicelab-token-value-12345"
    monkeypatch.setenv("DEVICELAB_API_TOKEN", secret_token)
    with caplog.at_level(logging.INFO, logger="devicelab.mcp"):
        mcp_server_module.main(
            [
                "--transport",
                "streamable-http",
                "--host",
                "127.0.0.1",
                "--port",
                "8812",
                "--driver",
                "mock",
            ]
        )
        mcp_server_module.main(
            [
                "--transport",
                "sse",
                "--host",
                "127.0.0.1",
                "--port",
                "8813",
                "--driver",
                "mock",
            ]
        )

    assert len(uvicorn_calls) == 2
    for app, host, port in uvicorn_calls:
        assert isinstance(app, BearerAuthMiddleware)
        assert app.api_token == secret_token
        assert host == "127.0.0.1"
        assert port in (8812, 8813)

    assert secret_token not in caplog.text
    assert secret_token[:6] not in caplog.text
    assert "DeviceLab MCP server ready" in caplog.text
    assert "token=<configured>" in caplog.text

    short_token = "demo12"
    caplog.clear()
    monkeypatch.setenv("DEVICELAB_API_TOKEN", short_token)
    with caplog.at_level(logging.INFO, logger="devicelab.mcp"):
        mcp_server_module.main(
            [
                "--transport",
                "streamable-http",
                "--host",
                "127.0.0.1",
                "--port",
                "8814",
                "--driver",
                "mock",
            ]
        )

    assert short_token not in caplog.text
    assert "DeviceLab MCP server ready" in caplog.text
    assert "token=<configured>" in caplog.text


async def test_mcp_serials_and_batch_actions_bounds(tmp_path: Path) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path)

    oversized = ["mock-android-01"] * (MAX_SERIALS_PER_REQUEST + 1)
    for tool_name, args in (
        ("web_sync_and_inspect", {"serials": oversized, "url": "http://localhost:3000/checkout"}),
        ("run_visual_qa", {"serials": oversized, "url": "http://localhost:3000/checkout"}),
        ("export_audit_bundle", {"serials": oversized, "url": "http://localhost:3000/checkout"}),
    ):
        _, oversized_res = await mcp.call_tool(tool_name, args)
        _assert_structured_mcp_error(
            oversized_res,
            error_code=ErrorCode.INVALID_ARGUMENT,
            retryable=False,
            error_contains="Too many serials",
        )
    assert fleet._locks == {}

    # Exceeding step count or cumulative wait rejects before acquiring session lock
    _, too_many_steps = await mcp.call_tool(
        "batch_actions",
        {
            "serial": "mock-android-01",
            "steps": [{"action": "wait", "seconds": 0.0}] * 120,
            "return_ui_tree": False,
        },
    )
    _assert_structured_mcp_error(
        too_many_steps,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="Too many batch steps",
    )
    _, too_much_wait = await mcp.call_tool(
        "batch_actions",
        {
            "serial": "mock-android-01",
            "steps": [{"action": "wait", "seconds": 10.0}] * 4,
            "return_ui_tree": False,
        },
    )
    _assert_structured_mcp_error(
        too_much_wait,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="Total wait duration",
    )
    assert fleet._locks == {}

    # Deduplicated web_sync_and_inspect runs once per unique serial
    _, sync_res = await mcp.call_tool(
        "web_sync_and_inspect",
        {"serials": ["mock-android-01"] * 5, "url": "http://localhost:3000/checkout"},
    )
    assert len(sync_res["result"]) == 1
    assert sync_res["result"][0]["serial"] == "mock-android-01"


async def test_mcp_streamable_http_rejects_oversized_batch_actions(tmp_path: Path) -> None:
    token = "test-mcp-bounds-secret-token"
    port = find_free_port(min_port=8801)
    _, fleet, mcp = make_mcp_stack(tmp_path, host="127.0.0.1", port=port)
    app = create_mcp_http_app(mcp, transport="streamable-http", api_token=token)
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }

    async with run_asgi_server(app, port) as base_url, httpx.AsyncClient(
        base_url=base_url, timeout=5.0
    ) as client:
        init_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
            headers=headers,
        )
        assert init_resp.status_code == 200
        session_id = init_resp.headers.get("mcp-session-id")
        if session_id:
            headers["mcp-session-id"] = session_id

        await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=headers,
        )

        call_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "batch_actions",
                    "arguments": {
                        "serial": "mock-android-01",
                        "steps": [{"action": "wait", "seconds": 0.0}] * 120,
                        "return_ui_tree": False,
                    },
                },
            },
            headers=headers,
        )
        assert call_resp.status_code == 200
        call_data = _parse_mcp_http_response(call_resp)
        assert call_data["result"]["isError"] is False
        structured = call_data["result"].get("structuredContent") or json.loads(
            call_data["result"]["content"][0]["text"]
        )
        _assert_structured_mcp_error(
            structured,
            error_code=ErrorCode.INVALID_ARGUMENT,
            retryable=False,
            error_contains="Too many batch steps",
        )
        assert fleet._locks == {}


async def test_mcp_export_audit_bundle_with_baseline_diff(tmp_path: Path) -> None:
    _, _, mcp = make_mcp_stack(tmp_path)
    # TOOL_TAGS stays strictly at 32 tools
    assert len(mcp_server_module.TOOL_TAGS) == 32
    assert len(await mcp.list_tools()) == 32

    checkout_url = "http://localhost:3000/checkout"
    pricing_url = "http://localhost:3000/pricing"

    # First run with baseline_bundle_id="latest" when no prior bundle exists for route
    _, first = await mcp.call_tool(
        "export_audit_bundle",
        {
            "scope": "all",
            "sheet_mode": "single",
            "url": checkout_url,
            "baseline_bundle_id": "latest",
        },
    )
    assert first["audit_json"]["schema"] == "devicelab.audit_bundle.v1"
    assert first["regression_diff"] is None
    assert first["diff_md"] == ""
    first_id = first["bundle_id"]

    # Generate an unrelated bundle on a different route (/pricing)
    time.sleep(0.02)
    _, pricing_bundle = await mcp.call_tool(
        "export_audit_bundle",
        {"scope": "all", "sheet_mode": "single", "url": pricing_url},
    )
    assert "regression_diff" not in pricing_bundle

    # Second /checkout run with baseline_bundle_id="latest" must compare against first /checkout run
    time.sleep(0.02)
    _, second = await mcp.call_tool(
        "export_audit_bundle",
        {
            "scope": "all",
            "sheet_mode": "single",
            "url": checkout_url,
            "baseline_bundle_id": "latest",
        },
    )
    diff = second["regression_diff"]
    assert diff is not None
    assert diff["schema"] == "devicelab.audit_diff.v1"
    assert diff["baseline"]["bundle_id"] == first_id
    assert diff["target"]["bundle_id"] == second["bundle_id"]
    assert diff["summary"]["sharedDeviceCount"] == 4
    assert diff["summary"]["resolvedCount"] == 0
    assert diff["summary"]["regressedCount"] == 0
    assert second["diff_md"] == diff["diff_md"]
    assert first_id in second["diff_md"]

    # Explicit baseline_bundle_id works across any stored bundle
    _, explicit = await mcp.call_tool(
        "export_audit_bundle",
        {
            "scope": "all",
            "sheet_mode": "single",
            "url": checkout_url,
            "baseline_bundle_id": first_id,
        },
    )
    assert explicit["regression_diff"]["baseline"]["bundle_id"] == first_id
    assert explicit["regression_diff"]["target"]["bundle_id"] == explicit["bundle_id"]

    # Invalid or missing baseline_bundle_id fails cleanly without creating a new bundle
    existing_dirs = sorted(p.name for p in tmp_path.iterdir())
    _, bad_baseline = await mcp.call_tool(
        "export_audit_bundle",
        {"url": checkout_url, "baseline_bundle_id": "../escape"},
    )
    _assert_structured_mcp_error(
        bad_baseline,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="Invalid identifier or filename",
    )
    _, missing_baseline = await mcp.call_tool(
        "export_audit_bundle",
        {"url": checkout_url, "baseline_bundle_id": "bundle-nonexistent"},
    )
    _assert_structured_mcp_error(
        missing_baseline,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="not found",
    )
    assert sorted(p.name for p in tmp_path.iterdir()) == existing_dirs


async def test_mcp_tool_tags_is_single_source_of_truth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(mcp_server_module.TOOL_TAGS, "hardware_vbus_cycle", "qa")

    _, _, qa_mcp = make_mcp_stack(tmp_path, include_tags={"qa"})
    qa_tools = {t.name: t for t in await qa_mcp.list_tools()}
    assert "hardware_vbus_cycle" in qa_tools
    assert (qa_tools["hardware_vbus_cycle"].meta or {}).get("tags") == ["qa"]

    _, _, hw_mcp = make_mcp_stack(tmp_path, include_tags={"hardware"})
    hw_tools = {t.name: t for t in await hw_mcp.list_tools()}
    assert "hardware_vbus_cycle" not in hw_tools


def _contains_untyped_dict_schema(schema: Any) -> bool:
    if isinstance(schema, dict):
        if schema.get("additionalProperties") is True:
            return True
        return any(_contains_untyped_dict_schema(v) for v in schema.values())
    if isinstance(schema, list):
        return any(_contains_untyped_dict_schema(item) for item in schema)
    return False


async def test_mcp_schema_descriptions_enums_bounds_and_typed_models(tmp_path: Path) -> None:
    _, _, mcp = make_mcp_stack(tmp_path)
    tools = await mcp.list_tools()
    assert len(TOOL_TAGS) == 32
    assert len(tools) == 32

    tools_by_name = {t.name: t for t in tools}
    total_params = 0
    missing_descriptions: list[str] = []
    untyped_dict_tools: list[str] = []
    required_nullable_serials: list[str] = []

    for tool in tools:
        schema = tool.inputSchema
        props = schema.get("properties", {})
        required = set(schema.get("required", []))

        if _contains_untyped_dict_schema(schema):
            untyped_dict_tools.append(tool.name)

        for param_name, param_schema in props.items():
            total_params += 1
            desc = param_schema.get("description")
            if not isinstance(desc, str) or not desc.strip():
                missing_descriptions.append(f"{tool.name}.{param_name}")

            if param_name == "serials" and param_name in required:
                any_of = param_schema.get("anyOf", [])
                if any(branch.get("type") == "null" for branch in any_of):
                    required_nullable_serials.append(f"{tool.name}.{param_name}")

        for def_name, def_schema in (schema.get("$defs") or {}).items():
            for field_name, field_schema in (def_schema.get("properties") or {}).items():
                desc = field_schema.get("description")
                if not isinstance(desc, str) or not desc.strip():
                    missing_descriptions.append(f"{tool.name}.$defs.{def_name}.{field_name}")

    assert total_params == 138
    assert missing_descriptions == []
    assert untyped_dict_tools == []
    assert required_nullable_serials == []

    # Enum exposure
    picker_props = tools_by_name["set_picker_value"].inputSchema["properties"]
    assert picker_props["order"]["enum"] == ["auto", "next", "previous"]
    assert picker_props["wheel_index"]["minimum"] == 0
    assert picker_props["wheel_index"]["maximum"] == 10
    assert picker_props["max_steps"]["minimum"] == 1
    assert picker_props["max_steps"]["maximum"] == 30

    scroll_props = tools_by_name["scroll_to_ocr_anchor"].inputSchema["properties"]
    assert scroll_props["direction"]["enum"] == ["down", "up"]
    assert scroll_props["max_swipes"]["minimum"] == 1
    assert scroll_props["max_swipes"]["maximum"] == 30

    audit_props = tools_by_name["export_audit_bundle"].inputSchema["properties"]
    assert audit_props["scope"]["enum"] == ["issues", "all"]
    assert audit_props["sheet_mode"]["enum"] == ["single", "per_device"]

    # Runtime-matching numeric bounds spot checks
    wait_props = tools_by_name["wait_for_element"].inputSchema["properties"]
    assert wait_props["timeout_sec"]["minimum"] == 0.1
    assert wait_props["timeout_sec"]["maximum"] == 30.0
    assert wait_props["poll_interval_sec"]["minimum"] == 0.05
    assert wait_props["poll_interval_sec"]["maximum"] == 5.0

    vbus_props = tools_by_name["hardware_vbus_cycle"].inputSchema["properties"]
    assert vbus_props["delay_sec"]["minimum"] == 3
    assert vbus_props["delay_sec"]["maximum"] == 10

    # Structured Pydantic model schemas replace untyped dict[str, Any]
    batch_schema = tools_by_name["batch_actions"].inputSchema
    assert "ActionStep" in batch_schema.get("$defs", {})
    assert "enum" in batch_schema["$defs"]["ActionStep"]["properties"]["action"]

    wf_schema = tools_by_name["run_native_workflow"].inputSchema
    assert "NativeWorkflowStep" in wf_schema.get("$defs", {})
    assert "enum" in wf_schema["$defs"]["NativeWorkflowStep"]["properties"]["action"]

    watcher_schema = tools_by_name["arm_watcher"].inputSchema
    assert "WatcherTrigger" in watcher_schema.get("$defs", {})
    assert "WatcherAction" in watcher_schema.get("$defs", {})
    assert "enum" in watcher_schema["$defs"]["WatcherTrigger"]["properties"]["type"]
    assert "enum" in watcher_schema["$defs"]["WatcherAction"]["properties"]["type"]

    # Optional serials on web_sync_and_inspect and run_visual_qa
    for tool_name in ("web_sync_and_inspect", "run_visual_qa"):
        tool_schema = tools_by_name[tool_name].inputSchema
        assert "serials" not in tool_schema.get("required", [])
        assert "url" in tool_schema.get("required", [])

    # Omitting serials succeeds at runtime for both QA tools
    _, sync_omitted = await mcp.call_tool(
        "web_sync_and_inspect",
        {"url": "http://localhost:3000/checkout"},
    )
    assert len(sync_omitted["result"]) == 4

    _, vqa_omitted = await mcp.call_tool(
        "run_visual_qa",
        {"url": "http://localhost:3000/checkout"},
    )
    assert len(vqa_omitted) == 4


async def test_mcp_automation_tools_sanitize_internal_errors_and_preserve_client_messages(
    tmp_path: Path,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    state_path = "/Users/host/.devicelab/automations_state.json"
    db_path = "/Users/host/.devicelab/automations_events.db"

    class _SanitizeErrorRunner:
        def __init__(self, exc_to_raise: Exception) -> None:
            self._exc = exc_to_raise

        def snapshot(self) -> dict[str, Any]:
            raise self._exc

        def set_enabled(self, _serial: str, _script_id: str, _enabled: bool) -> dict[str, Any]:
            raise self._exc

        async def run_script_for_device(self, _serial: str, _script_id: str) -> dict[str, Any]:
            raise self._exc

        def arm_watcher(self, **_kwargs: Any) -> dict[str, Any]:
            raise self._exc

        def disarm_watcher(self, **_kwargs: Any) -> dict[str, Any]:
            raise self._exc

        async def poll_events(self, **_kwargs: Any) -> dict[str, Any]:
            raise self._exc

    tool_calls: tuple[tuple[str, dict[str, Any]], ...] = (
        ("list_automations", {}),
        (
            "set_automation_enabled",
            {"serial": "mock-android-01", "script_id": "demo", "enabled": True},
        ),
        ("run_automation_once", {"serial": "mock-android-01", "script_id": "demo"}),
        (
            "arm_watcher",
            {
                "serials": ["mock-android-01"],
                "trigger": {"type": "ocr_match", "contains_any": ["OTP"]},
            },
        ),
        ("disarm_watcher", {"watcher_id": "w1"}),
        ("poll_automation_events", {"since_seq": 0}),
    )

    for exc, expected_label in (
        (OSError(f"Permission denied: {state_path}"), "OSError"),
        (
            sqlite3.OperationalError(f"unable to open database file: {db_path}"),
            "OperationalError",
        ),
        (RuntimeError(f"corrupt state at {state_path}"), "RuntimeError"),
    ):
        mcp_err = mcp_server_module.create_mcp_server(
            fleet,
            mcp_server_module.FleetOrchestrator(fleet),
            AuditBundleGenerator(tmp_path),
            include_tags={"automation"},
            automation_runner=_SanitizeErrorRunner(exc),
        )
        for tool_name, args in tool_calls:
            _, res = await mcp_err.call_tool(tool_name, args)
            assert res["ok"] is False
            assert res["error"] == expected_label
            serialized = json.dumps(res)
            assert state_path not in serialized
            assert db_path not in serialized

    # Safe client messages for KeyError and ValueError must be preserved
    mcp_key = mcp_server_module.create_mcp_server(
        fleet,
        mcp_server_module.FleetOrchestrator(fleet),
        AuditBundleGenerator(tmp_path),
        include_tags={"automation"},
        automation_runner=_SanitizeErrorRunner(KeyError("Unknown automation script: demo")),
    )
    _, key_res = await mcp_key.call_tool(
        "set_automation_enabled",
        {"serial": "mock-android-01", "script_id": "demo", "enabled": True},
    )
    assert key_res["ok"] is False
    assert "Unknown automation script" in key_res["error"]

    mcp_val = mcp_server_module.create_mcp_server(
        fleet,
        mcp_server_module.FleetOrchestrator(fleet),
        AuditBundleGenerator(tmp_path),
        include_tags={"automation"},
        automation_runner=_SanitizeErrorRunner(ValueError("Unsafe regex pattern rejected")),
    )
    _, val_res = await mcp_val.call_tool(
        "arm_watcher",
        {
            "serials": ["mock-android-01"],
            "trigger": {"type": "ocr_match", "regex": "(a+)+$"},
        },
    )
    assert val_res["ok"] is False
    assert "Unsafe regex pattern rejected" in val_res["error"]


async def test_stall_guard_blocks_mutating_actions_and_allows_recovery_and_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.fleet import STALL_NO_CHANGE_LIMIT

    driver, fleet, mcp = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"

    # Trip the stall breaker after STALL_NO_CHANGE_LIMIT consecutive no-change outcomes.
    for _ in range(STALL_NO_CHANGE_LIMIT):
        await fleet.record_action_outcome(
            serial, action_sig="tap_ocr:Continue", screen_changed=False
        )
    assert fleet.get_stall_state(serial)["tripped"] is True

    driver_calls: list[str] = []

    async def _fail_if_called(name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        driver_calls.append(name)
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(
        driver, "tap_coordinates", lambda *a, **kw: _fail_if_called("tap_coordinates", *a, **kw)
    )
    monkeypatch.setattr(
        driver, "tap_element", lambda *a, **kw: _fail_if_called("tap_element", *a, **kw)
    )
    monkeypatch.setattr(driver, "swipe", lambda *a, **kw: _fail_if_called("swipe", *a, **kw))
    monkeypatch.setattr(
        driver, "set_picker_value", lambda *a, **kw: _fail_if_called("set_picker_value", *a, **kw)
    )

    guarded_results = [
        await fleet.tap_ocr_text(serial, "Continue"),
        await fleet.set_picker_value(serial, "10"),
        await fleet.scroll_to_ocr_anchor(serial, "Continue"),
        await fleet.tap_element(serial, text="Continue"),
        await fleet.tap_coordinates(serial, 50.0, 50.0),
        await fleet.swipe(serial, 50.0, 70.0, 50.0, 30.0),
        await fleet.batch_actions(serial, [{"action": "tap", "text": "Continue"}]),
        await fleet.run_native_workflow(serial, [{"action": "tap_ocr", "pattern": "Continue"}]),
    ]
    for res in guarded_results:
        assert res["ok"] is False
        assert res["status"] == "stalled"
        assert res["circuit_breaker_tripped"] is True
        assert res["stall_state"]["tripped"] is True
    assert driver_calls == []

    # Read-only calls remain unblocked while tripped.
    shot = await fleet.get_screenshot_info(serial, include_base64=False)
    assert shot["byte_length"] > 0
    tree = await fleet.get_ui_tree(serial)
    assert isinstance(tree, list)
    sem = await fleet.get_semantic_view(serial)
    assert sem["ok"] is True

    # Each recovery action clears the tripped breaker on success.
    async def _trip() -> None:
        for _ in range(STALL_NO_CHANGE_LIMIT):
            await fleet.record_action_outcome(
                serial, action_sig="tap_ocr:Continue", screen_changed=False
            )
        assert fleet.get_stall_state(serial)["tripped"] is True

    # 1. open_app
    app_res = await fleet.open_app(serial, "com.apple.Preferences")
    assert app_res.get("ok") is True
    assert fleet.get_stall_state(serial)["tripped"] is False

    # 2. open_deep_link
    await _trip()
    dl_res = await fleet.open_deep_link(serial, "https://example.com/reset")
    assert dl_res.get("ok") is True
    assert fleet.get_stall_state(serial)["tripped"] is False

    # 3. set_soft_keyboard
    await _trip()
    kbd_res = await fleet.set_soft_keyboard(serial, visible=False)
    assert kbd_res.get("ok") is not False
    assert fleet.get_stall_state(serial)["tripped"] is False

    # 4. handle_system_alert
    await _trip()
    alert_res = await fleet.handle_system_alert(serial, action="accept", optional=True)
    assert alert_res["ok"] is True
    assert fleet.get_stall_state(serial)["tripped"] is False

    # 5. reset_stall=True override on guarded action
    await _trip()
    forced = await fleet.tap_coordinates(serial, 50.0, 50.0, reset_stall=True)
    assert forced["ok"] is True
    assert driver_calls == ["tap_coordinates"]
    assert fleet.get_stall_state(serial)["tripped"] is False

    # MCP tool surface remains strictly at 32 tools.
    assert len(TOOL_TAGS) == 32
    tools = await mcp.list_tools()
    assert len(tools) == 32


async def test_run_native_workflow_passes_observe_delta_and_halts_on_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"
    seen_observe_delta: list[tuple[str, bool]] = []

    async def _spy_tap_ocr(
        target: str, pattern: str, *, observe_delta: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        seen_observe_delta.append(("tap_ocr", observe_delta))
        if observe_delta:
            stall = await fleet.record_action_outcome(
                target, action_sig=f"tap_ocr:{pattern}", screen_changed=False
            )
            out: dict[str, Any] = {"ok": True, "screen_changed": False, "stall_state": stall}
            if stall["circuit_breaker_tripped"]:
                out["circuit_breaker_tripped"] = True
            return out
        return {"ok": True}

    async def _spy_set_picker(
        target: str, target_value: str, *, observe_delta: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        seen_observe_delta.append(("set_picker", observe_delta))
        if observe_delta:
            stall = await fleet.record_action_outcome(
                target, action_sig=f"set_picker:0:{target_value}", screen_changed=False
            )
            out: dict[str, Any] = {"ok": True, "screen_changed": False, "stall_state": stall}
            if stall["circuit_breaker_tripped"]:
                out["circuit_breaker_tripped"] = True
            return out
        return {"ok": True}

    monkeypatch.setattr(fleet, "tap_ocr_text", _spy_tap_ocr)
    monkeypatch.setattr(fleet, "set_picker_value", _spy_set_picker)

    # Explicit observe_delta=False is honored.
    opt_out = await fleet.run_native_workflow(
        serial,
        [
            {"action": "tap_ocr", "pattern": "Next", "observe_delta": False},
            {"action": "set_picker", "target_value": "10", "observe_delta": False},
        ],
        hitl_on_failure=False,
    )
    assert opt_out["status"] == "completed"
    assert seen_observe_delta == [("tap_ocr", False), ("set_picker", False)]

    # Default observe_delta=True detects 3 no-change outcomes and returns status="stalled".
    seen_observe_delta.clear()
    stalled_wf = await fleet.run_native_workflow(
        serial,
        [
            {"action": "tap_ocr", "pattern": "Next"},
            {"action": "set_picker", "target_value": "10"},
            {"action": "tap_ocr", "pattern": "Next"},
            {"action": "tap_ocr", "pattern": "NeverReached"},
        ],
        hitl_on_failure=False,
    )
    assert stalled_wf["ok"] is False
    assert stalled_wf["status"] == "stalled"
    assert stalled_wf["circuit_breaker_tripped"] is True
    assert seen_observe_delta == [("tap_ocr", True), ("set_picker", True), ("tap_ocr", True)]


async def test_batch_actions_stops_on_unsupported_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"
    tap_calls = 0

    async def _unsupported_picker(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"status": "unsupported_picker", "reason": "Picker unsupported on Android"}

    async def _spy_tap(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal tap_calls
        tap_calls += 1
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(driver, "set_picker_value", _unsupported_picker)
    monkeypatch.setattr(driver, "tap_element", _spy_tap)

    res = await fleet.batch_actions(
        serial,
        [
            {"action": "set_picker", "target_value": "12"},
            {"action": "tap", "text": "Save"},
        ],
        return_ui_tree=False,
    )
    assert res["ok"] is False
    assert res["status"] == "failed"
    assert res["failed_step"] == 1
    assert res["executed"] == 1
    assert tap_calls == 0


async def test_android_input_text_safe_checks_exists_before_clear_by_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.drivers.android_adb import AndroidAdbDriver

    driver = AndroidAdbDriver()
    events: list[str] = []

    class _FakeElement:
        def __init__(self, should_exist: bool) -> None:
            self._should_exist = should_exist

        def exists(self, timeout: float = 0.0) -> bool:
            events.append(f"exists:{timeout}")
            return self._should_exist

        def set_text(self, value: str) -> None:
            events.append(f"set_text:{value}")

    class _FakeU2:
        def __init__(self, should_exist: bool) -> None:
            self._el = _FakeElement(should_exist)

        def __call__(self, **kwargs: Any) -> _FakeElement:
            return self._el

    async def _spy_clear(serial: str, count: int = 10) -> None:
        events.append(f"clear_by_keys:{count}")

    monkeypatch.setattr(driver, "clear_by_keys", _spy_clear)

    # When target does not exist, clear_by_keys MUST NOT be called.
    monkeypatch.setattr(driver, "_connect_u2", lambda _serial: _FakeU2(False))
    missing = await driver.input_text_safe(
        "mock-android-01", "hello", resource_id="com.app:id/input", clear_first=True
    )
    assert missing["status"] == "not_found"
    assert events == ["exists:2.0"]

    # When target exists, exists(timeout=2.0) runs strictly before clear_by_keys and set_text.
    events.clear()
    monkeypatch.setattr(driver, "_connect_u2", lambda _serial: _FakeU2(True))
    ok = await driver.input_text_safe(
        "mock-android-01", "hello", resource_id="com.app:id/input", clear_first=True
    )
    assert ok["status"] == "ok"
    assert events == ["exists:2.0", "clear_by_keys:20", "set_text:hello"]


async def test_mcp_centralized_error_boundary_across_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, mcp = make_mcp_stack(tmp_path)
    assert len(TOOL_TAGS) == 32
    assert len(await mcp.list_tools()) == 32

    # 1. open_app unsupported alias on Android & unknown serial
    _, bad_alias = await mcp.call_tool(
        "open_app", {"serial": "mock-android-01", "package_or_bundle_id": "safari"}
    )
    _assert_structured_mcp_error(
        bad_alias,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="package_or_bundle_id",
    )

    _, unknown_app_serial = await mcp.call_tool(
        "open_app", {"serial": "unknown-serial-99", "package_or_bundle_id": "com.example.app"}
    )
    _assert_structured_mcp_error(
        unknown_app_serial,
        error_code=ErrorCode.DEVICE_NOT_FOUND,
        retryable=True,
    )

    # 2. get_screenshot unknown serial
    _, unknown_shot = await mcp.call_tool("get_screenshot", {"serial": "unknown-serial-99"})
    _assert_structured_mcp_error(
        unknown_shot,
        error_code=ErrorCode.DEVICE_NOT_FOUND,
        retryable=True,
    )

    # 3. open_deep_link forbidden scheme
    _, bad_scheme = await mcp.call_tool(
        "open_deep_link", {"serial": "mock-android-01", "uri": "javascript:alert(1)"}
    )
    _assert_structured_mcp_error(
        bad_scheme,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
    )

    # 4. wait_for_element missing selector
    _, missing_selector = await mcp.call_tool(
        "wait_for_element", {"serial": "mock-android-01"}
    )
    _assert_structured_mcp_error(
        missing_selector,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
    )

    # 5. tap_ocr_text invalid regex
    _, bad_regex = await mcp.call_tool(
        "tap_ocr_text", {"serial": "mock-android-01", "pattern": "[unclosed"}
    )
    _assert_structured_mcp_error(
        bad_regex,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
        error_contains="Invalid OCR regex",
    )

    # 6. Non-dict return-annotated tools return structured error dicts cleanly
    _, bad_dispatch = await mcp.call_tool(
        "dispatch_fleet_jobs",
        {"instruction": "check", "target_url": "file:///etc/passwd"},
    )
    _assert_structured_mcp_error(
        bad_dispatch,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
    )

    async def _broken_list_devices() -> list[Any]:
        raise OSError("Permission denied: /Users/devuser/.devicelab/secret_key.pem")

    monkeypatch.setattr(driver, "list_devices", _broken_list_devices)
    _, broken_list = await mcp.call_tool("list_devices", {})
    err_list = _assert_structured_mcp_error(
        broken_list,
        error_code=ErrorCode.INTERNAL_ERROR,
        retryable=False,
    )
    assert err_list["error"] == "OSError"
    assert "/Users/devuser" not in json.dumps(broken_list)


async def test_host_path_redaction_across_mcp_workflow_and_partial_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, mcp = make_mcp_stack(tmp_path)
    leaked_path = "/Users/devuser/.devicelab/secret_key.pem"
    secret_exc = OSError(f"Permission denied: {leaked_path}")

    # 1. Direct MCP tool (get_screenshot)
    async def _fail_shot(_serial: str) -> bytes:
        raise secret_exc

    monkeypatch.setattr(driver, "take_screenshot", _fail_shot)
    _, shot_res = await mcp.call_tool("get_screenshot", {"serial": "mock-android-01"})
    err_shot = _assert_structured_mcp_error(
        shot_res,
        error_code=ErrorCode.INTERNAL_ERROR,
        retryable=False,
    )
    assert err_shot["error"] == "OSError"
    assert "/Users/devuser" not in json.dumps(shot_res)
    monkeypatch.undo()

    # 2. run_native_workflow failure payload + step_results
    async def _fail_tap(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise secret_exc

    monkeypatch.setattr(driver, "tap_element", _fail_tap)
    _, wf_res = await mcp.call_tool(
        "run_native_workflow",
        {
            "serial": "mock-android-01",
            "steps": [{"action": "tap_element", "text": "Pay Now"}],
            "hitl_on_failure": False,
        },
    )
    assert wf_res["ok"] is False
    assert wf_res["error_code"] == ErrorCode.WORKFLOW_STEP_FAILED
    assert isinstance(wf_res["retryable"], bool)
    assert isinstance(wf_res["recovery_hint"], str) and wf_res["recovery_hint"].strip()
    assert "/Users/devuser" not in json.dumps(wf_res)
    monkeypatch.undo()

    # 3. Multi-device partial-failure errors map
    original_inspect = driver.web_open_and_inspect
    failing_serial = "mock-android-01"
    healthy_serial = "mock-ios-01"

    async def _flaky_inspect(serial: str, url: str, **kwargs: Any) -> Any:
        if serial == failing_serial:
            raise secret_exc
        return await original_inspect(serial, url, **kwargs)

    monkeypatch.setattr(driver, "web_open_and_inspect", _flaky_inspect)
    events = fleet.subscribe()
    try:
        results = await fleet.web_sync_and_inspect(
            [healthy_serial, failing_serial], "http://localhost:3000/checkout"
        )
    finally:
        fleet.unsubscribe(events)

    assert [r.serial for r in results] == [healthy_serial]
    drained = []
    while not events.empty():
        drained.append(events.get_nowait())
    sync_events = [e for e in drained if e["type"] == "qa_sync_completed"]
    assert len(sync_events) == 1
    payload = sync_events[0]["payload"]
    assert payload["failed_serials"] == [failing_serial]
    assert payload["errors"][failing_serial] == "OSError"
    assert "/Users/devuser" not in json.dumps(payload)


def test_sanitize_error_message_and_recovery_from_exception_contracts() -> None:
    # POSIX, file://, and Windows paths are stripped while preserving safe context.
    assert "/Users/devuser" not in sanitize_error_message(
        PermissionError("Denied opening /Users/devuser/.devicelab/secret_key.pem")
    )
    assert "C:\\Users\\devuser" not in sanitize_error_message(
        ValueError(r"Bad config at C:\Users\devuser\.devicelab\config.json for mock-android-01")
    )
    assert "mock-android-01" in sanitize_error_message(
        ValueError(r"Bad config at C:\Users\devuser\.devicelab\config.json for mock-android-01")
    )
    assert "file:///etc/passwd" not in sanitize_error_message(
        ValueError("Blocked URI file:///etc/passwd")
    )
    assert sanitize_error_message(
        ValueError("Invalid URL http://localhost:3000/checkout for mock-android-01")
    ) == "Invalid URL http://localhost:3000/checkout for mock-android-01"

    # OSError and sqlite3.Error collapse to exception class name.
    assert sanitize_error_message(OSError("Permission denied: /var/run/secret.sock")) == "OSError"
    assert (
        sanitize_error_message(sqlite3.OperationalError("unable to open /tmp/events.db"))
        == "OperationalError"
    )

    # recovery_from_exception explicitly maps FileNotFoundError and OSError.
    fnf_rec = recovery_from_exception(FileNotFoundError("Audit bundle not found: b1"))
    assert fnf_rec["error_code"] == ErrorCode.INVALID_ARGUMENT
    assert fnf_rec["retryable"] is False
    assert fnf_rec["recovery_hint"].strip()

    os_rec = recovery_from_exception(OSError("I/O error"))
    assert os_rec["error_code"] == ErrorCode.INTERNAL_ERROR
    assert os_rec["retryable"] is False
    assert os_rec["recovery_hint"].strip()


async def test_mcp_reset_stall_clears_tripped_breaker_for_all_seven_guarded_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.fleet import STALL_NO_CHANGE_LIMIT

    _, fleet, mcp = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"

    expected_reset_tools = {
        "tap_element",
        "input_text_safe",
        "set_picker_value",
        "batch_actions",
        "run_native_workflow",
        "tap_ocr_text",
        "scroll_to_ocr_anchor",
    }
    tools = await mcp.list_tools()
    assert len(TOOL_TAGS) == 32
    assert len(tools) == 32
    tools_by_name = {t.name: t for t in tools}
    for name in expected_reset_tools:
        props = tools_by_name[name].inputSchema["properties"]
        assert "reset_stall" in props
        assert props["reset_stall"]["type"] == "boolean"
        assert props["reset_stall"]["default"] is False

    async def _trip() -> None:
        for _ in range(STALL_NO_CHANGE_LIMIT):
            await fleet.record_action_outcome(
                serial, action_sig="tap_ocr:Continue", screen_changed=False
            )
        assert fleet.get_stall_state(serial)["tripped"] is True

    # Ensure OCR tools find a deterministic box without relying on screen pixels.
    from backend.automations.ocr_vision import OcrBox

    async def _fake_capture(
        target: str, **kwargs: Any
    ) -> tuple[bool, list[OcrBox], str, int, dict[str, Any] | None]:
        return (
            True,
            [OcrBox(id=1, text="Continue", confidence=0.99, bbox_norm=(0.4, 0.4, 0.6, 0.5))],
            "portrait",
            0x1234,
            None,
        )

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _fake_capture)

    calls: list[tuple[str, dict[str, Any]]] = [
        ("tap_element", {"serial": serial, "text": "Pay Now"}),
        ("input_text_safe", {"serial": serial, "text": "hello"}),
        ("set_picker_value", {"serial": serial, "target_value": "10"}),
        ("batch_actions", {"serial": serial, "steps": [{"action": "tap", "text": "Pay Now"}]}),
        (
            "run_native_workflow",
            {
                "serial": serial,
                "steps": [{"action": "tap_element", "text": "Pay Now"}],
                "hitl_on_failure": False,
            },
        ),
        ("tap_ocr_text", {"serial": serial, "pattern": "Continue", "hitl_on_not_found": False}),
        (
            "scroll_to_ocr_anchor",
            {"serial": serial, "pattern": "Continue", "hitl_on_not_found": False},
        ),
    ]

    for tool_name, base_args in calls:
        await _trip()
        _, blocked = await mcp.call_tool(tool_name, base_args)
        assert blocked["status"] == "stalled", tool_name
        assert blocked["error_code"] == ErrorCode.STALL_CIRCUIT_BREAKER, tool_name
        assert fleet.get_stall_state(serial)["tripped"] is True

        _, recovered = await mcp.call_tool(tool_name, {**base_args, "reset_stall": True})
        assert recovered.get("status") != "stalled", tool_name
        assert fleet.get_stall_state(serial)["tripped"] is False, tool_name


async def test_mcp_recovery_only_batch_and_workflow_exempt_from_stall_breaker(
    tmp_path: Path,
) -> None:
    from backend.core.fleet import STALL_NO_CHANGE_LIMIT

    _, fleet, mcp = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"

    async def _trip() -> None:
        for _ in range(STALL_NO_CHANGE_LIMIT):
            await fleet.record_action_outcome(
                serial, action_sig="tap_ocr:Continue", screen_changed=False
            )
        assert fleet.get_stall_state(serial)["tripped"] is True

    # Recovery-only batch_actions: handle_alert
    await _trip()
    _, batch_alert = await mcp.call_tool(
        "batch_actions",
        {"serial": serial, "steps": [{"action": "handle_alert", "optional": True}]},
    )
    assert batch_alert["status"] == "ok"
    assert fleet.get_stall_state(serial)["tripped"] is False

    # Recovery-only batch_actions: dismiss_keyboard
    await _trip()
    _, batch_kbd = await mcp.call_tool(
        "batch_actions",
        {"serial": serial, "steps": [{"action": "dismiss_keyboard"}]},
    )
    assert batch_kbd["status"] == "ok"
    assert fleet.get_stall_state(serial)["tripped"] is False

    # Recovery-only run_native_workflow: handle_alert
    await _trip()
    _, wf_alert = await mcp.call_tool(
        "run_native_workflow",
        {
            "serial": serial,
            "steps": [{"action": "handle_alert", "optional": True}],
            "hitl_on_failure": False,
        },
    )
    assert wf_alert["status"] == "completed"
    assert fleet.get_stall_state(serial)["tripped"] is False

    # Recovery-only run_native_workflow: dismiss_keyboard
    await _trip()
    _, wf_kbd = await mcp.call_tool(
        "run_native_workflow",
        {
            "serial": serial,
            "steps": [{"action": "dismiss_keyboard"}],
            "hitl_on_failure": False,
        },
    )
    assert wf_kbd["status"] == "completed"
    assert fleet.get_stall_state(serial)["tripped"] is False

    # Recovery-only run_native_workflow: open_app
    await _trip()
    _, wf_open = await mcp.call_tool(
        "run_native_workflow",
        {
            "serial": serial,
            "steps": [{"action": "open_app", "package": "com.apple.Preferences"}],
            "hitl_on_failure": False,
        },
    )
    assert wf_open["status"] == "completed"
    assert fleet.get_stall_state(serial)["tripped"] is False

    # Mixed recovery + non-recovery steps remain blocked when reset_stall=False.
    await _trip()
    _, mixed_batch = await mcp.call_tool(
        "batch_actions",
        {
            "serial": serial,
            "steps": [
                {"action": "handle_alert", "optional": True},
                {"action": "tap", "text": "Pay Now"},
            ],
        },
    )
    assert mixed_batch["status"] == "stalled"
    assert mixed_batch["error_code"] == ErrorCode.STALL_CIRCUIT_BREAKER
    assert fleet.get_stall_state(serial)["tripped"] is True

    _, mixed_wf = await mcp.call_tool(
        "run_native_workflow",
        {
            "serial": serial,
            "steps": [
                {"action": "handle_alert", "optional": True},
                {"action": "tap_element", "text": "Pay Now"},
            ],
            "hitl_on_failure": False,
        },
    )
    assert mixed_wf["status"] == "stalled"
    assert mixed_wf["error_code"] == ErrorCode.STALL_CIRCUIT_BREAKER
    assert fleet.get_stall_state(serial)["tripped"] is True


async def test_fleet_guard_parity_input_text_keyevent_perform_action_set_scroll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.fleet import STALL_NO_CHANGE_LIMIT

    driver, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    driver_calls: list[str] = []

    async def _record(name: str, payload: dict[str, Any]) -> dict[str, Any]:
        driver_calls.append(name)
        return payload

    monkeypatch.setattr(
        driver,
        "input_text_safe",
        lambda *a, **kw: _record("input_text_safe", {"ok": True, "status": "ok"}),
    )
    monkeypatch.setattr(
        driver,
        "keyevent",
        lambda *a, **kw: _record("keyevent", {"ok": True, "status": "ok"}),
    )
    monkeypatch.setattr(
        driver,
        "perform_action",
        lambda *a, **kw: _record("perform_action", {"ok": True, "status": "ok"}),
    )
    monkeypatch.setattr(
        driver,
        "set_scroll",
        lambda *a, **kw: _record("set_scroll", {"ok": True, "scroll_percent": 40}),
    )

    async def _trip() -> None:
        for _ in range(STALL_NO_CHANGE_LIMIT):
            await fleet.record_action_outcome(
                serial, action_sig="tap_ocr:Continue", screen_changed=False
            )
        assert fleet.get_stall_state(serial)["tripped"] is True

    await _trip()
    blocked_results = [
        await fleet.input_text_safe(serial, "abc"),
        await fleet.keyevent(serial, "KEYCODE_HOME"),
        await fleet.perform_action(serial, "back"),
        await fleet.set_scroll(serial, 40),
    ]
    for res in blocked_results:
        assert res["ok"] is False
        assert res["status"] == "stalled"
        assert res["error_code"] == ErrorCode.STALL_CIRCUIT_BREAKER
    assert driver_calls == []

    # Each method proceeds and clears stall state with reset_stall=True.
    for fn, expected_call in (
        (lambda: fleet.input_text_safe(serial, "abc", reset_stall=True), "input_text_safe"),
        (lambda: fleet.keyevent(serial, "KEYCODE_HOME", reset_stall=True), "keyevent"),
        (lambda: fleet.perform_action(serial, "back", reset_stall=True), "perform_action"),
        (lambda: fleet.set_scroll(serial, 40, reset_stall=True), "set_scroll"),
    ):
        await _trip()
        res = await fn()
        assert res["ok"] is True
        assert fleet.get_stall_state(serial)["tripped"] is False
        assert driver_calls[-1] == expected_call

    # Non-bool reset_stall is rejected.
    with pytest.raises(ValueError, match="reset_stall"):
        await fleet.input_text_safe(serial, "abc", reset_stall="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="reset_stall"):
        await fleet.keyevent(serial, "KEYCODE_HOME", reset_stall=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="reset_stall"):
        await fleet.perform_action(serial, "back", reset_stall=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="reset_stall"):
        await fleet.set_scroll(serial, 40, reset_stall=1)  # type: ignore[arg-type]


async def test_tap_ocr_early_failure_and_scroll_to_ocr_delta_and_keyboard_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.automations.ocr_vision import OcrBox
    from backend.core.fleet import STALL_NO_CHANGE_LIMIT

    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"

    async def _empty_capture(
        target: str, **kwargs: Any
    ) -> tuple[bool, list[OcrBox], str, int, dict[str, Any] | None]:
        return True, [], "portrait", 0x1111, None

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _empty_capture)

    for expected_count in range(1, STALL_NO_CHANGE_LIMIT + 1):
        res = await fleet.tap_ocr_text(serial, "MissingLabel", hitl_on_not_found=False)
        assert res["ok"] is False
        assert res["stall_state"]["consecutive_no_change"] == expected_count
        assert fleet.get_stall_state(serial)["consecutive_no_change"] == expected_count
    assert fleet.get_stall_state(serial)["tripped"] is True

    # Reset and test scroll_to_ocr_anchor observe_delta=True records outcome.
    fleet.reset_stall_tracker(serial)

    async def _match_capture(
        target: str, **kwargs: Any
    ) -> tuple[bool, list[OcrBox], str, int, dict[str, Any] | None]:
        return (
            True,
            [OcrBox(id=1, text="TargetRow", confidence=0.95, bbox_norm=(0.2, 0.4, 0.8, 0.5))],
            "portrait",
            0x2222,
            None,
        )

    async def _no_change_delta(target: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "has_baseline": True, "screen_changed": False}

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _match_capture)
    monkeypatch.setattr(fleet, "get_screen_delta", _no_change_delta)

    scroll_res = await fleet.scroll_to_ocr_anchor(
        serial, "TargetRow", observe_delta=True, hitl_on_not_found=False
    )
    assert scroll_res["ok"] is True
    assert scroll_res["found"] is True
    assert scroll_res["screen_changed"] is False
    assert scroll_res["stall_state"]["consecutive_no_change"] == 1
    assert fleet.get_stall_state(serial)["consecutive_no_change"] == 1

    # Verify scroll_to_ocr_anchor preserves _stall_state across internal keyboard dismissal.
    await fleet.record_action_outcome(
        serial, action_sig="tap_ocr:Other", screen_changed=False
    )
    assert fleet.get_stall_state(serial)["consecutive_no_change"] == 2
    kbd_called = False
    orig_set_soft_keyboard = fleet.set_soft_keyboard

    async def _spy_kbd(target: str, visible: bool | None = None) -> dict[str, Any]:
        nonlocal kbd_called
        kbd_called = True
        return await orig_set_soft_keyboard(target, visible=visible)

    capture_calls = 0

    async def _stalled_then_found_capture(
        target: str, **kwargs: Any
    ) -> tuple[bool, list[OcrBox], str, int, dict[str, Any] | None]:
        nonlocal capture_calls
        capture_calls += 1
        if capture_calls <= 2:
            # Same dHash and text triggers scroll stall -> dismiss_keyboard_on_stall.
            return (
                True,
                [OcrBox(id=1, text="Other", confidence=0.9, bbox_norm=(0.1, 0.1, 0.5, 0.2))],
                "portrait",
                0x3333,
                None,
            )
        return (
            True,
            [OcrBox(id=1, text="TargetRow", confidence=0.95, bbox_norm=(0.2, 0.4, 0.8, 0.5))],
            "portrait",
            0x4444,
            None,
        )

    monkeypatch.setattr(fleet, "set_soft_keyboard", _spy_kbd)
    monkeypatch.setattr(fleet, "_capture_ocr_frame", _stalled_then_found_capture)

    res_kbd = await fleet.scroll_to_ocr_anchor(
        serial,
        "TargetRow",
        max_swipes=3,
        dismiss_keyboard_on_stall=True,
        observe_delta=False,
        hitl_on_not_found=False,
    )
    assert res_kbd["ok"] is True
    assert res_kbd.get("keyboard_dismissed") is True
    assert kbd_called is True
    assert fleet.get_stall_state(serial)["consecutive_no_change"] == 2


async def test_native_workflow_step_preserves_observe_delta_false_through_fastmcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path)
    serial = "mock-ios-01"
    seen: list[tuple[str, bool]] = []

    async def _spy_tap_ocr(
        target: str, pattern: str, *, observe_delta: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        seen.append(("tap_ocr", observe_delta))
        return {"ok": True}

    async def _spy_set_picker(
        target: str, target_value: str, *, observe_delta: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        seen.append(("set_picker", observe_delta))
        return {"ok": True}

    monkeypatch.setattr(fleet, "tap_ocr_text", _spy_tap_ocr)
    monkeypatch.setattr(fleet, "set_picker_value", _spy_set_picker)

    _, res = await mcp.call_tool(
        "run_native_workflow",
        {
            "serial": serial,
            "steps": [
                {"action": "tap_ocr", "pattern": "Continue", "observe_delta": False},
                {"action": "set_picker", "target_value": "10", "observe_delta": False},
            ],
            "hitl_on_failure": False,
        },
    )
    assert res["status"] == "completed"
    assert seen == [("tap_ocr", False), ("set_picker", False)]


def test_stall_circuit_breaker_recovery_hint_mentions_reset_and_recovery_tools() -> None:
    from backend.core.errors import recovery_fields

    hint = recovery_fields(ErrorCode.STALL_CIRCUIT_BREAKER)["recovery_hint"]
    assert "reset_stall=True" in hint
    assert "open_app" in hint
    assert "open_deep_link" in hint
    assert "dismiss_keyboard" in hint
    assert "handle_alert" in hint


async def test_mcp_failure_payloads_sanitize_tap_batch_and_keyboard_without_altering_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path, include_tags={"fleet", "vision", "native"})
    serial = "mock-android-01"
    raw_serial = "R5CW12345AB"
    ios_udid = "00008130-001234567890001E"
    sample_jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiI0MiJ9."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )

    async def _leaky_tap(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "status": "error",
            "error": (
                f"Tap failed at /Users/devuser/wda.sock Bearer tap_secret_99 "
                f"jwt={sample_jwt} on {raw_serial}"
            ),
            "reason": f"Proxy https://admin:pw123@127.0.0.1:8100/?api_key=k99 rejected {ios_udid}",
        }

    async def _leaky_batch(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "status": "failed",
            "failed_step": 1,
            "error": f"Step 1 failed at /Users/devuser/adb.log Bearer batch_tok_88 {raw_serial}",
            "results": [
                {
                    "step": 1,
                    "action": "tap_element",
                    "result": {
                        "ok": False,
                        "error": f"Nested /Users/devuser/step.log {ios_udid}",
                        "reason": f"Auth {sample_jwt}",
                    },
                }
            ],
        }

    async def _leaky_kbd(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "status": "error",
            "error": f"Keyboard hide failed /Users/devuser/kbd.log Bearer kbd_tok_77 {ios_udid}",
        }

    monkeypatch.setattr(fleet, "tap_element", _leaky_tap)
    monkeypatch.setattr(fleet, "batch_actions", _leaky_batch)
    monkeypatch.setattr(fleet, "set_soft_keyboard", _leaky_kbd)

    _, tap_res = await mcp.call_tool("tap_element", {"serial": serial, "text": "Submit"})
    _, batch_res = await mcp.call_tool(
        "batch_actions",
        {"serial": serial, "steps": [{"action": "tap", "text": "Submit"}]},
    )
    _, kbd_res = await mcp.call_tool("dismiss_keyboard", {"serial": serial})

    for payload in (tap_res, batch_res, kbd_res):
        assert payload["ok"] is False
        assert payload["error_code"]
        assert isinstance(payload["retryable"], bool)
        assert payload["recovery_hint"].strip()
        dumped = json.dumps(payload)
        for leaked in (
            "/Users/devuser",
            "tap_secret_99",
            "batch_tok_88",
            "kbd_tok_77",
            "admin:pw123",
            "k99",
            sample_jwt,
            raw_serial,
            ios_udid,
        ):
            assert leaked not in dumped








