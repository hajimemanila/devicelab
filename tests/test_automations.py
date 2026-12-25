"""Tests for Automation plugin framework, Vision OCR mock behavior, and The Tower script."""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from backend.automations import (
    AutomationContext,
    AutomationResult,
    AutomationRunner,
    BaseAutomation,
    load_automations,
)
from backend.automations.ocr_vision import crop_and_enhance_roi, ocr_digits_from_roi
from backend.automations.scripts.the_tower_watch import (
    GEM_ROI_NORM,
    TheTowerWatchAutomation,
    detect_gem_button,
    find_best_gem_slot,
    parse_wave_label,
)
from tests.conftest import MockApiClient
from tests.helpers import make_solid_png


def _make_gem_image_in_roi(roi_norm: tuple[float, float, float, float]) -> Image.Image:
    """Create a 200x400 RGB image containing a cyan+white Gem button inside roi_norm."""
    img = Image.new("RGB", (200, 400), (15, 20, 35))
    draw = ImageDraw.Draw(img)
    x1 = int(roi_norm[0] * 200)
    y1 = int(roi_norm[1] * 400)
    x2 = int(roi_norm[2] * 200)
    y2 = int(roi_norm[3] * 400)
    draw.rectangle([x1, y1, x2, y2], fill=(40, 210, 240))
    mx = (x1 + x2) // 2
    my = (y1 + y2) // 2
    draw.rectangle([mx - 8, my - 6, mx + 8, my + 6], fill=(245, 248, 250))
    return img


def _make_gem_image(*, with_gem: bool) -> Image.Image:
    """Create a 200x400 RGB image with or without a cyan+white Gem button inside GEM_ROI_NORM."""
    if not with_gem:
        return Image.new("RGB", (200, 400), (15, 20, 35))
    return _make_gem_image_in_roi(GEM_ROI_NORM)


def test_load_automations_discovers_builtin_and_skips_private_files(tmp_path: Path) -> None:
    builtin = load_automations()
    ids = [s.id for s in builtin]
    assert "the_tower_watch" in ids

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "_ignored.py").write_text(
        "from backend.automations.base import AutomationResult, BaseAutomation\n"
        "class Ignored(BaseAutomation):\n"
        "    id = 'ignored'\n"
        "    async def run(self, ctx): return AutomationResult()\n",
        encoding="utf-8",
    )
    (scripts_dir / "custom_a.py").write_text(
        "from backend.automations.base import AutomationResult, BaseAutomation\n"
        "class CustomA(BaseAutomation):\n"
        "    id = 'custom_a'\n"
        "    name = 'Custom A'\n"
        "    interval_sec = 30\n"
        "    async def run(self, ctx): return AutomationResult(metric_text='OK')\n",
        encoding="utf-8",
    )
    loaded = load_automations(scripts_dir)
    assert [s.id for s in loaded] == ["custom_a"]


def test_detect_gem_button_color_features() -> None:
    detected_yes, cyan_yes, white_yes = detect_gem_button(_make_gem_image(with_gem=True))
    assert detected_yes is True
    assert cyan_yes > 0.2
    assert white_yes > 0.05

    detected_no, cyan_no, white_no = detect_gem_button(_make_gem_image(with_gem=False))
    assert detected_no is False
    assert cyan_no == 0.0
    assert white_no == 0.0


def test_find_best_gem_slot_upper_lower_and_ignores_above_065() -> None:
    # Upper slot (missile present: y ~ 0.65..0.75) -> taps upper center (0.20, 0.70)
    upper_tap, _, _ = find_best_gem_slot(_make_gem_image_in_roi((0.09, 0.66, 0.31, 0.74)))
    assert upper_tap == (0.2, 0.7)

    # Lower slot (missile absent: y ~ 0.74..0.82) -> taps lower center (0.20, 0.78)
    lower_tap, _, _ = find_best_gem_slot(_make_gem_image_in_roi((0.09, 0.74, 0.31, 0.82)))
    assert lower_tap == (0.2, 0.78)

    # Above y=0.65 (tower effect region) -> ignored (no false positive)
    above_tap, _, _ = find_best_gem_slot(_make_gem_image_in_roi((0.09, 0.45, 0.31, 0.58)))
    assert above_tap is None

    # Bright cyan glow (e.g. (160, 230, 255) with r >= 150) + white label is detected.
    bright_img = Image.new("RGB", (200, 400), (15, 20, 35))
    draw = ImageDraw.Draw(bright_img)
    x1, y1, x2, y2 = int(0.09 * 200), int(0.66 * 400), int(0.31 * 200), int(0.74 * 400)
    draw.rectangle([x1, y1, x2, y2], fill=(160, 230, 255))
    mx, my = (x1 + x2) // 2, (y1 + y2) // 2
    draw.rectangle([mx - 8, my - 6, mx + 8, my + 6], fill=(245, 248, 250))
    bright_tap, bright_cyan, bright_white = find_best_gem_slot(bright_img)
    assert bright_tap == (0.2, 0.7)
    assert bright_cyan >= 0.04
    assert bright_white >= 0.03

    # Cyan-tinted bright white (215, 245, 255) counts independently toward both cyan and white.
    tinted_img = Image.new("RGB", (200, 400), (15, 20, 35))
    tdraw = ImageDraw.Draw(tinted_img)
    tdraw.rectangle([x1, y1, x2, y2], fill=(215, 245, 255))
    tinted_tap, tinted_cyan, tinted_white = find_best_gem_slot(tinted_img)
    assert tinted_tap is not None
    assert tinted_cyan > 0.8
    assert tinted_white > 0.8

    # Full-res-like ratios (~5% cyan + ~10% white) are detected cleanly.
    fullres_img = Image.new("RGB", (200, 400), (15, 20, 35))
    fdraw = ImageDraw.Draw(fullres_img)
    roi_h = y2 - y1
    cyan_h = max(2, int(roi_h * 0.06))
    white_h = max(4, int(roi_h * 0.12))
    fdraw.rectangle([x1, y1, x2, y1 + cyan_h], fill=(40, 210, 240))
    fdraw.rectangle([x1, y1 + cyan_h, x2, y1 + cyan_h + white_h], fill=(245, 245, 245))
    fullres_tap, fullres_cyan, fullres_white = find_best_gem_slot(fullres_img)
    assert fullres_tap is not None
    assert 0.04 <= fullres_cyan < 0.08
    assert fullres_white >= 0.10


@pytest.mark.asyncio
async def test_the_tower_watch_gem_tap_cooldown_and_wave_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = TheTowerWatchAutomation()
    taps: list[tuple[float, float]] = []
    ocr_value: dict[str, str | None] = {"text": "Wave 11820 551.460"}

    monkeypatch.setattr(
        "backend.automations.scripts.the_tower_watch.ocr_text_from_roi",
        lambda _img, _roi: ocr_value["text"],
    )

    async def _tap(x: float, y: float) -> dict[str, Any]:
        taps.append((x, y))
        return {"status": "ok"}

    # 1. Gem visible + labeled Wave OCR ignores adjacent enemy HP -> sets Wave 11820.
    img_gem = _make_gem_image_in_roi((0.09, 0.66, 0.31, 0.74))
    res1 = await script.run(
        AutomationContext(
            serial="mock-android-01",
            get_image=lambda: _return_async(img_gem),
            tap_norm=_tap,
            prev_state={},
            now=100.0,
        )
    )
    assert taps == [(0.2, 0.7)]
    assert res1.last_action == "Gemタップ"
    assert res1.metric_text == "Wave 11820"

    # 2. Within 30s cooldown -> no tap; OCR failure -> preserves Wave 11820.
    ocr_value["text"] = None
    res2 = await script.run(
        AutomationContext(
            serial="mock-android-01",
            get_image=lambda: _return_async(img_gem),
            tap_norm=_tap,
            prev_state=res1.state,
            now=115.0,
        )
    )
    assert taps == [(0.2, 0.7)]
    assert res2.last_action is None
    assert res2.metric_text == "Wave 11820"

    # 3. Wave 62 with adjacent HP -> Wave 62 (does not merge 775.76M).
    ocr_value["text"] = "Wave 62   775.76M"
    res3 = await script.run(
        AutomationContext(
            serial="mock-android-01",
            get_image=lambda: _return_async(_make_gem_image(with_gem=False)),
            tap_norm=_tap,
            prev_state=res2.state,
            now=140.0,
        )
    )
    assert taps == [(0.2, 0.7)]
    assert res3.metric_text == "Wave 62"

    # 4. Drawer open (no Wave label, only upgrade numbers) -> keeps previous Wave 94.
    prev_94 = {**res3.state, "metric_text": "Wave 94"}
    ocr_value["text"] = "35.98% $ 353.27K"
    res4 = await script.run(
        AutomationContext(
            serial="mock-android-01",
            get_image=lambda: _return_async(_make_gem_image(with_gem=False)),
            tap_norm=_tap,
            prev_state=prev_94,
            now=200.0,
        )
    )
    assert res4.metric_text == "Wave 94"

    # 5. Lower-shifted Gem button (no missile) after cooldown -> taps lower slot center (0.2, 0.78).
    res5 = await script.run(
        AutomationContext(
            serial="mock-android-01",
            get_image=lambda: _return_async(_make_gem_image_in_roi((0.09, 0.74, 0.31, 0.82))),
            tap_norm=_tap,
            prev_state=res4.state,
            now=240.0,
        )
    )
    assert taps == [(0.2, 0.7), (0.2, 0.78)]
    assert res5.last_action == "Gemタップ"


@pytest.mark.parametrize(
    ("raw_text", "expected"),
    [
        ("Wave 62   775.76M", "62"),
        ("Wave 11820 551.460", "11820"),
        ("wave: 94", "94"),
        ("WAVE #7", "7"),
        ("35.98% $ 353.27K", None),
        ("123456", None),
        ("Wave 1234567", None),
        (None, None),
        ("", None),
    ],
)
def test_parse_wave_label_requires_wave_prefix(raw_text: str | None, expected: str | None) -> None:
    assert parse_wave_label(raw_text) == expected


async def _return_async(value: Any) -> Any:
    return value


def test_ocr_vision_returns_none_in_mock_env_and_crops_2x(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    img = Image.new("RGB", (200, 100), (10, 20, 30))
    assert ocr_digits_from_roi(img, (0.1, 0.2, 0.5, 0.6)) is None
    prepared = crop_and_enhance_roi(img, (0.1, 0.2, 0.5, 0.6), scale=2, contrast=2.0)
    assert prepared.mode == "L"
    assert prepared.size == (160, 80)


@pytest.mark.asyncio
async def test_runner_reuses_preview_cache_and_honors_interval_and_persistence(
    tmp_path: Path,
) -> None:
    class _DummyScript(BaseAutomation):
        id = "dummy"
        name = "Dummy"
        interval_sec = 60.0

        def __init__(self) -> None:
            self.calls = 0

        async def run(self, ctx: AutomationContext) -> AutomationResult:
            self.calls += 1
            img = await ctx.get_image()
            assert img.size == (32, 32)
            return AutomationResult(
                metric_text=f"Count {self.calls}",
                last_action="tick",
                state={"calls": self.calls},
            )

    class _FakeDevice:
        def __init__(self, serial: str) -> None:
            self.serial = serial

    class _FakeFleet:
        def __init__(self) -> None:
            self.screenshot_calls = 0

        async def list_devices(self) -> list[_FakeDevice]:
            return [_FakeDevice("mock-android-01")]

        async def get_device(self, serial: str) -> _FakeDevice:
            return _FakeDevice(serial)

        async def take_screenshot(self, serial: str) -> bytes:
            self.screenshot_calls += 1
            return make_solid_png((20, 40, 60), width=32, height=32)

    class _FakeRuntime:
        def __init__(self) -> None:
            self.fleet = _FakeFleet()

    state_file = tmp_path / "automations_state.json"
    cache: OrderedDict[tuple[str, int, str], tuple[float, bytes, str, str]] = OrderedDict()
    cache[("mock-android-01", 480, "png")] = (
        time.monotonic(),
        make_solid_png((20, 40, 60), width=32, height=32),
        "image/png",
        "e",
    )

    dummy = _DummyScript()
    runtime = _FakeRuntime()
    runner = AutomationRunner(
        runtime=runtime,
        preview_cache=cache,
        preview_cache_ttl_fn=lambda: 60.0,
        is_ios_fn=lambda _dev: False,
        state_path=state_file,
        scripts=[dummy],
    )
    runner.set_enabled("mock-android-01", "dummy", True)

    assert await runner.run_due_once(now=1000.0) == 1
    assert dummy.calls == 1
    assert runtime.fleet.screenshot_calls == 0  # Reused preview_cache!
    assert runner.snapshot()["metric_by_serial"] == {"mock-android-01": "Count 1"}

    # Within interval_sec -> skipped.
    assert await runner.run_due_once(now=1030.0) == 0
    assert dummy.calls == 1

    # After interval_sec -> executed again.
    assert await runner.run_due_once(now=1061.0) == 1
    assert dummy.calls == 2

    # Persisted to state_file and restored on new runner instance.
    raw = json.loads(state_file.read_text(encoding="utf-8"))
    assert raw == {"enabled": {"mock-android-01": {"dummy": True}}}
    reloaded = AutomationRunner(
        runtime=runtime,
        preview_cache=cache,
        preview_cache_ttl_fn=lambda: 60.0,
        is_ios_fn=lambda _dev: False,
        state_path=state_file,
        scripts=[_DummyScript()],
    )
    assert reloaded.is_enabled("mock-android-01", "dummy") is True

    # Disabling clears metric_text immediately.
    runner.set_enabled("mock-android-01", "dummy", False)
    assert "mock-android-01" not in runner.snapshot()["metric_by_serial"]


def test_automations_api_auth_validation_and_toggle(
    api_client: MockApiClient, tmp_path: Path
) -> None:
    _, client, _, headers = api_client

    res_get = client.get("/api/automations")
    assert res_get.status_code == 200
    body = res_get.json()
    assert any(s["id"] == "the_tower_watch" for s in body["scripts"])

    # Missing Bearer token -> 401.
    res_unauth = client.post(
        "/api/automations/mock-android-01/the_tower_watch",
        json={"enabled": True},
    )
    assert res_unauth.status_code == 401

    # Invalid script_id -> 400.
    res_bad = client.post(
        "/api/automations/mock-android-01/bad$id",
        headers=headers,
        json={"enabled": True},
    )
    assert res_bad.status_code == 400

    # Unknown script_id -> 404.
    res_missing = client.post(
        "/api/automations/mock-android-01/nonexistent_script",
        headers=headers,
        json={"enabled": True},
    )
    assert res_missing.status_code == 404

    # Toggle ON -> 200 and persisted.
    res_on = client.post(
        "/api/automations/mock-android-01/the_tower_watch",
        headers=headers,
        json={"enabled": True},
    )
    assert res_on.status_code == 200
    assert res_on.json()["enabled"] is True
    assert (tmp_path / "automations_state.json").is_file()

    # Toggle OFF -> 200.
    res_off = client.post(
        "/api/automations/mock-android-01/the_tower_watch",
        headers=headers,
        json={"enabled": False},
    )
    assert res_off.status_code == 200
    assert res_off.json()["enabled"] is False


async def test_mcp_automation_tools_with_runner_and_none_fallback(tmp_path: Path) -> None:
    from backend.core.audit_bundle import AuditBundleGenerator
    from backend.core.drivers.mock_driver import MockFleetDriver
    from backend.core.fleet import Fleet
    from backend.core.orchestrator import FleetOrchestrator
    from backend.mcp_server import create_mcp_server

    class _DummyAutomation(BaseAutomation):
        id = "dummy_watch"
        name = "Dummy Watch"
        description = "Test automation"
        interval_sec = 30.0

        async def run(self, ctx: AutomationContext) -> AutomationResult:
            return AutomationResult(
                metric_text="OK 42",
                last_action="checked",
                state={"runs": int(ctx.prev_state.get("runs", 0)) + 1},
            )

    driver = MockFleetDriver()
    fleet = Fleet(driver)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(tmp_path / "audit")

    # Fallback when automation_runner is None
    mcp_none = create_mcp_server(
        fleet, orchestrator, bundle_gen, include_tags={"automation"}
    )
    for tool_name, args in (
        ("list_automations", {}),
        (
            "set_automation_enabled",
            {"serial": "mock-android-01", "script_id": "dummy_watch", "enabled": True},
        ),
        (
            "run_automation_once",
            {"serial": "mock-android-01", "script_id": "dummy_watch"},
        ),
    ):
        _, res = await mcp_none.call_tool(tool_name, args)
        assert res["ok"] is False
        assert "not configured" in res["error"]

    # Active AutomationRunner
    class _FakeRuntime:
        def __init__(self) -> None:
            self.fleet = fleet

    runner = AutomationRunner(
        runtime=_FakeRuntime(),
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.8,
        is_ios_fn=lambda dev: False,
        state_path=tmp_path / "mcp_automations_state.json",
        scripts=[_DummyAutomation()],
    )
    mcp_auto = create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"automation"},
        automation_runner=runner,
    )

    _, listed = await mcp_auto.call_tool("list_automations", {})
    assert listed["ok"] is True
    assert listed["scripts"][0]["id"] == "dummy_watch"

    _, enabled_res = await mcp_auto.call_tool(
        "set_automation_enabled",
        {"serial": "mock-android-01", "script_id": "dummy_watch", "enabled": True},
    )
    assert enabled_res["ok"] is True
    assert enabled_res["state"]["enabled"] is True

    _, run_res = await mcp_auto.call_tool(
        "run_automation_once",
        {"serial": "mock-android-01", "script_id": "dummy_watch"},
    )
    assert run_res["ok"] is True
    assert run_res["state"]["metric_text"] == "OK 42"
    assert run_res["state"]["last_action"] == "checked"

    # Unknown script_id returns ok=False instead of raising
    _, bad_set = await mcp_auto.call_tool(
        "set_automation_enabled",
        {"serial": "mock-android-01", "script_id": "unknown_script", "enabled": True},
    )
    assert bad_set["ok"] is False
    assert "Unknown automation script" in bad_set["error"]

    _, bad_run = await mcp_auto.call_tool(
        "run_automation_once",
        {"serial": "mock-android-01", "script_id": "unknown_script"},
    )
    assert bad_run["ok"] is False
    assert "unknown_script" in bad_run["error"]


def test_mcp_main_injects_passive_automation_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.mcp_server as mcp_server_module
    from backend.core.runtime import create_fleet_runtime

    captured: dict[str, Any] = {}

    def _fake_runtime(driver_mode: str | None = None) -> Any:
        return create_fleet_runtime(driver_mode="mock", output_dir=tmp_path)

    def _fake_create_mcp_server(
        fleet: Any,
        orchestrator: Any,
        bundle_gen: Any,
        *,
        include_tags: set[str] | None = None,
        host: str = "127.0.0.1",
        port: int = 8802,
        automation_runner: Any | None = None,
    ) -> Any:
        captured["runner"] = automation_runner
        captured["host"] = host
        captured["port"] = port

        class _DummyServer:
            def run(self, transport: str = "stdio") -> None:
                captured["transport"] = transport

        return _DummyServer()

    monkeypatch.setattr(mcp_server_module, "create_fleet_runtime", _fake_runtime)
    monkeypatch.setattr(mcp_server_module, "create_mcp_server", _fake_create_mcp_server)

    mcp_server_module.main(["--driver", "mock", "--transport", "stdio"])

    runner = captured["runner"]
    assert isinstance(runner, AutomationRunner)
    assert runner._task is None
    assert runner._state_path == tmp_path / "automations_state.json"
    assert captured["transport"] == "stdio"


@pytest.mark.asyncio
async def test_crashing_automation_sanitizes_events_and_run_automation_once_returns_failure(
    tmp_path: Path,
) -> None:
    from backend.core.audit_bundle import AuditBundleGenerator
    from backend.core.drivers.mock_driver import MockFleetDriver
    from backend.core.errors import ErrorCode
    from backend.core.fleet import Fleet
    from backend.core.orchestrator import FleetOrchestrator
    from backend.mcp_server import create_mcp_server

    raw_serial = "R5CW12345AB"
    secret_path = "/Users/devuser/.devicelab/automation_secret.key"

    class _CrashingValueAutomation(BaseAutomation):
        id = "crash_val"
        name = "Crash Value"
        description = "Raises ValueError with secrets"
        interval_sec = 30.0

        async def run(self, ctx: AutomationContext) -> AutomationResult:
            raise ValueError(
                f"Bad token Bearer auto_secret_42 at {secret_path} for {raw_serial}"
            )

    class _CrashingRuntimeAutomation(BaseAutomation):
        id = "crash_rt"
        name = "Crash Runtime"
        description = "Raises RuntimeError with secrets"
        interval_sec = 30.0

        async def run(self, ctx: AutomationContext) -> AutomationResult:
            raise RuntimeError(f"Internal crash at {secret_path} Bearer hidden_tok_99")

    driver = MockFleetDriver()
    fleet = Fleet(driver)
    orchestrator = FleetOrchestrator(fleet)
    bundle_gen = AuditBundleGenerator(tmp_path / "audit")

    class _FakeRuntime:
        def __init__(self) -> None:
            self.fleet = fleet

    runner = AutomationRunner(
        runtime=_FakeRuntime(),
        preview_cache=OrderedDict(),
        preview_cache_ttl_fn=lambda: 0.8,
        is_ios_fn=lambda dev: False,
        state_path=tmp_path / "crash_automations_state.json",
        scripts=[_CrashingValueAutomation(), _CrashingRuntimeAutomation()],
    )
    mcp_auto = create_mcp_server(
        fleet,
        orchestrator,
        bundle_gen,
        include_tags={"automation"},
        automation_runner=runner,
    )

    _, val_res = await mcp_auto.call_tool(
        "run_automation_once",
        {"serial": "mock-android-01", "script_id": "crash_val"},
    )
    assert val_res["ok"] is False
    assert val_res["error_code"] == ErrorCode.DRIVER_ACTION_FAILED
    assert val_res["retryable"] is True
    assert val_res["recovery_hint"].strip()
    assert val_res["state"]["last_error"] == val_res["error"]
    for leaked in ("/Users/devuser", "auto_secret_42", raw_serial):
        assert leaked not in json.dumps(val_res)

    _, rt_res = await mcp_auto.call_tool(
        "run_automation_once",
        {"serial": "mock-android-01", "script_id": "crash_rt"},
    )
    assert rt_res["ok"] is False
    assert rt_res["error_code"] == ErrorCode.DRIVER_ACTION_FAILED
    assert rt_res["error"] == "RuntimeError"
    assert rt_res["state"]["last_error"] == "RuntimeError"
    assert "/Users/devuser" not in json.dumps(rt_res)
    assert "hidden_tok_99" not in json.dumps(rt_res)

    _, polled = await mcp_auto.call_tool(
        "poll_automation_events",
        {"serial": "mock-android-01", "limit": 10},
    )
    assert polled["ok"] is True
    summaries = [ev["summary"] for ev in polled["events"] if ev["event_type"] == "error"]
    assert len(summaries) == 2
    assert "RuntimeError" in summaries
    dumped_events = json.dumps(polled)
    for leaked in ("/Users/devuser", "auto_secret_42", "hidden_tok_99", raw_serial):
        assert leaked not in dumped_events

