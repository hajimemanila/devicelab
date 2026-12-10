"""FastMCP server exposing high-signal DeviceLab tools with tag filtering."""

from __future__ import annotations

import argparse
import asyncio
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.fleet import Fleet
from backend.core.orchestrator import FleetOrchestrator
from backend.core.runtime import create_fleet_runtime
from backend.core.security import validate_serial, validate_url

TOOL_TAGS: dict[str, str] = {
    "list_devices": "core",
    "batch_actions": "fleet",
    "get_ui_tree": "fleet",
    "tap_element": "fleet",
    "input_text_safe": "fleet",
    "dispatch_fleet_jobs": "fleet",
    "web_sync_and_inspect": "qa",
    "run_visual_qa": "qa",
    "export_audit_bundle": "qa",
    "hardware_vbus_cycle": "hardware",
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
            nodes = await fleet.get_ui_tree(serial, xpath=xpath)
            return [n.model_dump(by_alias=True) for n in nodes]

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

    if _enabled("web_sync_and_inspect"):

        @mcp.tool(
            name="web_sync_and_inspect",
            description=(
                "Open a URL in parallel across devices and collect console, "
                "network, LCP, and screenshots."
            ),
            meta={"tags": ["qa"]},
        )
        async def web_sync_and_inspect(
            serials: list[str] | None,
            url: str,
            clear_cache: bool = False,
        ) -> list[dict[str, Any]]:
            results = await fleet.web_sync_and_inspect(serials, url, clear_cache=clear_cache)
            return [r.model_dump() for r in results]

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
            description="Generate contact-sheet PNG, audit-bundle.json (v1), and fix-plan.md.",
            meta={"tags": ["qa"]},
        )
        async def export_audit_bundle(
            scope: Literal["issues", "all"] = "issues",
            sheet_mode: Literal["single", "per_device"] = "single",
            url: str = "http://localhost:3000/checkout",
            serials: list[str] | None = None,
        ) -> dict[str, Any]:
            clean_url = validate_url(url)
            devices = await fleet.list_devices()
            clean_serials: list[str] | None = None
            if serials:
                clean_serials = list(dict.fromkeys(validate_serial(s) for s in serials))
                allowed = set(clean_serials)
                devices = [d for d in devices if d.serial in allowed]

            inspections = {}
            missing = []
            for dev in devices:
                cached = fleet.get_cached_inspect(dev.serial)
                if cached and cached.url == clean_url:
                    inspections[dev.serial] = cached
                else:
                    missing.append(dev.serial)
            if missing:
                for res in await fleet.web_sync_and_inspect(missing, clean_url):
                    inspections[res.serial] = res
            return await asyncio.to_thread(
                bundle_gen.generate,
                devices,
                inspections,
                target_url=clean_url,
                scope=scope,
                sheet_mode=sheet_mode,
                serials=clean_serials,
            )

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

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DeviceLab FastMCP Server")
    parser.add_argument(
        "--include-tags", default="", help="Comma-separated tags (qa,fleet,hardware)"
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "streamable-http", "sse"],
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8802)
    parser.add_argument("--driver", default=None, choices=["mock", "android", "ios"])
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
    server.run(transport=args.transport)


if __name__ == "__main__":
    main()
