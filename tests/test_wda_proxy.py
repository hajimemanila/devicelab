"""Unit tests for WebDriverAgent proxy endpoints and session management."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

import backend.api_server as api_server_mod
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.models import DeviceInfo
from backend.core.security import verify_bearer_token
from backend.wda_proxy import (
    WDA_IOS_CAPABILITIES,
    WDA_LOW_LATENCY_SETTINGS,
    WdaProxyClient,
    create_wda_router,
)
from tests.conftest import ApiClientFactory, MockApiClient
from tests.helpers import make_test_device


class FakeWdaBackend:
    """In-memory fake WDA server behind httpx.MockTransport."""

    def __init__(self, *, fail_connect: bool = False) -> None:
        self.fail_connect = fail_connect
        self.session_counter = 0
        self.active_sessions: set[str] = set()
        self.expire_next_session = False
        self.locked = False
        self.orientation = "PORTRAIT"
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail_connect:
            raise httpx.ConnectError("connection refused", request=request)

        url_str = str(request.url)
        body: dict[str, Any] | None = None
        if request.content:
            body = json.loads(request.content.decode("utf-8"))
        self.requests.append((request.method, url_str, body))

        # MJPEG server on 9100
        if url_str.startswith("http://127.0.0.1:9100"):
            chunk = (
                b"--BoundaryString\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: 4\r\n\r\n"
                b"\xff\xd8\xff\xd9\r\n"
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "multipart/x-mixed-replace; boundary=--BoundaryString"},
                content=chunk,
            )

        path = request.url.path
        if request.method == "GET" and path == "/status":
            return httpx.Response(
                200,
                json={"value": {"ready": True, "state": "success"}, "sessionId": None},
            )

        if request.method == "POST" and path == "/session":
            self.session_counter += 1
            sid = f"sess-{self.session_counter}"
            self.active_sessions.add(sid)
            return httpx.Response(
                200,
                json={"sessionId": sid, "value": {"sessionId": sid, "capabilities": {}}},
            )

        if request.method == "POST" and path == "/wda/homescreen":
            return httpx.Response(200, json={"value": None, "sessionId": None})

        if request.method == "GET" and path == "/wda/locked":
            return httpx.Response(200, json={"value": self.locked, "sessionId": None})

        if request.method == "POST" and path == "/wda/lock":
            self.locked = True
            return httpx.Response(200, json={"value": None, "sessionId": None})

        if request.method == "POST" and path == "/wda/unlock":
            self.locked = False
            return httpx.Response(200, json={"value": None, "sessionId": None})

        # Session-scoped paths
        parts = path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "session":
            sid = parts[1]
            if self.expire_next_session:
                self.expire_next_session = False
                self.active_sessions.discard(sid)
                return httpx.Response(
                    404,
                    json={
                        "value": {"error": "invalid session id", "message": "Session expired"},
                        "sessionId": sid,
                    },
                )
            if sid not in self.active_sessions:
                return httpx.Response(
                    404,
                    json={"value": {"error": "invalid session id"}, "sessionId": sid},
                )
            subpath = "/" + "/".join(parts[2:])
            if request.method == "GET" and subpath == "/window/size":
                return httpx.Response(
                    200,
                    json={"value": {"width": 390, "height": 844}, "sessionId": sid},
                )
            if request.method == "GET" and subpath == "/orientation":
                return httpx.Response(
                    200,
                    json={"value": self.orientation, "sessionId": sid},
                )
            if request.method == "POST" and subpath == "/orientation":
                self.orientation = str((body or {}).get("orientation") or "PORTRAIT")
                return httpx.Response(200, json={"value": None, "sessionId": sid})
            if request.method == "POST" and subpath in (
                "/wda/tap",
                "/wda/dragfromtoforduration",
                "/wda/keys",
                "/wda/pressButton",
                "/wda/apps/launch",
                "/url",
                "/actions",
                "/appium/settings",
            ):
                return httpx.Response(200, json={"value": None, "sessionId": sid})

        return httpx.Response(404, json={"value": {"error": "unknown command"}})


def _make_router_app(fake: FakeWdaBackend, *, token: str = "test-token") -> TestClient:
    app = FastAPI()

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        if not verify_bearer_token(authorization, token):
            raise HTTPException(status_code=401, detail="Invalid or missing Bearer token")

    client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake.handler),
    )
    app.include_router(create_wda_router(require_auth=require_auth, client=client))
    return TestClient(app)


def test_wda_status_and_session_creation() -> None:
    fake = FakeWdaBackend()
    tc = _make_router_app(fake)

    resp = tc.get("/api/devices/mock-ios-01/wda/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["serial"] == "mock-ios-01"
    assert data["ready"] is True
    assert data["has_session"] is True
    assert data["session_id"] == "sess-1"
    assert data["windowSize"] == {"width": 390, "height": 844}


def test_wda_tap_scales_normalized_and_passes_pixels() -> None:
    fake = FakeWdaBackend()
    tc = _make_router_app(fake)
    headers = {"Authorization": "Bearer test-token"}

    # Normalized coordinates [0..1] scale to windowSize (390x844)
    resp = tc.post(
        "/api/devices/mock-ios-01/wda/tap",
        headers=headers,
        json={"x": 0.5, "y": 0.5},
    )
    assert resp.status_code == 200
    assert resp.json() == {"serial": "mock-ios-01", "status": "ok", "x": 195.0, "y": 422.0}

    # Pixel coordinates > 1 pass through directly
    resp2 = tc.post(
        "/api/devices/mock-ios-01/wda/tap",
        headers=headers,
        json={"x": 120, "y": 240},
    )
    assert resp2.status_code == 200
    assert resp2.json() == {"serial": "mock-ios-01", "status": "ok", "x": 120.0, "y": 240.0}


def test_wda_renews_expired_session_automatically() -> None:
    fake = FakeWdaBackend()
    tc = _make_router_app(fake)
    headers = {"Authorization": "Bearer test-token"}

    # Establish sess-1
    assert tc.get("/api/devices/mock-ios-01/wda/status").status_code == 200
    assert fake.session_counter == 1

    # Next session call returns 404 invalid session id -> proxy should renew sess-2 and retry
    fake.expire_next_session = True
    resp = tc.post(
        "/api/devices/mock-ios-01/wda/tap",
        headers=headers,
        json={"x": 0.25, "y": 0.5},
    )
    assert resp.status_code == 200
    assert fake.session_counter == 2
    assert resp.json()["x"] == 97.5
    assert resp.json()["y"] == 422.0


def test_wda_swipe_home_and_keys() -> None:
    fake = FakeWdaBackend()
    tc = _make_router_app(fake)
    headers = {"Authorization": "Bearer test-token"}

    swipe_resp = tc.post(
        "/api/devices/mock-ios-01/wda/swipe",
        headers=headers,
        json={"from_x": 0.5, "from_y": 0.8, "to_x": 0.5, "to_y": 0.2, "duration": 0.3},
    )
    assert swipe_resp.status_code == 200
    assert swipe_resp.json() == {
        "serial": "mock-ios-01",
        "status": "ok",
        "from_x": 195.0,
        "from_y": 675.2,
        "to_x": 195.0,
        "to_y": 168.8,
        "duration": 0.3,
    }
    action_calls = [r for r in fake.requests if r[1].endswith("/actions")]
    assert len(action_calls) == 1
    steps = action_calls[0][2]["actions"][0]["actions"]
    assert [s["type"] for s in steps] == ["pointerMove", "pointerDown", "pointerMove", "pointerUp"]
    assert steps[0]["x"] == 195 and steps[0]["y"] == 675
    assert steps[2]["x"] == 195 and steps[2]["y"] == 169
    assert steps[2]["duration"] == 300

    home_resp = tc.post("/api/devices/mock-ios-01/wda/home", headers=headers)
    assert home_resp.status_code == 200
    assert home_resp.json() == {"serial": "mock-ios-01", "status": "ok", "action": "home"}

    keys_resp = tc.post(
        "/api/devices/mock-ios-01/wda/keys",
        headers=headers,
        json={"text": "abc"},
    )
    assert keys_resp.status_code == 200
    assert keys_resp.json() == {"serial": "mock-ios-01", "status": "ok", "length": 3}
    key_calls = [r for r in fake.requests if r[1].endswith("/wda/keys")]
    assert len(key_calls) == 1
    assert key_calls[0][2] == {"value": ["a", "b", "c"]}


def test_wda_mjpeg_stream_and_head() -> None:
    fake = FakeWdaBackend()
    tc = _make_router_app(fake)

    head_resp = tc.head("/api/devices/mock-ios-01/wda/mjpeg")
    assert head_resp.status_code == 200
    assert "multipart/x-mixed-replace" in head_resp.headers["content-type"]

    get_resp = tc.get("/api/devices/mock-ios-01/wda/mjpeg")
    assert get_resp.status_code == 200
    assert "multipart/x-mixed-replace" in get_resp.headers["content-type"]
    assert b"--BoundaryString" in get_resp.content


def test_wda_unreachable_returns_503() -> None:
    fake = FakeWdaBackend(fail_connect=True)
    tc = _make_router_app(fake)
    headers = {"Authorization": "Bearer test-token"}

    assert tc.get("/api/devices/mock-ios-01/wda/status").status_code == 503
    assert tc.get("/api/devices/mock-ios-01/wda/mjpeg").status_code == 503
    assert (
        tc.post("/api/devices/mock-ios-01/wda/tap", headers=headers, json={"x": 0.5, "y": 0.5})
        .status_code
        == 503
    )
    assert (
        tc.post(
            "/api/devices/mock-ios-01/wda/swipe",
            headers=headers,
            json={"from_x": 0.2, "from_y": 0.8, "to_x": 0.2, "to_y": 0.2},
        )
        .status_code
        == 503
    )
    assert tc.post("/api/devices/mock-ios-01/wda/home", headers=headers).status_code == 503
    assert (
        tc.post("/api/devices/mock-ios-01/wda/keys", headers=headers, json={"text": "hi"})
        .status_code
        == 503
    )


def test_wda_router_mounted_on_main_app_enforces_auth_and_serial(
    api_client: MockApiClient,
) -> None:
    tc = api_client.client

    # Unauthorized writes are rejected
    assert tc.post("/api/devices/mock-ios-01/wda/home").status_code == 401
    assert (
        tc.post(
            "/api/devices/mock-ios-01/wda/tap",
            headers={"Authorization": "Bearer wrong"},
            json={"x": 0.5, "y": 0.5},
        ).status_code
        == 401
    )

    # Invalid serial is rejected with 400
    assert tc.get("/api/devices/bad;serial/wda/status").status_code == 400
    assert tc.get("/api/devices/bad;serial/wda/mjpeg").status_code == 400


def test_ios_action_and_input_text_route_to_wda(make_api_client: ApiClientFactory) -> None:
    fake = FakeWdaBackend()
    wda_client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake.handler),
    )
    _, tc, _, headers = make_api_client(wda_client=wda_client)

    # iOS capabilities enriched for sidebar parity when WDA routing is active
    devices = {d["serial"]: d for d in tc.get("/api/devices").json()}
    assert set(devices["mock-ios-01"]["capabilities"]) == set(WDA_IOS_CAPABILITIES)

    # All 14 sidebar/shortcut actions dispatch to WDA on iOS
    for action_name in (
        "nav_home",
        "nav_back",
        "nav_recents",
        "open_notifications",
        "open_quick_settings",
        "close_statusbar",
        "swipe_prev",
        "swipe_next",
        "volume_up",
        "volume_down",
        "open_settings",
    ):
        resp = tc.post(
            "/api/devices/mock-ios-01/action",
            headers=headers,
            json={"action": action_name},
        )
        assert resp.status_code == 200, f"{action_name}: {resp.text}"
        assert resp.json()["status"] == "ok"

    # wake_or_power toggles lock -> unlock
    lock_resp = tc.post(
        "/api/devices/mock-ios-01/action",
        headers=headers,
        json={"action": "wake_or_power"},
    )
    assert lock_resp.status_code == 200
    assert lock_resp.json()["locked"] is True
    unlock_resp = tc.post(
        "/api/devices/mock-ios-01/action",
        headers=headers,
        json={"action": "wake_or_power"},
    )
    assert unlock_resp.status_code == 200
    assert unlock_resp.json()["unlocked"] is True

    # rotate_toggle flips PORTRAIT -> LANDSCAPE -> PORTRAIT
    rot1 = tc.post(
        "/api/devices/mock-ios-01/action",
        headers=headers,
        json={"action": "rotate_toggle"},
    )
    assert rot1.status_code == 200
    assert rot1.json()["orientation"] == "LANDSCAPE"
    rot2 = tc.post(
        "/api/devices/mock-ios-01/action",
        headers=headers,
        json={"action": "rotate_toggle"},
    )
    assert rot2.status_code == 200
    assert rot2.json()["orientation"] == "PORTRAIT"

    # open_url validates URL and forwards to /session/{sid}/url
    url_ok = tc.post(
        "/api/devices/mock-ios-01/action",
        headers=headers,
        json={"action": "open_url", "params": {"url": "http://localhost:3000/checkout"}},
    )
    assert url_ok.status_code == 200
    assert url_ok.json()["url"] == "http://localhost:3000/checkout"
    assert (
        tc.post(
            "/api/devices/mock-ios-01/action",
            headers=headers,
            json={"action": "open_url", "params": {"url": "javascript:alert(1)"}},
        ).status_code
        == 400
    )
    assert (
        tc.post(
            "/api/devices/mock-ios-01/action",
            headers=headers,
            json={"action": "unknown_action"},
        ).status_code
        == 400
    )

    # Verify W3C Actions payload for nav_recents includes touch move + 350ms pause + pointerUp
    action_calls = [r for r in fake.requests if r[1].endswith("/actions")]
    assert len(action_calls) == 7
    recents_calls = [
        c for c in action_calls if len(c[2]["actions"][0]["actions"]) == 5
    ]
    assert len(recents_calls) == 1
    pointer_steps = recents_calls[0][2]["actions"][0]["actions"]
    assert [step["type"] for step in pointer_steps] == [
        "pointerMove",
        "pointerDown",
        "pointerMove",
        "pause",
        "pointerUp",
    ]
    assert pointer_steps[2]["duration"] == 250
    assert pointer_steps[3]["duration"] == 350

    # Verify pressButton and apps/launch payloads
    press_calls = [r for r in fake.requests if r[1].endswith("/wda/pressButton")]
    assert [c[2] for c in press_calls] == [{"name": "volumeUp"}, {"name": "volumeDown"}]
    launch_calls = [r for r in fake.requests if r[1].endswith("/wda/apps/launch")]
    assert launch_calls[-1][2] == {"bundleId": "com.apple.Preferences"}

    # input-text with clear_first sends backspaces then keystrokes
    text_resp = tc.post(
        "/api/devices/mock-ios-01/input-text",
        headers=headers,
        json={"text": "hi!", "clear_first": True},
    )
    assert text_resp.status_code == 200
    key_calls = [r for r in fake.requests if r[1].endswith("/wda/keys")]
    assert key_calls[-2][2] == {"value": ["\b"] * 32}
    assert key_calls[-1][2] == {"value": ["h", "i", "!"]}

    # Android device still routes to fleet driver, not WDA
    prev_count = len(fake.requests)
    and_resp = tc.post(
        "/api/devices/mock-android-01/action",
        headers=headers,
        json={"action": "nav_home"},
    )
    assert and_resp.status_code == 200
    assert len(fake.requests) == prev_count

    # WDA unreachable -> 503 on iOS /action and /input-text
    fake.fail_connect = True
    assert (
        tc.post(
            "/api/devices/mock-ios-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 503
    )
    assert (
        tc.post(
            "/api/devices/mock-ios-01/input-text",
            headers=headers,
            json={"text": "abc"},
        ).status_code
        == 503
    )


def test_wda_low_latency_settings_and_caching(make_api_client: ApiClientFactory) -> None:
    fake = FakeWdaBackend()
    wda_client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake.handler),
    )
    _, tc, _, headers = make_api_client(wda_client=wda_client)

    # Initial status creates session once, applies low-latency settings, and caches windowSize
    status_resp = tc.get("/api/devices/mock-ios-01/wda/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["settings_applied"] is True

    session_calls = [r for r in fake.requests if r[1].endswith("/session")]
    assert len(session_calls) == 1
    assert session_calls[0][2]["capabilities"]["alwaysMatch"] == {
        "shouldWaitForQuiescence": False
    }

    settings_calls = [r for r in fake.requests if r[1].endswith("/appium/settings")]
    assert len(settings_calls) == 1
    assert settings_calls[0][2] == {"settings": WDA_LOW_LATENCY_SETTINGS}
    assert settings_calls[0][2]["settings"]["snapshotMaxDepth"] == 1
    assert settings_calls[0][2]["settings"]["customSnapshotTimeout"] == 2

    # Three consecutive taps reuse cached session_id and windowSize with zero extra GETs
    before_count = len(fake.requests)
    for _ in range(3):
        resp = tc.post(
            "/api/devices/mock-ios-01/wda/tap",
            headers=headers,
            json={"x": 0.5, "y": 0.5},
        )
        assert resp.status_code == 200
        assert resp.json()["x"] == 195.0
        assert resp.json()["y"] == 422.0

    tap_slice = fake.requests[before_count:]
    assert [r[0] for r in tap_slice] == ["POST", "POST", "POST"]
    assert all(r[1].endswith("/actions") for r in tap_slice)
    tap_steps = tap_slice[0][2]["actions"][0]["actions"]
    assert [s["type"] for s in tap_steps] == [
        "pointerMove",
        "pointerDown",
        "pause",
        "pointerUp",
    ]
    assert tap_steps[2]["duration"] == 20

    # Close statusbar uses fast 150ms W3C swipe duration
    close_resp = tc.post(
        "/api/devices/mock-ios-01/action",
        headers=headers,
        json={"action": "close_statusbar"},
    )
    assert close_resp.status_code == 200
    action_calls = [r for r in fake.requests if r[1].endswith("/actions")]
    assert action_calls[-1][2]["actions"][0]["actions"][2]["duration"] == 150

    # Expired session transparently recreates session and re-applies low-latency settings
    fake.expire_next_session = True
    renewed_tap = tc.post(
        "/api/devices/mock-ios-01/wda/tap",
        headers=headers,
        json={"x": 0.25, "y": 0.5},
    )
    assert renewed_tap.status_code == 200
    assert fake.session_counter == 2
    assert len([r for r in fake.requests if r[1].endswith("/appium/settings")]) == 2


def test_android_mode_disables_wda_routing_and_calls_get_device_once(
    make_api_client: ApiClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    android_dev = make_test_device(
        serial="sim-android-01",
        name="Sim Android",
        os="Android 15",
        browser="Chrome",
        viewport="412x915",
        width=412,
        height=915,
        protocol="CDP",
    )
    get_device_calls: list[str] = []

    async def fake_get_device(self: AndroidAdbDriver, serial: str) -> DeviceInfo:
        get_device_calls.append(serial)
        if serial == android_dev.serial:
            return android_dev
        raise KeyError(f"Unknown device: {serial}")

    async def fake_perform_action(
        self: AndroidAdbDriver,
        serial: str,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {"serial": serial, "action": action, "status": "ok"}

    async def fake_input_text_safe(
        self: AndroidAdbDriver,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        return {"serial": serial, "length": len(text), "status": "ok"}

    monkeypatch.setattr(AndroidAdbDriver, "get_device", fake_get_device)
    monkeypatch.setattr(AndroidAdbDriver, "perform_action", fake_perform_action)
    monkeypatch.setattr(AndroidAdbDriver, "input_text_safe", fake_input_text_safe)

    fake_wda = FakeWdaBackend()
    wda_client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake_wda.handler),
    )
    _, tc, _, headers = make_api_client(driver_mode="android", wda_client=wda_client)

    resp_action = tc.post(
        "/api/devices/sim-android-01/action",
        headers=headers,
        json={"action": "nav_home"},
    )
    assert resp_action.status_code == 200
    assert len(get_device_calls) == 1

    resp_text = tc.post(
        "/api/devices/sim-android-01/input-text",
        headers=headers,
        json={"text": "hello"},
    )
    assert resp_text.status_code == 200
    assert len(get_device_calls) == 2
    assert fake_wda.requests == []

    resp_missing = tc.post(
        "/api/devices/sim-missing-01/action",
        headers=headers,
        json={"action": "nav_home"},
    )
    assert resp_missing.status_code == 404


def test_ios_mode_caches_platform_and_skips_list_devices_on_warm_requests(
    make_api_client: ApiClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ios_dev = make_test_device(
        serial="sim-ios-01",
        name="Sim iPhone",
        os="iOS 18.0",
        browser="Safari",
        viewport="390x844",
        width=390,
        height=844,
        protocol="WebKit Inspector",
    )
    ios_list_calls = 0

    async def fake_ios_list_devices(self: IosWebKitDriver) -> list[DeviceInfo]:
        nonlocal ios_list_calls
        ios_list_calls += 1
        return [ios_dev]

    monkeypatch.setattr(IosWebKitDriver, "list_devices", fake_ios_list_devices)

    fake_wda = FakeWdaBackend()
    wda_client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake_wda.handler),
    )
    app, tc, _, headers = make_api_client(driver_mode="ios", wda_client=wda_client)

    # Passively warm cache via GET /api/devices
    assert tc.get("/api/devices").status_code == 200
    assert ios_list_calls == 1

    # Warm requests invoke IosWebKitDriver.list_devices 0 times
    ios_list_calls = 0
    for _ in range(3):
        r1 = tc.post(
            "/api/devices/sim-ios-01/action",
            headers=headers,
            json={"action": "nav_home"},
        )
        assert r1.status_code == 200
        r2 = tc.post(
            "/api/devices/sim-ios-01/input-text",
            headers=headers,
            json={"text": "abc", "clear_first": False},
        )
        assert r2.status_code == 200
    assert ios_list_calls == 0

    # Unsupported iOS action returns 400 and preserves warm cache
    bad_action = tc.post(
        "/api/devices/sim-ios-01/action",
        headers=headers,
        json={"action": "not_a_real_action"},
    )
    assert bad_action.status_code == 400
    assert "sim-ios-01" in app.state.platform_cache
    assert ios_list_calls == 0

    # Cold miss calls list_devices once and caches for subsequent calls
    app.state.platform_cache.clear()
    r_cold = tc.post(
        "/api/devices/sim-ios-01/action",
        headers=headers,
        json={"action": "nav_home"},
    )
    assert r_cold.status_code == 200
    assert ios_list_calls == 1
    r_warm_again = tc.post(
        "/api/devices/sim-ios-01/input-text",
        headers=headers,
        json={"text": "xyz", "clear_first": False},
    )
    assert r_warm_again.status_code == 200
    assert ios_list_calls == 1

    # Unknown serial misses cache, calls list_devices, returns 404, and is not cached
    r_unknown = tc.post(
        "/api/devices/sim-ios-unknown/action",
        headers=headers,
        json={"action": "nav_home"},
    )
    assert r_unknown.status_code == 404
    assert "sim-ios-unknown" not in app.state.platform_cache


def test_hybrid_mode_warm_ios_zero_list_devices_and_android_single_get_device(
    make_api_client: ApiClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ios_dev = make_test_device(
        serial="sim-ios-01",
        name="Sim iPhone",
        os="iOS 18.0",
        browser="Safari",
        viewport="390x844",
        width=390,
        height=844,
        protocol="WebKit Inspector",
    )
    android_dev = make_test_device(
        serial="sim-android-01",
        name="Sim Android",
        os="Android 15",
        browser="Chrome",
        viewport="412x915",
        width=412,
        height=915,
        protocol="CDP",
    )
    ios_list_calls = 0
    android_get_calls = 0

    async def fake_ios_list_devices(self: IosWebKitDriver) -> list[DeviceInfo]:
        nonlocal ios_list_calls
        ios_list_calls += 1
        return [ios_dev]

    async def fake_android_list_devices(self: AndroidAdbDriver) -> list[DeviceInfo]:
        return [android_dev]

    async def fake_android_get_device(self: AndroidAdbDriver, serial: str) -> DeviceInfo:
        nonlocal android_get_calls
        android_get_calls += 1
        if serial == android_dev.serial:
            return android_dev
        raise KeyError(f"Unknown device: {serial}")

    async def fake_android_perform_action(
        self: AndroidAdbDriver,
        serial: str,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {"serial": serial, "action": action, "status": "ok"}

    async def fake_android_input_text_safe(
        self: AndroidAdbDriver,
        serial: str,
        text: str,
        *,
        resource_id: str | None = None,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        return {"serial": serial, "length": len(text), "status": "ok"}

    monkeypatch.setattr(IosWebKitDriver, "list_devices", fake_ios_list_devices)
    monkeypatch.setattr(AndroidAdbDriver, "list_devices", fake_android_list_devices)
    monkeypatch.setattr(AndroidAdbDriver, "get_device", fake_android_get_device)
    monkeypatch.setattr(AndroidAdbDriver, "perform_action", fake_android_perform_action)
    monkeypatch.setattr(AndroidAdbDriver, "input_text_safe", fake_android_input_text_safe)

    fake_wda = FakeWdaBackend()
    wda_client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake_wda.handler),
    )
    _, tc, _, headers = make_api_client(driver_mode="hybrid", wda_client=wda_client)

    # Warm routing and platform cache via GET /api/devices
    assert tc.get("/api/devices").status_code == 200
    ios_list_calls = 0
    android_get_calls = 0

    # Warm iOS requests hit WDA directly with 0 list_devices calls
    assert (
        tc.post(
            "/api/devices/sim-ios-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 200
    )
    assert (
        tc.post(
            "/api/devices/sim-ios-01/input-text",
            headers=headers,
            json={"text": "hi", "clear_first": False},
        ).status_code
        == 200
    )
    assert ios_list_calls == 0
    assert android_get_calls == 0

    # Warm Android requests call AndroidAdbDriver.get_device exactly once per request
    assert (
        tc.post(
            "/api/devices/sim-android-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 200
    )
    assert android_get_calls == 1
    assert (
        tc.post(
            "/api/devices/sim-android-01/input-text",
            headers=headers,
            json={"text": "hello"},
        ).status_code
        == 200
    )
    assert android_get_calls == 2
    assert ios_list_calls == 0


def test_mock_mode_wda_routing_gate_and_platform_cache(
    make_api_client: ApiClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Mock mode without WDA client/registry disables WDA routing -> 1 get_device per call
    app_plain, tc_plain, _, headers = make_api_client()
    plain_driver = app_plain.state.runtime.fleet.driver
    orig_plain_get = plain_driver.get_device
    plain_calls = 0

    async def counting_plain_get(serial: str) -> DeviceInfo:
        nonlocal plain_calls
        plain_calls += 1
        return await orig_plain_get(serial)

    monkeypatch.setattr(plain_driver, "get_device", counting_plain_get)

    assert (
        tc_plain.post(
            "/api/devices/mock-android-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 200
    )
    assert plain_calls == 1

    # Mock mode with WDA client enables WDA routing and caches platform lookups
    fake_wda = FakeWdaBackend()
    wda_client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake_wda.handler),
    )
    app_wda, tc_wda, _, headers_wda = make_api_client(wda_client=wda_client)
    wda_driver = app_wda.state.runtime.fleet.driver
    orig_wda_get = wda_driver.get_device
    wda_get_calls = 0

    async def counting_wda_get(serial: str) -> DeviceInfo:
        nonlocal wda_get_calls
        wda_get_calls += 1
        return await orig_wda_get(serial)

    monkeypatch.setattr(wda_driver, "get_device", counting_wda_get)

    assert tc_wda.get("/api/devices").status_code == 200
    wda_get_calls = 0

    assert (
        tc_wda.post(
            "/api/devices/mock-ios-01/action",
            headers=headers_wda,
            json={"action": "nav_home"},
        ).status_code
        == 200
    )
    assert (
        tc_wda.post(
            "/api/devices/mock-ios-01/input-text",
            headers=headers_wda,
            json={"text": "ok", "clear_first": False},
        ).status_code
        == 200
    )
    assert wda_get_calls == 0

    assert (
        tc_wda.post(
            "/api/devices/mock-android-01/action",
            headers=headers_wda,
            json={"action": "nav_home"},
        ).status_code
        == 200
    )
    assert wda_get_calls == 1


def test_platform_cache_eviction_on_errors_disconnect_ttl_and_cap(
    make_api_client: ApiClientFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ios_dev = make_test_device(
        serial="sim-ios-01",
        name="Sim iPhone",
        os="iOS 18.0",
        browser="Safari",
        viewport="390x844",
        width=390,
        height=844,
        protocol="WebKit Inspector",
    )
    android_dev = make_test_device(
        serial="sim-android-01",
        name="Sim Android",
        os="Android 15",
        browser="Chrome",
        viewport="412x915",
        width=412,
        height=915,
        protocol="CDP",
    )
    connected_ios: list[DeviceInfo] = [ios_dev]
    connected_android: list[DeviceInfo] = [android_dev]
    ios_list_calls = 0

    async def fake_ios_list_devices(self: IosWebKitDriver) -> list[DeviceInfo]:
        nonlocal ios_list_calls
        ios_list_calls += 1
        return list(connected_ios)

    async def fake_android_list_devices(self: AndroidAdbDriver) -> list[DeviceInfo]:
        return list(connected_android)

    async def fake_android_get_device(self: AndroidAdbDriver, serial: str) -> DeviceInfo:
        for dev in connected_android:
            if dev.serial == serial:
                return dev
        raise KeyError(f"Android device disconnected: {serial}")

    monkeypatch.setattr(IosWebKitDriver, "list_devices", fake_ios_list_devices)
    monkeypatch.setattr(AndroidAdbDriver, "list_devices", fake_android_list_devices)
    monkeypatch.setattr(AndroidAdbDriver, "get_device", fake_android_get_device)

    fake_wda = FakeWdaBackend()
    wda_client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake_wda.handler),
    )
    app, tc, _, headers = make_api_client(driver_mode="hybrid", wda_client=wda_client)
    # This test mutates connected_ios between back-to-back GET /api/devices calls
    # to verify platform_cache eviction independently of Fleet's discovery TTL cache.
    app.state.runtime.fleet._discovery_cache_ttl_sec = 0.0

    # Warm cache via GET /api/devices
    assert tc.get("/api/devices").status_code == 200
    assert "sim-ios-01" in app.state.platform_cache
    assert "sim-android-01" in app.state.platform_cache

    # WdaUnavailableError evicts iOS cache entry and returns 503
    fake_wda.fail_connect = True
    assert (
        tc.post(
            "/api/devices/sim-ios-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 503
    )
    assert "sim-ios-01" not in app.state.platform_cache

    # Re-warm and verify input-text WdaUnavailableError also evicts
    assert tc.get("/api/devices").status_code == 200
    assert "sim-ios-01" in app.state.platform_cache
    assert (
        tc.post(
            "/api/devices/sim-ios-01/input-text",
            headers=headers,
            json={"text": "hi"},
        ).status_code
        == 503
    )
    assert "sim-ios-01" not in app.state.platform_cache

    # If the iOS device was unplugged after eviction, next call re-verifies and returns 404
    connected_ios.clear()
    assert (
        tc.post(
            "/api/devices/sim-ios-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 404
    )

    # Cached Android device unplugged -> Fleet raises KeyError -> 404 + cache evicted
    connected_android.clear()
    assert "sim-android-01" in app.state.platform_cache
    assert (
        tc.post(
            "/api/devices/sim-android-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 404
    )
    assert "sim-android-01" not in app.state.platform_cache

    # Re-populate via GET /api/devices, then disconnect and verify GET /api/devices evicts
    connected_ios.append(ios_dev)
    fake_wda.fail_connect = False
    assert tc.get("/api/devices").status_code == 200
    assert "sim-ios-01" in app.state.platform_cache
    connected_ios.clear()
    assert tc.get("/api/devices").status_code == 200
    assert "sim-ios-01" not in app.state.platform_cache

    # TTL expiration forces re-discovery
    connected_ios.append(ios_dev)
    assert tc.get("/api/devices").status_code == 200
    ios_list_calls = 0
    app.state.platform_cache["sim-ios-01"] = (
        time.monotonic() - api_server_mod.PLATFORM_CACHE_TTL_SEC - 1.0,
        True,
    )
    assert (
        tc.post(
            "/api/devices/sim-ios-01/action",
            headers=headers,
            json={"action": "nav_home"},
        ).status_code
        == 200
    )
    assert ios_list_calls == 1

    # Bounded entry cap evicts oldest entries deterministically
    monkeypatch.setattr(api_server_mod, "PLATFORM_CACHE_MAX_ENTRIES", 2)
    connected_ios[:] = [
        make_test_device(
            serial="sim-ios-a",
            name="Sim iPhone",
            os="iOS 18.0",
            browser="Safari",
            viewport="390x844",
            width=390,
            height=844,
            protocol="WebKit Inspector",
        ),
        make_test_device(
            serial="sim-ios-b",
            name="Sim iPhone",
            os="iOS 18.0",
            browser="Safari",
            viewport="390x844",
            width=390,
            height=844,
            protocol="WebKit Inspector",
        ),
        make_test_device(
            serial="sim-ios-c",
            name="Sim iPhone",
            os="iOS 18.0",
            browser="Safari",
            viewport="390x844",
            width=390,
            height=844,
            protocol="WebKit Inspector",
        ),
    ]
    assert tc.get("/api/devices").status_code == 200
    assert len(app.state.platform_cache) == 2
    assert list(app.state.platform_cache.keys()) == ["sim-ios-b", "sim-ios-c"]

