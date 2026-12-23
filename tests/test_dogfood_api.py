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


def _setup_dogfood_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, TestClient]:
    dogfood_root = tmp_path / "dogfood"
    dogfood_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setenv("DEVICELAB_DOGFOOD_DIR", str(dogfood_root))
    app = create_app(output_dir=tmp_path)
    return dogfood_root, TestClient(app)


@pytest.mark.parametrize(
    "malicious_segment",
    [
        "%2e%2e",
        "%2e%2e%2foutside",
        "%252e%252e",
        "%5c",
    ],
)
def test_dogfood_encoded_traversal_rejected_with_404(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    malicious_segment: str,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    valid_bundle_id = "20261222_010000_valid_bundle"
    _write_bundle(
        dogfood_root,
        valid_bundle_id,
        meta={"task": "valid", "platform": "ios"},
        history={"count": 0, "items": []},
    )

    with client:
        assert (
            client.get(f"/api/dogfood/bundles/{malicious_segment}/bundle-json").status_code
            == 404
        )
        assert (
            client.get(f"/api/dogfood/bundles/{malicious_segment}/files/meta.json").status_code
            == 404
        )
        assert (
            client.get(
                f"/api/dogfood/bundles/{valid_bundle_id}/files/{malicious_segment}"
            ).status_code
            == 404
        )


def test_dogfood_bundle_id_length_and_status_limit_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    max_len_id = "a" * 128
    over_len_id = "a" * 129
    _write_bundle(
        dogfood_root,
        max_len_id,
        meta={"task": "boundary_128", "platform": "android"},
        history={"count": 0, "items": []},
    )

    with client:
        assert client.get(f"/api/dogfood/bundles/{max_len_id}/bundle-json").status_code == 200
        assert client.get(f"/api/dogfood/bundles/{max_len_id}/files/meta.json").status_code == 200

        assert client.get(f"/api/dogfood/bundles/{over_len_id}/bundle-json").status_code == 404
        assert client.get(f"/api/dogfood/bundles/{over_len_id}/files/meta.json").status_code == 404

        assert client.get("/api/dogfood/status?limit=0").status_code == 422
        assert client.get("/api/dogfood/status?limit=21").status_code == 422
        assert client.get("/api/dogfood/status?limit=1").status_code == 200
        assert client.get("/api/dogfood/status?limit=20").status_code == 200


def test_dogfood_symlink_confinement_rejects_outside_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)

    outside_dir = tmp_path / "outside"
    outside_bundle = outside_dir / "secret_bundle"
    outside_bundle.mkdir(parents=True)
    (outside_bundle / "meta.json").write_text(
        json.dumps({"task": "escaped_dir", "platform": "ios"}),
        encoding="utf-8",
    )
    (outside_bundle / "action_history.json").write_text(
        json.dumps({"count": 1, "items": []}),
        encoding="utf-8",
    )
    (outside_bundle / "recording.mp4").write_bytes(b"outside-mp4")

    outside_meta = outside_dir / "outside_meta.json"
    outside_meta.write_text(
        json.dumps({"task": "escaped_file_meta", "platform": "android"}),
        encoding="utf-8",
    )
    outside_history = outside_dir / "outside_history.json"
    outside_history.write_text(
        json.dumps({"count": 2, "items": []}),
        encoding="utf-8",
    )
    outside_active = outside_dir / "outside_active.json"
    outside_active.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "task": "escaped_active_capture",
                "platform": "ios",
                "device_name": "OutsidePhone",
                "serial": "MOCK-OUTSIDE-9999",
            }
        ),
        encoding="utf-8",
    )

    # 1. Valid in-root bundle
    _write_bundle(
        dogfood_root,
        "20261222_020000_in_root",
        meta={"task": "in_root_ok", "platform": "ios"},
        history={"count": 0, "items": []},
    )

    # 2. Directory symlink pointing outside DEVICELAB_DOGFOOD_DIR
    (dogfood_root / "20261222_020001_escaped_dir").symlink_to(
        outside_bundle,
        target_is_directory=True,
    )

    # 3. Bundle directory inside root whose meta.json and action_history.json escape root
    escaped_files_dir = dogfood_root / "20261222_020002_escaped_files"
    escaped_files_dir.mkdir()
    (escaped_files_dir / "meta.json").symlink_to(outside_meta)
    (escaped_files_dir / "action_history.json").symlink_to(outside_history)

    # 4. Symlinked .active_capture.json pointing outside root
    (dogfood_root / ".active_capture.json").symlink_to(outside_active)

    with client:
        r_status = client.get("/api/dogfood/status?limit=10")
        assert r_status.status_code == 200
        status_body = r_status.json()
        assert status_body["state"] == "idle"
        assert status_body["active"] is None
        assert status_body["progress"] is None

        bundles_by_id = {b["bundle_id"]: b for b in status_body["recent_bundles"]}
        assert "20261222_020000_in_root" in bundles_by_id
        assert "20261222_020001_escaped_dir" not in bundles_by_id
        assert "20261222_020002_escaped_files" in bundles_by_id
        assert bundles_by_id["20261222_020002_escaped_files"]["has_meta"] is False
        assert bundles_by_id["20261222_020002_escaped_files"]["has_action_history"] is False

        # Escaped directory bundle endpoints must return 404
        assert (
            client.get("/api/dogfood/bundles/20261222_020001_escaped_dir/bundle-json").status_code
            == 404
        )
        for filename in ("meta.json", "action_history.json", "recording.mp4"):
            assert (
                client.get(
                    f"/api/dogfood/bundles/20261222_020001_escaped_dir/files/{filename}"
                ).status_code
                == 404
            )

        # Escaped file symlinks inside an in-root bundle directory must return 404
        assert (
            client.get(
                "/api/dogfood/bundles/20261222_020002_escaped_files/bundle-json"
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/dogfood/bundles/20261222_020002_escaped_files/files/meta.json"
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/dogfood/bundles/20261222_020002_escaped_files/files/action_history.json"
            ).status_code
            == 404
        )


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        b"{not valid json",
        b"[1, 2, 3]",
        b"\xff\xfe\x00\x80",
    ],
    ids=["invalid_json", "non_dict_json", "non_utf8_bytes"],
)
def test_dogfood_malformed_meta_and_active_capture_degrade_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_payload: bytes,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    bundle_id = "20261222_030000_malformed_meta"
    bdir = dogfood_root / bundle_id
    bdir.mkdir()
    (bdir / "meta.json").write_bytes(corrupt_payload)
    (dogfood_root / ".active_capture.json").write_bytes(corrupt_payload)

    with client:
        r_status = client.get("/api/dogfood/status?limit=5")
        assert r_status.status_code == 200
        status_body = r_status.json()
        assert status_body["state"] == "idle"
        assert status_body["active"] is None
        assert status_body["progress"] is None
        assert len(status_body["recent_bundles"]) == 1
        assert status_body["recent_bundles"][0]["bundle_id"] == bundle_id
        assert status_body["recent_bundles"][0]["has_meta"] is False

        r_bj = client.get(f"/api/dogfood/bundles/{bundle_id}/bundle-json")
        assert r_bj.status_code == 200
        bj_body = r_bj.json()
        assert bj_body["bundle_id"] == bundle_id
        assert bj_body["meta"] is None
        assert bj_body["action_history"] is None


@pytest.mark.parametrize(
    "corrupt_payload",
    [
        b"{broken action history",
        b"[1, 2, 3]",
        b"\xff\xfe\x00\x80",
    ],
    ids=["invalid_json", "non_dict_json", "non_utf8_bytes"],
)
def test_dogfood_malformed_action_history_returns_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_payload: bytes,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    bundle_id = "20261222_040000_malformed_history"
    bdir = _write_bundle(
        dogfood_root,
        bundle_id,
        meta={"task": "malformed_history_test", "platform": "ios"},
        history=None,
    )
    (bdir / "action_history.json").write_bytes(corrupt_payload)

    with client:
        r_bj = client.get(f"/api/dogfood/bundles/{bundle_id}/bundle-json")
        assert r_bj.status_code == 200
        bj_body = r_bj.json()
        assert bj_body["meta"]["task"] == "malformed_history_test"
        assert bj_body["action_history"] is None


def test_dogfood_large_action_history_sanitized_and_responsive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    bundle_id = "20261222_050000_large_history"
    raw_serial = "MOCK-LARGE-SERIAL-9999"
    padding = "x" * 450
    item_count = 4500
    large_history = {
        "serial": raw_serial,
        "count": item_count,
        "items": [
            {
                "seq": idx,
                "serial": raw_serial,
                "action": "tap_element",
                "ok": True,
                "elapsed_ms": 25,
                "summary": f"path=/Users/alice/tmp/item_{idx} {padding}",
            }
            for idx in range(item_count)
        ],
    }
    bdir = _write_bundle(
        dogfood_root,
        bundle_id,
        meta={
            "task": "large_history_test",
            "platform": "android",
            "serial": raw_serial,
            "action_history_count": item_count,
        },
        history=large_history,
    )
    assert (bdir / "action_history.json").stat().st_size > 2 * 1024 * 1024

    with client:
        r_status = client.get("/api/dogfood/status?limit=5")
        assert r_status.status_code == 200
        status_body = r_status.json()
        assert status_body["state"] == "idle"
        assert len(status_body["recent_bundles"]) == 1
        assert status_body["recent_bundles"][0]["bundle_id"] == bundle_id
        assert status_body["recent_bundles"][0]["has_action_history"] is True

        r_bj = client.get(f"/api/dogfood/bundles/{bundle_id}/bundle-json")
        assert r_bj.status_code == 200
        bj_body = r_bj.json()
        assert bj_body["meta"]["serial_masked"] == "...9999"
        assert bj_body["action_history"]["count"] == item_count
        assert bj_body["action_history"]["serial_masked"] == "...9999"
        assert "serial" not in bj_body["action_history"]
        assert len(bj_body["action_history"]["items"]) == item_count
        first_item = bj_body["action_history"]["items"][0]
        assert first_item["serial_masked"] == "...9999"
        assert "serial" not in first_item
        assert first_item["summary"].startswith("path=~/tmp/item_0 ")
        assert raw_serial not in r_bj.text
        assert "/Users/alice" not in r_bj.text


def test_dogfood_files_json_routes_sanitize_and_reject_invalid_without_raw_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.api_server as api_server_mod

    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    raw_serial = "MOCK-SECRET-UDID-7788"
    bundle_id = "20261222_050000_sanitize_files"
    _write_bundle(
        dogfood_root,
        bundle_id,
        meta={
            "task": "sanitize_files",
            "platform": "ios",
            "serial": raw_serial,
            "output_dir": "/Users/bob/devicelab/audit_output/dogfood/x",
            "note": "saved at /Users/bob/tmp/note.txt",
        },
        history={
            "serial": raw_serial,
            "count": 1,
            "items": [
                {
                    "seq": 1,
                    "serial": raw_serial,
                    "summary": "path=/Users/bob/tmp/step1",
                }
            ],
        },
        mp4=b"0123456789mp4bytes",
    )

    corrupt_id = "20261222_050001_corrupt_files"
    corrupt_dir = dogfood_root / corrupt_id
    corrupt_dir.mkdir()
    (corrupt_dir / "meta.json").write_text('{"serial":"LEAK-RAW-9999", broken', encoding="utf-8")
    (corrupt_dir / "action_history.json").write_bytes(b"\xff\xfe{bad-utf8}")

    oversize_id = "20261222_050002_oversize_files"
    oversize_dir = dogfood_root / oversize_id
    oversize_dir.mkdir()
    monkeypatch.setattr(api_server_mod, "_DOGFOOD_MAX_JSON_BYTES", 64)
    (oversize_dir / "meta.json").write_text(
        json.dumps({"serial": raw_serial, "padding": "x" * 128}), encoding="utf-8"
    )
    (oversize_dir / "action_history.json").write_text(
        json.dumps({"serial": raw_serial, "padding": "y" * 128}), encoding="utf-8"
    )

    with client:
        # 1. Oversize JSON rejected with 413 (no raw leak)
        r_big_meta = client.get(f"/api/dogfood/bundles/{oversize_id}/files/meta.json")
        assert r_big_meta.status_code == 413
        assert raw_serial not in r_big_meta.text
        r_big_hist = client.get(f"/api/dogfood/bundles/{oversize_id}/files/action_history.json")
        assert r_big_hist.status_code == 413
        assert raw_serial not in r_big_hist.text

        # Restore limit for normal/corrupt checks
        monkeypatch.setattr(api_server_mod, "_DOGFOOD_MAX_JSON_BYTES", 16 * 1024 * 1024)

        # 2. Valid JSON files are sanitized
        r_meta = client.get(f"/api/dogfood/bundles/{bundle_id}/files/meta.json")
        assert r_meta.status_code == 200
        assert raw_serial not in r_meta.text
        assert "/Users/bob" not in r_meta.text
        meta_body = r_meta.json()
        assert meta_body["serial_masked"] == "...7788"
        assert "serial" not in meta_body
        assert "output_dir" not in meta_body
        assert "~/tmp/note.txt" in meta_body["note"]

        r_hist = client.get(f"/api/dogfood/bundles/{bundle_id}/files/action_history.json")
        assert r_hist.status_code == 200
        assert raw_serial not in r_hist.text
        assert "/Users/bob" not in r_hist.text
        hist_body = r_hist.json()
        assert hist_body["serial_masked"] == "...7788"
        assert "serial" not in hist_body
        assert hist_body["items"][0]["summary"] == "path=~/tmp/step1"

        # 3. Corrupt / non-UTF-8 JSON returns 422 without raw body leak
        r_bad_meta = client.get(f"/api/dogfood/bundles/{corrupt_id}/files/meta.json")
        assert r_bad_meta.status_code == 422
        assert "LEAK-RAW-9999" not in r_bad_meta.text
        r_bad_hist = client.get(f"/api/dogfood/bundles/{corrupt_id}/files/action_history.json")
        assert r_bad_hist.status_code == 422

        # 4. Non-JSON recording.mp4 preserves binary FileResponse behavior
        r_mp4 = client.get(f"/api/dogfood/bundles/{bundle_id}/files/recording.mp4")
        assert r_mp4.status_code == 200
        assert r_mp4.headers["content-type"].startswith("video/mp4")
        assert r_mp4.content == b"0123456789mp4bytes"


def test_dogfood_circular_symlinks_do_not_return_500(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)

    _write_bundle(
        dogfood_root,
        "20261222_060000_valid_bundle",
        meta={"task": "ok", "platform": "ios"},
        history={"count": 0, "items": []},
    )

    # Circular directory symlinks
    loop_a = dogfood_root / "20261222_060001_loop_a"
    loop_b = dogfood_root / "20261222_060002_loop_b"
    loop_a.symlink_to(loop_b, target_is_directory=True)
    loop_b.symlink_to(loop_a, target_is_directory=True)

    # Circular file symlink for meta.json inside a normal bundle dir
    loop_meta_dir = dogfood_root / "20261222_060003_loop_meta"
    loop_meta_dir.mkdir()
    m1 = loop_meta_dir / "meta.json"
    m2 = loop_meta_dir / "meta_alt.json"
    m1.symlink_to(m2)
    m2.symlink_to(m1)

    # Circular .active_capture.json symlink
    act_a = dogfood_root / ".active_capture.json"
    act_b = dogfood_root / ".active_capture_alt.json"
    act_a.symlink_to(act_b)
    act_b.symlink_to(act_a)

    with client:
        r_status = client.get("/api/dogfood/status?limit=10")
        assert r_status.status_code == 200
        body = r_status.json()
        assert body["state"] == "idle"
        ids = {b["bundle_id"] for b in body["recent_bundles"]}
        assert "20261222_060000_valid_bundle" in ids
        assert "20261222_060001_loop_a" not in ids
        assert "20261222_060002_loop_b" not in ids
        assert "20261222_060003_loop_meta" in ids

        assert (
            client.get("/api/dogfood/bundles/20261222_060001_loop_a/bundle-json").status_code
            == 404
        )
        assert (
            client.get("/api/dogfood/bundles/20261222_060003_loop_meta/files/meta.json").status_code
            == 404
        )


def test_dogfood_deeply_nested_json_bounded_without_recursion_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.api_server import _sanitize_dogfood_value

    nested: dict = {"leaf": "ok"}
    for _ in range(70):
        nested = {"child": nested}

    sanitized = _sanitize_dogfood_value(nested)
    assert isinstance(sanitized, dict)
    cur = sanitized
    depth = 0
    while isinstance(cur, dict) and "child" in cur:
        cur = cur["child"]
        depth += 1
    assert cur == "<max_depth>"
    assert depth <= 32

    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    bundle_id = "20261222_070000_deep_json"
    _write_bundle(
        dogfood_root,
        bundle_id,
        meta={"task": "deep", "payload": nested},
        history={"count": 0, "items": [], "deep": nested},
    )

    with client:
        r_bj = client.get(f"/api/dogfood/bundles/{bundle_id}/bundle-json")
        assert r_bj.status_code == 200
        assert "<max_depth>" in r_bj.text

        r_meta = client.get(f"/api/dogfood/bundles/{bundle_id}/files/meta.json")
        assert r_meta.status_code == 200
        assert "<max_depth>" in r_meta.text




def test_dogfood_bundle_json_includes_sanitized_agent_trace_when_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dogfood_root, client = _setup_dogfood_env(tmp_path, monkeypatch)
    raw_serial = "MOCK-SECRET-UDID-4455"

    with_trace_id = "20261222_080000_with_trace"
    with_dir = _write_bundle(
        dogfood_root,
        with_trace_id,
        meta={"task": "with_trace", "platform": "ios", "prompt": "check price"},
        history={"count": 0, "items": []},
    )
    (with_dir / "agent_trace.json").write_text(
        json.dumps(
            {
                "agent_status": "ok",
                "final_response": "done for /Users/alice/tmp/out",
                "trace": [{"serial": raw_serial, "tool": "get_screenshot"}],
            }
        ),
        encoding="utf-8",
    )

    no_trace_id = "20261222_080001_no_trace"
    _write_bundle(
        dogfood_root,
        no_trace_id,
        meta={"task": "no_trace", "platform": "ios"},
        history={"count": 0, "items": []},
    )

    with client:
        r_with = client.get(f"/api/dogfood/bundles/{with_trace_id}/bundle-json")
        assert r_with.status_code == 200
        assert raw_serial not in r_with.text
        assert "/Users/alice" not in r_with.text
        body_with = r_with.json()
        assert body_with["meta"]["prompt"] == "check price"
        assert body_with["agent_trace"]["agent_status"] == "ok"
        assert "~/tmp/out" in body_with["agent_trace"]["final_response"]
        assert body_with["agent_trace"]["trace"][0]["serial_masked"] == "...4455"
        assert "serial" not in body_with["agent_trace"]["trace"][0]

        r_without = client.get(f"/api/dogfood/bundles/{no_trace_id}/bundle-json")
        assert r_without.status_code == 200
        assert "agent_trace" not in r_without.json()
