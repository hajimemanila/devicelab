"""FastMCP server exposing high-signal DeviceLab tools with tag filtering."""

from __future__ import annotations

import argparse
import asyncio
import functools
import logging
import os
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.automations import AutomationRunner
from backend.core.action_history_store import action_caller_scope
from backend.core.audit_bundle import AuditBundleGenerator
from backend.core.drivers.composite import CompositeDeviceDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.errors import (
    AmbiguousDeviceError,
    DeviceNotFoundError,
    ErrorCode,
    build_error_payload,
    normalize_mcp_result,
    recovery_from_exception,
    sanitize_error_message,
)
from backend.core.fleet import Fleet, enrich_ios_wda_capabilities
from backend.core.models import (
    ActionStep,
    NativeWorkflowStep,
    WatcherAction,
    WatcherTrigger,
)
from backend.core.orchestrator import FleetOrchestrator
from backend.core.runtime import create_fleet_runtime
from backend.core.security import (
    MAX_SERIALS_PER_REQUEST,
    generate_api_token,
    validate_safe_filename,
    validate_serial,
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
    "set_picker_value": "fleet",
    "dismiss_keyboard": "fleet",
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
    "open_deep_link": "native",
    "get_semantic_view": "vision",
    "get_screen_delta": "vision",
    "wait_for_screen_settled": "vision",
    "tap_ocr_text": "vision",
    "scroll_to_ocr_anchor": "vision",
    "list_automations": "automation",
    "set_automation_enabled": "automation",
    "run_automation_once": "automation",
    "arm_watcher": "automation",
    "disarm_watcher": "automation",
    "poll_automation_events": "automation",
}

_READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "list_devices",
        "get_screenshot",
        "get_ui_tree",
        "wait_for_element",
        "list_apps",
        "get_notifications",
        "triage_notifications",
        "wait_for_notification",
        "get_semantic_view",
        "get_screen_delta",
        "wait_for_screen_settled",
        "list_automations",
        "poll_automation_events",
    }
)
_DESTRUCTIVE_TOOLS: frozenset[str] = frozenset(
    {
        "hardware_vbus_cycle",
        "disarm_watcher",
        "dispatch_fleet_jobs",
    }
)
_OPEN_WORLD_TOOLS: frozenset[str] = frozenset(
    {
        "open_deep_link",
        "web_sync_and_inspect",
    }
)


def _build_tool_annotations() -> dict[str, ToolAnnotations]:
    annotations: dict[str, ToolAnnotations] = {}
    for name in TOOL_TAGS:
        if name in _READ_ONLY_TOOLS:
            annotations[name] = ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            )
        elif name in _DESTRUCTIVE_TOOLS:
            annotations[name] = ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=False,
            )
        else:
            annotations[name] = ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=name in _OPEN_WORLD_TOOLS,
            )
    return annotations


TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = _build_tool_annotations()


_ToolRegistrar = Callable[[str], Callable[[Callable[..., Any]], Callable[..., Any]]]


async def _export_audit_bundle(
    fleet: Fleet,
    bundle_gen: AuditBundleGenerator,
    *,
    scope: Literal["issues", "all"] = "issues",
    sheet_mode: Literal["single", "per_device"] = "single",
    url: str = "http://localhost:3000/checkout",
    serials: list[str] | None = None,
    baseline_bundle_id: str | None = None,
) -> dict[str, Any]:
    clean_url = validate_url(url)
    clean_serials: list[str] | None = None
    if serials:
        clean_serials = await fleet.resolve_serials(serials)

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

    devices, inspections = await fleet.collect_inspections_for_audit(clean_url, clean_serials)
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


def _register_device_tools(
    register_tool: _ToolRegistrar,
    fleet: Fleet,
    *,
    wda_ios_routing: bool = False,
) -> None:
    @register_tool(
        "List connected devices with OS, browser, viewport, battery, "
        "thermal headroom, and active job."
    )
    async def list_devices() -> list[dict[str, Any]] | dict[str, Any]:
        return [
            enrich_ios_wda_capabilities(d.model_dump(), enabled=wda_ios_routing)
            for d in await fleet.list_devices()
        ]

    @register_tool(
        "Execute multiple deterministic steps (tap with optional near_text/include_post_hint, "
        "input_text, open_url, wait, reload, scroll, dismiss_keyboard, set_picker, tap_ocr, "
        "swipe_row, handle_alert) under a single Fleet.session(serial) lock; stops on first "
        "failed/not_found step with failed_step."
    )
    async def batch_actions(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        steps: Annotated[
            list[ActionStep],
            Field(description="Ordered list of deterministic ActionStep objects to execute."),
        ],
        return_ui_tree: Annotated[
            bool,
            Field(description="Include the compressed post-batch UI hierarchy in the response."),
        ] = True,
        reset_stall: Annotated[
            bool,
            Field(description="Clear a tripped stall circuit breaker before executing the batch."),
        ] = False,
    ) -> dict[str, Any]:
        return await fleet.batch_actions(
            serial, steps, return_ui_tree=return_ui_tree, reset_stall=reset_stall
        )

    @register_tool(
        "Capture a PNG screenshot from a device with dimensions, FLAG_SECURE "
        "black-screen detection, and optional base64 payload."
    )
    async def get_screenshot(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        include_base64: Annotated[
            bool,
            Field(description="Include base64-encoded PNG image bytes in the response."),
        ] = True,
    ) -> dict[str, Any]:
        return await fleet.get_screenshot_info(serial, include_base64=include_base64)

    @register_tool(
        "Return compressed UI hierarchy preserving empty EditText, Switch, and RadioButton nodes."
    )
    async def get_ui_tree(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        xpath: Annotated[
            str | None,
            Field(description="Optional validated XPath filter applied to the UI hierarchy."),
        ] = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        clean_xpath = validate_xpath(xpath)
        nodes = await fleet.get_ui_tree(serial, xpath=clean_xpath)
        return [n.model_dump(by_alias=True) for n in nodes]

    @register_tool(
        "Poll UI hierarchy without holding Fleet.session during sleeps until a "
        "matching element appears or timeout_sec elapses."
    )
    async def wait_for_element(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        text: Annotated[
            str | None,
            Field(description="Element text selector (exact or substring match)."),
        ] = None,
        resource_id: Annotated[
            str | None,
            Field(description="UI resource-id selector."),
        ] = None,
        desc: Annotated[
            str | None,
            Field(description="Accessibility content-desc selector."),
        ] = None,
        xpath: Annotated[
            str | None,
            Field(description="Optional validated XPath selector."),
        ] = None,
        timeout_sec: Annotated[
            float,
            Field(
                ge=0.1,
                le=30.0,
                description="Maximum wait timeout in seconds (0.1 to 30.0).",
            ),
        ] = 10.0,
        poll_interval_sec: Annotated[
            float,
            Field(
                ge=0.05,
                le=5.0,
                description="Polling interval between UI tree checks in seconds (0.05 to 5.0).",
            ),
        ] = 0.5,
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

    @register_tool(
        "Deterministically tap a UI element by text, resource_id, or content-desc. "
        "Pass include_post_hint=true to receive a lightweight post_hint receipt "
        "(active_app / nav_title / element_count_delta / checked) in one call "
        "and skip a follow-up get_ui_tree."
    )
    async def tap_element(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        text: Annotated[
            str | None,
            Field(description="Element visible text selector."),
        ] = None,
        resource_id: Annotated[
            str | None,
            Field(description="Element UI resource-id selector."),
        ] = None,
        desc: Annotated[
            str | None,
            Field(description="Element accessibility content-desc selector."),
        ] = None,
        include_post_hint: Annotated[
            bool,
            Field(description="Include lightweight post_hint state receipt after tapping."),
        ] = False,
        near_text: Annotated[
            str | None,
            Field(description="Anchor text near the target element to disambiguate matches."),
        ] = None,
        reset_stall: Annotated[
            bool,
            Field(description="Clear a tripped stall circuit breaker before tapping."),
        ] = False,
    ) -> dict[str, Any]:
        return await fleet.tap_element(
            serial,
            text=text,
            resource_id=resource_id,
            desc=desc,
            include_post_hint=include_post_hint,
            near_text=near_text,
            reset_stall=reset_stall,
        )

    @register_tool(
        "Safely clear via KEYCODE_DEL chunks and enter text with el.set_text()."
    )
    async def input_text_safe(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        text: Annotated[str, Field(description="Text string to enter into the target input.")],
        resource_id: Annotated[
            str | None,
            Field(description="Optional UI resource-id of the input field to target."),
        ] = None,
        clear_first: Annotated[
            bool,
            Field(description="Clear existing field text via KEYCODE_DEL chunks before typing."),
        ] = True,
        reset_stall: Annotated[
            bool,
            Field(description="Clear a tripped stall circuit breaker before entering text."),
        ] = False,
    ) -> dict[str, Any]:
        return await fleet.input_text_safe(
            serial,
            text,
            resource_id=resource_id,
            clear_first=clear_first,
            reset_stall=reset_stall,
        )

    @register_tool(
        "Set a picker wheel (iOS XCUIElementTypePickerWheel / Android NumberPicker) "
        "to target_value using 3-stage hybrid convergence; returns all_wheels "
        "with current values of all wheels on screen when available."
    )
    async def set_picker_value(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        target_value: Annotated[str, Field(description="Desired picker wheel value to select.")],
        wheel_index: Annotated[
            int,
            Field(
                ge=0,
                le=10,
                description="Zero-based index of the picker wheel on screen (0 to 10).",
            ),
        ] = 0,
        max_steps: Annotated[
            int,
            Field(
                ge=1,
                le=30,
                description="Maximum adjustment increments to reach target_value (1 to 30).",
            ),
        ] = 15,
        order: Annotated[
            Literal["auto", "next", "previous"],
            Field(description="Picker stepping direction: auto, next, or previous."),
        ] = "auto",
        observe_delta: Annotated[
            bool,
            Field(description="Capture post-action screen delta and stall state after adjustment."),
        ] = False,
        reset_stall: Annotated[
            bool,
            Field(description="Clear a tripped stall circuit breaker before adjusting the picker."),
        ] = False,
    ) -> dict[str, Any]:
        return await fleet.set_picker_value(
            serial,
            target_value,
            wheel_index=wheel_index,
            max_steps=max_steps,
            order=order,
            observe_delta=observe_delta,
            reset_stall=reset_stall,
        )

    @register_tool(
        "Dismiss the on-screen soft keyboard on iOS (WDA) or Android "
        "(ADB, only when IME is shown) to reveal obstructed buttons or form fields."
    )
    async def dismiss_keyboard(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
    ) -> dict[str, Any]:
        return await fleet.set_soft_keyboard(serial, visible=False)


def _register_app_and_notification_tools(register_tool: _ToolRegistrar, fleet: Fleet) -> None:
    @register_tool("List installed application packages on an Android device.")
    async def list_apps(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        include_system: Annotated[
            bool,
            Field(description="Include preinstalled system packages in addition to third-party."),
        ] = False,
    ) -> dict[str, Any]:
        return await fleet.list_apps(serial, include_system=include_system)

    @register_tool("Launch an application by Android package name or iOS bundle ID.")
    async def open_app(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        package_or_bundle_id: Annotated[
            str,
            Field(description="Android package name or iOS bundle identifier to launch."),
        ],
    ) -> dict[str, Any]:
        return await fleet.open_app(serial, package_or_bundle_id)

    @register_tool("Read recent notifications on an Android device via dumpsys.")
    async def get_notifications(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=100,
                description="Maximum number of recent notifications to return (1 to 100).",
            ),
        ] = 20,
    ) -> dict[str, Any]:
        return await fleet.get_notifications(serial, limit=limit)


def _register_qa_tools(
    register_tool: _ToolRegistrar,
    fleet: Fleet,
    bundle_gen: AuditBundleGenerator,
) -> None:
    @register_tool(
        "Open a URL in parallel across devices and collect console, "
        "network, and LCP metrics; base64 screenshots are omitted by "
        "default unless include_screenshot=True."
    )
    async def web_sync_and_inspect(
        url: Annotated[str, Field(description="Validated HTTP(S) URL to open and inspect.")],
        serials: Annotated[
            list[str] | None,
            Field(description="Optional list of target device serials; omit or null for all."),
        ] = None,
        clear_cache: Annotated[
            bool,
            Field(description="Bypass and refresh cached inspection results before returning."),
        ] = False,
        include_screenshot: Annotated[
            bool,
            Field(description="Include base64 screenshot payloads in each device result."),
        ] = False,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        results = await fleet.web_sync_and_inspect(serials, url, clear_cache=clear_cache)
        exclude = None if include_screenshot else {"screenshot_b64"}
        return [r.model_dump(exclude=exclude) for r in results]

    @register_tool("Detect layout overflow and safe-area issues from real-device screenshots.")
    async def run_visual_qa(
        url: Annotated[str, Field(description="Validated HTTP(S) URL to inspect for visual QA.")],
        serials: Annotated[
            list[str] | None,
            Field(description="Optional list of target device serials; omit or null for all."),
        ] = None,
    ) -> dict[str, Any]:
        mapping = await fleet.run_visual_qa(serials, url)
        return {k: [issue.model_dump() for issue in v] for k, v in mapping.items()}

    @register_tool(
        "Generate contact-sheet PNG, audit-bundle.json (v1), and fix-plan.md. "
        "Optionally pass baseline_bundle_id (a stored bundle ID or 'latest' for the "
        "same route) to include a structured regression_diff and diff_md."
    )
    async def export_audit_bundle(
        scope: Annotated[
            Literal["issues", "all"],
            Field(description="Bundle inclusion scope: issues only or all inspected devices."),
        ] = "issues",
        sheet_mode: Annotated[
            Literal["single", "per_device"],
            Field(description="Contact-sheet layout mode: single composite or per_device."),
        ] = "single",
        url: Annotated[
            str,
            Field(description="Validated HTTP(S) URL to audit."),
        ] = "http://localhost:3000/checkout",
        serials: Annotated[
            list[str] | None,
            Field(description="Optional list of target device serials; omit or null for all."),
        ] = None,
        baseline_bundle_id: Annotated[
            str | None,
            Field(
                description=(
                    "Optional stored bundle ID or 'latest' for the same route "
                    "to compute a regression diff."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        return await _export_audit_bundle(
            fleet,
            bundle_gen,
            scope=scope,
            sheet_mode=sheet_mode,
            url=url,
            serials=serials,
            baseline_bundle_id=baseline_bundle_id,
        )


def _register_fleet_and_workflow_tools(
    register_tool: _ToolRegistrar,
    fleet: Fleet,
    orchestrator: FleetOrchestrator,
) -> None:
    @register_tool("Dispatch heterogeneous parallel jobs across the device fleet.")
    async def dispatch_fleet_jobs(
        instruction: Annotated[
            str,
            Field(description="Natural-language task instruction to execute across the fleet."),
        ],
        assignments: Annotated[
            dict[str, str] | None,
            Field(
                description=(
                    "Optional mapping of target device identifier (canonical serial, "
                    "friendly name, alias, or 4+ character serial prefix) to "
                    "device-specific sub-instruction."
                )
            ),
        ] = None,
        target_url: Annotated[
            str,
            Field(description="Default HTTP(S) target URL for dispatched web verification jobs."),
        ] = "http://localhost:3000/checkout",
    ) -> list[dict[str, Any]] | dict[str, Any]:
        jobs = await orchestrator.dispatch(
            instruction, assignments=assignments, target_url=target_url, wait=False
        )
        return [j.model_dump() for j in jobs]

    @register_tool(
        "Power-cycle a USB hub port via uhubctl (requires DEVICELAB_ALLOW_WRITE=1)."
    )
    async def hardware_vbus_cycle(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        delay_sec: Annotated[
            int,
            Field(
                ge=3,
                le=10,
                description="Power-off dwell duration in seconds before re-enabling VBUS (3..10).",
            ),
        ] = 3,
    ) -> dict[str, Any]:
        return await fleet.hardware_vbus_cycle(serial, delay_sec=delay_sec)

    @register_tool("Filter device notifications by package/query/regex and extract OTP codes.")
    async def triage_notifications(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        package: Annotated[
            str | None,
            Field(description="Optional Android package name filter."),
        ] = None,
        query: Annotated[
            str | None,
            Field(description="Optional case-insensitive substring query."),
        ] = None,
        regex: Annotated[
            str | None,
            Field(description="Optional regex pattern to match notification title or body."),
        ] = None,
        otp_only: Annotated[
            bool,
            Field(description="Return only notifications containing extracted OTP codes."),
        ] = False,
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=100,
                description="Maximum number of filtered notifications to return (1 to 100).",
            ),
        ] = 50,
    ) -> dict[str, Any]:
        return await fleet.triage_notifications(
            serial,
            package=package,
            query=query,
            regex=regex,
            otp_only=otp_only,
            limit=limit,
        )

    @register_tool(
        "Poll device notifications without holding Fleet.session during sleeps "
        "until a matching notification arrives or timeout_s elapses."
    )
    async def wait_for_notification(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        package: Annotated[
            str | None,
            Field(description="Optional Android package name filter."),
        ] = None,
        query: Annotated[
            str | None,
            Field(description="Optional case-insensitive substring query."),
        ] = None,
        regex: Annotated[
            str | None,
            Field(description="Optional regex pattern to match notification title or body."),
        ] = None,
        otp_only: Annotated[
            bool,
            Field(description="Match only notifications containing extracted OTP codes."),
        ] = False,
        timeout_s: Annotated[
            float,
            Field(
                ge=0.1,
                le=60.0,
                description="Maximum wait timeout in seconds (0.1 to 60.0).",
            ),
        ] = 10.0,
        poll_interval_s: Annotated[
            float,
            Field(
                ge=0.05,
                le=5.0,
                description="Polling interval between notification checks in seconds (0.05..5.0).",
            ),
        ] = 0.5,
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

    @register_tool(
        "Execute up to 20 declarative native steps (open_app, wait_for_element, tap_element "
        "with optional near_text, input_text, wait_for_notification, keyevent, wait_for_settled, "
        "tap_ocr, scroll_to_ocr, set_picker, dismiss_keyboard, swipe_row, handle_alert) with "
        "{{otp}} template expansion and automatic cockpit_focus HITL handoff on failure or "
        "timeout."
    )
    async def run_native_workflow(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        steps: Annotated[
            list[NativeWorkflowStep],
            Field(description="Ordered list of 1 to 20 declarative NativeWorkflowStep objects."),
        ],
        hitl_on_failure: Annotated[
            bool,
            Field(description="Emit cockpit_focus HITL handoff if any step fails or times out."),
        ] = True,
        workflow_name: Annotated[
            str | None,
            Field(description="Optional human-readable label recorded in workflow results."),
        ] = None,
        reset_stall: Annotated[
            bool,
            Field(description="Clear a tripped stall circuit breaker before running the workflow."),
        ] = False,
    ) -> dict[str, Any]:
        step_dicts = [step.model_dump(exclude_none=True) for step in steps]
        return await fleet.run_native_workflow(
            serial,
            step_dicts,
            hitl_on_failure=hitl_on_failure,
            workflow_name=workflow_name,
            reset_stall=reset_stall,
        )

    @register_tool(
        "Open a validated http(s) or custom-scheme deep link URI on a device."
    )
    async def open_deep_link(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        uri: Annotated[
            str,
            Field(description="Validated http(s) or custom-scheme deep link URI to open."),
        ],
    ) -> dict[str, Any]:
        return await fleet.open_deep_link(serial, uri)


def _register_vision_tools(_register_tool: _ToolRegistrar, fleet: Fleet) -> None:
    @_register_tool(
        "Inspect current screen via Vision OCR and return normalized text boxes, "
        "orientation, dHash, and optional Set-of-Mark PNG."
    )
    async def get_semantic_view(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        min_confidence: Annotated[
            float,
            Field(
                ge=0.0,
                le=1.0,
                description="Minimum OCR confidence score to include a text box (0.0 to 1.0).",
            ),
        ] = 0.3,
        settle_first: Annotated[
            bool,
            Field(description="Wait for the screen to settle before capturing OCR frame."),
        ] = False,
        settle_timeout_sec: Annotated[
            float,
            Field(
                ge=0.05,
                le=60.0,
                description="Maximum seconds to wait when settle_first is true (0.05 to 60.0).",
            ),
        ] = 3.0,
        include_som_image: Annotated[
            bool,
            Field(description="Include a base64 Set-of-Mark annotated PNG image in the response."),
        ] = False,
        som_max_edge: Annotated[
            int,
            Field(
                ge=128,
                le=2048,
                description="Maximum pixel edge length for the Set-of-Mark PNG (128 to 2048).",
            ),
        ] = 960,
    ) -> dict[str, Any]:
        return await fleet.get_semantic_view(
            serial,
            min_confidence=min_confidence,
            settle_first=settle_first,
            settle_timeout_sec=settle_timeout_sec,
            include_som_image=include_som_image,
            som_max_edge=som_max_edge,
        )

    @_register_tool(
        "Compare the current screen OCR semantics and central-crop dHash against "
        "the previous lightweight baseline snapshot for this device."
    )
    async def get_screen_delta(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        min_confidence: Annotated[
            float,
            Field(
                ge=0.0,
                le=1.0,
                description="Minimum OCR confidence score to include a text box (0.0 to 1.0).",
            ),
        ] = 0.3,
        settle_first: Annotated[
            bool,
            Field(description="Wait for the screen to settle before comparing against baseline."),
        ] = False,
        settle_timeout_sec: Annotated[
            float,
            Field(
                ge=0.05,
                le=60.0,
                description="Maximum seconds to wait when settle_first is true (0.05 to 60.0).",
            ),
        ] = 3.0,
        update_baseline: Annotated[
            bool,
            Field(description="Replace the stored per-device baseline snapshot with this frame."),
        ] = True,
        dhash_threshold: Annotated[
            int,
            Field(
                ge=0,
                le=64,
                description="Minimum dHash Hamming distance indicating visual change (0 to 64).",
            ),
        ] = 2,
    ) -> dict[str, Any]:
        return await fleet.get_screen_delta(
            serial,
            min_confidence=min_confidence,
            settle_first=settle_first,
            settle_timeout_sec=settle_timeout_sec,
            update_baseline=update_baseline,
            dhash_threshold=dhash_threshold,
        )

    @_register_tool(
        "Poll screenshots without holding device lock until consecutive frame "
        "difference falls below diff_threshold."
    )
    async def wait_for_screen_settled(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        timeout_sec: Annotated[
            float,
            Field(
                ge=0.05,
                le=60.0,
                description="Maximum wait timeout in seconds (0.05 to 60.0).",
            ),
        ] = 6.0,
        poll_interval_sec: Annotated[
            float,
            Field(
                ge=0.05,
                le=10.0,
                description="Interval between screenshot comparisons in seconds (0.05 to 10.0).",
            ),
        ] = 0.45,
        diff_threshold: Annotated[
            float,
            Field(
                ge=0.0,
                le=1.0,
                description="Maximum normalized frame difference ratio considered settled (0..1).",
            ),
        ] = 0.012,
    ) -> dict[str, Any]:
        return await fleet.wait_for_screen_settled(
            serial,
            timeout_sec=timeout_sec,
            poll_interval_sec=poll_interval_sec,
            diff_threshold=diff_threshold,
        )

    @_register_tool(
        "Match an OCR regex pattern against the screen and tap the Nth matching "
        "element center."
    )
    async def tap_ocr_text(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        pattern: Annotated[
            str,
            Field(description="Case-insensitive regex pattern to match against OCR text."),
        ],
        min_confidence: Annotated[
            float,
            Field(
                ge=0.0,
                le=1.0,
                description="Minimum OCR confidence score to consider a match (0.0 to 1.0).",
            ),
        ] = 0.3,
        occurrence: Annotated[
            int,
            Field(
                description="Zero-based index of the matching OCR box to tap (supports negatives)."
            ),
        ] = 0,
        settle_first: Annotated[
            bool,
            Field(description="Wait for the screen to settle before capturing OCR frame."),
        ] = False,
        hitl_on_not_found: Annotated[
            bool,
            Field(description="Trigger cockpit_focus HITL handoff if no OCR match is found."),
        ] = True,
        observe_delta: Annotated[
            bool,
            Field(description="Measure post-tap screen delta and update stall circuit breaker."),
        ] = False,
        delta_settle_timeout_sec: Annotated[
            float,
            Field(
                ge=0.05,
                le=60.0,
                description="Settle timeout in seconds when observe_delta is true (0.05 to 60.0).",
            ),
        ] = 2.0,
        dismiss_keyboard_on_stall: Annotated[
            bool,
            Field(
                description=(
                    "Dismiss the soft keyboard once and retry the tap when no screen "
                    "change is detected after tapping."
                )
            ),
        ] = False,
        near_text: Annotated[
            str | None,
            Field(description="Optional nearby anchor text to disambiguate duplicate OCR matches."),
        ] = None,
        reset_stall: Annotated[
            bool,
            Field(description="Clear a tripped stall circuit breaker before tapping OCR text."),
        ] = False,
    ) -> dict[str, Any]:
        return await fleet.tap_ocr_text(
            serial,
            pattern,
            min_confidence=min_confidence,
            occurrence=occurrence,
            settle_first=settle_first,
            hitl_on_not_found=hitl_on_not_found,
            observe_delta=observe_delta,
            delta_settle_timeout_sec=delta_settle_timeout_sec,
            dismiss_keyboard_on_stall=dismiss_keyboard_on_stall,
            near_text=near_text,
            reset_stall=reset_stall,
        )

    @_register_tool(
        "Scroll down or up until an OCR regex anchor appears (or end of scroll "
        "is detected via dHash + OCR text stability)."
    )
    async def scroll_to_ocr_anchor(
        serial: Annotated[str, Field(description="Target device serial identifier.")],
        pattern: Annotated[
            str,
            Field(description="Case-insensitive regex pattern to search for while scrolling."),
        ],
        direction: Annotated[
            Literal["down", "up"],
            Field(description="Scroll direction: down or up."),
        ] = "down",
        max_swipes: Annotated[
            int,
            Field(
                ge=1,
                le=30,
                description="Maximum number of scroll swipes to perform (1 to 30).",
            ),
        ] = 8,
        min_confidence: Annotated[
            float,
            Field(
                ge=0.0,
                le=1.0,
                description="Minimum OCR confidence score to consider a match (0.0 to 1.0).",
            ),
        ] = 0.3,
        occurrence: Annotated[
            int,
            Field(
                description="Zero-based index of the matching OCR box (supports negative indexing)."
            ),
        ] = 0,
        tap_on_match: Annotated[
            bool,
            Field(description="Tap the matched OCR box center once found."),
        ] = False,
        hitl_on_not_found: Annotated[
            bool,
            Field(description="Trigger cockpit_focus HITL handoff if anchor is not found."),
        ] = True,
        observe_delta: Annotated[
            bool,
            Field(description="Measure screen delta and stall state after scrolling/tapping."),
        ] = False,
        delta_settle_timeout_sec: Annotated[
            float,
            Field(
                ge=0.05,
                le=60.0,
                description="Settle timeout in seconds when observe_delta is true (0.05 to 60.0).",
            ),
        ] = 2.0,
        dismiss_keyboard_on_stall: Annotated[
            bool,
            Field(description="Attempt to dismiss the soft keyboard once if scrolling stalls."),
        ] = False,
        reset_stall: Annotated[
            bool,
            Field(description="Clear a tripped stall circuit breaker before scrolling to OCR."),
        ] = False,
    ) -> dict[str, Any]:
        return await fleet.scroll_to_ocr_anchor(
            serial,
            pattern,
            direction=direction,
            max_swipes=max_swipes,
            min_confidence=min_confidence,
            occurrence=occurrence,
            tap_on_match=tap_on_match,
            hitl_on_not_found=hitl_on_not_found,
            observe_delta=observe_delta,
            delta_settle_timeout_sec=delta_settle_timeout_sec,
            dismiss_keyboard_on_stall=dismiss_keyboard_on_stall,
            reset_stall=reset_stall,
        )


async def _resolve_automation_serial_with_offline_fallback(
    fleet: Fleet,
    automation_runner: Any,
    raw_serial: str,
) -> str:
    """Resolve a live device alias or accept a validated offline serial with watcher/event state."""
    try:
        return await fleet.resolve_serial(raw_serial)
    except AmbiguousDeviceError:
        raise
    except DeviceNotFoundError:
        try:
            candidate = validate_serial(raw_serial)
        except ValueError:
            candidate = None
        if candidate is not None:
            has_known = getattr(automation_runner, "has_known_serial", None)
            if callable(has_known) and await has_known(candidate):
                return candidate
        raise


def _register_automation_tools(
    _register_tool: _ToolRegistrar,
    fleet: Fleet,
    automation_runner: Any | None,
) -> None:
    @_register_tool(
        "List registered automation plugins and their per-device runtime status snapshot."
    )
    async def list_automations() -> dict[str, Any]:
        if automation_runner is None:
            return build_error_payload(
                "Automation runner is not configured",
                ErrorCode.AUTOMATION_NOT_CONFIGURED,
            )
        return {"ok": True, **automation_runner.snapshot()}

    @_register_tool(
        "Enable or disable an automation plugin for a specific device serial."
    )
    async def set_automation_enabled(
        serial: Annotated[
            str,
            Field(
                description=(
                    "Target device identifier (canonical serial, friendly name, "
                    "alias, or 4+ character serial prefix)."
                )
            ),
        ],
        script_id: Annotated[str, Field(description="Registered automation plugin identifier.")],
        enabled: Annotated[
            bool,
            Field(description="True to enable the automation plugin, false to disable it."),
        ],
    ) -> dict[str, Any]:
        if automation_runner is None:
            return build_error_payload(
                "Automation runner is not configured",
                ErrorCode.AUTOMATION_NOT_CONFIGURED,
            )
        clean = await fleet.resolve_serial(serial)
        clean_script_id = script_id.strip()
        result = automation_runner.set_enabled(clean, clean_script_id, bool(enabled))
        return {
            "ok": True,
            "serial": clean,
            "script_id": clean_script_id,
            "state": result,
        }

    @_register_tool(
        "Run an automation plugin once immediately for a specific device serial."
    )
    async def run_automation_once(
        serial: Annotated[
            str,
            Field(
                description=(
                    "Target device identifier (canonical serial, friendly name, "
                    "alias, or 4+ character serial prefix)."
                )
            ),
        ],
        script_id: Annotated[str, Field(description="Registered automation plugin identifier.")],
    ) -> dict[str, Any]:
        if automation_runner is None:
            return build_error_payload(
                "Automation runner is not configured",
                ErrorCode.AUTOMATION_NOT_CONFIGURED,
            )
        clean = await fleet.resolve_serial(serial)
        clean_script_id = script_id.strip()
        result = await automation_runner.run_script_for_device(clean, clean_script_id)
        if isinstance(result, dict):
            raw_last_error = result.get("last_error")
            if isinstance(raw_last_error, str) and raw_last_error.strip():
                safe_error = sanitize_error_message(raw_last_error.strip())
                safe_state = dict(result)
                safe_state["last_error"] = safe_error
                return build_error_payload(
                    safe_error,
                    ErrorCode.DRIVER_ACTION_FAILED,
                    extra={
                        "serial": clean,
                        "script_id": clean_script_id,
                        "state": safe_state,
                    },
                )
        return {
            "ok": True,
            "serial": clean,
            "script_id": clean_script_id,
            "state": result,
        }

    @_register_tool(
        "Arm a declarative dynamic watcher on one or more device serials."
    )
    async def arm_watcher(
        serials: Annotated[
            list[str],
            Field(
                description=(
                    "Non-empty list of target device identifiers to watch (canonical "
                    "serials, friendly names, aliases, or 4+ character serial prefixes)."
                )
            ),
        ],
        trigger: Annotated[
            WatcherTrigger,
            Field(description="Typed trigger condition specification for the dynamic watcher."),
        ],
        action: Annotated[
            WatcherAction | None,
            Field(
                description=(
                    "Optional typed action to execute when triggered (defaults to emit_only)."
                )
            ),
        ] = None,
        name: Annotated[
            str | None,
            Field(description="Optional human-readable watcher name (max 80 chars)."),
        ] = None,
        watcher_id: Annotated[
            str | None,
            Field(
                description=(
                    "Optional custom watcher ID (1..64 alphanumeric, underscore, or hyphen chars)."
                )
            ),
        ] = None,
        interval_sec: Annotated[
            float,
            Field(
                ge=1.0,
                le=3600.0,
                description="Evaluation interval in seconds (1.0 to 3600.0).",
            ),
        ] = 5.0,
        ttl_sec: Annotated[
            float,
            Field(
                ge=5.0,
                le=86400.0,
                description="Watcher time-to-live in seconds before auto-expiry (5.0 to 86400.0).",
            ),
        ] = 1800.0,
        one_shot: Annotated[
            bool,
            Field(description="Automatically disarm the watcher after its first trigger."),
        ] = True,
        max_fires: Annotated[
            int,
            Field(
                ge=1,
                le=1000,
                description="Maximum trigger fires when one_shot is false (1 to 1000).",
            ),
        ] = 1,
        cooldown_sec: Annotated[
            float,
            Field(
                ge=0.0,
                le=3600.0,
                description="Minimum cooldown in seconds between repeated fires (0.0 to 3600.0).",
            ),
        ] = 10.0,
    ) -> dict[str, Any]:
        if automation_runner is None:
            return build_error_payload(
                "Automation runner is not configured",
                ErrorCode.AUTOMATION_NOT_CONFIGURED,
            )
        if len(serials) > MAX_SERIALS_PER_REQUEST:
            raise ValueError(
                f"Too many serials: {len(serials)} exceeds maximum of {MAX_SERIALS_PER_REQUEST}"
            )
        resolved_serials = list(
            dict.fromkeys([await fleet.resolve_serial(raw) for raw in serials])
        )
        trigger_dict = trigger.model_dump(exclude_none=True)
        action_dict = action.model_dump(exclude_none=True) if action is not None else None
        watcher = automation_runner.arm_watcher(
            serials=resolved_serials,
            trigger=trigger_dict,
            action=action_dict,
            name=name,
            watcher_id=watcher_id,
            interval_sec=interval_sec,
            ttl_sec=ttl_sec,
            one_shot=one_shot,
            max_fires=max_fires,
            cooldown_sec=cooldown_sec,
        )
        return {"ok": True, "watcher": watcher}

    @_register_tool(
        "Disarm a dynamic watcher by watcher_id or detach all watchers from a device serial."
    )
    async def disarm_watcher(
        watcher_id: Annotated[
            str | None,
            Field(description="Watcher ID to remove completely across all serials."),
        ] = None,
        serial: Annotated[
            str | None,
            Field(
                description=(
                    "Target device identifier (canonical serial, friendly name, alias, "
                    "or 4+ character serial prefix) to detach from all armed watchers."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        if automation_runner is None:
            return build_error_payload(
                "Automation runner is not configured",
                ErrorCode.AUTOMATION_NOT_CONFIGURED,
            )
        clean_serial = (
            await _resolve_automation_serial_with_offline_fallback(
                fleet, automation_runner, serial
            )
            if serial is not None
            else None
        )
        result = automation_runner.disarm_watcher(
            watcher_id=watcher_id,
            serial=clean_serial,
        )
        return {"ok": True, **result}

    @_register_tool(
        "Poll automation and watcher events from the shared SQLite WAL event inbox."
    )
    async def poll_automation_events(
        serials: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Optional list of device identifiers to filter events by (canonical "
                    "serials, friendly names, aliases, or 4+ character serial prefixes)."
                )
            ),
        ] = None,
        source_id: Annotated[
            str | None,
            Field(description="Optional watcher ID or automation script ID filter."),
        ] = None,
        since_seq: Annotated[
            int,
            Field(
                ge=0,
                description="Return events with sequence number strictly greater than since_seq.",
            ),
        ] = 0,
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=200,
                description="Maximum number of events to return per poll (1 to 200).",
            ),
        ] = 50,
        wait_timeout_sec: Annotated[
            float,
            Field(
                ge=0.0,
                le=60.0,
                description="Long-poll wait timeout in seconds (0.0 for immediate, max 60.0).",
            ),
        ] = 0.0,
    ) -> dict[str, Any]:
        if automation_runner is None:
            return build_error_payload(
                "Automation runner is not configured",
                ErrorCode.AUTOMATION_NOT_CONFIGURED,
            )
        clean_serials: list[str] | None = None
        if serials is not None:
            if len(serials) > MAX_SERIALS_PER_REQUEST:
                raise ValueError(
                    f"Too many serials: {len(serials)} exceeds maximum of "
                    f"{MAX_SERIALS_PER_REQUEST}"
                )
            clean_serials = list(
                dict.fromkeys(
                    [
                        await _resolve_automation_serial_with_offline_fallback(
                            fleet, automation_runner, raw
                        )
                        for raw in serials
                    ]
                )
            )
        result = await automation_runner.poll_events(
            serials=clean_serials,
            source_id=source_id,
            since_seq=since_seq,
            limit=limit,
            wait_timeout_sec=wait_timeout_sec,
        )
        return {"ok": True, **result}


def create_mcp_server(
    fleet: Fleet,
    orchestrator: FleetOrchestrator,
    bundle_gen: AuditBundleGenerator,
    *,
    include_tags: set[str] | None = None,
    host: str = "127.0.0.1",
    port: int = 8802,
    automation_runner: Any | None = None,
    wda_ios_routing: bool | None = None,
    auth_settings: Any | None = None,
    auth_server_provider: Any | None = None,
    transport_security: Any | None = None,
) -> FastMCP:
    """Create a FastMCP instance filtered by `--include-tags`."""
    if port < 8801:
        raise ValueError("DeviceLab MCP port must be >= 8801")

    driver_obj = getattr(fleet, "driver", None)
    resolved_wda_routing = (
        wda_ios_routing
        if wda_ios_routing is not None
        else (
            isinstance(driver_obj, (IosWebKitDriver, CompositeDeviceDriver))
            or os.environ.get("DEVICELAB_DRIVER", "mock").strip().lower() in {"ios", "hybrid"}
        )
    )

    mcp_kwargs: dict[str, Any] = {"host": host, "port": port}
    if auth_settings is not None:
        mcp_kwargs["auth"] = auth_settings
    if auth_server_provider is not None:
        mcp_kwargs["auth_server_provider"] = auth_server_provider
    if transport_security is not None:
        mcp_kwargs["transport_security"] = transport_security
    mcp = FastMCP("devicelab", **mcp_kwargs)

    def _enabled(tool_name: str) -> bool:
        if not include_tags:
            return True
        tag = TOOL_TAGS[tool_name]
        return tag == "core" or tag in include_tags

    def _register_tool(
        description: str,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = fn.__name__
            if _enabled(tool_name):

                @functools.wraps(fn)
                async def _tagged_tool(*args: Any, **kwargs: Any) -> Any:
                    with action_caller_scope("mcp"):
                        try:
                            result = await fn(*args, **kwargs)
                        except Exception as exc:
                            rec = recovery_from_exception(exc)
                            extra: dict[str, Any] | None = None
                            if isinstance(exc, (DeviceNotFoundError, AmbiguousDeviceError)):
                                extra = {"device_candidates": list(exc.device_candidates)}
                            result = build_error_payload(
                                sanitize_error_message(exc, redact_internal=True),
                                rec["error_code"],
                                retryable=rec["retryable"],
                                recovery_hint=rec["recovery_hint"],
                                extra=extra,
                            )
                        return normalize_mcp_result(result, tool_name=tool_name)

                mcp.tool(
                    name=tool_name,
                    description=description,
                    annotations=TOOL_ANNOTATIONS[tool_name],
                    meta={"tags": [TOOL_TAGS[tool_name]]},
                )(_tagged_tool)
            return fn

        return decorator

    _register_device_tools(
        _register_tool,
        fleet,
        wda_ios_routing=resolved_wda_routing,
    )
    _register_app_and_notification_tools(_register_tool, fleet)
    _register_qa_tools(_register_tool, fleet, bundle_gen)
    _register_fleet_and_workflow_tools(_register_tool, fleet, orchestrator)
    _register_vision_tools(_register_tool, fleet)
    _register_automation_tools(_register_tool, fleet, automation_runner)

    if auth_server_provider is not None and hasattr(
        auth_server_provider, "create_approval_challenge"
    ):
        from starlette.requests import Request
        from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse

        from backend.core.mcp_oauth import approval_response_headers

        @mcp.custom_route("/oauth/approve", methods=["GET", "POST"])
        async def _oauth_approve(request: Request) -> Any:
            headers = approval_response_headers()
            if request.method == "GET":
                qp = request.query_params
                try:
                    _nonce, body = auth_server_provider.create_approval_challenge(
                        client_id=qp.get("client_id", ""),
                        redirect_uri=qp.get("redirect_uri", ""),
                        code_challenge=qp.get("code_challenge", ""),
                        state=qp.get("state"),
                        scopes=[s for s in qp.get("scope", "").split() if s],
                    )
                except Exception:
                    return PlainTextResponse(
                        "Invalid authorization request", status_code=400, headers=headers
                    )
                return HTMLResponse(body, status_code=200, headers=headers)

            form = await request.form()
            status, payload = auth_server_provider.complete_approval_challenge(
                csrf_nonce=str(form.get("csrf_nonce", "")),
                operator_token=str(form.get("operator_token", "")),
            )
            if status == 302 and "Location" in payload:
                return RedirectResponse(
                    url=payload["Location"], status_code=302, headers=headers
                )
            return PlainTextResponse(
                payload.get("error", "Forbidden"), status_code=status, headers=headers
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


def _is_ios_device(dev: Any) -> bool:
    platform = str(getattr(dev, "platform", "") or "").lower()
    if platform == "ios":
        return True
    os_name = str(getattr(dev, "os", "") or "").lower()
    return "ios" in os_name or "ipados" in os_name


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DeviceLab FastMCP Server")
    parser.add_argument(
        "--include-tags",
        default="",
        help="Comma-separated tags (qa,fleet,hardware,notify,native,vision,automation)",
    )
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "streamable-http", "sse"],
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8802)
    parser.add_argument("--driver", default=None, choices=["mock", "android", "ios", "hybrid"])
    parser.add_argument("--auth-mode", default="bearer", choices=["bearer", "oauth"])
    parser.add_argument(
        "--public-url", default=None, help="Public issuer URL for --auth-mode oauth"
    )
    args = parser.parse_args(argv)

    auth_settings = None
    auth_provider = None
    transport_security = None
    if args.auth_mode == "oauth":
        from backend.core.mcp_oauth import (
            SingleOwnerOAuthProvider,
            build_transport_security_settings,
            create_oauth_auth_settings,
            load_oauth_config_from_env,
            validate_oauth_issuer_url,
        )

        oauth_cfg = load_oauth_config_from_env()
        raw_issuer = (args.public_url or f"http://{args.host}:{args.port}").rstrip("/")
        issuer_url = validate_oauth_issuer_url(raw_issuer)
        auth_settings = create_oauth_auth_settings(
            issuer_url=issuer_url,
            resource_server_url=f"{issuer_url}/mcp",
        )
        auth_provider = SingleOwnerOAuthProvider(oauth_cfg)
        if args.transport == "streamable-http":
            transport_security = build_transport_security_settings(args.public_url)
    elif args.transport == "streamable-http" and args.public_url:
        from backend.core.mcp_oauth import build_transport_security_settings

        transport_security = build_transport_security_settings(args.public_url)

    tags = {t.strip() for t in args.include_tags.split(",") if t.strip()} or None
    runtime = create_fleet_runtime(driver_mode=args.driver)
    env_state_path = os.environ.get("DEVICELAB_AUTOMATION_STATE_PATH", "").strip()
    if env_state_path:
        state_path: Path | None = Path(env_state_path)
    else:
        output_root = getattr(runtime.bundle_gen, "output_root", None)
        state_path = Path(output_root) / "automations_state.json" if output_root else None
    # Passive runner only: never call .start() here to avoid duplicating api_server's loop.
    automation_runner = AutomationRunner(
        runtime=runtime,
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.0,
        is_ios_fn=_is_ios_device,
        state_path=state_path,
    )
    extra_server_kwargs: dict[str, Any] = {}
    if args.auth_mode == "oauth":
        extra_server_kwargs["auth_settings"] = auth_settings
        extra_server_kwargs["auth_server_provider"] = auth_provider
    if transport_security is not None:
        extra_server_kwargs["transport_security"] = transport_security
    server = create_mcp_server(
        runtime.fleet,
        runtime.orchestrator,
        runtime.bundle_gen,
        include_tags=tags,
        host=args.host,
        port=args.port,
        automation_runner=automation_runner,
        **extra_server_kwargs,
    )
    if args.transport == "stdio":
        server.run(transport="stdio")
        return

    if args.auth_mode == "oauth":
        logger.info(
            "DeviceLab MCP server ready (transport=%s, auth_mode=oauth, host=%s, port=%d)",
            args.transport,
            args.host,
            args.port,
        )
        app = (
            server.streamable_http_app()
            if args.transport == "streamable-http"
            else server.sse_app()
        )
        uvicorn.run(app, host=args.host, port=args.port)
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
