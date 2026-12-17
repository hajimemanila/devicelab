"""FastMCP server exposing high-signal DeviceLab tools with tag filtering."""

from __future__ import annotations

import argparse
import asyncio
import logging
from typing import Any, Literal
from urllib.parse import urlparse

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator
from backend.core.runtime import create_fleet_runtime
from backend.core.security import (
    generate_api_token,
    validate_safe_filename,
    validate_serials,
    validate_url,
    validate_xpath,
    verify_bearer_token,
)

logger = logging.getLogger("devicelab.mcp")

TOOL_TAGS: dict[str, str] = {
    "list_devices": "core",
    "batch_actions": "fleet",
    "get_screenshot": "fleet",
    "get_ui_tree": "fleet",
    "wait_for_element": "fleet",
    "tap_element": "fleet",
    "input_text_safe": "fleet",
    "list_apps": "fleet",
    "open_app": "fleet",
    "get_notifications": "fleet",
    "dispatch_fleet_jobs": "fleet",
    "web_sync_and_inspect": "qa",
    "run_visual_qa": "qa",
    "export_audit_bundle": "qa",
    "hardware_vbus_cycle": "hardware",
    "triage_notifications": "notify",
    "wait_for_notification": "notify",
    "run_native_workflow": "native",
}


def create_mcp_server(
    fleet: Fleet,
    orchestrator: FleetOrchestrator,
    bundle_gen: AuditBundleGenerator,
    *,
    include_tags: set[str] | None = None,
    host: str = "127.0.0.1",
    port: int = 8802,
) -> FastMCP:
    """Create a FastMCP instance filtered by `--include-tags`."""
    if port < 8801:
        raise ValueError("DeviceLab MCP port must be >= 8801")

    mcp = FastMCP("devicelab", host=host, port=port)

    def _enabled(tool_name: str) -> bool:
        if not include_tags:
            return True
        tag = TOOL_TAGS[tool_name]
        return tag == "core" or tag in include_tags

    if _enabled("list_devices"):

        @mcp.tool(
            name="list_devices",
            description=(
                "List connected devices with OS, browser, viewport, battery, "
                "thermal headroom, and active job."
            ),
            meta={"tags": ["core"]},
        )
        async def list_devices() -> list[dict[str, Any]]:
            return [d.model_dump() for d in await fleet.list_devices()]

    if _enabled("batch_actions"):

        @mcp.tool(
            name="batch_actions",
            description=(
                "Execute multiple deterministic steps under a single Fleet.session(serial) lock."
            ),
            meta={"tags": ["fleet"]},
        )
        async def batch_actions(
            serial: str,
            steps: list[dict[str, Any]],
            return_ui_tree: bool = True,
        ) -> dict[str, Any]:
            return await fleet.batch_actions(serial, steps, return_ui_tree=return_ui_tree)

    if _enabled("get_screenshot"):

        @mcp.tool(
            name="get_screenshot",
            description=(
                "Capture a PNG screenshot from a device with dimensions, FLAG_SECURE "
                "black-screen detection, and optional base64 payload."
            ),
            meta={"tags": ["fleet"]},
        )
        async def get_screenshot(
            serial: str,
            include_base64: bool = True,
        ) -> dict[str, Any]:
            return await fleet.get_screenshot_info(serial, include_base64=include_base64)

    if _enabled("get_ui_tree"):

        @mcp.tool(
            name="get_ui_tree",
            description=(
                "Return compressed UI hierarchy preserving empty EditText, "
                "Switch, and RadioButton nodes."
            ),
            meta={"tags": ["fleet"]},
        )
        async def get_ui_tree(serial: str, xpath: str | None = None) -> list[dict[str, Any]]:
            clean_xpath = validate_xpath(xpath)
            nodes = await fleet.get_ui_tree(serial, xpath=clean_xpath)
            return [n.model_dump(by_alias=True) for n in nodes]

    if _enabled("wait_for_element"):

        @mcp.tool(
            name="wait_for_element",
            description=(
                "Poll UI hierarchy without holding Fleet.session during sleeps until a "
                "matching element appears or timeout_sec elapses."
            ),
            meta={"tags": ["fleet"]},
        )
        async def wait_for_element(
            serial: str,
            text: str | None = None,
            resource_id: str | None = None,
            desc: str | None = None,
            xpath: str | None = None,
            timeout_sec: float = 10.0,
            poll_interval_sec: float = 0.5,
        ) -> dict[str, Any]:
            return await fleet.wait_for_element(
                serial,
                text=text,
                resource_id=resource_id,
                desc=desc,
                xpath=xpath,
                timeout_sec=timeout_sec,
                poll_interval_sec=poll_interval_sec,
            )

    if _enabled("tap_element"):

        @mcp.tool(
            name="tap_element",
            description="Deterministically tap a UI element by text, resource_id, or content-desc.",
            meta={"tags": ["fleet"]},
        )
        async def tap_element(
            serial: str,
            text: str | None = None,
            resource_id: str | None = None,
            desc: str | None = None,
        ) -> dict[str, Any]:
            return await fleet.tap_element(serial, text=text, resource_id=resource_id, desc=desc)

    if _enabled("input_text_safe"):

        @mcp.tool(
            name="input_text_safe",
            description="Safely clear via KEYCODE_DEL chunks and enter text with el.set_text().",
            meta={"tags": ["fleet"]},
        )
        async def input_text_safe(
            serial: str,
            text: str,
            resource_id: str | None = None,
            clear_first: bool = True,
        ) -> dict[str, Any]:
            return await fleet.input_text_safe(
                serial, text, resource_id=resource_id, clear_first=clear_first
            )

    if _enabled("list_apps"):

        @mcp.tool(
            name="list_apps",
            description="List installed application packages on an Android device.",
            meta={"tags": ["fleet"]},
        )
        async def list_apps(serial: str, include_system: bool = False) -> dict[str, Any]:
            return await fleet.list_apps(serial, include_system=include_system)

    if _enabled("open_app"):

        @mcp.tool(
            name="open_app",
            description="Launch an application by Android package name or iOS bundle ID.",
            meta={"tags": ["fleet"]},
        )
        async def open_app(serial: str, package_or_bundle_id: str) -> dict[str, Any]:
            return await fleet.open_app(serial, package_or_bundle_id)

    if _enabled("get_notifications"):

        @mcp.tool(
            name="get_notifications",
            description="Read recent notifications on an Android device via dumpsys.",
            meta={"tags": ["fleet"]},
        )
        async def get_notifications(serial: str, limit: int = 20) -> dict[str, Any]:
            return await fleet.get_notifications(serial, limit=limit)

    if _enabled("web_sync_and_inspect"):

        @mcp.tool(
            name="web_sync_and_inspect",
            description=(
                "Open a URL in parallel across devices and collect console, "
                "network, and LCP metrics; base64 screenshots are omitted by "
                "default unless include_screenshot=True."
            ),
            meta={"tags": ["qa"]},
        )
        async def web_sync_and_inspect(
            serials: list[str] | None,
            url: str,
            clear_cache: bool = False,
            include_screenshot: bool = False,
        ) -> list[dict[str, Any]]:
            results = await fleet.web_sync_and_inspect(serials, url, clear_cache=clear_cache)
            exclude = None if include_screenshot else {"screenshot_b64"}
            return [r.model_dump(exclude=exclude) for r in results]

    if _enabled("run_visual_qa"):

        @mcp.tool(
            name="run_visual_qa",
            description="Detect layout overflow and safe-area issues from real-device screenshots.",
            meta={"tags": ["qa"]},
        )
        async def run_visual_qa(
            serials: list[str] | None,
            url: str,
        ) -> dict[str, list[dict[str, Any]]]:
            mapping = await fleet.run_visual_qa(serials, url)
            return {k: [issue.model_dump() for issue in v] for k, v in mapping.items()}

    if _enabled("export_audit_bundle"):

        @mcp.tool(
            name="export_audit_bundle",
            description=(
                "Generate contact-sheet PNG, audit-bundle.json (v1), and fix-plan.md. "
                "Optionally pass baseline_bundle_id (a stored bundle ID or 'latest' for the "
                "same route) to include a structured regression_diff and diff_md."
            ),
            meta={"tags": ["qa"]},
        )
        async def export_audit_bundle(
            scope: Literal["issues", "all"] = "issues",
            sheet_mode: Literal["single", "per_device"] = "single",
            url: str = "http://localhost:3000/checkout",
            serials: list[str] | None = None,
            baseline_bundle_id: str | None = None,
        ) -> dict[str, Any]:
            clean_url = validate_url(url)
            clean_serials: list[str] | None = None
            if serials:
                clean_serials = validate_serials(serials)

            resolved_baseline_id: str | None = None
            wants_diff = False
            if baseline_bundle_id is not None:
                stripped_baseline = baseline_bundle_id.strip()
                if stripped_baseline:
                    wants_diff = True
                    if stripped_baseline == "latest":
                        target_route = urlparse(clean_url).path or "/"
                        resolved_baseline_id = await asyncio.to_thread(
                            bundle_gen.find_latest_bundle_id,
                            route=target_route,
                        )
                    else:
                        safe_baseline = validate_safe_filename(stripped_baseline)
                        await asyncio.to_thread(bundle_gen.load_bundle, safe_baseline)
                        resolved_baseline_id = safe_baseline

            devices, inspections = await fleet.collect_inspections_for_audit(
                clean_url, clean_serials
            )
            bundle = await asyncio.to_thread(
                bundle_gen.generate,
                devices,
                inspections,
                target_url=clean_url,
                scope=scope,
                sheet_mode=sheet_mode,
                serials=clean_serials,
            )
            if wants_diff:
                if resolved_baseline_id is not None:
                    diff = await asyncio.to_thread(
                        bundle_gen.diff_bundles,
                        resolved_baseline_id,
                        bundle["bundle_id"],
                    )
                    bundle["regression_diff"] = diff
                    bundle["diff_md"] = diff["diff_md"]
                else:
                    bundle["regression_diff"] = None
                    bundle["diff_md"] = ""
            return bundle

    if _enabled("dispatch_fleet_jobs"):

        @mcp.tool(
            name="dispatch_fleet_jobs",
            description="Dispatch heterogeneous parallel jobs across the device fleet.",
            meta={"tags": ["fleet"]},
        )
        async def dispatch_fleet_jobs(
            instruction: str,
            assignments: dict[str, str] | None = None,
            target_url: str = "http://localhost:3000/checkout",
        ) -> list[dict[str, Any]]:
            jobs = await orchestrator.dispatch(
                instruction, assignments=assignments, target_url=target_url, wait=False
            )
            return [j.model_dump() for j in jobs]

    if _enabled("hardware_vbus_cycle"):

        @mcp.tool(
            name="hardware_vbus_cycle",
            description=(
                "Power-cycle a USB hub port via uhubctl (requires DEVICELAB_ALLOW_WRITE=1)."
            ),
            meta={"tags": ["hardware"]},
        )
        async def hardware_vbus_cycle(serial: str, delay_sec: int = 3) -> dict[str, Any]:
            return await fleet.hardware_vbus_cycle(serial, delay_sec=delay_sec)

    if _enabled("triage_notifications"):

        @mcp.tool(
            name="triage_notifications",
            description=(
                "Filter device notifications by package/query/regex and extract OTP codes."
            ),
            meta={"tags": ["notify"]},
        )
        async def triage_notifications(
            serial: str,
            package: str | None = None,
            query: str | None = None,
            regex: str | None = None,
            otp_only: bool = False,
            limit: int = 50,
        ) -> dict[str, Any]:
            return await fleet.triage_notifications(
                serial,
                package=package,
                query=query,
                regex=regex,
                otp_only=otp_only,
                limit=limit,
            )

    if _enabled("wait_for_notification"):

        @mcp.tool(
            name="wait_for_notification",
            description=(
                "Poll device notifications without holding Fleet.session during sleeps "
                "until a matching notification arrives or timeout_s elapses."
            ),
            meta={"tags": ["notify"]},
        )
        async def wait_for_notification(
            serial: str,
            package: str | None = None,
            query: str | None = None,
            regex: str | None = None,
            otp_only: bool = False,
            timeout_s: float = 10.0,
            poll_interval_s: float = 0.5,
        ) -> dict[str, Any]:
            return await fleet.wait_for_notification(
                serial,
                package=package,
                query=query,
                regex=regex,
                otp_only=otp_only,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
            )

    if _enabled("run_native_workflow"):

        @mcp.tool(
            name="run_native_workflow",
            description=(
                "Execute up to 20 declarative native steps with {{otp}} template expansion "
                "and automatic cockpit_focus HITL handoff on failure or timeout."
            ),
            meta={"tags": ["native"]},
        )
        async def run_native_workflow(
            serial: str,
            steps: list[dict[str, Any]],
            hitl_on_failure: bool = True,
            workflow_name: str | None = None,
        ) -> dict[str, Any]:
            return await fleet.run_native_workflow(
                serial,
                steps,
                hitl_on_failure=hitl_on_failure,
                workflow_name=workflow_name,
            )

    return mcp


class BearerAuthMiddleware:
    """Pure ASGI middleware enforcing constant-time Bearer token auth on MCP HTTP/SSE apps."""

    def __init__(self, app: ASGIApp, api_token: str) -> None:
        if not api_token or not api_token.strip():
            raise ValueError("API token must be a non-empty string")
        self.app = app
        self.api_token = api_token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope["type"]
        if scope_type == "lifespan":
            await self.app(scope, receive, send)
            return

        auth_headers = Headers(scope=scope).getlist("authorization")
        is_authorized = len(auth_headers) == 1 and verify_bearer_token(
            auth_headers[0], self.api_token
        )
        if not is_authorized:
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = JSONResponse(
                {"detail": "Invalid or missing Bearer token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


def create_mcp_http_app(
    server: FastMCP,
    *,
    transport: Literal["streamable-http", "sse"] = "streamable-http",
    api_token: str | None = None,
) -> ASGIApp:
    """Wrap FastMCP HTTP or SSE Starlette app with Bearer token authentication."""
    token = api_token or generate_api_token()
    if transport == "streamable-http":
        base_app = server.streamable_http_app()
    elif transport == "sse":
        base_app = server.sse_app()
    else:
        raise ValueError(f"Unsupported HTTP MCP transport: {transport!r}")
    return BearerAuthMiddleware(base_app, token)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DeviceLab FastMCP Server")
    parser.add_argument(
        "--include-tags",
        default="",
        help="Comma-separated tags (qa,fleet,hardware,notify,native)",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "streamable-http", "sse"],
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8802)
    parser.add_argument("--driver", default=None, choices=["mock", "android", "ios", "hybrid"])
    args = parser.parse_args(argv)

    tags = {t.strip() for t in args.include_tags.split(",") if t.strip()} or None
    runtime = create_fleet_runtime(driver_mode=args.driver)
    server = create_mcp_server(
        runtime.fleet,
        runtime.orchestrator,
        runtime.bundle_gen,
        include_tags=tags,
        host=args.host,
        port=args.port,
    )
    if args.transport == "stdio":
        server.run(transport="stdio")
        return

    token = generate_api_token()
    logger.info(
        "DeviceLab MCP server ready (transport=%s, host=%s, port=%d, token=<configured>)",
        args.transport,
        args.host,
        args.port,
    )
    app = create_mcp_http_app(server, transport=args.transport, api_token=token)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
