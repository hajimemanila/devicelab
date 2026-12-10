"""Security, UI compression, black screen, API routes, and static repo hygiene tests."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from starlette.websockets import WebSocketDisconnect

from backend.api_server import create_app, encode_preview_image
from backend.core.drivers.android_adb import (
    build_cdp_forward_cmd,
    build_cdp_remove_cmd,
    parse_thermal_headroom,
    resolve_adb_bin,
)
from backend.core.drivers.base import compress_ui_xml, is_black_screen
from backend.core.scrcpy_stream import (
    build_scrcpy_server_args,
    extract_jpegs_from_buffer,
    pack_h264_ws_frame,
)
from backend.core.security import validate_keycode, validate_serial, validate_url

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_compress_ui_xml_preserves_empty_interactive_widgets() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <hierarchy>
      <node class="android.widget.FrameLayout" text="" content-desc="" clickable="false">
        <node class="android.widget.EditText" text="" content-desc="" clickable="true" />
        <node class="android.widget.Switch" text="" content-desc="" clickable="false" />
        <node class="android.widget.RadioButton" text="" content-desc="" clickable="false" />
        <node class="android.widget.TextView" text="" content-desc="" clickable="false" />
      </node>
    </hierarchy>
    """
    nodes = compress_ui_xml(xml)
    classes = [n.cls for n in nodes]
    assert "android.widget.EditText" in classes
    assert "android.widget.Switch" in classes
    assert "android.widget.RadioButton" in classes
    assert "android.widget.TextView" not in classes


def test_is_black_screen_detection() -> None:
    black = Image.new("RGB", (60, 100), color=(0, 0, 0))
    b_buf = io.BytesIO()
    black.save(b_buf, format="PNG")
    assert is_black_screen(b_buf.getvalue()) is True

    lit = Image.new("RGB", (60, 100), color=(30, 60, 120))
    l_buf = io.BytesIO()
    lit.save(l_buf, format="PNG")
    assert is_black_screen(l_buf.getvalue()) is False


def test_input_validation_rejects_injection_and_unsafe_urls() -> None:
    assert validate_serial("mock-android-01") == "mock-android-01"
    for bad_serial in ["abc;rm -rf /", "../etc/passwd", "dev$(whoami)", ""]:
        with pytest.raises(ValueError):
            validate_serial(bad_serial)

    assert validate_url("http://localhost:3000/checkout") == "http://localhost:3000/checkout"
    for bad_url in ["file:///etc/passwd", "javascript:alert(1)", "http://localhost:3000\nbad", ""]:
        with pytest.raises(ValueError):
            validate_url(bad_url)


def test_api_auth_and_write_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(driver_mode="mock", api_token="test-secret-token", output_dir=tmp_path)
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert 'meta name="devicelab-token" content="test-secret-token"' in home.text

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/devices").status_code == 200

    # Unauthenticated mutating call must be rejected
    unauth = client.post("/api/qa/sync", json={"url": "http://localhost:3000/checkout"})
    assert unauth.status_code == 401

    headers = {"Authorization": "Bearer test-secret-token"}
    sync = client.post(
        "/api/qa/sync", json={"url": "http://localhost:3000/checkout"}, headers=headers
    )
    assert sync.status_code == 200
    assert len(sync.json()) == 4

    bundle = client.post(
        "/api/audit-bundle",
        json={"url": "http://localhost:3000/checkout", "scope": "issues", "sheet_mode": "single"},
        headers=headers,
    )
    assert bundle.status_code == 200
    b_data = bundle.json()
    sheet_resp = client.get(
        f"/api/audit-bundle/{b_data['bundle_id']}/file/{b_data['contact_sheet_files'][0]}"
    )
    assert sheet_resp.status_code == 200
    assert sheet_resp.headers["content-type"] == "image/png"

    dispatch = client.post(
        "/api/fleet/dispatch",
        json={"instruction": "全端末で /checkout を並列検証", "wait": True},
        headers=headers,
    )
    assert dispatch.status_code == 200
    assert len(dispatch.json()) == 4

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    assert (
        client.post(
            "/api/hardware/mock-android-01/vbus-cycle", json={"delay_sec": 3}, headers=headers
        ).status_code
        == 403
    )

    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "1")
    vbus_ok = client.post(
        "/api/hardware/mock-android-01/vbus-cycle", json={"delay_sec": 3}, headers=headers
    )
    assert vbus_ok.status_code == 200
    assert vbus_ok.json()["status"] == "ok"


def test_android_cdp_forward_commands() -> None:
    fwd = build_cdp_forward_cmd("adb", "mock-android-01")
    assert fwd == [
        "adb",
        "-s",
        "mock-android-01",
        "forward",
        "tcp:0",
        "localabstract:chrome_devtools_remote",
    ]
    rem = build_cdp_remove_cmd("adb", "mock-android-01", 51234)
    assert rem == ["adb", "-s", "mock-android-01", "forward", "--remove", "tcp:51234"]
    assert resolve_adb_bin("adb")
    assert parse_thermal_headroom("Headroom in 10 seconds: 0.29790002\n") == 0.2979
    assert parse_thermal_headroom("") == 1.0


def test_screenshot_preview_resize_and_cache(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token="test-secret-token", output_dir=tmp_path)
    client = TestClient(app)

    webp_resp = client.get("/api/devices/mock-android-01/screenshot")
    assert webp_resp.status_code == 200
    assert webp_resp.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(webp_resp.content)) as im:
        assert im.format == "WEBP"
        assert max(im.width, im.height) <= 480

    raw_resp = client.get("/api/devices/mock-android-01/screenshot?max_edge=0&format=png")
    assert raw_resp.status_code == 200
    assert raw_resp.headers["content-type"] == "image/png"
    assert len(webp_resp.content) < len(raw_resp.content)

    # Large 1200x2670 synthetic PNG shrinks to max edge 480 WebP
    large = Image.new("RGB", (1200, 2670), color=(24, 48, 96))
    buf = io.BytesIO()
    large.save(buf, format="PNG")
    encoded, mime = encode_preview_image(buf.getvalue(), max_edge=480, fmt="webp", quality=75)
    assert mime == "image/webp"
    with Image.open(io.BytesIO(encoded)) as thumb:
        assert max(thumb.width, thumb.height) == 480


def test_swipe_keyevent_and_ws_stream_mock(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", api_token="test-secret-token", output_dir=tmp_path)
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-secret-token"}

    assert (
        client.post(
            "/api/devices/mock-android-01/swipe",
            json={"x1_pct": 50, "y1_pct": 70, "x2_pct": 50, "y2_pct": 30},
        ).status_code
        == 401
    )

    swipe = client.post(
        "/api/devices/mock-android-01/swipe",
        json={"x1_pct": 50, "y1_pct": 70, "x2_pct": 50, "y2_pct": 30, "duration_ms": 250},
        headers=headers,
    )
    assert swipe.status_code == 200
    assert swipe.json()["status"] == "ok"

    key = client.post(
        "/api/devices/mock-android-01/keyevent",
        json={"keycode": "KEYCODE_BACK"},
        headers=headers,
    )
    assert key.status_code == 200
    assert key.json()["keycode"] == "KEYCODE_BACK"

    assert (
        client.post(
            "/api/devices/mock-android-01/keyevent",
            json={"keycode": "BAD;KEY"},
            headers=headers,
        ).status_code
        == 400
    )

    text_res = client.post(
        "/api/devices/mock-android-01/input-text",
        json={"text": "hello", "clear_first": False},
        headers=headers,
    )
    assert text_res.status_code == 200
    assert text_res.json()["status"] == "ok"

    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
        "/ws/stream/mock-android-01?mode=mjpeg&token=wrong"
    ) as ws:
        ws.receive_text()

    with client.websocket_connect(
        "/ws/stream/mock-android-01?mode=mjpeg&token=test-secret-token"
    ) as ws:
        meta = json.loads(ws.receive_text())
        assert meta["type"] == "meta"
        assert meta["mode"] == "mjpeg"
        frame = ws.receive_bytes()
        assert frame.startswith(b"\xff\xd8")

    with client.websocket_connect(
        "/ws/stream/mock-android-01?mode=h264&token=test-secret-token"
    ) as ws:
        meta = json.loads(ws.receive_text())
        assert meta["type"] == "meta"
        assert meta["mode"] == "h264"
        pkt = ws.receive_bytes()
        assert len(pkt) > 9


def test_scrcpy_helpers_and_keycode_validation() -> None:
    args = build_scrcpy_server_args("abcd1234", max_size=720, max_fps=30)
    assert "com.genymobile.scrcpy.Server" in args
    assert "max_size=720" in args
    assert "max_fps=30" in args
    assert "audio=false" in args

    pkt = pack_h264_ws_frame((1 << 63) | 12345, b"\x00\x00\x00\x01\x67")
    assert pkt[0] == 1
    assert pkt[9:] == b"\x00\x00\x00\x01\x67"

    buf = bytearray(b"\x00\xff\xd8abc\xff\xd9\xff\xd8xyz\xff\xd9\xff\xd8partial")
    jpegs = extract_jpegs_from_buffer(buf)
    assert jpegs == [b"\xff\xd8abc\xff\xd9", b"\xff\xd8xyz\xff\xd9"]
    assert bytes(buf) == b"\xff\xd8partial"

    assert validate_keycode("KEYCODE_HOME") == "KEYCODE_HOME"
    with pytest.raises(ValueError):
        validate_keycode("HOME;rm -rf /")


def test_static_repo_hygiene() -> None:
    forbidden_serial = "".join(["b279", "5d00"])
    forbidden_port = "".join(["87", "99"])
    for folder in ("backend", "frontend", "tests"):
        for file_path in (REPO_ROOT / folder).rglob("*"):
            if not file_path.is_file() or "__pycache__" in file_path.parts:
                continue
            content = file_path.read_text(encoding="utf-8")
            assert forbidden_serial not in content, f"Real serial leaked in {file_path}"
            assert forbidden_port not in content, f"Forbidden port referenced in {file_path}"
            if folder == "backend":
                assert "shell=True" not in content, f"shell=True forbidden in {file_path}"
