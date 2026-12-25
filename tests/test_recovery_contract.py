"""Unit tests for the shared structured recovery contract across Fleet, drivers, and MCP."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from backend.automations.ocr_vision import OcrBox
from backend.core.drivers.base import is_black_screen
from backend.core.drivers.ios_webkit import IosWebKitDriver, get_ios_screenshot_concurrency
from backend.core.errors import (
    DEFAULT_CANDIDATE_LIMIT,
    DeviceLabDriverError,
    DeviceLabDriverTimeoutError,
    ErrorCode,
    build_error_payload,
    default_recovery_hint,
    default_retryable,
    normalize_mcp_result,
    recovery_fields,
    recovery_from_exception,
)
from backend.core.models import UiNode
from backend.mcp_server import TOOL_TAGS, create_mcp_server
from tests.helpers import black_png_bytes, make_mcp_stack, make_solid_png


def _assert_recovery_contract(
    payload: dict[str, Any],
    *,
    expected_code: str | None = None,
    expected_retryable: bool | None = None,
) -> None:
    assert isinstance(payload.get("error_code"), str) and payload["error_code"].strip()
    assert isinstance(payload.get("retryable"), bool)
    assert isinstance(payload.get("recovery_hint"), str) and payload["recovery_hint"].strip()
    if expected_code is not None:
        assert payload["error_code"] == expected_code
    if expected_retryable is not None:
        assert payload["retryable"] is expected_retryable


def test_all_canonical_error_codes_have_defaults() -> None:
    for code in ErrorCode:
        fields = recovery_fields(code)
        _assert_recovery_contract(
            fields,
            expected_code=str(code),
            expected_retryable=default_retryable(code),
        )
        assert fields["recovery_hint"] == default_recovery_hint(code)

    err = build_error_payload("bad input", ErrorCode.INVALID_ARGUMENT, extra={"field": "x"})
    assert err["ok"] is False
    assert err["error"] == "bad input"
    assert err["field"] == "x"
    _assert_recovery_contract(
        err, expected_code=ErrorCode.INVALID_ARGUMENT, expected_retryable=False
    )


def test_normalize_mcp_result_fallback_fills_missing_fields() -> None:
    assert normalize_mcp_result({"ok": True, "value": 1}) == {"ok": True, "value": 1}

    raw_fail = {"ok": False, "status": "not_found", "error": "missing"}
    normalized = normalize_mcp_result(raw_fail, tool_name="tap_element")
    _assert_recovery_contract(
        normalized, expected_code=ErrorCode.ELEMENT_NOT_FOUND, expected_retryable=True
    )
    assert normalized["status"] == "not_found"
    assert normalized["ok"] is False

    # Existing structured fields are preserved.
    custom = {
        "ok": False,
        "error": "custom",
        "error_code": "custom_code",
        "retryable": False,
        "recovery_hint": "Do custom step.",
    }
    assert normalize_mcp_result(custom) == custom


def test_is_black_screen_empty_bytes_is_not_flag_secure() -> None:
    assert is_black_screen(b"") is False
    assert is_black_screen(black_png_bytes(32, 32)) is True
    assert is_black_screen(make_solid_png((40, 120, 200), width=32, height=32)) is False


@pytest.mark.asyncio
async def test_ios_driver_take_screenshot_raises_structured_errors_and_keeps_semaphore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DEVICELAB_IOS_SCREENSHOT_CONCURRENCY", raising=False)
    assert get_ios_screenshot_concurrency() == 2
    driver = IosWebKitDriver()

    def _raise_timeout(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd=["pymobiledevice3"], timeout=15.0)

    monkeypatch.setattr("backend.core.drivers.ios_webkit.subprocess.run", _raise_timeout)
    with pytest.raises(DeviceLabDriverTimeoutError) as exc_to:
        await driver.take_screenshot("mock-ios-01")
    assert isinstance(exc_to.value, TimeoutError)
    assert exc_to.value.error_code == ErrorCode.DRIVER_SCREENSHOT_FAILED  # type: ignore[attr-defined]
    assert exc_to.value.retryable is True  # type: ignore[attr-defined]
    assert exc_to.value.recovery_hint  # type: ignore[attr-defined]

    def _fail_rc(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"dvt channel closed")

    monkeypatch.setattr("backend.core.drivers.ios_webkit.subprocess.run", _fail_rc)
    with pytest.raises(
        DeviceLabDriverError, match=r"iOS screenshot capture failed \(rc=1\)"
    ) as exc_rc:
        await driver.take_screenshot("mock-ios-01")
    assert "dvt channel closed" not in str(exc_rc.value)
    assert isinstance(exc_rc.value, RuntimeError)
    assert exc_rc.value.error_code == ErrorCode.DRIVER_SCREENSHOT_FAILED  # type: ignore[attr-defined]
    assert exc_rc.value.retryable is True  # type: ignore[attr-defined]

    def _empty_file(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        Path(cmd[-1]).write_bytes(b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr("backend.core.drivers.ios_webkit.subprocess.run", _empty_file)
    with pytest.raises(DeviceLabDriverError, match="empty output") as exc_empty:
        await driver.take_screenshot("mock-ios-01")
    assert exc_empty.value.error_code == ErrorCode.DRIVER_SCREENSHOT_FAILED  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_ios_driver_get_ui_tree_distinguishes_wda_outage_from_unconfigured() -> None:
    class _EmptyRegistry:
        def get_client(self, _serial: str) -> Any:
            return None

    unconfigured = IosWebKitDriver(wda_client=None, wda_registry=_EmptyRegistry())  # type: ignore[arg-type]
    assert await unconfigured.get_ui_tree("mock-ios-01") == []

    class _FailingWda:
        async def get_source(self) -> str:
            raise ConnectionError("WDA connection refused")

    failing_driver = IosWebKitDriver(wda_client=_FailingWda())  # type: ignore[arg-type]
    with pytest.raises(DeviceLabDriverError, match="WDA get_source failed") as exc_wda:
        await failing_driver.get_ui_tree("mock-ios-01")
    assert exc_wda.value.error_code == ErrorCode.DRIVER_WDA_UNAVAILABLE  # type: ignore[attr-defined]
    assert exc_wda.value.retryable is True  # type: ignore[attr-defined]
    assert exc_wda.value.recovery_hint  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_near_text_and_tap_element_return_bounded_ui_candidates_without_extra_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _mcp = make_mcp_stack(tmp_path)

    # Missing selector -> invalid_argument
    bad_sel = await fleet.tap_element("mock-android-01")
    assert bad_sel["ok"] is False
    _assert_recovery_contract(
        bad_sel, expected_code=ErrorCode.INVALID_ARGUMENT, expected_retryable=False
    )

    # Build 20 visible nodes and verify get_ui_tree is called exactly once per lookup
    many_nodes = [
        UiNode(
            ref=f"n{i}",
            **{"class": "android.widget.Button"},
            text=f"Item {i}",
            desc=f"Desc {i}",
            resource_id=f"id/item_{i}",
            bounds=f"[0,{i * 40}][200,{(i + 1) * 40}]",
            clickable=True,
            editable=False,
        )
        for i in range(20)
    ]
    tree_calls = 0

    async def _fake_tree(_serial: str, xpath: str | None = None) -> list[UiNode]:
        nonlocal tree_calls
        tree_calls += 1
        return many_nodes

    monkeypatch.setattr(driver, "get_ui_tree", _fake_tree)

    # Missing anchor
    anchor_miss = await fleet.tap_element(
        "mock-android-01", text="Item 1", near_text="NonexistentAnchor"
    )
    assert tree_calls == 1
    assert anchor_miss["ok"] is False
    assert anchor_miss["status"] == "not_found"
    _assert_recovery_contract(
        anchor_miss, expected_code=ErrorCode.ANCHOR_NOT_FOUND, expected_retryable=True
    )
    assert anchor_miss["candidate_count"] == 20
    assert len(anchor_miss["visible_candidates"]) == DEFAULT_CANDIDATE_LIMIT
    assert anchor_miss["visible_candidates"][0]["text"] == "Item 0"

    # Existing anchor, missing target selector
    selector_miss = await fleet.tap_element(
        "mock-android-01", text="MissingButton", near_text="Item 1"
    )
    assert tree_calls == 2
    assert selector_miss["ok"] is False
    assert selector_miss["status"] == "not_found"
    _assert_recovery_contract(
        selector_miss, expected_code=ErrorCode.ELEMENT_NOT_FOUND, expected_retryable=True
    )
    assert selector_miss["candidate_count"] == 20
    assert len(selector_miss["visible_candidates"]) == DEFAULT_CANDIDATE_LIMIT


@pytest.mark.asyncio
async def test_tap_ocr_text_returns_bounded_ocr_candidates_without_extra_ocr_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _driver, fleet, _mcp = make_mcp_stack(tmp_path)
    many_boxes = [
        OcrBox(
            id=i,
            text=f"OCR Label {i}",
            confidence=0.95,
            bbox_norm=(0.1, round(i * 0.04, 3), 0.4, round(i * 0.04 + 0.03, 3)),
        )
        for i in range(18)
    ]
    ocr_calls = 0

    def _fake_ocr(_img: Any, *, min_confidence: float = 0.3) -> list[OcrBox]:
        nonlocal ocr_calls
        ocr_calls += 1
        return many_boxes

    monkeypatch.setattr("backend.core.fleet.ocr_boxes_from_image", _fake_ocr)

    miss = await fleet.tap_ocr_text(
        "mock-android-01", "DoesNotExist", hitl_on_not_found=False
    )
    assert ocr_calls == 1
    assert miss["ok"] is False
    _assert_recovery_contract(
        miss, expected_code=ErrorCode.OCR_TARGET_NOT_FOUND, expected_retryable=True
    )
    assert miss["candidate_count"] == 18
    assert len(miss["visible_candidates"]) == DEFAULT_CANDIDATE_LIMIT
    assert miss["visible_candidates"][0]["text"] == "OCR Label 0"


@pytest.mark.asyncio
async def test_wait_and_list_apps_recovery_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, fleet, _mcp = make_mcp_stack(tmp_path)

    # wait_for_element timeout
    timeout_res = await fleet.wait_for_element(
        "mock-android-01", text="NeverAppears", timeout_sec=0.1, poll_interval_sec=0.05
    )
    assert timeout_res["ok"] is False
    assert timeout_res["found"] is False
    assert timeout_res["timed_out"] is True
    _assert_recovery_contract(
        timeout_res, expected_code=ErrorCode.WAIT_TIMEOUT, expected_retryable=True
    )
    assert isinstance(timeout_res["visible_candidates"], list)
    assert isinstance(timeout_res["candidate_count"], int)

    # wait_for_screen_settled timeout (returns ok=False with uniform settle fields)
    frame_idx = 0

    async def _changing_shot(_serial: str) -> bytes:
        nonlocal frame_idx
        frame_idx += 1
        c = 40 if frame_idx % 2 == 0 else 200
        return make_solid_png((c, c, c), width=32, height=32)

    monkeypatch.setattr(driver, "take_screenshot", _changing_shot)
    settle_timeout = await fleet.wait_for_screen_settled(
        "mock-android-01", timeout_sec=0.1, poll_interval_sec=0.05, diff_threshold=0.001
    )
    assert settle_timeout["ok"] is False
    assert settle_timeout["serial"] == "mock-android-01"
    assert settle_timeout["settled"] is False
    assert settle_timeout["timed_out"] is True
    assert settle_timeout["flag_secure"] is False
    assert settle_timeout["diff_ratio"] == settle_timeout["last_diff_ratio"]
    assert settle_timeout["stable_frames"] == 0
    _assert_recovery_contract(
        settle_timeout,
        expected_code=ErrorCode.SCREEN_SETTLE_TIMEOUT,
        expected_retryable=True,
    )

    # wait_for_screen_settled FLAG_SECURE
    async def _black_shot(_serial: str) -> bytes:
        return black_png_bytes(32, 32)

    monkeypatch.setattr(driver, "take_screenshot", _black_shot)
    flag_res = await fleet.wait_for_screen_settled(
        "mock-android-01", timeout_sec=0.2, poll_interval_sec=0.05
    )
    assert flag_res["ok"] is False
    assert flag_res["flag_secure"] is True
    _assert_recovery_contract(
        flag_res, expected_code=ErrorCode.FLAG_SECURE_BLOCKED, expected_retryable=False
    )

    # list_apps unsupported on iOS
    ios_apps = await fleet.list_apps("mock-ios-01")
    assert ios_apps["supported"] is False
    assert "known_system_apps" in ios_apps
    _assert_recovery_contract(
        ios_apps, expected_code=ErrorCode.UNSUPPORTED_OPERATION, expected_retryable=False
    )


@pytest.mark.asyncio
async def test_batch_actions_and_run_native_workflow_align_step_indices(
    tmp_path: Path,
) -> None:
    _driver, fleet, _mcp = make_mcp_stack(tmp_path)

    batch_res = await fleet.batch_actions(
        "mock-android-01",
        [
            {"action": "wait", "seconds": 0.01},
            {"action": "tap", "text": "NonexistentTarget"},
            {"action": "wait", "seconds": 0.01},
        ],
        return_ui_tree=False,
    )
    assert batch_res["status"] == "failed"
    assert batch_res["ok"] is False
    assert batch_res["failed_step"] == 2
    assert batch_res["failed_step_number"] == 2
    assert batch_res["failed_step_index"] == 1
    assert batch_res["remaining_steps"] == 1
    _assert_recovery_contract(
        batch_res, expected_code=ErrorCode.ELEMENT_NOT_FOUND, expected_retryable=True
    )

    wf_res = await fleet.run_native_workflow(
        "mock-android-01",
        [
            {"action": "open_app", "package": "com.devicelab.app"},
            {"action": "tap_element", "text": "NonexistentTarget"},
            {"action": "keyevent", "key": "HOME"},
        ],
        hitl_on_failure=False,
    )
    assert wf_res["status"] == "failed"
    assert wf_res["ok"] is False
    assert wf_res["failed_step_index"] == 1
    assert wf_res["failed_step_number"] == 2
    assert wf_res["remaining_steps"] == 1
    _assert_recovery_contract(
        wf_res, expected_code=ErrorCode.ELEMENT_NOT_FOUND, expected_retryable=True
    )


@pytest.mark.asyncio
async def test_security_and_validation_exceptions_preserve_types_and_attach_recovery_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _driver, fleet, _mcp = make_mcp_stack(tmp_path)

    monkeypatch.delenv("DEVICELAB_ALLOW_WRITE", raising=False)
    with pytest.raises(PermissionError, match="DEVICELAB_ALLOW_WRITE") as exc_perm:
        await fleet.hardware_vbus_cycle("mock-android-01", delay_sec=3)
    rec_perm = recovery_from_exception(exc_perm.value)
    _assert_recovery_contract(
        rec_perm, expected_code=ErrorCode.PERMISSION_DENIED, expected_retryable=False
    )

    with pytest.raises(ValueError, match="package_or_bundle_id") as exc_val:
        await fleet.open_app("mock-android-01", "com.app; rm -rf /")
    rec_val = recovery_from_exception(exc_val.value)
    _assert_recovery_contract(
        rec_val, expected_code=ErrorCode.INVALID_ARGUMENT, expected_retryable=False
    )


@pytest.mark.asyncio
async def test_mcp_six_automation_handlers_return_structured_recovery_fields(
    tmp_path: Path,
) -> None:
    assert len(TOOL_TAGS) == 32
    _driver, fleet, _mcp = make_mcp_stack(tmp_path)
    from backend.core.audit_bundle import AuditBundleGenerator
    from backend.core.orchestrator import FleetOrchestrator

    mcp_no_runner = create_mcp_server(
        fleet,
        FleetOrchestrator(fleet),
        AuditBundleGenerator(tmp_path),
        automation_runner=None,
    )

    for tool_name, args in (
        ("list_automations", {}),
        (
            "set_automation_enabled",
            {"serial": "mock-android-01", "script_id": "demo", "enabled": True},
        ),
        ("run_automation_once", {"serial": "mock-android-01", "script_id": "demo"}),
        (
            "arm_watcher",
            {
                "serials": ["mock-android-01"],
                "trigger": {"type": "ocr_match", "contains_any": ["OTP"]},
            },
        ),
        ("disarm_watcher", {"watcher_id": "w1"}),
        ("poll_automation_events", {}),
    ):
        _, payload = await mcp_no_runner.call_tool(tool_name, args)
        assert payload["ok"] is False
        _assert_recovery_contract(
            payload,
            expected_code=ErrorCode.AUTOMATION_NOT_CONFIGURED,
            expected_retryable=False,
        )

    class _ErrorRunner:
        def snapshot(self) -> dict[str, Any]:
            return {"scripts": []}

        def set_enabled(self, _serial: str, _script_id: str, _enabled: bool) -> dict[str, Any]:
            raise KeyError("unknown script")

        async def run_script_for_device(self, _serial: str, _script_id: str) -> dict[str, Any]:
            raise ValueError("invalid script")

        def arm_watcher(self, **_kwargs: Any) -> dict[str, Any]:
            raise ValueError("bad trigger")

        def disarm_watcher(self, **_kwargs: Any) -> dict[str, Any]:
            raise ValueError("watcher_id or serial required")

        async def poll_events(self, **_kwargs: Any) -> dict[str, Any]:
            raise ValueError("bad filter")

    mcp_err_runner = create_mcp_server(
        fleet,
        FleetOrchestrator(fleet),
        AuditBundleGenerator(tmp_path),
        automation_runner=_ErrorRunner(),
    )
    for tool_name, args in (
        (
            "set_automation_enabled",
            {"serial": "mock-android-01", "script_id": "bad", "enabled": True},
        ),
        ("run_automation_once", {"serial": "mock-android-01", "script_id": "bad"}),
        (
            "arm_watcher",
            {
                "serials": ["mock-android-01"],
                "trigger": {"type": "ocr_match", "contains_any": ["OTP"]},
            },
        ),
        ("disarm_watcher", {"watcher_id": "w1"}),
        ("poll_automation_events", {}),
    ):
        _, payload = await mcp_err_runner.call_tool(tool_name, args)
        assert payload["ok"] is False
        _assert_recovery_contract(
            payload, expected_code=ErrorCode.INVALID_ARGUMENT, expected_retryable=False
        )


@pytest.mark.asyncio
async def test_shared_error_formatters_and_uhubctl_power_driver_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    from backend.core.drivers.uhubctl_power import UhubctlPowerDriver
    from backend.core.errors import (
        format_returncode_error,
        format_safe_exception,
        format_subprocess_error,
    )

    secret_path = "/Users/tester/bin/uhubctl"
    serial = "mock-power-serial-01"

    # 1. Shared formatters
    assert (
        format_subprocess_error(subprocess.TimeoutExpired(cmd=[secret_path], timeout=12.0))
        == "TimeoutExpired (12.0s)"
    )
    assert (
        format_subprocess_error(FileNotFoundError(2, "missing", secret_path))
        == "FileNotFoundError (errno=2)"
    )
    assert format_returncode_error("uhubctl", 3) == "uhubctl failed (rc=3)"
    assert format_safe_exception(ValueError("")) == "ValueError"
    assert (
        format_safe_exception(PermissionError(f"Denied {secret_path}"))
        == "Denied [redacted-path]"
    )
    assert (
        format_safe_exception(sqlite3.OperationalError(f"db {secret_path}"))
        == "OperationalError"
    )
    assert format_safe_exception(RuntimeError(f"raw {secret_path}")) == "RuntimeError"
    assert (
        format_safe_exception(
            DeviceLabDriverError(
                "screencap failed (rc=1)", error_code=ErrorCode.DRIVER_SCREENSHOT_FAILED
            )
        )
        == "screencap failed (rc=1)"
    )

    # 2. UhubctlPowerDriver: write gate, KeyError without serial, timeout/OSError/non-zero rc
    power = UhubctlPowerDriver(port_map={serial: ("1-1", "2")})
    monkeypatch.delenv("DEVICELAB_ALLOW_WRITE", raising=False)
    with pytest.raises(PermissionError, match="DEVICELAB_ALLOW_WRITE=1"):
        await power.vbus_cycle(serial, delay_sec=3)
    with pytest.raises(PermissionError, match="DEVICELAB_ALLOW_WRITE=1"):
        await power.set_charge_limit(serial, enabled=True)

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    with pytest.raises(KeyError) as exc_key:
        await power.vbus_cycle("missing-serial-99", delay_sec=3)
    assert "missing-serial-99" not in str(exc_key.value)
    assert recovery_from_exception(exc_key.value)["error_code"] == ErrorCode.DEVICE_NOT_FOUND

    seen_shell: list[bool] = []

    def _timeout_run(*_a: Any, **kw: Any) -> Any:
        seen_shell.append(bool(kw.get("shell")))
        raise subprocess.TimeoutExpired(cmd=[secret_path, "-l", "1-1"], timeout=18)

    monkeypatch.setattr("backend.core.drivers.uhubctl_power.subprocess.run", _timeout_run)
    for res in (
        await power.vbus_cycle(serial, delay_sec=3),
        await power.set_charge_limit(serial, enabled=True),
    ):
        assert res["ok"] is False
        assert res["status"] == "error"
        assert res["error"] == "TimeoutExpired (18s)"
        assert "stdout" not in res
        assert "stderr" not in res
        assert secret_path not in res["error"]
        _assert_recovery_contract(
            res, expected_code=ErrorCode.DRIVER_ACTION_FAILED, expected_retryable=True
        )
    assert seen_shell == [False, False]

    def _missing_bin(*_a: Any, **_kw: Any) -> Any:
        raise FileNotFoundError(2, f"No such file: {secret_path}", secret_path)

    monkeypatch.setattr("backend.core.drivers.uhubctl_power.subprocess.run", _missing_bin)
    for res in (
        await power.vbus_cycle(serial, delay_sec=3),
        await power.set_charge_limit(serial, enabled=False),
    ):
        assert res["ok"] is False
        assert res["status"] == "error"
        assert res["error"] == "FileNotFoundError (errno=2)"
        assert "stdout" not in res
        assert "stderr" not in res
        _assert_recovery_contract(
            res, expected_code=ErrorCode.DRIVER_ACTION_FAILED, expected_retryable=True
        )

    def _nonzero_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout=f"raw stdout {secret_path}",
            stderr=f"raw stderr {serial} secret-hub-err",
        )

    monkeypatch.setattr("backend.core.drivers.uhubctl_power.subprocess.run", _nonzero_run)
    for res in (
        await power.vbus_cycle(serial, delay_sec=3),
        await power.set_charge_limit(serial, enabled=True),
    ):
        assert res["ok"] is False
        assert res["status"] == "error"
        assert res["returncode"] == 1
        assert res["error"] == "uhubctl failed (rc=1)"
        assert "stdout" not in res
        assert "stderr" not in res
        assert "secret-hub-err" not in str(res)
        _assert_recovery_contract(
            res, expected_code=ErrorCode.DRIVER_ACTION_FAILED, expected_retryable=True
        )

    def _ok_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="Current status", stderr="")

    monkeypatch.setattr("backend.core.drivers.uhubctl_power.subprocess.run", _ok_run)
    ok_cycle = await power.vbus_cycle(serial, delay_sec=3)
    assert ok_cycle["ok"] is True
    assert ok_cycle["status"] == "ok"
    assert "stdout" not in ok_cycle
    assert "stderr" not in ok_cycle

    ok_charge = await power.set_charge_limit(serial, enabled=True)
    assert ok_charge["ok"] is True
    assert ok_charge["status"] == "ok"
    assert "stdout" not in ok_charge
    assert "stderr" not in ok_charge


def test_unified_sensitive_text_redaction_in_core_error_helpers() -> None:
    from backend.core.errors import (
        DeviceNotFoundError,
        format_safe_exception,
        normalize_mcp_result,
        sanitize_error_message,
    )

    sample_jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    ios_udid = "00008130-001234567890001E"
    legacy_udid = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    android_serial = "R5CW12345AB"
    hex_serial = "9a8b7c6d5e4f"
    raw_msg = (
        f"Failed /Users/tester/secret.pem C:\\Users\\tester\\cfg.json file:///etc/passwd "
        f"Authorization: Bearer topsecret_tok_99 jwt={sample_jwt} "
        "https://alice:hunter2@api.example.com/v1"
        "?api_key=sk_live_1&token=t1&secret=s1&password=p1 "
        f"ios={ios_udid} legacy={legacy_udid} adb={android_serial} hex={hex_serial} "
        f"mock-android-01 http://localhost:3000/checkout"
    )

    for out in (
        sanitize_error_message(raw_msg),
        sanitize_error_message(ValueError(raw_msg)),
        format_safe_exception(ValueError(raw_msg)),
        format_safe_exception(PermissionError(raw_msg)),
        format_safe_exception(KeyError(raw_msg)),
        format_safe_exception(
            DeviceLabDriverError(raw_msg, error_code=ErrorCode.DRIVER_ACTION_FAILED)
        ),
    ):
        for leaked in (
            "/Users/tester",
            "C:\\Users\\tester",
            "file:///etc/passwd",
            "topsecret_tok_99",
            sample_jwt,
            "alice:hunter2",
            "sk_live_1",
            "token=t1",
            "secret=s1",
            "password=p1",
            ios_udid,
            legacy_udid,
            android_serial,
            hex_serial,
        ):
            assert leaked not in out
        assert "mock-android-01" in out
        assert "http://localhost:3000/checkout" in out

    # DeviceNotFoundError omits raw serials from message while preserving device_candidates.
    dnf = DeviceNotFoundError(
        ios_udid,
        device_candidates=[{"serial": "mock-ios-01", "name": "Mock iPhone", "platform": "ios"}],
    )
    assert ios_udid not in str(dnf)
    assert "device" in str(dnf).lower()
    assert recovery_from_exception(dnf)["error_code"] == ErrorCode.DEVICE_NOT_FOUND
    assert dnf.device_candidates[0]["serial"] == "mock-ios-01"

    dnf_custom = DeviceNotFoundError(
        android_serial,
        message=f"Device {android_serial} missing at /Users/tester/dev.sock",
    )
    assert android_serial not in str(dnf_custom)
    assert "/Users/tester" not in str(dnf_custom)

    # normalize_mcp_result sanitizes failure dicts + nested batch results, leaving success intact.
    success_payload = {
        "ok": True,
        "bundle_path": "/Users/tester/audit_output/bundle_01",
    }
    assert normalize_mcp_result(success_payload, tool_name="export_audit_bundle") == success_payload

    batch_failure = {
        "ok": False,
        "status": "failed",
        "failed_step": 1,
        "error": f"Step failed at /Users/tester/bin with Bearer secret_xyz on {android_serial}",
        "reason": f"WDA https://user:pass@127.0.0.1:8100/?token=tok99 failed for {ios_udid}",
        "results": [
            {
                "step": 1,
                "action": "tap_element",
                "result": {
                    "ok": False,
                    "error": f"Crash at /Users/tester/app jwt={sample_jwt}",
                    "reason": f"Disconnected {android_serial}",
                },
            }
        ],
    }
    normalized = normalize_mcp_result(batch_failure, tool_name="batch_actions")
    _assert_recovery_contract(normalized, expected_code=ErrorCode.BATCH_STEP_FAILED)
    serialized = str(normalized)
    for leaked in (
        "/Users/tester",
        "secret_xyz",
        "user:pass",
        "tok99",
        sample_jwt,
        android_serial,
        ios_udid,
    ):
        assert leaked not in serialized


async def test_driver_keyerrors_omit_raw_serials_and_ios_set_soft_keyboard_sanitizes_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.drivers.android_adb import AndroidAdbDriver
    from backend.core.drivers.composite import CompositeDeviceDriver
    from backend.core.drivers.ios_webkit import IosWebKitDriver
    from backend.core.drivers.mock_driver import MockFleetDriver

    raw_android = "R5CW12345AB"
    raw_ios = "00008130-001234567890001E"

    # MockFleetDriver
    mock_driver = MockFleetDriver()
    with pytest.raises(KeyError) as exc_mock:
        await mock_driver.get_device(raw_android)
    assert raw_android not in str(exc_mock.value)
    assert recovery_from_exception(exc_mock.value)["error_code"] == ErrorCode.DEVICE_NOT_FOUND

    # CompositeDeviceDriver
    composite = CompositeDeviceDriver([mock_driver])
    with pytest.raises(KeyError) as exc_comp:
        await composite.get_device(raw_android)
    assert raw_android not in str(exc_comp.value)
    assert recovery_from_exception(exc_comp.value)["error_code"] == ErrorCode.DEVICE_NOT_FOUND

    # AndroidAdbDriver (get_device, _read_screen_size, _read_display_size)
    adb_driver = AndroidAdbDriver(adb_bin="adb")
    monkeypatch.setattr(adb_driver, "_list_adb_devices", lambda: [])
    with pytest.raises(KeyError) as exc_adb_get:
        await adb_driver.get_device(raw_android)
    assert raw_android not in str(exc_adb_get.value)
    assert recovery_from_exception(exc_adb_get.value)["error_code"] == ErrorCode.DEVICE_NOT_FOUND

    async def _fail_adb(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["adb"], returncode=1, stdout="", stderr="err")

    monkeypatch.setattr(adb_driver, "_adb", _fail_adb)
    for coro in (
        adb_driver._read_screen_size(raw_android),
        adb_driver._read_display_size(raw_android),
    ):
        with pytest.raises(KeyError) as exc_adb_size:
            await coro
        assert raw_android not in str(exc_adb_size.value)
        assert (
            recovery_from_exception(exc_adb_size.value)["error_code"]
            == ErrorCode.DEVICE_NOT_FOUND
        )

    # IosWebKitDriver.get_device
    ios_driver = IosWebKitDriver()

    async def _empty_ios() -> list[Any]:
        return []

    monkeypatch.setattr(ios_driver, "list_devices", _empty_ios)
    with pytest.raises(KeyError) as exc_ios:
        await ios_driver.get_device(raw_ios)
    assert raw_ios not in str(exc_ios.value)
    assert recovery_from_exception(exc_ios.value)["error_code"] == ErrorCode.DEVICE_NOT_FOUND

    # IosWebKitDriver.set_soft_keyboard sanitizes raw WDA extra["error"]
    class _LeakyWda:
        async def dismiss_keyboard(self) -> dict[str, Any]:
            return {
                "ok": False,
                "dismissed": False,
                "already_hidden": False,
                "soft_keyboard_visible": True,
                "error": (
                    f"WDA /Users/tester/wda.log Bearer wda_secret_123 "
                    f"failed for {raw_ios}"
                ),
            }

    ios_kbd = IosWebKitDriver(wda_client=_LeakyWda())
    res = await ios_kbd.set_soft_keyboard(raw_ios, visible=False)
    assert res["ok"] is False
    assert "/Users/tester" not in res["error"]
    assert "wda_secret_123" not in res["error"]
    assert raw_ios not in res["error"]


def test_recovery_from_exception_classifies_wda_unavailable_errors() -> None:
    from backend.wda_proxy import WdaDeviceNotConfiguredError, WdaUnavailableError

    for exc in (
        WdaUnavailableError("WDA down"),
        WdaDeviceNotConfiguredError("UDID missing from WDA map"),
    ):
        fields = recovery_from_exception(exc)
        _assert_recovery_contract(
            fields,
            expected_code=ErrorCode.DRIVER_WDA_UNAVAILABLE,
            expected_retryable=True,
        )


@pytest.mark.asyncio
async def test_android_input_methods_fail_loud_on_adb_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.drivers.android_adb import AndroidAdbDriver

    driver = AndroidAdbDriver(adb_bin="adb")
    serial = "mock-android-01"
    secret_stderr = "adb: /Users/tester/secret.sock device offline secret-token-xyz"

    async def _screen_size(_serial: str) -> tuple[int, int]:
        return (1080, 2400)

    async def _fg_pkg(_serial: str, **_kw: Any) -> str | None:
        return "com.android.chrome"

    monkeypatch.setattr(driver, "_read_screen_size", _screen_size)
    monkeypatch.setattr(driver, "_read_foreground_package", _fg_pkg)

    async def _fail_rc(
        _clean: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr=secret_stderr)

    monkeypatch.setattr(driver, "_adb", _fail_rc)

    for coro in (
        driver.tap_coordinates(serial, 50.0, 50.0),
        driver.swipe(serial, 50.0, 70.0, 50.0, 30.0),
        driver.keyevent(serial, "KEYCODE_BACK"),
        driver.keyevent(serial, "KEYCODE_F5"),
        driver.set_scroll(serial, 50),
        driver.perform_action(serial, "open_notifications"),
        driver.perform_action(serial, "rotate_toggle"),
        driver.perform_action(serial, "open_settings"),
    ):
        with pytest.raises(DeviceLabDriverError) as exc_info:
            await coro
        assert exc_info.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]
        assert exc_info.value.retryable is True  # type: ignore[attr-defined]
        assert "rc=1" in str(exc_info.value)
        assert "/Users/tester" not in str(exc_info.value)
        assert "secret-token-xyz" not in str(exc_info.value)

    # KEYCODE_F5 keeps KEYCODE_REFRESH best-effort and succeeds when fallback KEYCODE_F5 returns 0
    seen_keycodes: list[str] = []

    async def _refresh_fails_f5_ok(
        _clean: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        seen_keycodes.append(args[-1])
        rc = 1 if args[-1] == "KEYCODE_REFRESH" else 0
        return subprocess.CompletedProcess(args, rc, stdout="", stderr="")

    monkeypatch.setattr(driver, "_adb", _refresh_fails_f5_ok)
    f5_res = await driver.keyevent(serial, "KEYCODE_F5")
    assert f5_res["status"] == "ok"
    assert seen_keycodes == ["KEYCODE_REFRESH", "KEYCODE_F5"]

    # TimeoutExpired -> DeviceLabDriverTimeoutError; OSError -> DeviceLabDriverError
    async def _raise_timeout(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["adb"], timeout=15.0)

    monkeypatch.setattr(driver, "_adb", _raise_timeout)
    with pytest.raises(DeviceLabDriverTimeoutError) as exc_to:
        await driver.tap_coordinates(serial, 50.0, 50.0)
    assert exc_to.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]
    assert exc_to.value.retryable is True  # type: ignore[attr-defined]

    async def _raise_oserror(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "No such file", "/Users/tester/adb")

    monkeypatch.setattr(driver, "_adb", _raise_oserror)
    with pytest.raises(DeviceLabDriverError) as exc_os:
        await driver.set_scroll(serial, 40)
    assert exc_os.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]
    assert exc_os.value.retryable is True  # type: ignore[attr-defined]
    assert "/Users/tester" not in str(exc_os.value)


@pytest.mark.asyncio
async def test_android_wifi_cdp_and_cleanup_subprocess_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from backend.core.drivers.android_adb import AndroidAdbDriver

    serial = "mock-android-01"
    driver = AndroidAdbDriver(adb_bin="adb")

    # 1. enable_wifi_adb guards TimeoutExpired and OSError in _resolve_hw_serial
    async def _resolve_timeout(_s: str) -> str:
        raise subprocess.TimeoutExpired(cmd=["adb"], timeout=5.0)

    monkeypatch.setattr(driver, "_resolve_hw_serial", _resolve_timeout)
    with pytest.raises(DeviceLabDriverTimeoutError) as exc_hw_to:
        await driver.enable_wifi_adb(serial, host="192.168.1.50", port=5555)
    assert exc_hw_to.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]
    assert exc_hw_to.value.retryable is True  # type: ignore[attr-defined]

    async def _resolve_os(_s: str) -> str:
        raise OSError(2, "adb missing")

    monkeypatch.setattr(driver, "_resolve_hw_serial", _resolve_os)
    with pytest.raises(DeviceLabDriverError) as exc_hw_os:
        await driver.enable_wifi_adb(serial, host="192.168.1.50", port=5555)
    assert exc_hw_os.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]
    assert exc_hw_os.value.retryable is True  # type: ignore[attr-defined]

    # enable_wifi_adb guards TimeoutExpired in ip addr and tcpip via _adb_checked
    async def _resolve_ok(_s: str) -> str:
        return serial

    async def _adb_timeout(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["adb"], timeout=5.0)

    monkeypatch.setattr(driver, "_resolve_hw_serial", _resolve_ok)
    monkeypatch.setattr(driver, "_adb", _adb_timeout)
    with pytest.raises(DeviceLabDriverTimeoutError) as exc_ip_to:
        await driver.enable_wifi_adb(serial)
    assert exc_ip_to.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]

    with pytest.raises(DeviceLabDriverTimeoutError) as exc_tcp_to:
        await driver.enable_wifi_adb(serial, host="192.168.1.50", port=5555)
    assert exc_tcp_to.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]

    # 2. _forward_cdp_port with cdp_port > 0 uses _adb_checked
    fixed_driver = AndroidAdbDriver(adb_bin="adb", cdp_port=9222)

    async def _adb_rc1(*args: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="port in use")

    monkeypatch.setattr(fixed_driver, "_adb", _adb_rc1)
    with pytest.raises(DeviceLabDriverError, match=r"adb forward failed \(rc=1\)") as exc_fixed:
        await fixed_driver._forward_cdp_port(serial)
    assert exc_fixed.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]
    assert exc_fixed.value.retryable is True  # type: ignore[attr-defined]

    # _forward_cdp_port with cdp_port == 0 validates empty / non-numeric stdout
    for bad_stdout in ("", "   \n", "not-a-port\n", "99999\n"):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, _out=bad_stdout, **_kw: subprocess.CompletedProcess(
                cmd, 0, stdout=_out, stderr=""
            ),
        )
        with pytest.raises(DeviceLabDriverError) as exc_bad_out:
            await driver._forward_cdp_port(serial)
        assert exc_bad_out.value.error_code == ErrorCode.DRIVER_ACTION_FAILED  # type: ignore[attr-defined]
        assert exc_bad_out.value.retryable is True  # type: ignore[attr-defined]

    # 3. _cdp_page_session suppresses teardown TimeoutExpired/OSError without masking primary error
    import sys
    from types import ModuleType

    fake_pw = ModuleType("playwright")
    fake_pw_async = ModuleType("playwright.async_api")
    fake_pw_async.async_playwright = None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", fake_pw)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_async)

    async def _adb_ok(*args: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    async def _fwd_ok(_s: str) -> int:
        return 19222

    async def _wait_boom(_port: int, timeout_sec: float = 6.0) -> None:
        raise RuntimeError("primary cdp session failure")

    monkeypatch.setattr(driver, "_adb", _adb_ok)
    monkeypatch.setattr(driver, "_forward_cdp_port", _fwd_ok)
    monkeypatch.setattr(driver, "_wait_cdp_ready", _wait_boom)

    for cleanup_exc in (
        subprocess.TimeoutExpired(cmd=["adb"], timeout=10.0),
        OSError(5, "cleanup io error"),
    ):
        def _fail_remove(*_a: Any, _exc: Exception = cleanup_exc, **_kw: Any) -> Any:
            raise _exc

        monkeypatch.setattr(subprocess, "run", _fail_remove)
        with (
            caplog.at_level("WARNING"),
            pytest.raises(RuntimeError, match="primary cdp session failure"),
        ):
            async with driver._cdp_page_session(serial, "https://example.com"):
                pass
    assert any("adb forward --remove failed" in rec.message for rec in caplog.records)


