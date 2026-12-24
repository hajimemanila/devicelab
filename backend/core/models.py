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
    ] = Field(description="Deterministic step action to execute on the device.")
    text: str | None = Field(
        default=None,
        description="Element label to tap, or text payload to enter for input_text.",
    )
    resource_id: str | None = Field(
        default=None,
        description="UI resource-id selector for tap or input_text.",
    )
    desc: str | None = Field(
        default=None,
        description="Accessibility content-desc selector for tap.",
    )
    near_text: str | None = Field(
        default=None,
        description="Anchor text near the target element to disambiguate duplicate tap matches.",
    )
    include_post_hint: bool = Field(
        default=False,
        description="Return a lightweight post_hint receipt after a tap step.",
    )
    url: str | None = Field(
        default=None,
        description="Validated HTTP(S) URL to open for open_url.",
    )
    clear_first: bool = Field(
        default=True,
        description="Clear existing input field contents before entering text in input_text.",
    )
    seconds: float = Field(
        default=0.2,
        description="Duration in seconds to sleep for a wait step (0.0 to 10.0).",
    )
    percent: int = Field(
        default=0,
        description="Target vertical scroll percentage for a scroll step (0 to 100).",
    )
    target_value: str | None = Field(
        default=None,
        description="Desired picker wheel value for set_picker.",
    )
    wheel_index: int = Field(
        default=0,
        description="Zero-based index of the picker wheel on screen for set_picker (0 to 10).",
    )
    max_steps: int = Field(
        default=15,
        description="Maximum adjustment increments for set_picker (1 to 30).",
    )
    order: Literal["auto", "next", "previous"] = Field(
        default="auto",
        description="Picker wheel stepping direction: auto, next, or previous.",
    )
    pattern: str | None = Field(
        default=None,
        description="Case-insensitive regex pattern to match OCR text for tap_ocr.",
    )
    min_confidence: float = Field(
        default=0.3,
        description="Minimum OCR confidence threshold for tap_ocr (0.0 to 1.0).",
    )
    occurrence: int = Field(
        default=0,
        description="Zero-based index of the OCR regex match to tap (supports negative indexing).",
    )
    anchor_text: str | None = Field(
        default=None,
        description="Visible row label used to locate the row for swipe_row.",
    )
    direction: Literal["left", "right", "up", "down"] | None = Field(
        default=None,
        description="Gesture direction (left or right for swipe_row; up or down where supported).",
    )
    duration_ms: int | None = Field(
        default=None,
        description="Swipe gesture duration in milliseconds for swipe_row (50 to 3000).",
    )
    alert_action: Literal["accept", "dismiss"] = Field(
        default="accept",
        description="System alert button action for handle_alert: accept or dismiss.",
    )
    optional: bool = Field(
        default=True,
        description="When true, handle_alert succeeds even if no system alert is present.",
    )


class NativeWorkflowStep(BaseModel):
    action: Literal[
        "open_app",
        "wait_for_element",
        "tap_element",
        "input_text",
        "wait_for_notification",
        "keyevent",
        "wait_for_settled",
        "tap_ocr",
        "scroll_to_ocr",
        "set_picker",
        "dismiss_keyboard",
        "swipe_row",
        "handle_alert",
    ] = Field(description="Declarative native workflow step action.")
    package: str | None = Field(
        default=None,
        description="App package/bundle ID for open_app or notification package filter.",
    )
    text: str | None = Field(
        default=None,
        description=(
            "UI element text selector, or input text (supports {{otp}} template expansion)."
        ),
    )
    resource_id: str | None = Field(
        default=None,
        description="UI resource-id selector for wait_for_element, tap_element, or input_text.",
    )
    content_desc: str | None = Field(
        default=None,
        description="Accessibility content-desc selector for wait_for_element or tap_element.",
    )
    near_text: str | None = Field(
        default=None,
        description="Nearby anchor text used to disambiguate duplicate tap_element matches.",
    )
    clear_first: bool | None = Field(
        default=None,
        description="Clear existing field text before typing in input_text (default true).",
    )
    query: str | None = Field(
        default=None,
        description="Substring filter for wait_for_notification.",
    )
    regex: str | None = Field(
        default=None,
        description="Regex filter for wait_for_notification.",
    )
    otp_only: bool | None = Field(
        default=None,
        description="Match only notifications containing an OTP code (default true).",
    )
    save_otp: bool | None = Field(
        default=None,
        description="Capture extracted OTP for {{otp}} template expansion (default true).",
    )
    timeout_s: float | None = Field(
        default=None,
        description="Step timeout in seconds for wait_for_element, wait_for_notification, "
        "or wait_for_settled.",
    )
    poll_interval_s: float | None = Field(
        default=None,
        description="Polling interval in seconds for wait_* workflow steps.",
    )
    key: str | None = Field(
        default=None,
        description="Android/iOS keycode name or number for keyevent (e.g. KEYCODE_HOME).",
    )
    diff_threshold: float | None = Field(
        default=None,
        description="Frame difference ratio threshold for wait_for_settled (0.001 to 0.25).",
    )
    fail_on_timeout: bool | None = Field(
        default=None,
        description="Fail the workflow if wait_for_settled times out (default false).",
    )
    pattern: str | None = Field(
        default=None,
        description="Case-insensitive OCR regex pattern for tap_ocr or scroll_to_ocr.",
    )
    min_confidence: float | None = Field(
        default=None,
        description="Minimum OCR confidence threshold (0.0 to 1.0, default 0.3).",
    )
    occurrence: int | None = Field(
        default=None,
        description="Zero-based index of the OCR match to target (-100 to 100, default 0).",
    )
    settle_first: bool | None = Field(
        default=None,
        description="Wait for the screen to settle before OCR capture in tap_ocr (default false).",
    )
    direction: Literal["down", "up", "left", "right"] | None = Field(
        default=None,
        description="Scroll direction (down/up for scroll_to_ocr) or swipe direction "
        "(left/right for swipe_row).",
    )
    max_swipes: int | None = Field(
        default=None,
        description="Maximum scroll swipes for scroll_to_ocr (1 to 20, default 8).",
    )
    tap_on_match: bool | None = Field(
        default=None,
        description="Tap the matched OCR element once found in scroll_to_ocr (default false).",
    )
    target_value: str | None = Field(
        default=None,
        description="Target value for set_picker.",
    )
    wheel_index: int | None = Field(
        default=None,
        description="Zero-based picker wheel index for set_picker (0 to 10, default 0).",
    )
    max_steps: int | None = Field(
        default=None,
        description="Maximum picker adjustment steps for set_picker (1 to 30, default 15).",
    )
    order: Literal["auto", "next", "previous"] | None = Field(
        default=None,
        description="Picker stepping direction for set_picker: auto, next, or previous.",
    )
    anchor_text: str | None = Field(
        default=None,
        description="Visible row label used to locate the row for swipe_row.",
    )
    duration_ms: int | None = Field(
        default=None,
        description="Swipe gesture duration in milliseconds for swipe_row (50 to 3000).",
    )
    alert_action: Literal["accept", "dismiss"] | None = Field(
        default=None,
        description="System alert button action for handle_alert: accept or dismiss.",
    )
    optional: bool | None = Field(
        default=None,
        description="When true, handle_alert succeeds even if no alert is shown (default true).",
    )
    observe_delta: bool | None = Field(
        default=None,
        description=(
            "Capture post-action screen delta and update stall state for tap_ocr or set_picker "
            "(defaults to true in workflows)."
        ),
    )


class WatcherTrigger(BaseModel):
    type: Literal["ui_element", "ocr_match", "ocr_absent", "stagnant", "notification"] = Field(
        description="Condition type that fires the dynamic watcher."
    )
    debounce_hits: int = Field(
        default=1,
        ge=1,
        le=10,
        description="Consecutive matching evaluations required before firing (1 to 10).",
    )
    case_sensitive: bool = Field(
        default=False,
        description="Enable case-sensitive text/regex matching for text-based triggers.",
    )
    contains_any: list[str] | None = Field(
        default=None,
        description="List of up to 16 non-empty substrings; matches if any substring appears.",
    )
    regex: str | None = Field(
        default=None,
        description="ReDoS-safe regex pattern (max 160 chars) for text-based triggers.",
    )
    clickable_only: bool = Field(
        default=False,
        description="Restrict ui_element trigger matching to clickable nodes only.",
    )
    roi_norm: list[float] | None = Field(
        default=None,
        description=(
            "Optional normalized region of interest [x1, y1, x2, y2] in 0.0..1.0 "
            "for ocr_match, ocr_absent, or stagnant triggers."
        ),
    )
    dhash_min_delta: int = Field(
        default=3,
        ge=0,
        le=64,
        description="Minimum dHash Hamming distance to re-run OCR for ocr_match/ocr_absent.",
    )
    min_ocr_interval_sec: float = Field(
        default=2.0,
        ge=0.0,
        le=300.0,
        description="Minimum seconds between OCR runs for ocr_match/ocr_absent (0 to 300).",
    )
    stagnant_sec: float | None = Field(
        default=None,
        ge=5.0,
        le=86400.0,
        description=(
            "Required unchanging screen duration in seconds for stagnant trigger (5..86400)."
        ),
    )
    dhash_max_delta: int = Field(
        default=2,
        ge=0,
        le=64,
        description="Maximum dHash Hamming distance still considered stagnant (0 to 64).",
    )
    package: str | None = Field(
        default=None,
        description="Optional notification package filter for notification triggers.",
    )


class WatcherAction(BaseModel):
    type: Literal[
        "emit_only",
        "tap_matched",
        "tap_matched_ocr",
        "tap_norm",
        "keyevent",
        "escalate_hitl",
    ] = Field(description="Action to execute when the watcher fires.")
    x: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Normalized horizontal tap coordinate (0.0 to 1.0) for tap_norm.",
    )
    y: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Normalized vertical tap coordinate (0.0 to 1.0) for tap_norm.",
    )
    key: str | None = Field(
        default=None,
        description="Keycode name or number for keyevent (e.g. KEYCODE_BACK).",
    )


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
