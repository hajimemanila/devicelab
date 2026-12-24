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
    assert settled_res["serial"] == serial
    assert settled_res["settled"] is True
    assert settled_res["timed_out"] is False
    assert settled_res["flag_secure"] is False
    assert settled_res["diff_ratio"] == 0.0
    assert settled_res["last_diff_ratio"] == 0.0
    assert settled_res["stable_frames"] == 1
    assert settled_res["attempts"] == 3
    assert settled_res["elapsed_sec"] >= 0.0
    assert sleep_lock_states and all(locked is False for locked in sleep_lock_states)

    # Timeout case: alternating frames never settle; returns ok=False with recovery_hint.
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
    assert timeout_res["ok"] is False
    assert timeout_res["serial"] == serial
    assert timeout_res["settled"] is False
    assert timeout_res["timed_out"] is True
    assert timeout_res["flag_secure"] is False
    assert timeout_res["diff_ratio"] is not None
    assert timeout_res["last_diff_ratio"] == timeout_res["diff_ratio"]
    assert timeout_res["stable_frames"] == 0
    assert isinstance(timeout_res["recovery_hint"], str) and timeout_res["recovery_hint"]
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
    assert settle_res["serial"] == serial
    assert settle_res["settled"] is False
    assert settle_res["timed_out"] is False
    assert settle_res["flag_secure"] is True
    assert settle_res["diff_ratio"] is None
    assert settle_res["stable_frames"] == 0
    assert settle_res["attempts"] == 1
    assert settle_res["elapsed_sec"] >= 0.0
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
    monkeypatch.setattr(fleet.driver, "take_screenshot", _black_screenshot)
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


# ---------------------------------------------------------------------------
# 4. Phase 6A delta perception
# ---------------------------------------------------------------------------


def test_compute_semantic_delta_multiset_order_and_dhash() -> None:
    curr_boxes = [
        {"id": 1, "text": "Item", "confidence": 0.9, "bbox_pct": [10, 10, 20, 20]},
        {"id": 2, "text": "NewA", "confidence": 0.9, "bbox_pct": [10, 30, 20, 40]},
        {"id": 3, "text": "Item", "confidence": 0.9, "bbox_pct": [10, 50, 20, 60]},
        {"id": 4, "text": "Item", "confidence": 0.9, "bbox_pct": [10, 70, 20, 80]},
    ]
    curr_snap = {"dhash": "0000000000000003", "boxes": curr_boxes}

    # No baseline: baseline is initialized with screen_changed=None.
    first = vision_assist.compute_semantic_delta(None, curr_snap)
    assert first["has_baseline"] is False
    assert first["baseline_status"] == "initialized"
    assert first["screen_changed"] is None
    assert first["dhash_distance"] is None
    assert first["prev_dhash"] is None
    assert first["curr_dhash"] == "0000000000000003"
    assert first["added"] == curr_boxes
    assert first["removed"] == []
    assert first["added_count"] == 4
    assert first["removed_count"] == 0

    # Multiset diff: prev has two "Item" + "OldB" + "OldC"; curr has three "Item" + "NewA".
    prev_boxes = [
        {"id": 1, "text": "OldB", "confidence": 0.9, "bbox_pct": [10, 10, 20, 20]},
        {"id": 2, "text": "Item", "confidence": 0.9, "bbox_pct": [10, 20, 20, 30]},
        {"id": 3, "text": " OldC ", "confidence": 0.9, "bbox_pct": [10, 30, 20, 40]},
        {"id": 4, "text": "Item", "confidence": 0.9, "bbox_pct": [10, 40, 20, 50]},
    ]
    prev_snap = {"dhash": "0000000000000000", "boxes": prev_boxes}
    diff = vision_assist.compute_semantic_delta(prev_snap, curr_snap, dhash_threshold=2)
    assert diff["has_baseline"] is True
    assert diff["screen_changed"] is True
    assert diff["dhash_distance"] == 2
    assert diff["added"] == [curr_boxes[1], curr_boxes[3]]
    assert diff["removed"] == [prev_boxes[0], prev_boxes[2]]
    assert diff["added_count"] == 2
    assert diff["removed_count"] == 2

    # Same text and dhash distance <= threshold => unchanged; > threshold => changed.
    same_text_snap = {"dhash": "0000000000000003", "boxes": prev_boxes}
    unchanged = vision_assist.compute_semantic_delta(prev_snap, same_text_snap, dhash_threshold=2)
    assert unchanged["dhash_distance"] == 2
    assert unchanged["added"] == []
    assert unchanged["removed"] == []
    assert unchanged["screen_changed"] is False

    far_snap = {"dhash": "0000000000000007", "boxes": prev_boxes}
    changed_by_dhash = vision_assist.compute_semantic_delta(prev_snap, far_snap, dhash_threshold=2)
    assert changed_by_dhash["dhash_distance"] == 3
    assert changed_by_dhash["added"] == []
    assert changed_by_dhash["removed"] == []
    assert changed_by_dhash["screen_changed"] is True


async def test_fleet_get_screen_delta_baseline_lifecycle_and_flag_secure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    events: list[tuple[str, dict[str, Any]]] = []
    frame_a = _make_striped_frame(center_left=(40, 80, 160), center_right=(210, 220, 230))
    frame_b = _make_striped_frame(center_left=(230, 220, 210), center_right=(20, 30, 40))
    current_frame = {"bytes": frame_a}

    async def _fake_screenshot(target: str) -> bytes:
        assert target == serial
        return current_frame["bytes"]

    async def _fake_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)
    monkeypatch.setattr(fleet, "broadcast", _fake_broadcast)

    # get_semantic_view(include_som_image=True) records snapshot WITHOUT som_image_b64.
    sem = await fleet.get_semantic_view(serial, include_som_image=True)
    assert "som_image_b64" in sem
    assert serial in fleet._vision_snapshots
    assert "som_image_b64" not in fleet._vision_snapshots[serial]

    # _clear_device_state removes the snapshot so next delta has no baseline.
    fleet._clear_device_state(serial)
    assert serial not in fleet._vision_snapshots

    first = await fleet.get_screen_delta(serial)
    assert first["ok"] is True
    assert first["has_baseline"] is False
    assert first["baseline_status"] == "initialized"
    assert first["screen_changed"] is None
    base_dhash = first["curr_dhash"]
    assert serial in fleet._vision_snapshots
    assert "som_image_b64" not in fleet._vision_snapshots[serial]

    # Second call with same frame => unchanged.
    second = await fleet.get_screen_delta(serial)
    assert second["ok"] is True
    assert second["has_baseline"] is True
    assert second["screen_changed"] is False
    assert second["dhash_distance"] == 0

    # Changed frame with update_baseline=False detects change without overwriting snapshot.
    current_frame["bytes"] = frame_b
    third = await fleet.get_screen_delta(serial, update_baseline=False)
    assert third["ok"] is True
    assert third["screen_changed"] is True
    assert third["dhash_distance"] is not None and third["dhash_distance"] > 2
    assert fleet._vision_snapshots[serial]["dhash"] == base_dhash

    # Calling again with update_baseline=True updates stored baseline to frame_b.
    fourth = await fleet.get_screen_delta(serial, update_baseline=True)
    assert fourth["ok"] is True
    assert fourth["screen_changed"] is True
    assert fleet._vision_snapshots[serial]["dhash"] == fourth["curr_dhash"]
    assert fleet._vision_snapshots[serial]["dhash"] != base_dhash

    # FLAG_SECURE black screen triggers immediate HITL.
    current_frame["bytes"] = black_png_bytes(64, 64)
    sec_res = await fleet.get_screen_delta(serial)
    assert sec_res["ok"] is False
    assert sec_res["flag_secure"] is True
    assert sec_res["hitl_triggered"] is True
    assert fleet._status_overrides[serial] == DeviceStatus.HITL_REQUIRED
    focus_events = [payload for etype, payload in events if etype == "cockpit_focus"]
    assert len(focus_events) == 1
    assert focus_events[0]["source"] == "get_screen_delta"


async def test_tap_and_scroll_ocr_observe_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    frame_a = _make_striped_frame(center_left=(40, 80, 160), center_right=(210, 220, 230))
    frame_b = _make_striped_frame(center_left=(230, 220, 210), center_right=(20, 30, 40))
    current_frame = {"bytes": frame_a}
    clock = _FakeClock()

    async def _fake_screenshot(target: str) -> bytes:
        return current_frame["bytes"]

    async def _fake_tap(target: str, x_pct: float, y_pct: float) -> dict[str, Any]:
        # Simulate screen transition caused by tap.
        current_frame["bytes"] = frame_b
        return {"ok": True, "x_pct": x_pct, "y_pct": y_pct}

    async def _fake_sleep(delay: float) -> None:
        assert fleet.get_lock_state(serial)["locked"] is False
        clock.now += max(delay, 0.05)

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)
    monkeypatch.setattr(fleet, "tap_coordinates", _fake_tap)
    monkeypatch.setattr(fleet_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(fleet_module.asyncio, "sleep", _fake_sleep)

    # Default observe_delta=False omits delta and screen_changed.
    tap_default = await fleet.tap_ocr_text(serial, "Continue")
    assert tap_default["ok"] is True
    assert "delta" not in tap_default
    assert "screen_changed" not in tap_default

    scroll_default = await fleet.scroll_to_ocr_anchor(serial, "Continue", tap_on_match=True)
    assert scroll_default["ok"] is True
    assert "delta" not in scroll_default
    assert "screen_changed" not in scroll_default

    # observe_delta=True includes delta and screen_changed (with lock-free settle).
    current_frame["bytes"] = frame_a
    tap_delta = await fleet.tap_ocr_text(
        serial, "Continue", observe_delta=True, delta_settle_timeout_sec=1.0
    )
    assert tap_delta["ok"] is True
    assert tap_delta["delta"]["ok"] is True
    assert tap_delta["delta"]["has_baseline"] is True
    assert tap_delta["screen_changed"] is True

    current_frame["bytes"] = frame_a
    scroll_delta = await fleet.scroll_to_ocr_anchor(
        serial, "Continue", tap_on_match=True, observe_delta=True, delta_settle_timeout_sec=1.0
    )
    assert scroll_delta["ok"] is True
    assert scroll_delta["delta"]["ok"] is True
    assert scroll_delta["delta"]["has_baseline"] is True
    assert scroll_delta["screen_changed"] is True


def test_compute_dhash_falls_back_to_full_frame_on_uniform_crop_band() -> None:
    # Simulate sparse page: middle 15%-85% is pure white, top text band sits at ~7% height.
    sparse_img = Image.new("RGB", (240, 460), (255, 255, 255))
    draw = ImageDraw.Draw(sparse_img)
    draw.rectangle([48, 28, 120, 44], fill=(10, 10, 10))  # ~6%-9.5% height

    # Sanity-check the default (0.15, 0.85) band is completely uniform white.
    center_band = sparse_img.crop(
        (0, int(round(0.15 * 460)), 240, int(round(0.85 * 460)))
    ).convert("L")
    assert center_band.getextrema() == (255, 255)

    dhash_val = vision_assist.compute_dhash(sparse_img)
    assert dhash_val != 0
    assert f"{dhash_val:016x}" != "0000000000000000"


@pytest.mark.parametrize(
    ("width", "height", "expected_y_start", "expected_y_end"),
    [
        (240, 460, 52.0, 20.0),  # portrait
        (460, 240, 48.0, 20.0),  # landscape
    ],
)
async def test_scroll_to_ocr_anchor_swipes_above_keyboard_band(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    height: int,
    expected_y_start: float,
    expected_y_end: float,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    swipes: list[tuple[float, float, float, float]] = []
    frame = _make_striped_frame(width=width, height=height)

    async def _fake_screenshot(target: str) -> bytes:
        return frame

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

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)
    monkeypatch.setattr(fleet, "swipe", _fake_swipe)
    monkeypatch.setattr(fleet, "wait_for_screen_settled", _fake_settled)

    res = await fleet.scroll_to_ocr_anchor(
        serial, r"NeverAppears", max_swipes=3, hitl_on_not_found=False
    )
    assert res["ok"] is False
    assert res["reached_end"] is True
    assert res["swipes"] == 1
    assert len(swipes) == 1
    x1, y1, x2, y2 = swipes[0]
    assert (x1, y1, x2, y2) == (50.0, expected_y_start, 50.0, expected_y_end)
    assert y1 < 58.0
    assert y2 < 58.0


@pytest.mark.parametrize("timed_out", [False, True])
async def test_vision_tools_attach_compact_settle_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timed_out: bool,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    frame = _make_striped_frame()
    expected_settle = {
        "settled": not timed_out,
        "timed_out": timed_out,
        "diff_ratio": 0.42 if timed_out else 0.002,
        "attempts": 4 if timed_out else 2,
        "elapsed_sec": 1.25 if timed_out else 0.45,
    }

    async def _fake_settled(target: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": not timed_out,
            "serial": target,
            "flag_secure": False,
            "stable_frames": 0 if timed_out else 1,
            "last_diff_ratio": expected_settle["diff_ratio"],
            **expected_settle,
        }

    async def _fake_screenshot(target: str) -> bytes:
        return frame

    async def _fake_swipe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "wait_for_screen_settled", _fake_settled)
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)
    monkeypatch.setattr(fleet, "swipe", _fake_swipe)

    sem_res = await fleet.get_semantic_view(serial, settle_first=True)
    assert sem_res["ok"] is True
    assert sem_res["settle"] == expected_settle

    delta_res = await fleet.get_screen_delta(serial, settle_first=True)
    assert delta_res["ok"] is True
    assert delta_res["settle"] == expected_settle

    ok, _boxes, _orient, _dhash, meta = await fleet._capture_ocr_frame(
        serial, min_confidence=0.3, source="test", settle_first=True
    )
    assert ok is True
    assert isinstance(meta, dict)
    assert meta["settle"] == expected_settle

    tap_res = await fleet.tap_ocr_text(serial, "Continue", settle_first=True)
    assert tap_res["ok"] is True
    assert tap_res["settle"] == expected_settle

    scroll_res = await fleet.scroll_to_ocr_anchor(
        serial, r"NeverAppears", max_swipes=2, hitl_on_not_found=False
    )
    assert scroll_res["ok"] is False
    assert scroll_res["settle"] == expected_settle


async def test_unbaselined_delta_does_not_reset_stall_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    frame = _make_striped_frame()

    async def _fake_screenshot(target: str) -> bytes:
        return frame

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)

    # Prime stall counter with 2 no-change outcomes.
    await fleet.record_action_outcome(serial, action_sig="tap:a", screen_changed=False)
    await fleet.record_action_outcome(serial, action_sig="tap:a", screen_changed=False)
    assert fleet._stall_state[serial]["consecutive_no_change"] == 2

    # Unbaselined get_screen_delta must return screen_changed=None and not reset stall state.
    fleet._vision_snapshots.pop(serial, None)
    delta_res = await fleet.get_screen_delta(serial)
    assert delta_res["has_baseline"] is False
    assert delta_res["baseline_status"] == "initialized"
    assert delta_res["screen_changed"] is None
    assert fleet._stall_state[serial]["consecutive_no_change"] == 2

    # record_action_outcome with has_baseline=False must not reset stall tracker.
    stall = await fleet.record_action_outcome(
        serial,
        action_sig="tap:a",
        screen_changed=True,
        action_ok=True,
        has_baseline=False,
    )
    assert stall["consecutive_no_change"] == 2
    assert fleet._stall_state[serial]["consecutive_no_change"] == 2



