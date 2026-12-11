"""Contract tests for FastMCP tools and tag filtering using MockFleetDriver."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

import backend.mcp_server as mcp_server_module
from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator
from backend.core.security import MAX_SERIALS_PER_REQUEST
from backend.mcp_server import (
    BearerAuthMiddleware,
    create_mcp_http_app,
    create_mcp_server,
)


def _build_mcp(tmp_path: Path, include_tags: set[str] | None = None):
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(output_root=tmp_path)
    return create_mcp_server(fleet, orchestrator, bundle_gen, include_tags=include_tags)


async def test_mcp_tag_filtering(tmp_path: Path) -> None:
    qa_only = _build_mcp(tmp_path, include_tags={"qa"})
    qa_names = {t.name for t in await qa_only.list_tools()}
    assert qa_names == {
        "list_devices",
        "web_sync_and_inspect",
        "run_visual_qa",
        "export_audit_bundle",
    }

    full = _build_mcp(tmp_path, include_tags=None)
    full_names = {t.name for t in await full.list_tools()}
    assert len(full_names) == 10


async def test_mcp_tools_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = _build_mcp(tmp_path)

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

    with pytest.raises(Exception, match="Invalid device serial"):
        await mcp.call_tool(
            "export_audit_bundle",
            {"serials": ["../bad;serial"], "url": "http://localhost:3000/checkout"},
        )

    _, tree = await mcp.call_tool("get_ui_tree", {"serial": "mock-android-01"})
    classes = {n["class"] for n in tree["result"]}
    assert "android.widget.EditText" in classes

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
    with pytest.raises(Exception, match="DEVICELAB_ALLOW_WRITE"):
        await mcp.call_tool("hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3})

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    _, vbus_res = await mcp.call_tool(
        "hardware_vbus_cycle", {"serial": "mock-android-01", "delay_sec": 3}
    )
    assert json.loads(json.dumps(vbus_res))["status"] == "ok"


async def test_mcp_export_audit_bundle_does_not_block_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mcp = _build_mcp(tmp_path)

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


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    assert port >= 8801
    return port


@contextlib.asynccontextmanager
async def _run_asgi_server(app: Any, port: int) -> AsyncIterator[str]:
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        deadline = time.monotonic() + 5.0
        while not server.started:
            if task.done():
                await task
            assert time.monotonic() < deadline, "uvicorn server failed to start"
            await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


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
    port = _pick_free_port()
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    mcp = create_mcp_server(
        fleet,
        FleetOrchestrator(fleet),
        AuditBundleGenerator(output_root=tmp_path),
        host="127.0.0.1",
        port=port,
    )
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

    async with _run_asgi_server(app, port) as base_url, httpx.AsyncClient(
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
        assert len(tool_names) == 10
        assert "list_devices" in tool_names

        call_resp = await client.post("/mcp", json=call_payload, headers=auth_headers)
        assert call_resp.status_code == 200
        call_data = _parse_mcp_http_response(call_resp)
        assert call_data["result"]["isError"] is False
        assert len(call_data["result"]["structuredContent"]["result"]) == 4


async def test_mcp_sse_bearer_auth(tmp_path: Path) -> None:
    token = "test-mcp-sse-secret-token"
    port = _pick_free_port()
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    mcp = create_mcp_server(
        fleet,
        FleetOrchestrator(fleet),
        AuditBundleGenerator(output_root=tmp_path),
        host="127.0.0.1",
        port=port,
    )
    app = create_mcp_http_app(mcp, transport="sse", api_token=token)

    async with _run_asgi_server(app, port) as base_url, httpx.AsyncClient(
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
            assert len(list_msg["result"]["tools"]) == 10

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


async def test_mcp_serials_and_batch_actions_bounds(tmp_path: Path) -> None:
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    mcp = create_mcp_server(
        fleet,
        FleetOrchestrator(fleet),
        AuditBundleGenerator(output_root=tmp_path),
    )

    oversized = ["mock-android-01"] * (MAX_SERIALS_PER_REQUEST + 1)
    for tool_name, args in (
        ("web_sync_and_inspect", {"serials": oversized, "url": "http://localhost:3000/checkout"}),
        ("run_visual_qa", {"serials": oversized, "url": "http://localhost:3000/checkout"}),
        ("export_audit_bundle", {"serials": oversized, "url": "http://localhost:3000/checkout"}),
    ):
        with pytest.raises(Exception, match="Too many serials"):
            await mcp.call_tool(tool_name, args)
    assert fleet._locks == {}

    # Exceeding step count or cumulative wait rejects before acquiring session lock
    with pytest.raises(Exception, match="Too many batch steps"):
        await mcp.call_tool(
            "batch_actions",
            {
                "serial": "mock-android-01",
                "steps": [{"action": "wait", "seconds": 0.0}] * 120,
                "return_ui_tree": False,
            },
        )
    with pytest.raises(Exception, match="Total wait duration"):
        await mcp.call_tool(
            "batch_actions",
            {
                "serial": "mock-android-01",
                "steps": [{"action": "wait", "seconds": 10.0}] * 4,
                "return_ui_tree": False,
            },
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
    port = _pick_free_port()
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    mcp = create_mcp_server(
        fleet,
        FleetOrchestrator(fleet),
        AuditBundleGenerator(output_root=tmp_path),
        host="127.0.0.1",
        port=port,
    )
    app = create_mcp_http_app(mcp, transport="streamable-http", api_token=token)
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }

    async with _run_asgi_server(app, port) as base_url, httpx.AsyncClient(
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
        assert call_data["result"]["isError"] is True
        assert fleet._locks == {}

