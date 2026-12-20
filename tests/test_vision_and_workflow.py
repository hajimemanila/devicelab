"""Unit and contract tests for Phase 5 Vision OCR helpers, Fleet methods, and workflows."""

from __future__ import annotations

import base64
import io
import re
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

import backend.core.fleet as fleet_module
from backend.automations import ocr_vision, vision_assist
from backend.automations.ocr_vision import OcrBox
from backend.core.models import DeviceStatus
from backend.modules.native_workflow import OTP_REDACTED_VALUE, validate_native_workflow_steps
from tests.helpers import black_png_bytes, make_mcp_stack, make_solid_png


def _png_bytes_from_image(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _make_striped_frame(
    *,
    width: int = 240,
    height: int = 460,
    top_color: tuple[int, int, int] = (20, 20, 20),
    bottom_color: tuple[int, int, int] = (20, 20, 20),
    center_left: tuple[int, int, int] = (40, 80, 160),
    center_right: tuple[int, int, int] = (210, 220, 230),
) -> bytes:
    """Create a synthetic frame with distinct edge bands and horizontal center gradient."""
    img = Image.new("RGB", (width, height), color=(120, 120, 120))
    draw = ImageDraw.Draw(img)
    top_h = int(height * 0.12)
    bot_y = int(height * 0.88)
    draw.rectangle([0, 0, width, top_h], fill=top_color)
    draw.rectangle([0, bot_y, width, height], fill=bottom_color)
    draw.rectangle([0, top_h, width // 2, bot_y], fill=center_left)
    draw.rectangle([width // 2, top_h, width, bot_y], fill=center_right)
    return _png_bytes_from_image(img)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now


# ---------------------------------------------------------------------------
# 1. Image analysis & OCR helpers
# ---------------------------------------------------------------------------


def test_ocr_box_percent_conversions_and_to_dict() -> None:
    box = OcrBox(id=7, text="Continue", confidence=0.987654, bbox_norm=(0.1234, 0.25, 0.6234, 0.75))

    assert box.bbox_pct == (12.34, 25.0, 62.34, 75.0)
    assert box.center_pct == (37.34, 50.0)
    assert box.to_dict() == {
        "id": 7,
        "text": "Continue",
        "confidence": 0.9877,
        "bbox_norm": [0.1234, 0.25, 0.6234, 0.75],
        "bbox_pct": [12.34, 25.0, 62.34, 75.0],
        "center_pct": [37.34, 50.0],
    }


def test_analyze_frame_semantics_orientation_and_optional_som(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")

    portrait_png = make_solid_png((30, 90, 150), width=240, height=480)
    portrait_res = vision_assist.analyze_frame_semantics(portrait_png)
    assert portrait_res["orientation"] == "portrait"
    assert portrait_res["width"] == 240
    assert portrait_res["height"] == 480
    assert "som_image_b64" not in portrait_res
    assert portrait_res["element_count"] == 2

    landscape_png = make_solid_png((30, 90, 150), width=480, height=240)
    landscape_res = vision_assist.analyze_frame_semantics(
        landscape_png,
        include_som_image=True,
        som_max_edge=320,
    )
    assert landscape_res["orientation"] == "landscape"
    assert "som_image_b64" in landscape_res
    som_b64 = landscape_res["som_image_b64"]
    assert isinstance(som_b64, str)
    raw_png = base64.b64decode(som_b64)
    assert raw_png.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(io.BytesIO(raw_png)) as decoded:
        assert max(decoded.size) <= 320


def test_compute_dhash_vertical_crop_and_frame_diff_ratio() -> None:
    base_img = vision_assist.decode_png_image(
        _make_striped_frame(top_color=(10, 10, 10), bottom_color=(10, 10, 10))
    )
    edge_changed_img = vision_assist.decode_png_image(
        _make_striped_frame(top_color=(250, 240, 230), bottom_color=(240, 250, 200))
    )
    center_flipped_img = vision_assist.decode_png_image(
        _make_striped_frame(
            top_color=(10, 10, 10),
            bottom_color=(10, 10, 10),
            center_left=(230, 230, 230),
            center_right=(20, 20, 20),
        )
    )

    h_base = vision_assist.compute_dhash(base_img)
    h_edges = vision_assist.compute_dhash(edge_changed_img)
    h_center = vision_assist.compute_dhash(center_flipped_img)

    # Top/bottom fixed bars lie outside the default (0.15, 0.85) center crop.
    assert vision_assist.hamming_distance(h_base, h_edges) == 0
    assert vision_assist.hamming_distance(h_base, h_center) >= 20

    black_img = vision_assist.decode_png_image(black_png_bytes(64, 64))
    white_img = vision_assist.decode_png_image(make_solid_png((255, 255, 255), width=64, height=64))
    assert vision_assist.frame_diff_ratio(black_img, black_img) == 0.0
    assert vision_assist.frame_diff_ratio(black_img, white_img) == pytest.approx(1.0)


def test_match_ocr_pattern_occurrences_and_bounds() -> None:
    boxes = [
        OcrBox(id=1, text="Item Alpha", confidence=0.95, bbox_norm=(0.1, 0.1, 0.5, 0.2)),
        OcrBox(id=2, text="Header", confidence=0.99, bbox_norm=(0.1, 0.25, 0.5, 0.35)),
        OcrBox(id=3, text="Item Beta", confidence=0.92, bbox_norm=(0.1, 0.4, 0.5, 0.5)),
        OcrBox(id=4, text="Item Gamma", confidence=0.90, bbox_norm=(0.1, 0.6, 0.5, 0.7)),
    ]
    pattern = re.compile(r"^Item ", re.IGNORECASE)

    assert vision_assist.match_ocr_pattern(boxes, pattern, occurrence=0) == boxes[0]
    assert vision_assist.match_ocr_pattern(boxes, pattern, occurrence=1) == boxes[2]
    assert vision_assist.match_ocr_pattern(boxes, pattern, occurrence=-1) == boxes[3]
    assert vision_assist.match_ocr_pattern(boxes, pattern, occurrence=3) is None
    assert vision_assist.match_ocr_pattern(boxes, pattern, occurrence=-4) is None


# ---------------------------------------------------------------------------
# 2. Fleet async Vision methods
# ---------------------------------------------------------------------------


async def test_wait_for_screen_settled_releases_lock_and_handles_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    clock = _FakeClock()
    sleep_lock_states: list[bool] = []

    frame_a = make_solid_png((20, 20, 20), width=120, height=200)
    frame_b = make_solid_png((240, 240, 240), width=120, height=200)
    frames = iter([frame_a, frame_b, frame_b])

    async def _fake_take_screenshot(target: str) -> bytes:
        assert target == serial
        return next(frames, frame_b)

    async def _fake_sleep(delay: float) -> None:
        # Must NOT hold session lock while waiting between polls.
        sleep_lock_states.append(fleet.get_lock_state(serial)["locked"])
        clock.now += max(delay, 0.05)

    monkeypatch.setattr(fleet, "take_screenshot", _fake_take_screenshot)
    monkeypatch.setattr(fleet_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(fleet_module.asyncio, "sleep", _fake_sleep)

    settled_res = await fleet.wait_for_screen_settled(
        serial, timeout_sec=5.0, poll_interval_sec=0.5, diff_threshold=0.01
    )
    assert settled_res["ok"] is True
    assert settled_res["settled"] is True
    assert settled_res["attempts"] == 3
    assert sleep_lock_states and all(locked is False for locked in sleep_lock_states)

    # Timeout case: alternating frames never settle; returns timed_out=True without raising.
    clock.now = 200.0
    toggle = {"i": 0}
    timeout_sleep_locks: list[bool] = []

    async def _alternating_screenshot(target: str) -> bytes:
        assert target == serial
        toggle["i"] += 1
        return frame_a if toggle["i"] % 2 == 1 else frame_b

    async def _fake_sleep_timeout(delay: float) -> None:
        timeout_sleep_locks.append(fleet.get_lock_state(serial)["locked"])
        clock.now += max(delay, 0.05)

    monkeypatch.setattr(fleet, "take_screenshot", _alternating_screenshot)
    monkeypatch.setattr(fleet_module.asyncio, "sleep", _fake_sleep_timeout)

    timeout_res = await fleet.wait_for_screen_settled(
        serial, timeout_sec=1.0, poll_interval_sec=0.4, diff_threshold=0.01
    )
    assert timeout_res["ok"] is True
    assert timeout_res["settled"] is False
    assert timeout_res["timed_out"] is True
    assert timeout_sleep_locks and all(locked is False for locked in timeout_sleep_locks)


async def test_scroll_to_ocr_anchor_reached_end_triggers_single_hitl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    events: list[tuple[str, dict[str, Any]]] = []
    swipes: list[tuple[float, float, float, float]] = []
    static_frame = _make_striped_frame()

    async def _fake_screenshot(target: str) -> bytes:
        return static_frame

    async def _fake_swipe(
        target: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 300,
    ) -> dict[str, Any]:
        swipes.append((x1, y1, x2, y2))
        return {"ok": True}

    async def _fake_settled(target: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "settled": True}

    async def _fake_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)
    monkeypatch.setattr(fleet, "swipe", _fake_swipe)
    monkeypatch.setattr(fleet, "wait_for_screen_settled", _fake_settled)
    monkeypatch.setattr(fleet, "broadcast", _fake_broadcast)

    res = await fleet.scroll_to_ocr_anchor(
        serial,
        r"NeverAppears",
        max_swipes=6,
        hitl_on_not_found=True,
    )
    assert res["ok"] is False
    assert res["found"] is False
    assert res["reached_end"] is True
    assert res["swipes"] == 1
    assert len(swipes) == 1
    assert res["hitl_triggered"] is True
    assert fleet._status_overrides[serial] == DeviceStatus.HITL_REQUIRED

    focus_events = [payload for etype, payload in events if etype == "cockpit_focus"]
    assert len(focus_events) == 1
    assert focus_events[0]["source"] == "scroll_to_ocr_anchor"
    assert focus_events[0]["reached_end"] is True


async def test_flag_secure_skips_ocr_and_marks_hitl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    ocr_calls = 0
    events: list[tuple[str, dict[str, Any]]] = []

    async def _black_screenshot(target: str) -> bytes:
        return black_png_bytes(64, 64)

    async def _fake_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    def _fail_if_ocr_called(*args: Any, **kwargs: Any) -> list[OcrBox]:
        nonlocal ocr_calls
        ocr_calls += 1
        raise AssertionError("OCR must be skipped on FLAG_SECURE black screen")

    monkeypatch.setattr(fleet, "take_screenshot", _black_screenshot)
    monkeypatch.setattr(fleet, "broadcast", _fake_broadcast)
    monkeypatch.setattr(ocr_vision, "ocr_boxes_from_image", _fail_if_ocr_called)
    monkeypatch.setattr(vision_assist, "ocr_boxes_from_image", _fail_if_ocr_called)
    monkeypatch.setattr(fleet_module, "ocr_boxes_from_image", _fail_if_ocr_called)

    sem_res = await fleet.get_semantic_view(serial)
    assert sem_res["ok"] is False
    assert sem_res["flag_secure"] is True
    assert sem_res["hitl_triggered"] is True
    assert fleet._status_overrides[serial] == DeviceStatus.HITL_REQUIRED
    assert ocr_calls == 0

    events.clear()
    fleet._status_overrides.pop(serial, None)
    settle_res = await fleet.wait_for_screen_settled(serial, timeout_sec=1.0, poll_interval_sec=0.1)
    assert settle_res["ok"] is False
    assert settle_res["flag_secure"] is True
    assert fleet._status_overrides[serial] == DeviceStatus.HITL_REQUIRED
    assert ocr_calls == 0


# ---------------------------------------------------------------------------
# 3. run_native_workflow integration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_steps",
    [
        pytest.param([{"action": "tap_ocr", "pattern": "[invalid"}], id="tap_ocr-bad-regex"),
        pytest.param(
            [{"action": "scroll_to_ocr", "pattern": "End", "direction": "sideways"}],
            id="scroll-bad-direction",
        ),
        pytest.param(
            [{"action": "scroll_to_ocr", "pattern": "End", "max_swipes": 0}],
            id="scroll-max-swipes-zero",
        ),
        pytest.param(
            [{"action": "scroll_to_ocr", "pattern": "End", "max_swipes": 21}],
            id="scroll-max-swipes-too-high",
        ),
        pytest.param(
            [{"action": "scroll_to_ocr", "pattern": "End", "max_swipes": True}],
            id="scroll-max-swipes-bool",
        ),
        pytest.param(
            [{"action": "wait_for_settled", "timeout_s": 0.05}],
            id="wait_for_settled-timeout-low",
        ),
    ],
)
def test_validate_native_workflow_vision_steps_rejects_invalid(
    bad_steps: list[dict[str, Any]],
) -> None:
    with pytest.raises(ValueError):
        validate_native_workflow_steps(bad_steps)


async def test_run_native_workflow_vision_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")

    async def _stable_frame(target: str) -> bytes:
        return _make_striped_frame()

    clock = _FakeClock()

    async def _instant_sleep(delay: float) -> None:
        clock.now += max(delay, 0.05)

    monkeypatch.setattr(fleet, "take_screenshot", _stable_frame)
    monkeypatch.setattr(fleet_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(fleet_module.asyncio, "sleep", _instant_sleep)

    res = await fleet.run_native_workflow(
        serial,
        [
            {"action": "wait_for_settled", "timeout_s": 2.0, "poll_interval_s": 0.1},
            {"action": "tap_ocr", "pattern": "Continue"},
        ],
        workflow_name="vision-happy-path",
    )
    assert res["status"] == "completed"
    assert res["completed_steps"] == 2
    assert res["step_results"][0]["action"] == "wait_for_settled"
    assert res["step_results"][0]["result"]["settled"] is True
    assert res["step_results"][1]["action"] == "tap_ocr"
    assert res["step_results"][1]["result"]["matched"]["text"] == "Continue"


@pytest.mark.parametrize(
    "fail_step",
    [
        pytest.param({"action": "tap_ocr", "pattern": "MissingBtn"}, id="tap_ocr-not-found"),
        pytest.param(
            {"action": "scroll_to_ocr", "pattern": "MissingAnchor", "max_swipes": 4},
            id="scroll_to_ocr-reached-end",
        ),
    ],
)
async def test_run_native_workflow_vision_failure_fires_single_hitl_and_redacts_otp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_step: dict[str, Any],
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    otp_secret = "948271"
    events: list[tuple[str, dict[str, Any]]] = []
    static_frame = _make_striped_frame()

    async def _fake_screenshot(target: str) -> bytes:
        return static_frame

    async def _fake_swipe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    async def _fake_settled(target: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "settled": True}

    async def _fake_wait_notification(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "found": True,
            "otp_codes": [otp_secret],
            "message": f"Verification code is {otp_secret}",
        }

    async def _fake_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)
    monkeypatch.setattr(fleet, "swipe", _fake_swipe)
    monkeypatch.setattr(fleet, "wait_for_screen_settled", _fake_settled)
    monkeypatch.setattr(fleet, "wait_for_notification", _fake_wait_notification)
    monkeypatch.setattr(fleet, "broadcast", _fake_broadcast)

    res = await fleet.run_native_workflow(
        serial,
        [
            {"action": "wait_for_notification", "otp_only": True, "save_otp": True},
            fail_step,
        ],
        workflow_name="vision-fail-redact",
        hitl_on_failure=True,
    )

    assert res["status"] == "hitl_required"
    assert res["completed_steps"] == 1
    assert res["failed_step_index"] == 1
    assert res["failed_action"] == fail_step["action"]
    assert res["hitl_triggered"] is True
    assert res["captured_otp"] == OTP_REDACTED_VALUE
    assert otp_secret not in str(res)
    assert otp_secret not in res["error"]

    # Must fire cockpit_focus exactly ONCE (from _fail_workflow, no double fire).
    focus_events = [payload for etype, payload in events if etype == "cockpit_focus"]
    assert len(focus_events) == 1
    assert focus_events[0]["source"] == "native_workflow"
    assert focus_events[0]["failed_action"] == fail_step["action"]


@pytest.mark.parametrize(
    "step",
    [
        pytest.param({"action": "tap_ocr", "pattern": "Continue"}, id="tap_ocr-flag-secure"),
        pytest.param(
            {"action": "scroll_to_ocr", "pattern": "MissingAnchor", "max_swipes": 3},
            id="scroll_to_ocr-flag-secure",
        ),
    ],
)
async def test_run_native_workflow_vision_flag_secure_fires_single_hitl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: dict[str, Any],
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    events: list[tuple[str, dict[str, Any]]] = []

    async def _black_screenshot(target: str) -> bytes:
        return black_png_bytes(64, 64)

    async def _fake_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _black_screenshot)
    monkeypatch.setattr(fleet, "broadcast", _fake_broadcast)

    res = await fleet.run_native_workflow(
        serial,
        [step],
        workflow_name="vision-flag-secure",
        hitl_on_failure=True,
    )

    assert res["status"] == "hitl_required"
    assert res["failed_step_index"] == 0
    assert res["failed_action"] == step["action"]
    assert res["hitl_triggered"] is True
    assert fleet._status_overrides[serial] == DeviceStatus.HITL_REQUIRED

    focus_events = [payload for etype, payload in events if etype == "cockpit_focus"]
    assert len(focus_events) == 1
    assert focus_events[0]["source"] == "native_workflow"
    assert focus_events[0]["failed_action"] == step["action"]

