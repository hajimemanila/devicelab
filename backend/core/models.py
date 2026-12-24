"""Pydantic v2 domain models for DeviceLab."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DeviceStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    HITL_REQUIRED = "hitl_required"
    ERROR = "error"
    OFFLINE = "offline"


class DeviceFormFactor(StrEnum):
    PHONE = "phone"
    TABLET = "tablet"


class DeviceInfo(BaseModel):
    serial: str
    name: str
    os: str
    browser: str
    viewport: str
    width: int
    height: int
    dpr: float = 2.0
    form_factor: DeviceFormFactor = DeviceFormFactor.PHONE
    protocol: str = "CDP"
    usb_port: str = "1-1"
    battery_pct: int = 75
    charging_cutoff_80: bool = True
    thermal_headroom: float = 1.0
    shizuku_status: str = "ShizukuPlus ready"
    adb_reverse: str = "tcp:8801 -> tcp:8801"
    status: DeviceStatus = DeviceStatus.IDLE
    latency_ms: int = 0
    lcp_sec: float = 0.0
    current_url: str = "http://localhost:3000/checkout"
    active_job: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    connection_type: Literal["usb", "wifi"] | None = None
    wifi_target: str | None = None
    platform: str = ""
    os_version: str = ""
    product_type: str | None = None
    aliases: list[str] = Field(default_factory=list)
    locked: bool = False
    lock_holder: str | None = None


class UiNode(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ref: str
    cls: str = Field(alias="class")
    text: str = ""
    desc: str = ""
    resource_id: str = ""
    bounds: str = "[0,0][0,0]"
    clickable: bool = False
    editable: bool = False


class BBox(BaseModel):
    left: float
    top: float
    width: float
    height: float


class QaIssue(BaseModel):
    id: str
    label: str
    severity: Literal["info", "warn", "error"] = "warn"
    title: str
    selector: str
    bbox: BBox
    confidence: float = 0.9
    suggestion: str = ""


class ConsoleEntry(BaseModel):
    level: Literal["log", "warn", "error"] = "log"
    message: str
    source: str = ""
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class NetworkEntry(BaseModel):
    method: str = "GET"
    url: str
    status: int = 200
    duration_ms: int = 12
    resource_type: str = "document"


class WebInspectResult(BaseModel):
    serial: str
    url: str
    latency_ms: int
    lcp_sec: float
    console_logs: list[ConsoleEntry] = Field(default_factory=list)
    network_logs: list[NetworkEntry] = Field(default_factory=list)
    screenshot_b64: str = ""
    black_screen_detected: bool = False
    qa_issues: list[QaIssue] = Field(default_factory=list)
    scroll_percent: int = 0
    soft_keyboard_visible: bool = False


class ActionStep(BaseModel):
    action: Literal[
        "tap",
        "input_text",
        "open_url",
        "wait",
        "reload",
        "scroll",
        "dismiss_keyboard",
        "set_picker",
        "tap_ocr",
        "swipe_row",
        "handle_alert",
    ]
    text: str | None = None
    resource_id: str | None = None
    desc: str | None = None
    near_text: str | None = None
    include_post_hint: bool = False
    url: str | None = None
    clear_first: bool = True
    seconds: float = 0.2
    percent: int = 0
    target_value: str | None = None
    wheel_index: int = 0
    max_steps: int = 15
    order: Literal["auto", "next", "previous"] = "auto"
    pattern: str | None = None
    min_confidence: float = 0.3
    occurrence: int = 0
    anchor_text: str | None = None
    direction: Literal["left", "right", "up", "down"] | None = None
    duration_ms: int | None = None
    alert_action: Literal["accept", "dismiss"] = "accept"
    optional: bool = True


class FleetJobState(BaseModel):
    job_id: str
    serial: str
    title: str
    instruction: str
    layer: Literal["deterministic", "vlm"] = "deterministic"
    status: Literal[
        "queued",
        "running",
        "completed",
        "hitl_required",
        "failed",
        "cancelled",
    ] = "queued"
    progress: int = 0
    logs: list[str] = Field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None
