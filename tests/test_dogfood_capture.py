"""Deterministic unit tests for scripts/dogfood_capture.py (no real devices or binaries)."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import stat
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
    assert "-use_wallclock_as_timestamps" in ios_cmd
    wall_idx = ios_cmd.index("-use_wallclock_as_timestamps")
    in_idx = ios_cmd.index("-i")
    assert wall_idx < in_idx and ios_cmd[wall_idx + 1] == "1"
    assert "-fps_mode" in ios_cmd and ios_cmd[ios_cmd.index("-fps_mode") + 1] == "cfr"
    assert "h264_videotoolbox" in ios_cmd
    assert "-t" in ios_cmd and ios_cmd[ios_cmd.index("-t") + 1] == "120"
    assert "setpts=PTS-STARTPTS,fps=4,scale='min(720,iw)':-2" in ios_cmd
    assert any(part.endswith("/wda/mjpeg") for part in ios_cmd)
    assert ios_cmd[-1] == str(out_mp4)

    and_cmd = dc.build_recording_command(
        platform="android",
        serial="MOCK-AND-SER-9999-BBBB",
        output_mp4=out_mp4,
        max_seconds=90,
    )
    assert and_cmd[0] == "/opt/homebrew/bin/scrcpy"
    assert "--no-window" in and_cmd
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
        Path(cmd[-1]).write_bytes(b"f" * 2048)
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
    monkeypatch.setattr(dc, "FIRST_FRAME_WAIT_TIMEOUT_SEC", 0.0)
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
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"a" * 2048)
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
    # (video_duration_sec is None here so recording_ok is False and exit code is 2)
    assert dc.main(["stop"]) == 2
    stop_out = capsys.readouterr().out
    assert raw_serial not in stop_out
    stop_summary = json.loads(stop_out)
    assert (51515, signal.SIGINT) in sent_os_signals
    assert stop_summary["serial_masked"] == "...BBBB"
    assert stop_summary["video_duration_sec"] is None
    assert stop_summary["recording_ok"] is False
    assert stop_summary["after_seq"] == 6
    assert not state_path.exists()
    assert raw_serial not in Path(stop_summary["meta_path"]).read_text(encoding="utf-8")


def test_compute_recording_sync_meta_and_signed_offsets() -> None:
    # iOS (CFR ffmpeg): normal duration_backcalc
    popen_r, exited_r, started_epoch, source = dc.compute_recording_sync_meta(
        1000.0, 1010.0, 7.6, platform="ios"
    )
    assert popen_r == 1000.0
    assert exited_r == 1010.0
    assert started_epoch == 1002.4
    assert source == "duration_backcalc"

    # Clamped when duration exceeds elapsed window
    _, _, clamped_epoch, clamped_src = dc.compute_recording_sync_meta(
        1000.0, 1005.0, 12.0, platform="ios"
    )
    assert clamped_epoch == 1000.0
    assert clamped_src == "duration_backcalc"

    # Fallback when video_duration_sec unavailable
    _, _, fallback_epoch, fallback_src = dc.compute_recording_sync_meta(
        1000.0, 1010.0, None, platform="ios"
    )
    assert fallback_epoch == 1000.0
    assert fallback_src == "popen_fallback"

    # Android (VFR scrcpy): never uses duration_backcalc even when duration is positive
    _, _, and_fallback_epoch, and_fallback_src = dc.compute_recording_sync_meta(
        1000.0, 1004.5, 1.1, platform="android"
    )
    assert and_fallback_epoch == 1000.0
    assert and_fallback_src == "popen_fallback"

    and_payload = {"items": [{"seq": 1, "ts": 1001.4}]}
    dc.annotate_action_history_offsets(and_payload, and_fallback_epoch)
    assert and_payload["items"][0]["video_offset_sec"] == 1.4

    # Signed video_offset_sec (negative before start preserved, never clamped to 0.0)
    payload = {
        "items": [
            {"seq": 1, "ts": 1001.15},
            {"seq": 2, "ts": 1004.90},
            {"seq": 3, "ts": "invalid"},
        ]
    }
    dc.annotate_action_history_offsets(payload, started_epoch)
    assert payload["items"][0]["video_offset_sec"] == -1.25
    assert payload["items"][1]["video_offset_sec"] == 2.5
    assert payload["items"][2]["video_offset_sec"] is None


def test_start_stop_bundle_includes_sync_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_dir = tmp_path / "dogfood"
    alive_pids: set[int] = set()

    class _FakeProc:
        pid = 61616

    def _fake_launch_ios(cmd: list[str], log_path: Path) -> _FakeProc:
        alive_pids.add(61616)
        Path(cmd[-1]).write_bytes(b"m" * 2048)
        return _FakeProc()

    def _fake_launch_android(cmd: list[str], log_path: Path) -> _FakeProc:
        alive_pids.add(61616)
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"m" * 2048)
        log_path.write_text("INFO: Recording started to mp4 file: dummy.mp4\n", encoding="utf-8")
        return _FakeProc()

    def _fake_kill(pid: int, sig: int) -> None:
        if sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
            alive_pids.discard(pid)

    # Part A: iOS keeps duration_backcalc
    clock_ios = iter([2000.0, 2010.0])
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc.time, "time", lambda: next(clock_ios))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 2)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...AAAA",
            "before_seq": before,
            "after_seq": 3,
            "count": 1,
            "failed_count": 0,
            "max_elapsed_ms": 100,
            "items": [{"seq": 3, "ts": 2003.5, "serial": "...AAAA", "ok": True}],
        },
    )
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 8.0)
    monkeypatch.setattr(dc, "FIRST_FRAME_WAIT_TIMEOUT_SEC", 0.0)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch_ios)
    monkeypatch.setattr(dc, "_is_pid_alive", lambda pid: pid in alive_pids)
    monkeypatch.setattr(dc.os, "kill", _fake_kill)

    dc.cmd_start(device_query="AAAA", task="sync-meta-ios", max_seconds=60)
    state_json = json.loads((dogfood_dir / ".active_capture.json").read_text(encoding="utf-8"))
    assert state_json["popen_at_epoch"] == 2000.0

    summary_ios = dc.cmd_stop()
    assert summary_ios["popen_at_epoch"] == 2000.0
    assert summary_ios["recording_exited_at_epoch"] == 2010.0
    assert summary_ios["recording_started_at_epoch"] == 2002.0
    assert summary_ios["recording_started_at_source"] == "duration_backcalc"
    hist_ios = json.loads(Path(summary_ios["action_history_path"]).read_text(encoding="utf-8"))
    assert hist_ios["items"][0]["video_offset_sec"] == 1.5

    # Part B: Android (VFR scrcpy) goes straight to popen_fallback (never duration_backcalc)
    clock_and = iter([3000.0, 3004.5])
    monkeypatch.setattr(dc.time, "time", lambda: next(clock_and))
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 1.1)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch_android)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...BBBB",
            "before_seq": before,
            "after_seq": 4,
            "count": 1,
            "failed_count": 0,
            "max_elapsed_ms": 100,
            "items": [{"seq": 4, "ts": 3001.4, "serial": "...BBBB", "ok": True}],
        },
    )

    dc.cmd_start(device_query="BBBB", task="sync-meta-android", max_seconds=60)
    state_and = json.loads((dogfood_dir / ".active_capture.json").read_text(encoding="utf-8"))
    assert state_and["popen_at_epoch"] == 3000.0

    summary_and = dc.cmd_stop()
    assert summary_and["recording_started_at_epoch"] == 3000.0
    assert summary_and["recording_started_at_source"] == "popen_fallback"
    meta_and = json.loads(Path(summary_and["meta_path"]).read_text(encoding="utf-8"))
    hist_and = json.loads(Path(summary_and["action_history_path"]).read_text(encoding="utf-8"))
    assert meta_and["recording_started_at_source"] == "popen_fallback"
    assert hist_and["items"][0]["video_offset_sec"] == 1.4


def test_wait_for_first_frame_ready_exit_and_timeout(tmp_path: Path) -> None:
    log_path = tmp_path / "recorder.log"

    class _AliveProc:
        def poll(self) -> int | None:
            return None

    class _ExitedProc:
        def poll(self) -> int:
            return 1

    # Ready immediately when frame >= 1 appears
    log_path.write_text("frame=    0 fps=0.0\nframe=    1 fps=0.8\n", encoding="utf-8")
    assert (
        dc._wait_for_first_frame(
            log_path, _AliveProc(), timeout_sec=0.5, poll_interval_sec=0.01
        )
        is True
    )

    # Early exit without frame >= 1 returns False
    log_path.write_text("frame=    0 fps=0.0\n", encoding="utf-8")
    assert (
        dc._wait_for_first_frame(
            log_path, _ExitedProc(), timeout_sec=0.5, poll_interval_sec=0.01
        )
        is False
    )

    # Timeout without frame >= 1 returns False quickly
    assert (
        dc._wait_for_first_frame(
            log_path, _AliveProc(), timeout_sec=0.05, poll_interval_sec=0.01
        )
        is False
    )

    # Zero timeout returns False immediately
    assert (
        dc._wait_for_first_frame(
            log_path, _AliveProc(), timeout_sec=0.0, poll_interval_sec=0.01
        )
        is False
    )


def test_run_mode_recording_ok_gate_valid_and_corrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _FakeRecorder:
        pid = 71717

        def poll(self) -> int | None:
            return 0

        def send_signal(self, sig: signal.Signals) -> None:
            pass

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(tmp_path / "dogfood"))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 0)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...BBBB",
            "before_seq": before,
            "after_seq": 0,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )
    monkeypatch.setattr(
        dc.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(args=cmd, returncode=0),
    )

    # Case 1: 48-byte corrupt MP4 -> recording_ok=False, exit code 2
    def _launch_corrupt(cmd: list[str], log_path: Path) -> _FakeRecorder:
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"x" * 48)
        return _FakeRecorder()

    monkeypatch.setattr(dc, "_launch_recorder", _launch_corrupt)
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: None)
    rc_bad = dc.main(["run", "--device", "BBBB", "--task", "bad-rec", "--", "true"])
    assert rc_bad == 2
    captured_bad = capsys.readouterr()
    assert "ERROR: recording invalid" in captured_bad.err
    meta_bad = json.loads(
        Path(json.loads(captured_bad.out)["meta_path"]).read_text(encoding="utf-8")
    )
    assert meta_bad["recording_ok"] is False
    assert meta_bad["recorder_returncode"] == 0
    assert meta_bad["recording_error"] is not None

    # Case 2: valid MP4 (>1024 bytes, positive duration) -> recording_ok=True, exit code 0
    def _launch_valid(cmd: list[str], log_path: Path) -> _FakeRecorder:
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"v" * 4096)
        return _FakeRecorder()

    monkeypatch.setattr(dc, "_launch_recorder", _launch_valid)
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 4.2)
    rc_ok = dc.main(["run", "--device", "BBBB", "--task", "ok-rec", "--", "true"])
    assert rc_ok == 0
    meta_ok = json.loads(
        Path(json.loads(capsys.readouterr().out)["meta_path"]).read_text(encoding="utf-8")
    )
    assert meta_ok["recording_ok"] is True
    assert meta_ok["recording_error"] is None


def test_stop_fails_when_active_state_deleted_between_start_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / "dogfood"
    alive_pids: set[int] = set()

    class _FakeProc:
        pid = 62626

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeProc:
        alive_pids.add(62626)
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"v" * 2048)
        return _FakeProc()

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 1)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(dc, "_is_pid_alive", lambda pid: pid in alive_pids)
    monkeypatch.setattr(dc.os, "kill", lambda _pid, _sig: None)

    assert dc.main(["start", "--device", "BBBB", "--task", "deleted-state"]) == 0
    capsys.readouterr()

    state_path = dogfood_dir / ".active_capture.json"
    assert state_path.exists()
    state_path.unlink()

    rc = dc.main(["stop"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    err_payload = json.loads(captured.err)
    assert err_payload["ok"] is False
    assert ".active_capture.json missing" in err_payload["error"]


@pytest.mark.parametrize(
    ("case_name", "raw_payload"),
    [
        ("invalid_json", "{not valid json"),
        ("non_dict_json", "[]"),
        (
            "missing_output_dir",
            json.dumps(
                {
                    "pid": 63636,
                    "recording_path": "/tmp/unused-out/recording.mp4",
                }
            ),
        ),
        (
            "missing_recording_path",
            json.dumps(
                {
                    "pid": 63636,
                    "output_dir": "/tmp/unused-out",
                }
            ),
        ),
    ],
)
def test_stop_corrupt_state_unlinks_state_file(
    case_name: str,
    raw_payload: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / f"dogfood-{case_name}"
    dogfood_dir.mkdir(parents=True, exist_ok=True)
    state_path = dogfood_dir / ".active_capture.json"
    state_path.write_text(raw_payload, encoding="utf-8")

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(dc.os, "kill", lambda _pid, _sig: None)

    rc = dc.main(["stop"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    err_payload = json.loads(captured.err)
    assert err_payload["ok"] is False
    assert err_payload["error"]
    assert not state_path.exists()


@pytest.mark.parametrize("bad_pid", [True, "not-an-int"])
def test_stop_ignores_bool_and_non_int_pid_without_signaling(
    bad_pid: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / f"dogfood-pid-{type(bad_pid).__name__}"
    out_dir = dogfood_dir / "20260101_000000_bad-pid"
    out_dir.mkdir(parents=True, exist_ok=True)
    recording_path = out_dir / "recording.mp4"
    recording_path.write_bytes(b"v" * 2048)
    state_path = dogfood_dir / ".active_capture.json"
    state_path.write_text(
        json.dumps(
            {
                "pid": bad_pid,
                "task": "bad-pid",
                "platform": "android",
                "device_name": "TestDroid",
                "serial": "MOCK-AND-SER-9999-BBBB",
                "serial_masked": "...BBBB",
                "started_at": "2026-01-01T00:00:00+00:00",
                "popen_at_epoch": 1000.0,
                "before_seq": 0,
                "output_dir": str(out_dir),
                "recording_path": str(recording_path),
                "base_url": "http://127.0.0.1:8801",
            }
        ),
        encoding="utf-8",
    )

    stop_pid_calls: list[int] = []
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...BBBB",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 2.0)
    monkeypatch.setattr(dc, "_stop_pid", lambda pid: stop_pid_calls.append(pid))

    rc = dc.main(["stop"])
    captured = capsys.readouterr()
    assert rc == 0
    assert stop_pid_calls == []
    assert not state_path.exists()
    summary = json.loads(captured.out)
    assert summary["recording_ok"] is True


@pytest.mark.parametrize(
    ("case_name", "raw_payload"),
    [
        ("invalid_json", "{not valid json"),
        ("non_dict_json", "[]"),
        ("non_int_pid", json.dumps({"pid": "not-an-int"})),
        ("bool_pid", json.dumps({"pid": True})),
    ],
)
def test_start_recovers_from_corrupt_and_bool_pid_state(
    case_name: str,
    raw_payload: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / f"dogfood-start-{case_name}"
    dogfood_dir.mkdir(parents=True, exist_ok=True)
    state_path = dogfood_dir / ".active_capture.json"
    state_path.write_text(raw_payload, encoding="utf-8")

    alive_checks: list[int] = []

    class _FakeProc:
        pid = 72727

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeProc:
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"v" * 2048)
        return _FakeProc()

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 0)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(
        dc, "_is_pid_alive", lambda pid: (alive_checks.append(pid), False)[1]
    )

    rc = dc.main(["start", "--device", "BBBB", "--task", f"recover-{case_name}"])
    captured = capsys.readouterr()
    assert rc == 0
    assert 1 not in alive_checks
    out = json.loads(captured.out)
    assert out["status"] == "recording"
    assert out["pid"] == 72727
    new_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert new_state["pid"] == 72727


def test_stop_non_int_before_seq_unlinks_state_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / "dogfood"
    out_dir = dogfood_dir / "20260101_000000_bad-seq"
    out_dir.mkdir(parents=True, exist_ok=True)
    recording_path = out_dir / "recording.mp4"
    state_path = dogfood_dir / ".active_capture.json"
    state_path.write_text(
        json.dumps(
            {
                "pid": 64646,
                "task": "bad-seq",
                "platform": "android",
                "device_name": "TestDroid",
                "serial": "MOCK-AND-SER-9999-BBBB",
                "serial_masked": "...BBBB",
                "started_at": "2026-01-01T00:00:00+00:00",
                "popen_at_epoch": 1000.0,
                "before_seq": "not-an-int",
                "output_dir": str(out_dir),
                "recording_path": str(recording_path),
                "base_url": "http://127.0.0.1:8801",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(dc.os, "kill", lambda _pid, _sig: None)

    rc = dc.main(["stop"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    err_payload = json.loads(captured.err)
    assert err_payload["ok"] is False
    assert "not-an-int" in err_payload["error"]
    assert not state_path.exists()


def test_stop_exit_codes_for_missing_and_valid_recording(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / "dogfood"
    alive_pids: set[int] = set()
    sent_signals: list[tuple[int, int]] = []

    class _FakeProc:
        pid = 65656

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeProc:
        alive_pids.add(65656)
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"v" * 4096)
        return _FakeProc()

    def _fake_kill(pid: int, sig: int) -> None:
        sent_signals.append((pid, sig))
        if sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
            alive_pids.discard(pid)

    def _fake_getpgid(_pid: int) -> int:
        raise ProcessLookupError

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 10)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...BBBB",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(dc, "_is_pid_alive", lambda pid: pid in alive_pids)
    monkeypatch.setattr(dc.os, "getpgid", _fake_getpgid)
    monkeypatch.setattr(dc.os, "kill", _fake_kill)
    monkeypatch.setattr(
        dc,
        "probe_video_duration_sec",
        lambda path: 5.25 if path.exists() and path.stat().st_size > 0 else None,
    )

    state_path = dogfood_dir / ".active_capture.json"

    # Case 1: missing recording.mp4 -> video_bytes=0, recording_ok=False, state unlinked, exit 2
    assert dc.main(["start", "--device", "BBBB", "--task", "missing-mp4"]) == 0
    start_missing = json.loads(capsys.readouterr().out)
    missing_rec_path = Path(start_missing["recording_path"])
    assert missing_rec_path.exists()
    missing_rec_path.unlink()

    rc_missing = dc.main(["stop"])
    captured_missing = capsys.readouterr()
    assert rc_missing == 2
    assert "ERROR: recording invalid" in captured_missing.err
    summary_missing = json.loads(captured_missing.out)
    assert summary_missing["recording_ok"] is False
    assert summary_missing["video_bytes"] == 0
    assert summary_missing["video_duration_sec"] is None
    assert not state_path.exists()
    meta_missing = json.loads(Path(summary_missing["meta_path"]).read_text(encoding="utf-8"))
    assert meta_missing["recording_ok"] is False
    assert meta_missing["video_bytes"] == 0

    # Case 2: valid recording.mp4 with positive size and duration -> recording_ok=True, exit 0
    assert dc.main(["start", "--device", "BBBB", "--task", "valid-mp4"]) == 0
    start_valid = json.loads(capsys.readouterr().out)
    assert Path(start_valid["recording_path"]).stat().st_size == 4096

    rc_valid = dc.main(["stop"])
    captured_valid = capsys.readouterr()
    assert rc_valid == 0
    assert captured_valid.err == ""
    summary_valid = json.loads(captured_valid.out)
    assert summary_valid["recording_ok"] is True
    assert summary_valid["video_bytes"] == 4096
    assert summary_valid["video_duration_sec"] == 5.25
    assert summary_valid["recording_error"] is None
    assert not state_path.exists()
    assert (65656, signal.SIGINT) in sent_signals
    meta_valid = json.loads(Path(summary_valid["meta_path"]).read_text(encoding="utf-8"))
    assert meta_valid["recording_ok"] is True
    assert meta_valid["recording_error"] is None


def test_cli_argument_error_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(tmp_path / "dogfood"))
    monkeypatch.setattr(
        dc,
        "fetch_ephemeral_token",
        lambda _u: pytest.fail("unexpected network call"),
    )
    monkeypatch.setattr(
        dc,
        "fetch_devices",
        lambda _u, token=None: pytest.fail("unexpected network call"),
    )
    monkeypatch.setattr(
        dc,
        "_launch_recorder",
        lambda _cmd, _log: pytest.fail("unexpected recorder launch"),
    )
    monkeypatch.setattr(
        dc.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("unexpected subprocess run"),
    )

    # run without '-- <cmd>' returns 1 with JSON error on stderr
    rc_missing_cmd = dc.main(["run", "--device", "AAAA", "--task", "missing-cmd"])
    captured_missing_cmd = capsys.readouterr()
    assert rc_missing_cmd == 1
    assert captured_missing_cmd.out == ""
    err_missing_cmd = json.loads(captured_missing_cmd.err)
    assert err_missing_cmd["ok"] is False
    assert "--" in err_missing_cmd["error"]

    # run with --max-seconds 0 returns 1 with JSON error on stderr
    rc_run_zero = dc.main(
        ["run", "--device", "AAAA", "--task", "zero-sec", "--max-seconds", "0", "--", "true"]
    )
    captured_run_zero = capsys.readouterr()
    assert rc_run_zero == 1
    assert captured_run_zero.out == ""
    err_run_zero = json.loads(captured_run_zero.err)
    assert err_run_zero["ok"] is False
    assert "max_seconds" in err_run_zero["error"]

    # start with --max-seconds 0 returns 1 with JSON error on stderr
    rc_start_zero = dc.main(
        ["start", "--device", "AAAA", "--task", "zero-sec", "--max-seconds", "0"]
    )
    captured_start_zero = capsys.readouterr()
    assert rc_start_zero == 1
    assert captured_start_zero.out == ""
    err_start_zero = json.loads(captured_start_zero.err)
    assert err_start_zero["ok"] is False
    assert "max_seconds" in err_start_zero["error"]

    # start without required flags raises SystemExit(2) from argparse
    with pytest.raises(SystemExit) as exc_info:
        dc.main(["start"])
    assert exc_info.value.code == 2
    assert capsys.readouterr().err



def test_start_and_stop_persist_prompt_and_agent_trace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dogfood_dir = tmp_path / "dogfood-trace"
    trace_file = tmp_path / "trace.json"
    trace_file.write_text(json.dumps([{"tool": "open_app", "ok": True}]), encoding="utf-8")

    class _FakeProc:
        pid = 81818

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeProc:
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"v" * 2048)
        return _FakeProc()

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 0)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...BBBB",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(dc, "_stop_pid", lambda _pid: None)
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 3.0)

    # 1. File path trace + prompt
    assert (
        dc.main(["start", "--device", "BBBB", "--task", "with-trace", "--prompt", "open clock"])
        == 0
    )
    capsys.readouterr()
    assert dc.main([
        "stop",
        "--trace-json", str(trace_file),
        "--final-response", "Clock opened",
        "--agent-status", "ok",
    ]) == 0
    summary = json.loads(capsys.readouterr().out)
    meta = json.loads(Path(summary["meta_path"]).read_text(encoding="utf-8"))
    assert meta["prompt"] == "open clock"
    assert meta["has_agent_trace"] is True
    trace_path = Path(summary["output_dir"]) / "agent_trace.json"
    trace_out = json.loads(trace_path.read_text(encoding="utf-8"))
    assert trace_out == {
        "agent_status": "ok",
        "final_response": "Clock opened",
        "trace": [{"tool": "open_app", "ok": True}],
    }

    # 2. Invalid inline JSON falls back safely without failing stop
    assert dc.main(["start", "--device", "BBBB", "--task", "bad-trace"]) == 0
    capsys.readouterr()
    assert dc.main(["stop", "--trace-json", "{invalid-json"]) == 0
    summary_bad = json.loads(capsys.readouterr().out)
    trace_bad_path = Path(summary_bad["output_dir"]) / "agent_trace.json"
    trace_bad = json.loads(trace_bad_path.read_text(encoding="utf-8"))
    assert "parse_error" in trace_bad["trace"]

    # 3. Omitting new flags does not create agent_trace.json or prompt
    assert dc.main(["start", "--device", "BBBB", "--task", "no-trace"]) == 0
    capsys.readouterr()
    assert dc.main(["stop"]) == 0
    summary_plain = json.loads(capsys.readouterr().out)
    meta_plain = json.loads(Path(summary_plain["meta_path"]).read_text(encoding="utf-8"))
    assert "prompt" not in meta_plain
    assert "has_agent_trace" not in meta_plain
    assert not (Path(summary_plain["output_dir"]) / "agent_trace.json").exists()


def test_build_agent_trace_payload_masks_all_eight_leak_vectors_and_nested_fields() -> None:
    raw_udid = "00008110-0011223344556677"
    legacy_udid = "a1b2c3d4e5f678901234567890abcdef12345678"
    raw_serial = "MOCK-ANDROID-SER-8899"
    bearer_val = "eyJhbGciOiJIUzI1NiJ9.synthetic_payload.sig123"
    sk_val = "sk-proj-syntheticApiKey1234567890"
    gh_tokens = [
        "ghp_syntheticToken0001",
        "gho_syntheticToken0002",
        "ghu_syntheticToken0003",
        "ghs_syntheticToken0004",
        "ghr_syntheticToken0005",
    ]
    trace_obj = {
        "serial": raw_serial,
        "udid": raw_udid,
        "free_text": (
            f"Ran on {raw_serial} and {raw_udid} and {legacy_udid} "
            f"with Authorization: Bearer {bearer_val} and key {sk_val}"
        ),
        "github_tokens": gh_tokens,
        "nested": {
            "secret": "top-secret-value",
            "password": "hunter2-password",
            "token": "raw-token-value",
            "api_key": "raw-api-key-value",
            "authorization": f"Bearer {bearer_val}",
            "cookie": "session_id=abc123xyz",
            "otp": "654321",
            "access_token": "nested-access-token",
            "prompt_tokens": 120,
            "total_tokens": 250,
            "paths": [
                "/Users/alice/projects/devicelab/trace.json",
                "/home/bob/work/app.py",
                "/tmp/dogfood_run/out.txt",
                "/private/tmp/dogfood_run/in.txt",
                "/var/folders/ab/cdef123456/T/snap.png",
            ],
            "safe_url": "https://example.com/home/dashboard",
        },
    }

    payload = dc._build_agent_trace_payload(
        trace_json=json.dumps(trace_obj),
        final_response=(
            f"Done on {raw_udid} using Bearer {bearer_val} "
            "saved to /Users/alice/out.png and /tmp/run.log"
        ),
        agent_status=f"ok-{raw_serial}",
    )
    assert payload is not None
    serialized = json.dumps(payload)

    # All 8 leak vectors + GitHub tokens must be absent from output
    for leaked in (
        raw_serial,
        raw_udid,
        legacy_udid,
        bearer_val,
        sk_val,
        *gh_tokens,
        "top-secret-value",
        "hunter2-password",
        "raw-token-value",
        "raw-api-key-value",
        "session_id=abc123xyz",
        "654321",
        "nested-access-token",
        "/Users/alice",
        "/home/bob",
        "/tmp/",
        "/private/tmp/",
        "/var/folders/",
    ):
        assert leaked not in serialized, f"Leaked value remained in payload: {leaked}"

    trace = payload["trace"]
    assert trace["serial"] == "...8899"
    assert trace["udid"] == "...6677"
    assert "...8899" in trace["free_text"]
    assert "...6677" in trace["free_text"]
    assert "...5678" in trace["free_text"]
    assert "Bearer [REDACTED]" in trace["free_text"]
    assert trace["github_tokens"] == ["[REDACTED]"] * len(gh_tokens)

    nested = trace["nested"]
    for key in (
        "secret",
        "password",
        "token",
        "api_key",
        "authorization",
        "cookie",
        "otp",
        "access_token",
    ):
        assert nested[key] == "[REDACTED]"
    assert nested["prompt_tokens"] == 120
    assert nested["total_tokens"] == 250
    assert nested["paths"] == [
        "~/projects/devicelab/trace.json",
        "~/work/app.py",
        "<tmp>/dogfood_run/out.txt",
        "<tmp>/dogfood_run/in.txt",
        "<tmp>/snap.png",
    ]
    assert nested["safe_url"] == "https://example.com/home/dashboard"
    assert payload["agent_status"] == "ok-...8899"
    assert "...6677" in payload["final_response"]
    assert "Bearer [REDACTED]" in payload["final_response"]
    assert "~/out.png" in payload["final_response"]
    assert "<tmp>/run.log" in payload["final_response"]


def test_sanitizer_enforces_recursion_depth_bound_and_sanitizes_parse_errors() -> None:
    deep: Any = {"leaf": "sk-syntheticDeepKey9999"}
    for _ in range(40):
        deep = {"child": deep}

    sanitized = dc._sanitize_value(deep)
    cursor: Any = sanitized
    depth = 0
    while isinstance(cursor, dict) and "child" in cursor:
        cursor = cursor["child"]
        depth += 1
    assert depth <= dc._MAX_SANITIZE_DEPTH
    assert cursor == "<max_depth>"

    # Invalid inline JSON still returns a sanitized parse_error
    payload = dc._build_agent_trace_payload(
        trace_json='{"bad": "sk-syntheticParseErr1234"',
        serial="MOCK-SERIAL-1234",
    )
    assert payload is not None
    assert "parse_error" in payload["trace"]
    assert "sk-syntheticParseErr1234" not in json.dumps(payload)


def test_fetch_action_history_since_sanitizes_summary_and_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_serial = "MOCK-IOS-UDID-0001-AAAA"
    other_udid = "00008110-AABBCCDDEEFF0011"
    fake_response = {
        "latest_seq": 5,
        "items": [
            {
                "seq": 4,
                "serial": raw_serial,
                "action": "type_text",
                "ok": True,
                "elapsed_ms": 120,
                "summary": (
                    f"Typed into {raw_serial} with Bearer tok_secret_987654 "
                    "from /Users/devuser/creds.json"
                ),
                "details": {
                    "udid": other_udid,
                    "api_key": "sk-syntheticActionKey12345",
                    "headers": {"Authorization": "Bearer hdr_secret_token_999"},
                    "note": "Saved to /home/ciuser/out.log and /private/tmp/cache.bin",
                    "otp": "998877",
                },
            }
        ],
    }
    monkeypatch.setattr(dc, "_http_get_json", lambda _url, token=None: fake_response)

    history = dc.fetch_action_history_since("http://127.0.0.1:8801", raw_serial, before_seq=3)
    assert history["count"] == 1
    item = history["items"][0]
    serialized = json.dumps(history)

    for leaked in (
        raw_serial,
        other_udid,
        "tok_secret_987654",
        "/Users/devuser",
        "sk-syntheticActionKey12345",
        "hdr_secret_token_999",
        "/home/ciuser",
        "/private/tmp/",
        "998877",
    ):
        assert leaked not in serialized, f"Leaked value in action_history: {leaked}"

    assert item["serial"] == "...AAAA"
    assert "...AAAA" in item["summary"]
    assert "Bearer [REDACTED]" in item["summary"]
    assert "~/creds.json" in item["summary"]
    assert item["details"]["udid"] == "...0011"
    assert item["details"]["api_key"] == "[REDACTED]"
    assert item["details"]["headers"]["Authorization"] == "[REDACTED]"
    assert "~/out.log" in item["details"]["note"]
    assert "<tmp>/cache.bin" in item["details"]["note"]
    assert item["details"]["otp"] == "[REDACTED]"


def test_finalize_bundle_sanitizes_prompt_and_active_serial_in_meta_and_trace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_serial = "MOCK-IOS-UDID-0001-AAAA"
    out_dir = tmp_path / "bundle"
    out_dir.mkdir()
    rec_path = out_dir / "recording.mp4"
    rec_path.write_bytes(b"m" * 2048)

    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 2.5)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...AAAA",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )

    dc._finalize_bundle(
        out_dir=out_dir,
        recording_path=rec_path,
        task="sanitize-prompt",
        platform="ios",
        device_name="TestPhone",
        serial=raw_serial,
        started_at="2026-01-01T00:00:00+00:00",
        before_seq=0,
        base_url="http://127.0.0.1:8801",
        token=None,
        prompt=(
            f"Open app on {raw_serial} using Bearer prompt_secret_tok_123, "
            "sk-syntheticPromptKey9876, and /Users/tester/file.txt"
        ),
        trace_json=json.dumps([{"msg": f"active device {raw_serial}"}]),
        final_response=f"Completed for {raw_serial}",
        agent_status="ok",
    )

    meta_text = (out_dir / "meta.json").read_text(encoding="utf-8")
    meta = json.loads(meta_text)
    for leaked in (
        raw_serial,
        "prompt_secret_tok_123",
        "sk-syntheticPromptKey9876",
        "/Users/tester",
    ):
        assert leaked not in meta_text
    assert "...AAAA" in meta["prompt"]
    assert "Bearer [REDACTED]" in meta["prompt"]
    assert "[REDACTED]" in meta["prompt"]
    assert "~/file.txt" in meta["prompt"]

    trace_text = (out_dir / "agent_trace.json").read_text(encoding="utf-8")
    assert raw_serial not in trace_text
    trace_doc = json.loads(trace_text)
    assert trace_doc["trace"] == [{"msg": "active device ...AAAA"}]
    assert trace_doc["final_response"] == "Completed for ...AAAA"


def test_build_agent_trace_payload_rejects_symlinks_without_reading_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_target = tmp_path / "secret_target.json"
    secret_target.write_text('{"leaked": "MUST_NOT_BE_READ"}', encoding="utf-8")
    symlink_path = tmp_path / "trace_link.json"
    symlink_path.symlink_to(secret_target)

    broken_symlink = tmp_path / "broken_link.json"
    broken_symlink.symlink_to(tmp_path / "does_not_exist.json")

    def _fail_open(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("os.open must not be called for symlinks")

    monkeypatch.setattr(dc.os, "open", _fail_open)

    payload = dc._build_agent_trace_payload(trace_json=str(symlink_path))
    assert payload is not None
    assert payload["trace"] == {"parse_error": "symlink_not_allowed"}
    assert "MUST_NOT_BE_READ" not in json.dumps(payload)

    broken_payload = dc._build_agent_trace_payload(trace_json=str(broken_symlink))
    assert broken_payload is not None
    assert broken_payload["trace"] == {"parse_error": "symlink_not_allowed"}


def test_build_agent_trace_payload_rejects_oversized_and_non_regular_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized = tmp_path / "huge_trace.json"
    oversized.write_text(json.dumps({"data": "x" * 2048}), encoding="utf-8")

    subdir = tmp_path / "trace_dir"
    subdir.mkdir()

    def _fail_open(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("os.open must not be called for oversized or non-regular files")

    monkeypatch.setattr(dc.os, "open", _fail_open)

    oversized_payload = dc._build_agent_trace_payload(trace_json=str(oversized), max_bytes=512)
    assert oversized_payload is not None
    assert oversized_payload["trace"]["parse_error"] == "trace_file_too_large"
    assert oversized_payload["trace"]["max_bytes"] == 512
    assert oversized_payload["trace"]["file_bytes"] > 512

    dir_payload = dc._build_agent_trace_payload(trace_json=str(subdir), max_bytes=512)
    assert dir_payload is not None
    assert dir_payload["trace"] == {"parse_error": "not_a_regular_file"}


def test_sanitize_text_redacts_wifi_adb_android_serials_credentials_and_host_paths() -> None:
    github_pat = "github_pat_11ABCDEFG_syntheticTokenValue987654321"
    google_key = "AIzaSySyntheticGoogleApiKey1234567890"
    basic_b64 = "dXNlcjpzdXBlcnNlY3JldA=="
    sample = "\n".join(
        [
            "adb connect 192.168.1.42:5555",
            "url http://127.0.0.1:8801/api/devices/192.168.1.42%3A5555/wda/mjpeg",
            "usb R5CX123456A and emu emulator-5554",
            f"pat {github_pat} and gcp {google_key}",
            "x-api-key: synthetic-x-api-secret-999",
            f"Authorization: Basic {basic_b64}",
            f"Basic {basic_b64} vs Basic settings",
            "Cookie: session_id=abc123; csrf=xyz789",
            "Set-Cookie: sid=secret999; HttpOnly; Secure",
            "https://alice:hunter2@example.com/app?token=tok123&api_key=key456&safe=ok",
            "postgres://admin:dbpass123@db.local:5432/prod",
            "paths /private/var/mobile/app.log /root/.ssh/id_rsa C:\\Users\\alice\\trace.json",
            "safe https://example.com/home/dashboard",
        ]
    )

    cleaned = dc._sanitize_text(sample)

    for leaked in (
        "192.168.1.42:5555",
        "192.168.1.42%3A5555",
        "R5CX123456A",
        "emulator-5554",
        github_pat,
        google_key,
        "synthetic-x-api-secret-999",
        basic_b64,
        "session_id=abc123",
        "sid=secret999",
        "alice:hunter2",
        "tok123",
        "key456",
        "admin:dbpass123",
        "/private/var",
        "/root/",
        "C:\\Users\\alice",
    ):
        assert leaked not in cleaned, f"Leaked value remained: {leaked}"

    assert "127.0.0.1:8801" in cleaned
    assert "...5555" in cleaned
    assert "...456A" in cleaned
    assert "...5554" in cleaned
    assert "x-api-key: [REDACTED]" in cleaned
    assert "Authorization: Basic [REDACTED]" in cleaned
    assert "Basic [REDACTED] vs Basic settings" in cleaned
    assert "Cookie: [REDACTED]" in cleaned
    assert "Set-Cookie: [REDACTED]" in cleaned
    assert (
        "https://[REDACTED]@example.com/app?token=[REDACTED]&api_key=[REDACTED]&safe=ok"
        in cleaned
    )
    assert "postgres://[REDACTED]@db.local:5432/prod" in cleaned
    assert "<var>/mobile/app.log" in cleaned
    assert "~/.ssh/id_rsa" in cleaned
    assert "~\\trace.json" in cleaned
    assert "https://example.com/home/dashboard" in cleaned


def test_sanitize_value_expanded_keys_and_dict_key_redaction_with_collisions() -> None:
    raw_serial_1 = "MOCK-CUSTOM-SER-1111"
    raw_serial_2 = "MOCK-CUSTOM-SER-2222"
    raw = {
        "serial_number": raw_serial_1,
        "device_id": "R5CX123456A",
        "serials": [raw_serial_2, "192.168.1.42:5555"],
        "dsn": "https://pub@sentry.example.com/1",
        "sentry_dsn": "https://pub2@sentry.example.com/2",
        "database_url": "postgres://user:pass@localhost/db",
        "credentials": {"user": "alice", "pass": "secret"},
        "session_id": "sess_abcdef123456",
        "prompt_tokens": 120,
        "total_tokens": 340,
        "note": f"mentions {raw_serial_1} and {raw_serial_2}",
        "by_path": {
            "/Users/alice/report.json": "first",
            "/Users/bob/report.json": "second",
        },
        "by_key": {
            "sk-proj-secretKeyOne111": "v1",
            "sk-proj-secretKeyTwo222": "v2",
            "00008110-0011223344556677": "ios-entry",
        },
    }

    sanitized = dc._sanitize_value(raw)
    serialized = json.dumps(sanitized)

    for leaked in (
        raw_serial_1,
        raw_serial_2,
        "R5CX123456A",
        "192.168.1.42:5555",
        "sentry.example.com",
        "postgres://user:pass",
        "sess_abcdef123456",
        "/Users/alice",
        "/Users/bob",
        "sk-proj-secretKeyOne111",
        "sk-proj-secretKeyTwo222",
        "00008110-0011223344556677",
    ):
        assert leaked not in serialized, f"Leaked value remained: {leaked}"

    assert sanitized["serial_number"] == "...1111"
    assert sanitized["device_id"] == "...456A"
    assert sanitized["serials"] == ["...2222", "...5555"]
    for key in ("dsn", "sentry_dsn", "database_url", "credentials", "session_id"):
        assert sanitized[key] == "[REDACTED]"
    assert sanitized["prompt_tokens"] == 120
    assert sanitized["total_tokens"] == 340
    assert "...1111" in sanitized["note"] and "...2222" in sanitized["note"]
    assert sanitized["by_path"] == {
        "~/report.json": "first",
        "~/report.json#2": "second",
    }
    assert sanitized["by_key"] == {
        "[REDACTED]": "v1",
        "[REDACTED]#2": "v2",
        "...6677": "ios-entry",
    }


def test_cli_stderr_and_resolve_device_mask_raw_selectors_and_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_udid = "00008110-0011223344556677"
    with pytest.raises(ValueError) as exc_info:
        dc.resolve_device(_sample_devices(), raw_udid)
    assert raw_udid not in str(exc_info.value)
    assert "...6677" in str(exc_info.value)

    # main() sanitizes resolve_device and OSError paths/tokens on stderr
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(tmp_path / "dogfood"))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())

    rc = dc.main(["start", "--device", raw_udid, "--task", "err-check"])
    captured = capsys.readouterr()
    assert rc == 1
    assert raw_udid not in captured.err
    assert "...6677" in captured.err

    def _raise_os_error(_u: str, token: str | None = None) -> list[dict[str, Any]]:
        raise OSError("Cannot open /Users/alice/secret.pem with Bearer tok_secret_abc123")

    monkeypatch.setattr(dc, "fetch_devices", _raise_os_error)
    rc2 = dc.main(["start", "--device", "AAAA", "--task", "oserr-check"])
    captured2 = capsys.readouterr()
    assert rc2 == 1
    assert "/Users/alice" not in captured2.err
    assert "tok_secret_abc123" not in captured2.err
    assert "~/secret.pem" in captured2.err
    assert "Bearer [REDACTED]" in captured2.err

    # cmd_run() sanitizes wrapped command exception stderr
    raw_serial = "MOCK-IOS-UDID-0001-AAAA"

    class _FakeRec:
        pid = 91919

        def poll(self) -> int | None:
            return 0

        def send_signal(self, _sig: signal.Signals) -> None:
            pass

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeRec:
        Path(cmd[-1]).write_bytes(b"v" * 2048)
        return _FakeRec()

    def _boom_run(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            f"failed on {raw_serial} at /root/private/run.sh with sk-syntheticCmdErr1234"
        )

    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 0)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...AAAA",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 2.0)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(dc, "FIRST_FRAME_WAIT_TIMEOUT_SEC", 0.0)
    monkeypatch.setattr(dc.subprocess, "run", _boom_run)

    rc3 = dc.main(["run", "--device", "AAAA", "--task", "cmd-exc", "--", "boom"])
    captured3 = capsys.readouterr()
    assert rc3 == 1
    assert raw_serial not in captured3.err
    assert "/root/private" not in captured3.err
    assert "sk-syntheticCmdErr1234" not in captured3.err
    assert "...AAAA" in captured3.err
    assert "~/private/run.sh" in captured3.err
    assert "[REDACTED]" in captured3.err


def test_sanitize_task_slug_and_recorder_log_scrubbing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_udid = "00008110-0011223344556677"
    wifi_serial = "192.168.1.42:5555"
    slug = dc.sanitize_task_slug(f"audit-{raw_udid}-{wifi_serial}-R5CX123456A")
    assert raw_udid not in slug
    assert "192.168.1.42" not in slug
    assert "R5CX123456A" not in slug
    assert "6677" in slug

    out_dir = dc._create_output_dir(
        tmp_path / "dogfood",
        f"capture-{raw_udid}",
        serial=raw_udid,
    )
    assert raw_udid not in out_dir.name
    rec_path = out_dir / "recording.mp4"
    rec_path.write_bytes(b"v" * 2048)
    log_path = out_dir / "recorder.log"
    log_path.write_text(
        "\n".join(
            [
                f"Input #0, mpjpeg, from 'http://127.0.0.1:8801/api/devices/{raw_udid}/wda/mjpeg'",
                "INFO: scrcpy -s 192.168.1.42%3A5555 --record=/Users/alice/out.mp4",
                "Header Authorization: Bearer secret_rec_tok_999",
                "frame=   12 fps=4.0 q=28.0 size=128kB",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 3.0)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...6677",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )

    dc._finalize_bundle(
        out_dir=out_dir,
        recording_path=rec_path,
        task=f"capture-{raw_udid}",
        platform="ios",
        device_name="TestPhone",
        serial=raw_udid,
        started_at="2026-01-01T00:00:00+00:00",
        before_seq=0,
        base_url="http://127.0.0.1:8801",
        token=None,
    )

    meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
    assert raw_udid not in meta["task"]
    scrubbed_log = log_path.read_text(encoding="utf-8")
    assert raw_udid not in scrubbed_log
    assert "192.168.1.42" not in scrubbed_log
    assert "/Users/alice" not in scrubbed_log
    assert "secret_rec_tok_999" not in scrubbed_log
    assert "frame=   12 fps=4.0" in scrubbed_log
    assert "Bearer [REDACTED]" in scrubbed_log


def test_build_agent_trace_payload_handles_recursion_error_and_inline_size_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deeply_nested = "[" * 10000 + "]" * 10000
    payload = dc._build_agent_trace_payload(trace_json=deeply_nested)
    assert payload is not None
    assert isinstance(payload["trace"], dict)
    assert "parse_error" in payload["trace"]
    assert len(payload["trace"]["parse_error"]) <= 200

    # End-to-end _finalize_bundle still writes meta.json on RecursionError
    out_dir = tmp_path / "nested-bundle"
    out_dir.mkdir()
    rec_path = out_dir / "recording.mp4"
    rec_path.write_bytes(b"v" * 2048)
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 2.0)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...AAAA",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )
    dc._finalize_bundle(
        out_dir=out_dir,
        recording_path=rec_path,
        task="nested-json",
        platform="ios",
        device_name="TestPhone",
        serial="MOCK-IOS-UDID-0001-AAAA",
        started_at="2026-01-01T00:00:00+00:00",
        before_seq=0,
        base_url="http://127.0.0.1:8801",
        token=None,
        trace_json=deeply_nested,
    )
    assert (out_dir / "meta.json").exists()
    trace_doc = json.loads((out_dir / "agent_trace.json").read_text(encoding="utf-8"))
    assert "parse_error" in trace_doc["trace"]

    # Oversized inline payload rejected BEFORE calling json.loads()
    huge_inline = json.dumps({"blob": "x" * 2048})
    monkeypatch.setattr(
        dc.json,
        "loads",
        lambda *_a, **_kw: pytest.fail("json.loads must not be called for oversized inline input"),
    )
    capped = dc._build_agent_trace_payload(trace_json=huge_inline, max_bytes=512)
    assert capped is not None
    assert capped["trace"]["parse_error"] == "trace_payload_too_large"
    assert capped["trace"]["max_bytes"] == 512
    assert capped["trace"]["payload_bytes"] > 512


def test_read_bounded_trace_file_uses_o_nonblock_and_rejects_parent_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    regular = tmp_path / "regular_trace.json"
    regular.write_text('{"ok": true}', encoding="utf-8")

    observed_flags: list[int] = []
    real_open = os.open

    def _spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        observed_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(dc.os, "open", _spy_open)
    raw_text, err = dc._read_bounded_trace_file(str(regular), max_bytes=1024)
    assert err is None
    assert raw_text == '{"ok": true}'
    assert len(observed_flags) == 1
    expected_nonblock = getattr(os, "O_NONBLOCK", 0)
    expected_nofollow = getattr(os, "O_NOFOLLOW", 0)
    assert (observed_flags[0] & expected_nonblock) == expected_nonblock
    assert (observed_flags[0] & expected_nofollow) == expected_nofollow

    # Symlinked parent directory rejected before os.open
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    secret_file = real_dir / "trace.json"
    secret_file.write_text('{"secret": "nope"}', encoding="utf-8")
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)

    observed_flags.clear()
    raw_parent, err_parent = dc._read_bounded_trace_file(
        str(link_dir / "trace.json"), max_bytes=1024
    )
    assert raw_parent is None
    assert err_parent == {"parse_error": "symlink_not_allowed"}
    assert observed_flags == []

    # System root symlink helper allows macOS /var -> private/var, rejects others
    monkeypatch.setattr(dc.os, "readlink", lambda _p: "private/var")
    assert dc._is_system_root_symlink(Path("/var")) is True
    assert dc._is_system_root_symlink(tmp_path / "var") is False


def test_write_json_private_creates_file_with_0600_and_o_nofollow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_path = tmp_path / ".active_capture.json"
    calls: list[tuple[str, Any]] = []
    real_open = os.open
    real_fchmod = os.fchmod

    def _spy_open(path: Any, flags: int, mode: int = 0o777) -> int:
        calls.append(("open", (flags, mode)))
        return real_open(path, flags, mode)

    def _spy_fchmod(fd: int, mode: int) -> None:
        calls.append(("fchmod", mode))
        real_fchmod(fd, mode)

    monkeypatch.setattr(dc.os, "open", _spy_open)
    monkeypatch.setattr(dc.os, "fchmod", _spy_fchmod)

    dc._write_json(state_path, {"serial": "MOCK-SECRET-1234"}, private=True)

    assert len(calls) == 2
    assert calls[0][0] == "open"
    flags_used, mode_used = calls[0][1]
    assert mode_used == 0o600
    expected_nofollow = getattr(os, "O_NOFOLLOW", 0)
    assert (flags_used & expected_nofollow) == expected_nofollow
    assert calls[1] == ("fchmod", 0o600)
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert json.loads(state_path.read_text(encoding="utf-8")) == {"serial": "MOCK-SECRET-1234"}

    # Refuses to follow a pre-existing symlink when private=True
    if hasattr(os, "O_NOFOLLOW"):
        target = tmp_path / "target.json"
        target.write_text("original", encoding="utf-8")
        sym = tmp_path / "sym_state.json"
        sym.symlink_to(target)
        with pytest.raises(OSError):
            dc._write_json(sym, {"serial": "MOCK"}, private=True)
        assert target.read_text(encoding="utf-8") == "original"


def test_sanitize_text_and_value_cover_bare_jwt_lower_hex_serial_url_fragment_and_keys() -> None:
    bare_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyMTIzIn0.sig_part-9876-"
    bearer_jwt = "eyJhbGciOiJSUzI1NiJ9.eyJyb2xlIjoiYWRtaW4ifQ.bearerSig456"
    lower_serial_1 = "a1b2c3d4e5f60718"
    lower_serial_2 = "0123456789abcdef"
    sample = "\n".join(
        [
            f"bare token {bare_jwt}.",
            f"Authorization: Bearer {bearer_jwt}",
            f"adb -s {lower_serial_1} shell and path /api/devices/{lower_serial_2}/wda/mjpeg",
            "guards: deadbeef abcdefabcdefabcd 0123456789012345 fedcba9876543210fedcba9876543210",
            "ffmpeg: frame= 12 fps=4.0 q=28.0 size=128kB yuv420p h264_videotoolbox 0x7f8b1c004a00",
            "https://example.com/cb#access_token=frag_tok_123&id_token=frag_id_456&state=ok",
            "https://example.com/app?safe=1#jwt=frag_jwt_789",
        ]
    )

    cleaned = dc._sanitize_text(sample)

    for leaked in (
        bare_jwt,
        bearer_jwt,
        lower_serial_1,
        lower_serial_2,
        "frag_tok_123",
        "frag_id_456",
        "frag_jwt_789",
    ):
        assert leaked not in cleaned, f"Leaked value remained: {leaked}"

    assert "bare token [REDACTED]." in cleaned
    assert "Authorization: Bearer [REDACTED]" in cleaned
    assert "adb -s ...0718 shell" in cleaned
    assert "/api/devices/...cdef/wda/mjpeg" in cleaned
    # False-positive guards stay intact
    assert "deadbeef" in cleaned
    assert "abcdefabcdefabcd" in cleaned
    assert "0123456789012345" in cleaned
    assert "fedcba9876543210fedcba9876543210" in cleaned
    assert "frame= 12 fps=4.0 q=28.0 size=128kB yuv420p h264_videotoolbox 0x7f8b1c004a00" in cleaned
    assert (
        "https://example.com/cb#access_token=[REDACTED]&id_token=[REDACTED]&state=ok"
        in cleaned
    )
    assert "https://example.com/app?safe=1#jwt=[REDACTED]" in cleaned

    # Sensitive jwt and bearer dict keys (exact and compound)
    sanitized_dict = dc._sanitize_value(
        {
            "jwt": "raw-jwt-value",
            "bearer": "raw-bearer-value",
            "user_jwt": "compound-jwt-value",
            "auth_bearer": "compound-bearer-value",
            "JWT": "upper-jwt-value",
            "prompt_tokens": 42,
            "total_tokens": 99,
        }
    )
    for key in ("jwt", "bearer", "user_jwt", "auth_bearer", "JWT"):
        assert sanitized_dict[key] == "[REDACTED]"
    assert sanitized_dict["prompt_tokens"] == 42
    assert sanitized_dict["total_tokens"] == 99


def test_device_name_raw_serial_fallback_sanitized_in_start_and_finalize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw_serial = "a1b2c3d4e5f60718"
    dogfood_dir = tmp_path / "dogfood-device-name"
    alive_pids: set[int] = set()

    class _FakeProc:
        pid = 84848

    def _fake_launch(cmd: list[str], log_path: Path) -> _FakeProc:
        alive_pids.add(84848)
        rec_arg = next(p for p in cmd if p.startswith("--record="))
        Path(rec_arg.split("=", 1)[1]).write_bytes(b"v" * 2048)
        return _FakeProc()

    fallback_devices = [
        {"serial": raw_serial, "name": raw_serial, "os": "Android 15"},
    ]
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: fallback_devices)
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 0)
    monkeypatch.setattr(
        dc,
        "fetch_action_history_since",
        lambda _u, _s, before, token=None: {
            "serial_masked": "...0718",
            "before_seq": before,
            "after_seq": before,
            "count": 0,
            "failed_count": 0,
            "max_elapsed_ms": 0,
            "items": [],
        },
    )
    monkeypatch.setattr(dc, "probe_video_duration_sec", lambda _p: 2.0)
    monkeypatch.setattr(dc, "_launch_recorder", _fake_launch)
    monkeypatch.setattr(dc, "_is_pid_alive", lambda pid: pid in alive_pids)
    monkeypatch.setattr(dc, "_stop_pid", lambda pid: alive_pids.discard(pid))

    assert dc.main(["start", "--device", "0718", "--task", "fallback-name"]) == 0
    start_out = capsys.readouterr().out
    assert raw_serial not in start_out
    start_summary = json.loads(start_out)
    assert start_summary["device_name"] == "...0718"

    state_doc = json.loads((dogfood_dir / ".active_capture.json").read_text(encoding="utf-8"))
    assert state_doc["device_name"] == "...0718"

    # Also test direct _finalize_bundle with raw serial as device_name
    assert dc.main(["stop"]) == 0
    stop_out = capsys.readouterr().out
    assert raw_serial not in stop_out
    stop_summary = json.loads(stop_out)
    assert stop_summary["device_name"] == "...0718"
    meta_text = Path(stop_summary["meta_path"]).read_text(encoding="utf-8")
    assert raw_serial not in meta_text
    assert json.loads(meta_text)["device_name"] == "...0718"

    direct_dir = tmp_path / "direct-bundle"
    direct_dir.mkdir()
    direct_rec = direct_dir / "recording.mp4"
    direct_rec.write_bytes(b"v" * 2048)
    direct_summary = dc._finalize_bundle(
        out_dir=direct_dir,
        recording_path=direct_rec,
        task="direct-fallback",
        platform="android",
        device_name=raw_serial,
        serial=raw_serial,
        started_at="2026-01-01T00:00:00+00:00",
        before_seq=0,
        base_url="http://127.0.0.1:8801",
        token=None,
    )
    assert direct_summary["device_name"] == "...0718"
    direct_meta_text = (direct_dir / "meta.json").read_text(encoding="utf-8")
    assert raw_serial not in direct_meta_text
    assert json.loads(direct_meta_text)["device_name"] == "...0718"


def test_cmd_start_stops_recorder_on_state_write_oserror_and_suppresses_cleanup_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_dir = tmp_path / "dogfood-write-fail"
    signals_sent: list[signal.Signals] = []

    class _FakeRecorder:
        pid = 93939

        def __init__(self, *, fail_cleanup: bool = False) -> None:
            self._alive = True
            self._fail_cleanup = fail_cleanup

        def poll(self) -> int | None:
            if self._fail_cleanup:
                raise OSError("already exited")
            return None if self._alive else 0

        def send_signal(self, sig: signal.Signals) -> None:
            signals_sent.append(sig)
            self._alive = False

        def terminate(self) -> None:
            signals_sent.append(signal.SIGTERM)
            self._alive = False

        def kill(self) -> None:
            signals_sent.append(signal.SIGKILL)
            self._alive = False

        def wait(self, timeout: float | None = None) -> int:
            self._alive = False
            return 0

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(dc, "fetch_ephemeral_token", lambda _u: None)
    monkeypatch.setattr(dc, "fetch_devices", lambda _u, token=None: _sample_devices())
    monkeypatch.setattr(dc, "fetch_latest_seq", lambda _u, _s, token=None: 0)
    monkeypatch.setattr(
        dc,
        "_write_json",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )

    # Case 1: active recorder is stopped when _write_json raises OSError
    active_rec = _FakeRecorder()
    monkeypatch.setattr(dc, "_launch_recorder", lambda _cmd, _log: active_rec)
    with pytest.raises(OSError, match="disk full"):
        dc.cmd_start(device_query="BBBB", task="write-fail", max_seconds=60)
    assert active_rec._alive is False
    assert signal.SIGINT in signals_sent

    # Case 2: secondary OSError from already-exited recorder does not mask original write error
    exited_rec = _FakeRecorder(fail_cleanup=True)
    monkeypatch.setattr(dc, "_launch_recorder", lambda _cmd, _log: exited_rec)
    with pytest.raises(OSError, match="disk full"):
        dc.cmd_start(device_query="BBBB", task="write-fail-2", max_seconds=60)


def test_read_private_json_text_and_state_commands_reject_symlinks_and_non_regular_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. _read_private_json_text uses O_NOFOLLOW and reads regular files
    regular = tmp_path / "regular_state.json"
    regular.write_text('{"pid": 123}', encoding="utf-8")
    observed_flags: list[int] = []
    real_open = os.open

    def _spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        observed_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(dc.os, "open", _spy_open)
    assert dc._read_private_json_text(regular) == '{"pid": 123}'
    expected_nofollow = getattr(os, "O_NOFOLLOW", 0)
    assert len(observed_flags) == 1
    assert (observed_flags[0] & expected_nofollow) == expected_nofollow
    monkeypatch.setattr(dc.os, "open", real_open)

    # 2. Symlinked .active_capture.json rejected by cmd_start and cmd_stop without reading target
    dogfood_dir = tmp_path / "dogfood-symlink"
    dogfood_dir.mkdir()
    target = tmp_path / "secret_target.json"
    target_content = json.dumps(
        {
            "pid": 12345,
            "output_dir": str(tmp_path),
            "recording_path": str(tmp_path / "rec.mp4"),
        }
    )
    target.write_text(target_content, encoding="utf-8")
    state_link = dogfood_dir / ".active_capture.json"
    state_link.symlink_to(target)

    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_dir))
    monkeypatch.setattr(
        dc,
        "_launch_recorder",
        lambda *_a, **_kw: pytest.fail("recorder must not launch when state is a symlink"),
    )

    with pytest.raises(RuntimeError, match="Refusing symlink or non-regular"):
        dc.cmd_start(device_query="BBBB", task="symlink-start", max_seconds=60)
    assert target.exists()
    assert target.read_text(encoding="utf-8") == target_content

    with pytest.raises(RuntimeError, match="Refusing symlink or non-regular"):
        dc.cmd_stop()
    assert target.exists()
    assert target.read_text(encoding="utf-8") == target_content

    # 3. Non-regular directory at .active_capture.json is also rejected
    dir_dogfood = tmp_path / "dogfood-dir-state"
    dir_dogfood.mkdir()
    (dir_dogfood / ".active_capture.json").mkdir()
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dir_dogfood))

    with pytest.raises(RuntimeError, match="Refusing symlink or non-regular"):
        dc.cmd_start(device_query="BBBB", task="dir-start", max_seconds=60)
    with pytest.raises(RuntimeError, match="Refusing symlink or non-regular"):
        dc.cmd_stop()



