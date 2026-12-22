"""Unit/contract tests for Read-Only /api/dogfood/* endpoints."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app


def _write_bundle(
    dogfood_root: Path,
    bundle_id: str,
    *,
    meta: dict | None = None,
    history: dict | None = None,
    mp4: bytes | None = b"fake-mp4-bytes",
    log: bytes | None = b"internal ffmpeg log",
) -> Path:
    bdir = dogfood_root / bundle_id
    bdir.mkdir(parents=True, exist_ok=True)
    if meta is not None:
        (bdir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if history is not None:
        (bdir / "action_history.json").write_text(json.dumps(history), encoding="utf-8")
    if mp4 is not None:
        (bdir / "recording.mp4").write_bytes(mp4)
    if log is not None:
        (bdir / "recorder.log").write_bytes(log)
    return bdir


def test_dogfood_status_idle_recording_stale_and_sanitization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_root = tmp_path / "dogfood"
    dogfood_root.mkdir()
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_root))

    raw_serial = "SECRET-UDID-1234-9999"
    # Legacy bundle without recording_started_at_epoch (like smoke_capture_ios)
    _write_bundle(
        dogfood_root,
        "20261221_230304_legacy_smoke",
        meta={
            "task": "legacy_smoke",
            "platform": "ios",
            "device_name": "TestPhone",
            "serial": raw_serial,
            "started_at": "2026-12-21T23:03:04+00:00",
            "ended_at": "2026-12-21T23:03:07+00:00",
            "video_bytes": 14,
            "video_duration_sec": 1.0,
            "action_history_count": 1,
            "action_history_failed_count": 0,
            "output_dir": "/Users/alice/devicelab/audit_output/dogfood/x",
        },
        history={
            "serial": raw_serial,
            "count": 1,
            "items": [
                {
                    "seq": 1,
                    "serial": raw_serial,
                    "action": "open_app",
                    "ok": True,
                    "elapsed_ms": 120,
                    "summary": "path=/Users/alice/tmp/file",
                }
            ],
        },
    )

    app = create_app(output_dir=tmp_path)
    with TestClient(app) as client:
        # 1. Idle state
        r = client.get("/api/dogfood/status?limit=5")
        assert r.status_code == 200
        body = r.json()
        raw_text = json.dumps(body)
        assert body["state"] == "idle"
        assert body["active"] is None
        assert body["progress"] is None
        assert raw_serial not in raw_text
        assert "/Users/alice" not in raw_text
        assert len(body["recent_bundles"]) == 1
        lb = body["recent_bundles"][0]
        assert lb["bundle_id"] == "20261221_230304_legacy_smoke"
        assert lb["serial_masked"] == "...9999"
        assert lb["recording_started_at_epoch"] is None
        assert lb["has_mp4"] is True
        assert lb["has_meta"] is True
        assert lb["has_action_history"] is True

        # 2. Recording state with live PID (current process pid)
        store = app.state.action_history_store
        store._db_path = tmp_path / "action_history.db"
        store._enabled = True
        store.record(
            raw_serial,
            "tap_element",
            ok=True,
            elapsed_ms=40,
            caller="mcp",
            summary="ok",
        )
        active_path = dogfood_root / ".active_capture.json"
        active_path.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "task": "live_test",
                    "platform": "ios",
                    "device_name": "TestPhone",
                    "serial": raw_serial,
                    "serial_masked": "...9999",
                    "started_at": "2026-12-22T00:00:00+00:00",
                    "max_seconds": 180,
                    "before_seq": 0,
                    "output_dir": "/Users/alice/secret",
                    "recording_path": "/Users/alice/secret/rec.mp4",
                    "base_url": "http://127.0.0.1:8801",
                }
            ),
            encoding="utf-8",
        )
        r_rec = client.get("/api/dogfood/status?limit=5")
        assert r_rec.status_code == 200
        rec_body = r_rec.json()
        rec_text = json.dumps(rec_body)
        assert rec_body["state"] == "recording"
        assert rec_body["active"]["task"] == "live_test"
        assert "pid" not in rec_body["active"]
        assert "base_url" not in rec_body["active"]
        assert raw_serial not in rec_text
        assert "/Users/alice" not in rec_text
        assert rec_body["progress"]["count"] == 1
        assert rec_body["progress"]["latest_items"][0]["serial_masked"] == "...9999"

        # 3. Stale state with dead PID
        active_path.write_text(
            json.dumps(
                {
                    "pid": 999999,
                    "task": "stale_test",
                    "platform": "android",
                    "device_name": "TestDroid",
                    "serial": raw_serial,
                    "serial_masked": "...9999",
                    "before_seq": 0,
                }
            ),
            encoding="utf-8",
        )
        r_stale = client.get("/api/dogfood/status?limit=5")
        assert r_stale.status_code == 200
        assert r_stale.json()["state"] == "stale"

        # 4. bundle-json sanitization & 404
        r_bj = client.get("/api/dogfood/bundles/20261221_230304_legacy_smoke/bundle-json")
        assert r_bj.status_code == 200
        bj_text = json.dumps(r_bj.json())
        assert raw_serial not in bj_text
        assert "/Users/alice" not in bj_text
        assert client.get("/api/dogfood/bundles/does_not_exist/bundle-json").status_code == 404
        assert (
            client.get("/api/dogfood/bundles/.active_capture.json/bundle-json").status_code == 404
        )

        # 5. files/{filename} whitelist & path traversal rejection
        assert (
            client.get(
                "/api/dogfood/bundles/20261221_230304_legacy_smoke/files/recording.mp4"
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/dogfood/bundles/20261221_230304_legacy_smoke/files/meta.json"
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/dogfood/bundles/20261221_230304_legacy_smoke/files/action_history.json"
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/dogfood/bundles/20261221_230304_legacy_smoke/files/recorder.log"
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/dogfood/bundles/..%2F..%2Fetc/files/meta.json"
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/dogfood/bundles/.active_capture.json/files/meta.json"
            ).status_code
            == 404
        )
