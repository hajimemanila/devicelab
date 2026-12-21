"""Deterministic unit tests for scripts/dogfood_capture.py (no real devices or binaries)."""

from __future__ import annotations

import importlib.util
import json
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest


def _load_module() -> Any:
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "dogfood_capture.py"
    spec = importlib.util.spec_from_file_location("dogfood_capture", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dc = _load_module()


def _sample_devices() -> list[dict[str, Any]]:
    return [
        {"serial": "MOCK-IOS-UDID-0001-AAAA", "name": "TestPhone", "os": "iOS 18.2"},
        {"serial": "MOCK-AND-SER-9999-BBBB", "name": "TestDroid", "os": "Android 15"},
    ]


def test_build_recording_command_ios_and_android(tmp_path: Path) -> None:
    out_mp4 = tmp_path / "recording.mp4"

    ios_cmd = dc.build_recording_command(
        platform="ios",
        serial="MOCK-IOS-UDID-0001-AAAA",
        output_mp4=out_mp4,
        max_seconds=120,
        base_url="http://127.0.0.1:8801",
    )
    assert ios_cmd[0] == "/opt/homebrew/bin/ffmpeg"
    assert "h264_videotoolbox" in ios_cmd
    assert "-t" in ios_cmd and ios_cmd[ios_cmd.index("-t") + 1] == "120"
    assert "fps=4,scale='min(720,iw)':-2" in ios_cmd
    assert any(part.endswith("/wda/mjpeg") for part in ios_cmd)
    assert ios_cmd[-1] == str(out_mp4)

    and_cmd = dc.build_recording_command(
        platform="android",
        serial="MOCK-AND-SER-9999-BBBB",
        output_mp4=out_mp4,
        max_seconds=90,
    )
    assert and_cmd[0] == "/opt/homebrew/bin/scrcpy"
    assert "--no-playback" in and_cmd
    assert "--no-audio" in and_cmd
    assert "--max-size=720" in and_cmd
    assert "--max-fps=5" in and_cmd
    assert "--video-bit-rate=800K" in and_cmd
    assert "--time-limit=90" in and_cmd
    assert f"--record={out_mp4}" in and_cmd

    with pytest.raises(ValueError, match="max_seconds"):
        dc.build_recording_command(
            platform="ios", serial="abc123", output_mp4=out_mp4, max_seconds=601
        )
    with pytest.raises(ValueError, match="max_seconds"):
        dc.build_recording_command(
            platform="android", serial="abc123", output_mp4=out_mp4, max_seconds=0
        )


def test_resolve_device_by_suffix_name_and_errors() -> None:
    devices = _sample_devices()

    by_suffix = dc.resolve_device(devices, "AAAA")
    assert by_suffix["platform"] == "ios"
    assert by_suffix["serial_masked"] == "...AAAA"

    by_name = dc.resolve_device(devices, "testdroid")
    assert by_name["platform"] == "android"
    assert by_name["serial_masked"] == "...BBBB"

    by_full = dc.resolve_device(devices, "MOCK-IOS-UDID-0001-AAAA")
    assert by_full["name"] == "TestPhone"

    with pytest.raises(ValueError, match="Device not found"):
        dc.resolve_device(devices, "ZZZZ")


def test_run_mode_stops_recorder_on_nonzero_and_exception_and_masks_udid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_serial = "MOCK-IOS-UDID-0001-AAAA"
    signals_sent: list[signal.Signals] = []

    class _FakeRecorder:
        pid = 42424

        def __init__(self) -> None:
            self._alive = True

        def poll(self) -> int | None:
            return None if self._alive else 0

        def send_signal(self, sig: signal.Signals) -> None:
            signals_sent.append(sig)
            if sig == signal.SIGINT:
                self._alive = False

        def terminate(self) -> None:
            self._alive = False

        def kill(self) -> None:
            self._alive = False

        def wait(self, timeout: float | None = None) -> int:
            self._alive = False
            return 0

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeRecorder:
        Path(cmd[-1]).write_bytes(b"fake-mp4")
        return _FakeRecorder()

    def _fake_subproc_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd == ["boom"]:
            raise RuntimeError("simulated crash")
        return subprocess.CompletedProcess(args=cmd, returncode=7)

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(tmp_path / "dogfood"))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 10)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...AAAA",
            "before_seq": before,
            "after_seq": 12,
            "count": 2,
            "failed_count": 1,
            "max_elapsed_ms": 420,
            "items": [
                {"seq": 11, "serial": "...AAAA", "action": "tap_element", "ok": True},
                {"seq": 12, "serial": "...AAAA", "action": "swipe_row", "ok": False},
            ],
        },
    )
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 3.5)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(dc.subprocess, "run", _fake_subproc_run)

    # Case 1: non-zero exit
    rc = dc.main(["run", "--device", "AAAA", "--task", "smoke-fail", "--", "false"])
    assert rc == 7
    assert signal.SIGINT in signals_sent
    out_json_1 = capsys.readouterr().out
    assert raw_serial not in out_json_1
    summary_1 = json.loads(out_json_1)
    assert summary_1["serial_masked"] == "...AAAA"
    assert summary_1["video_duration_sec"] == 3.5
    assert summary_1["action_history_count"] == 2
    assert summary_1["action_history_failed_count"] == 1
    meta_text = Path(summary_1["meta_path"]).read_text(encoding="utf-8")
    assert raw_serial not in meta_text
    assert Path(summary_1["action_history_path"]).exists()

    # Case 2: exception inside wrapped command
    signals_sent.clear()
    rc2 = dc.main(["run", "--device", "AAAA", "--task", "smoke-exc", "--", "boom"])
    assert rc2 == 1
    assert signal.SIGINT in signals_sent
    out_json_2 = capsys.readouterr().out
    assert raw_serial not in out_json_2
    summary_2 = json.loads(out_json_2)
    assert Path(summary_2["meta_path"]).exists()
    assert Path(summary_2["action_history_path"]).exists()


def test_start_prevents_double_start_and_stop_cleans_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / "dogfood"
    raw_serial = "MOCK-AND-SER-9999-BBBB"
    alive_pids: set[int] = set()
    sent_os_signals: list[tuple[int, int]] = []

    class _FakeProc:
        pid = 51515

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeProc:
        alive_pids.add(51515)
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"android-mp4")
        return _FakeProc()

    def _fake_kill(pid: int, sig: int) -> None:
        sent_os_signals.append((pid, sig))
        if sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
            alive_pids.discard(pid)

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 5)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...BBBB",
            "before_seq": before,
            "after_seq": 6,
            "count": 1,
            "failed_count": 0,
            "max_elapsed_ms": 180,
            "items": [{"seq": 6, "serial": "...BBBB", "action": "tap_element", "ok": True}],
        },
    )
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: None)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(dc, "_is_pid_alive", lambda pid: pid in alive_pids)
    monkeypatch.setattr(dc.os, "kill", _fake_kill)

    # Start succeeds and writes .active_capture.json
    assert dc.main(["start", "--device", "BBBB", "--task", "mcp-session"]) == 0
    start_out = capsys.readouterr().out
    assert raw_serial not in start_out
    state_path = dogfood_dir / ".active_capture.json"
    assert state_path.exists()

    # Double start rejected while active PID is alive
    assert dc.main(["start", "--device", "BBBB", "--task", "dup"]) == 1
    err_out = capsys.readouterr().err
    assert "already active" in err_out

    # Stop sends SIGINT, finalizes bundle, masks raw UDID, and deletes state file
    assert dc.main(["stop"]) == 0
    stop_out = capsys.readouterr().out
    assert raw_serial not in stop_out
    stop_summary = json.loads(stop_out)
    assert (51515, signal.SIGINT) in sent_os_signals
    assert stop_summary["serial_masked"] == "...BBBB"
    assert stop_summary["video_duration_sec"] is None
    assert stop_summary["after_seq"] == 6
    assert not state_path.exists()
    assert raw_serial not in Path(stop_summary["meta_path"]).read_text(encoding="utf-8")
