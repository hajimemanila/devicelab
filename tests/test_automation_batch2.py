"""Tests for Phase 7 Batch 2: declarative dynamic watchers and runner integration."""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

import backend.automations.watchers as watchers_mod
from backend.automations.ocr_vision import OcrBox
from backend.automations.runner import AutomationRunner
from backend.automations.watchers import (
    MAX_REGEX_LEN,
    MAX_WATCHERS_PER_DEVICE,
    validate_and_build_watcher,
    validate_safe_regex,
)
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceStatus


def _make_stack(
    tmp_path: Path, *, human_cooldown_sec: float = 30.0
) -> tuple[MockFleetDriver, Fleet, AutomationRunner]:
    driver = MockFleetDriver()
    fleet = Fleet(driver)
    runtime = SimpleNamespace(fleet=fleet)
    runner = AutomationRunner(
        runtime=runtime,
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.0,
        is_ios_fn=lambda _dev: False,
        state_path=tmp_path / "automations_state.json",
        scripts=[],
        human_cooldown_sec=human_cooldown_sec,
    )
    return driver, fleet, runner


def _make_frame(left_color: tuple[int, int, int], right_color: tuple[int, int, int]) -> Image.Image:
    img = Image.new("RGB", (200, 400), (10, 10, 10))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, 100, 400], fill=left_color)
    draw.rectangle([100, 0, 200, 400], fill=right_color)
    return img


# 1. Validation & ReDoS rejection
@pytest.mark.parametrize(
    "bad_regex",
    [
        "",
        "(a+)+$",
        "(.*)*",
        "([a-z]+)+",
        r"(a)\1",
        "(?=a)a",
        "(?!b)a",
        "(?<=x)a",
        "(?<!y)a",
        "a" * (MAX_REGEX_LEN + 1),
        "[unclosed",
    ],
)
def test_validate_safe_regex_rejects_dangerous_patterns(bad_regex: str) -> None:
    with pytest.raises(ValueError):
        validate_safe_regex(bad_regex)


def test_watcher_validation_limits_and_action_compatibility(tmp_path: Path) -> None:
    # Invalid ROI
    with pytest.raises(ValueError):
        validate_and_build_watcher(
            serials=["mock-android-01"],
            trigger={"type": "ocr_match", "contains_any": ["OK"], "roi_norm": [0.8, 0.2, 0.2, 0.9]},
        )

    # Incompatible action + trigger
    with pytest.raises(ValueError):
        validate_and_build_watcher(
            serials=["mock-android-01"],
            trigger={"type": "stagnant", "stagnant_sec": 10.0},
            action={"type": "tap_matched"},
        )

    # Per-device watcher limit exceeded (> MAX_WATCHERS_PER_DEVICE)
    _, _, runner = _make_stack(tmp_path)
    for i in range(MAX_WATCHERS_PER_DEVICE):
        runner.arm_watcher(
            serials=["mock-android-01"],
            trigger={"type": "ui_element", "contains_any": [f"btn_{i}"]},
            now=1000.0,
        )
    with pytest.raises(ValueError, match="limit exceeded"):
        runner.arm_watcher(
            serials=["mock-android-01"],
            trigger={"type": "ui_element", "contains_any": ["overflow"]},
            now=1000.0,
        )

    # Disarm by serial detaches/removes all watchers for that device
    disarm = runner.disarm_watcher(serial="mock-android-01")
    assert disarm["count"] == MAX_WATCHERS_PER_DEVICE
    assert runner.list_watchers(serial="mock-android-01") == []


# 2. Accessibility-first ui_element trigger (zero OCR)
async def test_ui_element_watcher_fires_without_ocr_and_auto_disarms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, runner = _make_stack(tmp_path)
    serial = "mock-android-01"
    taps: list[tuple[float, float]] = []

    async def _fake_tap_norm(target: str, x: float, y: float) -> dict[str, Any]:
        taps.append((x, y))
        return {"ok": True}

    def _forbid_ocr(*args: Any, **kwargs: Any) -> list[OcrBox]:
        raise AssertionError("OCR must not be called for ui_element watcher")

    monkeypatch.setattr(runner, "_tap_norm", _fake_tap_norm)
    monkeypatch.setattr(watchers_mod, "ocr_boxes_from_image", _forbid_ocr)

    # Mock XML contains button text "Pay Now" with bounds [48,2100][1032,2260]
    w = runner.arm_watcher(
        serials=[serial],
        name="pay-watch",
        trigger={"type": "ui_element", "contains_any": ["pay now"]},
        action={"type": "tap_matched"},
        one_shot=True,
        now=1000.0,
    )
    executed = await runner.run_due_once(now=1000.0)
    assert executed == 1
    assert len(taps) == 1
    # Center of [48,2100][1032,2260] on 1080x2400 -> x=0.5, y=2180/2400=0.9083
    assert taps[0][0] == pytest.approx(0.5, abs=0.01)
    assert taps[0][1] == pytest.approx(2180 / 2400, abs=0.01)

    # Auto-disarmed because one_shot=True
    assert runner.list_watchers(serial=serial, now=1000.0) == []

    polled = await runner.poll_events(source_id=w["watcher_id"], since_seq=0)
    assert len(polled["events"]) == 1
    assert polled["events"][0]["source_kind"] == "watcher"
    assert polled["events"][0]["event_type"] == "action_executed"


# 3. ROI crop + inverse coordinate mapping + dHash OCR gate + debounce_hits
async def test_ocr_match_roi_inverse_map_dhash_gate_and_debounce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, runner = _make_stack(tmp_path)
    serial = "mock-android-01"
    ocr_calls: list[tuple[int, int]] = []
    taps: list[tuple[float, float]] = []
    current_img = {"img": _make_frame((20, 40, 200), (220, 200, 20))}

    async def _fake_load_img(target: str) -> Image.Image:
        return current_img["img"]

    async def _fake_tap_norm(target: str, x: float, y: float) -> dict[str, Any]:
        taps.append((x, y))
        return {"ok": True}

    def _fake_ocr(img: Image.Image, **kwargs: Any) -> list[OcrBox]:
        ocr_calls.append(img.size)
        return [OcrBox(id=1, text="CLAIM", confidence=0.99, bbox_norm=(0.2, 0.4, 0.8, 0.6))]

    monkeypatch.setattr(runner, "_load_device_image", _fake_load_img)
    monkeypatch.setattr(runner, "_tap_norm", _fake_tap_norm)
    monkeypatch.setattr(watchers_mod, "ocr_boxes_from_image", _fake_ocr)

    # ROI is [0.1, 0.5, 0.5, 0.9] -> center (0.5, 0.5) inside ROI maps to (0.3, 0.7) full-screen.
    runner.arm_watcher(
        serials=[serial],
        trigger={
            "type": "ocr_match",
            "contains_any": ["CLAIM"],
            "roi_norm": [0.1, 0.5, 0.5, 0.9],
            "dhash_min_delta": 3,
            "min_ocr_interval_sec": 2.0,
            "debounce_hits": 2,
        },
        action={"type": "tap_matched_ocr"},
        interval_sec=1.0,
        one_shot=True,
        now=1000.0,
    )

    # Tick 1: OCR runs on cropped ROI (80x160 on 200x400 image); hit 1/2 -> does NOT fire yet.
    await runner.run_due_once(now=1000.0)
    assert ocr_calls == [(80, 160)]
    assert taps == []

    # Tick 2: Same image (dHash distance 0 < 3) -> OCR skipped, cached box hits 2/2 -> FIRES!
    await runner.run_due_once(now=1005.0)
    assert len(ocr_calls) == 1
    assert len(taps) == 1
    assert taps[0][0] == pytest.approx(0.3, abs=0.001)
    assert taps[0][1] == pytest.approx(0.7, abs=0.001)


# 4. ocr_absent, stagnant, and notification (OTP masked)
async def test_ocr_absent_stagnant_and_notification_otp_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, runner = _make_stack(tmp_path)
    serial = "mock-android-01"
    static_img = _make_frame((30, 30, 200), (200, 220, 30))

    async def _fake_load_img(target: str) -> Image.Image:
        return static_img

    monkeypatch.setattr(runner, "_load_device_image", _fake_load_img)
    monkeypatch.setattr(
        watchers_mod,
        "ocr_boxes_from_image",
        lambda img, **kw: [
            OcrBox(id=1, text="Ready", confidence=0.9, bbox_norm=(0.1, 0.1, 0.5, 0.2))
        ],
    )

    # ocr_absent
    w_abs = runner.arm_watcher(
        serials=[serial],
        trigger={"type": "ocr_absent", "contains_any": ["Loading"]},
        action={"type": "emit_only"},
        interval_sec=1.0,
        now=1000.0,
    )
    # stagnant (10s threshold)
    w_stag = runner.arm_watcher(
        serials=[serial],
        trigger={"type": "stagnant", "stagnant_sec": 10.0, "dhash_max_delta": 2},
        action={"type": "emit_only"},
        interval_sec=1.0,
        now=1000.0,
    )
    # notification with 6-digit OTP that must be redacted
    async def _fake_triage(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "items": [
                {
                    "pkg": "com.example.bank",
                    "title": "Security Code",
                    "text": "Your login code is 948271 do not share",
                }
            ]
        }

    monkeypatch.setattr(fleet, "triage_notifications", _fake_triage)
    w_notif = runner.arm_watcher(
        serials=[serial],
        trigger={"type": "notification", "contains_any": ["login code"], "package": "bank"},
        action={"type": "emit_only"},
        interval_sec=1.0,
        now=1000.0,
    )

    # Tick at t=1000: ocr_absent & notification fire; stagnant starts timer.
    await runner.run_due_once(now=1000.0)
    active_after_first = runner.list_watchers(serial=serial, now=1000.0)
    assert [w["watcher_id"] for w in active_after_first] == [w_stag["watcher_id"]]

    # Tick at t=1011: stagnant >= 10s -> fires.
    await runner.run_due_once(now=1011.0)
    assert runner.list_watchers(serial=serial, now=1011.0) == []

    events = (await runner.poll_events(since_seq=0, limit=20))["events"]
    by_src = {e["source_id"]: e for e in events}
    assert w_abs["watcher_id"] in by_src
    assert w_stag["watcher_id"] in by_src
    notif_ev = by_src[w_notif["watcher_id"]]
    assert "948271" not in notif_ev["summary"]
    assert "[REDACTED_CODE]" in notif_ev["summary"]
    assert "948271" not in str(notif_ev["details"])


# 5. escalate_hitl, TTL expiry, and os.stat() hot-reload across runner instances
async def test_escalate_hitl_expiry_and_hot_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, runner_a = _make_stack(tmp_path)
    _, _, runner_b = _make_stack(tmp_path)
    serial = "mock-android-01"
    events_ws: list[tuple[str, dict[str, Any]]] = []

    async def _fake_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        events_ws.append((event_type, payload))

    monkeypatch.setattr(fleet, "broadcast", _fake_broadcast)

    # Arm via runner_b (simulating MCP process); runner_a must hot-reload via os.stat().
    w_hitl = runner_b.arm_watcher(
        serials=[serial],
        trigger={"type": "ui_element", "contains_any": ["Pay Now"]},
        action={"type": "escalate_hitl"},
        ttl_sec=60.0,
        now=1000.0,
    )
    w_exp = runner_b.arm_watcher(
        serials=[serial],
        trigger={"type": "ui_element", "contains_any": ["NeverExists"]},
        action={"type": "emit_only"},
        ttl_sec=10.0,
        now=1000.0,
    )
    st = os.stat(tmp_path / "automations_state.json")
    os.utime(tmp_path / "automations_state.json", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    # t=1020: w_exp expires (event emitted & removed), w_hitl escalates HITL once.
    await runner_a.run_due_once(now=1020.0)
    assert fleet.get_status_override(serial) == DeviceStatus.HITL_REQUIRED
    focus_events = [p for et, p in events_ws if et == "cockpit_focus"]
    assert len(focus_events) == 1
    assert focus_events[0]["source"] == f"watcher:{w_hitl['watcher_id']}"

    polled = (await runner_a.poll_events(since_seq=0, limit=20))["events"]
    by_src = {e["source_id"]: e for e in polled}
    assert by_src[w_exp["watcher_id"]]["event_type"] == "expired"
    assert by_src[w_hitl["watcher_id"]]["event_type"] == "hitl_escalated"
    assert runner_a.snapshot()["active_watcher_count"] == 0


# 6. Non-interference skips dynamic watchers too
async def test_watcher_skipped_when_locked_or_human_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, runner = _make_stack(tmp_path, human_cooldown_sec=30.0)
    s_locked = "mock-android-01"
    s_human = "mock-android-02"
    taps: list[str] = []

    async def _fake_tap_norm(target: str, x: float, y: float) -> dict[str, Any]:
        taps.append(target)
        return {"ok": True}

    monkeypatch.setattr(runner, "_tap_norm", _fake_tap_norm)
    now_ts = time.time()
    runner.arm_watcher(
        serials=[s_locked, s_human],
        trigger={"type": "ui_element", "contains_any": ["Pay Now"]},
        action={"type": "tap_matched"},
        now=now_ts,
    )
    fleet.record_human_interaction(s_human)
    async with fleet.session(s_locked, "manual_op"):
        executed = await runner.run_due_once(now=now_ts)

    assert executed == 0
    assert taps == []
    snap = runner.snapshot()
    assert snap["skip_by_serial"][s_locked]["reason"] == "skipped_locked"
    assert snap["skip_by_serial"][s_human]["reason"] == "skipped_human_active"
    assert snap["active_watcher_count"] == 1
