"""MockTransport contract tests for WDA alert endpoints and tree_snapshot_scope."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from backend.wda_proxy import (
    WDA_LOW_LATENCY_SETTINGS,
    WDA_TREE_SNAPSHOT_MAX_DEPTH,
    WdaProxyClient,
    WdaUnavailableError,
    _is_invalid_session,
    _is_no_such_alert_payload,
)

ALERT_METHODS: tuple[str, ...] = ("get_alert_text", "accept_alert", "dismiss_alert")


class FakeWdaTransportBackend:
    """In-memory fake WDA server behind httpx.MockTransport for alert and scope tests."""

    def __init__(self) -> None:
        self.session_counter = 0
        self.active_sessions: set[str] = set()
        self.requests: list[tuple[str, str, Any]] = []
        self.alert_handler: Callable[[httpx.Request, str], httpx.Response] | None = None
        self.settings_handler: (
            Callable[[httpx.Request, str, dict[str, Any]], httpx.Response] | None
        ) = None
        self.expire_next_window_size = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body: Any = None
        if request.content:
            try:
                body = json.loads(request.content.decode("utf-8"))
            except ValueError:
                body = request.content.decode("utf-8", errors="replace")
        self.requests.append((request.method, path, body))

        if request.method == "POST" and path == "/session":
            self.session_counter += 1
            sid = f"sess-{self.session_counter}"
            self.active_sessions.add(sid)
            return httpx.Response(
                200,
                json={"sessionId": sid, "value": {"sessionId": sid, "capabilities": {}}},
            )

        parts = path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "session":
            sid = parts[1]
            subpath = "/" + "/".join(parts[2:])

            if subpath == "/window/size" and request.method == "GET":
                if self.expire_next_window_size:
                    self.expire_next_window_size = False
                    self.active_sessions.discard(sid)
                    return httpx.Response(
                        404,
                        json={
                            "value": {
                                "error": "invalid session id",
                                "message": "Session expired",
                            },
                            "sessionId": sid,
                        },
                    )
                if sid not in self.active_sessions:
                    return httpx.Response(
                        404,
                        json={"value": {"error": "invalid session id"}, "sessionId": sid},
                    )
                return httpx.Response(
                    200,
                    json={"value": {"width": 390, "height": 844}, "sessionId": sid},
                )

            if sid not in self.active_sessions:
                return httpx.Response(
                    404,
                    json={"value": {"error": "invalid session id"}, "sessionId": sid},
                )

            if subpath == "/appium/settings" and request.method == "POST":
                payload = body if isinstance(body, dict) else {}
                if self.settings_handler is not None:
                    return self.settings_handler(request, sid, payload)
                return httpx.Response(200, json={"value": None, "sessionId": sid})

            if subpath in ("/alert/text", "/alert/accept", "/alert/dismiss"):
                if self.alert_handler is not None:
                    return self.alert_handler(request, sid)
                if subpath == "/alert/text":
                    return httpx.Response(
                        200,
                        json={"value": "Allow Notifications?", "sessionId": sid},
                    )
                return httpx.Response(200, json={"value": None, "sessionId": sid})

        return httpx.Response(404, json={"value": {"error": "unknown command"}})


def _make_client(fake: FakeWdaTransportBackend) -> WdaProxyClient:
    return WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        mjpeg_url="http://127.0.0.1:9100",
        transport=httpx.MockTransport(fake.handler),
    )


async def _close_client(client: WdaProxyClient) -> None:
    if client._http_client is not None and not client._http_client.is_closed:
        await client._http_client.aclose()


async def _call_alert_method(client: WdaProxyClient, method_name: str) -> dict[str, Any]:
    method = getattr(client, method_name)
    return await method()


@pytest.mark.parametrize("method_name", ALERT_METHODS)
async def test_alert_methods_http_404_no_such_alert_without_session_renewal(
    method_name: str,
) -> None:
    fake = FakeWdaTransportBackend()

    def _no_alert(request: httpx.Request, sid: str) -> httpx.Response:
        del request
        return httpx.Response(
            404,
            json={
                "value": {"error": "no such alert", "message": "No alert open"},
                "sessionId": sid,
            },
        )

    fake.alert_handler = _no_alert
    client = _make_client(fake)
    try:
        result = await _call_alert_method(client, method_name)
    finally:
        await _close_client(client)

    assert result == {"ok": False, "status": "no_alert"}
    session_posts = [r for r in fake.requests if r[0] == "POST" and r[1] == "/session"]
    assert len(session_posts) == 1
    assert fake.session_counter == 1


@pytest.mark.parametrize("method_name", ALERT_METHODS)
@pytest.mark.parametrize(
    ("failure_kind", "expected_match"),
    [
        ("read_timeout", "WDA request failed"),
        ("connect_timeout", "WDA request failed"),
        ("http_500", "HTTP 500"),
        ("http_502", "HTTP 502"),
    ],
)
async def test_alert_methods_raise_wda_unavailable_on_timeouts_and_5xx(
    method_name: str,
    failure_kind: str,
    expected_match: str,
) -> None:
    fake = FakeWdaTransportBackend()

    def _failing_alert(request: httpx.Request, sid: str) -> httpx.Response:
        if failure_kind == "read_timeout":
            raise httpx.ReadTimeout("timed out reading alert", request=request)
        if failure_kind == "connect_timeout":
            raise httpx.ConnectTimeout("timed out connecting to WDA", request=request)
        status_code = 500 if failure_kind == "http_500" else 502
        return httpx.Response(
            status_code,
            json={
                "value": {"error": "unknown error", "message": "upstream failure"},
                "sessionId": sid,
            },
        )

    fake.alert_handler = _failing_alert
    client = _make_client(fake)
    try:
        with pytest.raises(WdaUnavailableError, match=expected_match):
            await _call_alert_method(client, method_name)
    finally:
        await _close_client(client)


@pytest.mark.parametrize(
    ("method_name", "expected_result"),
    [
        ("get_alert_text", {"ok": True, "status": "ok", "text": ""}),
        ("accept_alert", {"ok": True, "status": "ok", "action": "accept"}),
        ("dismiss_alert", {"ok": True, "status": "ok", "action": "dismiss"}),
    ],
)
@pytest.mark.parametrize("raw_body", [b"not-valid-json{", b"[]"])
async def test_alert_methods_handle_malformed_http_200_json(
    method_name: str,
    expected_result: dict[str, Any],
    raw_body: bytes,
) -> None:
    fake = FakeWdaTransportBackend()

    def _malformed_200(request: httpx.Request, sid: str) -> httpx.Response:
        del request, sid
        return httpx.Response(
            200,
            content=raw_body,
            headers={"Content-Type": "application/json"},
        )

    fake.alert_handler = _malformed_200
    client = _make_client(fake)
    try:
        result = await _call_alert_method(client, method_name)
    finally:
        await _close_client(client)

    assert result == expected_result


async def test_tree_snapshot_scope_nested_inner_exception_restores_depth_once() -> None:
    fake = FakeWdaTransportBackend()
    client = _make_client(fake)
    try:
        with pytest.raises(RuntimeError, match="inner scope boom"):
            async with client.tree_snapshot_scope(depth=WDA_TREE_SNAPSHOT_MAX_DEPTH):
                assert client._tree_depth_refcount == 1
                async with client.tree_snapshot_scope(depth=WDA_TREE_SNAPSHOT_MAX_DEPTH):
                    assert client._tree_depth_refcount == 2
                    raise RuntimeError("inner scope boom")
    finally:
        await _close_client(client)

    assert client._tree_depth_refcount == 0
    settings_posts = [
        (path, body)
        for method, path, body in fake.requests
        if method == "POST" and path.endswith("/appium/settings")
    ]
    assert settings_posts == [
        ("/session/sess-1/appium/settings", {"settings": WDA_LOW_LATENCY_SETTINGS}),
        ("/session/sess-1/appium/settings", {"settings": {"snapshotMaxDepth": 50}}),
        ("/session/sess-1/appium/settings", {"settings": {"snapshotMaxDepth": 1}}),
    ]


@pytest.mark.parametrize("restore_failure", ["http_500", "connect_error"])
@pytest.mark.parametrize("body_raises", [False, True])
async def test_tree_snapshot_scope_suppresses_restore_errors_and_resets_refcount(
    restore_failure: str,
    body_raises: bool,
) -> None:
    fake = FakeWdaTransportBackend()
    restore_attempts = 0

    def _settings_handler(
        request: httpx.Request,
        sid: str,
        payload: dict[str, Any],
    ) -> httpx.Response:
        nonlocal restore_attempts
        settings = payload.get("settings")
        if settings == {"snapshotMaxDepth": 1}:
            restore_attempts += 1
            if restore_failure == "http_500":
                return httpx.Response(500, json={"value": {"error": "unknown error"}})
            raise httpx.ConnectError("WDA connection lost during restore", request=request)
        return httpx.Response(200, json={"value": None, "sessionId": sid})

    fake.settings_handler = _settings_handler
    client = _make_client(fake)
    try:
        if body_raises:
            with pytest.raises(RuntimeError, match="body error preserved"):
                async with client.tree_snapshot_scope():
                    assert client._tree_depth_refcount == 1
                    raise RuntimeError("body error preserved")
        else:
            async with client.tree_snapshot_scope():
                assert client._tree_depth_refcount == 1
    finally:
        await _close_client(client)

    assert restore_attempts == 1
    assert client._tree_depth_refcount == 0


async def test_tree_snapshot_scope_restores_depth_on_renewed_session_id() -> None:
    fake = FakeWdaTransportBackend()
    client = _make_client(fake)
    try:
        async with client.tree_snapshot_scope(depth=WDA_TREE_SNAPSHOT_MAX_DEPTH):
            assert client._session_id == "sess-1"
            fake.expire_next_window_size = True
            win = await client.get_window_size()
            assert win == {"width": 390, "height": 844}
            assert client._session_id == "sess-2"
    finally:
        await _close_client(client)

    assert client._tree_depth_refcount == 0
    assert fake.session_counter == 2
    settings_posts = [
        (path, body)
        for method, path, body in fake.requests
        if method == "POST" and path.endswith("/appium/settings")
    ]
    assert settings_posts == [
        ("/session/sess-1/appium/settings", {"settings": WDA_LOW_LATENCY_SETTINGS}),
        ("/session/sess-1/appium/settings", {"settings": {"snapshotMaxDepth": 50}}),
        ("/session/sess-2/appium/settings", {"settings": WDA_LOW_LATENCY_SETTINGS}),
        ("/session/sess-2/appium/settings", {"settings": {"snapshotMaxDepth": 1}}),
    ]


@pytest.mark.parametrize("exc_kind", ["cancelled", "unavailable"])
async def test_tree_snapshot_scope_rolls_back_refcount_on_enter_failure(
    monkeypatch: pytest.MonkeyPatch,
    exc_kind: str,
) -> None:
    fake = FakeWdaTransportBackend()
    client = _make_client(fake)
    try:
        # Ensure session is created first with normal settings
        await client.get_window_size()
        orig_update = client._update_settings
        fail_once = True

        async def _flaky_update(sid: str, settings: dict[str, Any]) -> None:
            nonlocal fail_once
            if fail_once and settings == {"snapshotMaxDepth": WDA_TREE_SNAPSHOT_MAX_DEPTH}:
                fail_once = False
                if exc_kind == "cancelled":
                    raise asyncio.CancelledError("cancelled during enter")
                raise WdaUnavailableError("settings post failed")
            await orig_update(sid, settings)

        monkeypatch.setattr(client, "_update_settings", _flaky_update)
        expected_exc = asyncio.CancelledError if exc_kind == "cancelled" else WdaUnavailableError
        with pytest.raises(expected_exc):
            async with client.tree_snapshot_scope():
                pytest.fail("body should not execute when enter update fails")

        assert client._tree_depth_refcount == 0

        # Subsequent scope enters and restores cleanly
        async with client.tree_snapshot_scope():
            assert client._tree_depth_refcount == 1
        assert client._tree_depth_refcount == 0
    finally:
        await _close_client(client)


@pytest.mark.parametrize("method_name", ALERT_METHODS)
async def test_alert_methods_raise_on_persistent_invalid_session_404(
    method_name: str,
) -> None:
    fake = FakeWdaTransportBackend()

    def _persistent_invalid_session(request: httpx.Request, sid: str) -> httpx.Response:
        del request
        return httpx.Response(
            404,
            json={
                "value": {"error": "invalid session id", "message": "session expired"},
                "sessionId": sid,
            },
        )

    fake.alert_handler = _persistent_invalid_session
    client = _make_client(fake)
    try:
        with pytest.raises(WdaUnavailableError, match="HTTP 404"):
            await _call_alert_method(client, method_name)
    finally:
        await _close_client(client)


def test_is_no_such_alert_payload_and_is_invalid_session_strictness() -> None:
    # Explicit no-such-alert signals -> True
    assert _is_no_such_alert_payload(
        {"_http_status": 404, "value": {"error": "no such alert", "message": "none"}}
    ) is True
    assert _is_no_such_alert_payload({"_http_status": 404, "status": 27}) is True
    assert _is_no_such_alert_payload({"value": {"status": 27}}) is True

    # Generic 404 or session errors -> False
    assert _is_no_such_alert_payload({"_http_status": 404}) is False
    assert _is_no_such_alert_payload(
        {"_http_status": 404, "value": {"error": "invalid session id", "message": "expired"}}
    ) is False
    assert _is_no_such_alert_payload(
        {"_http_status": 404, "value": {"error": "unknown command"}}
    ) is False

    # _is_invalid_session rejects legacy status=27 and bare/non-JSON 404
    resp_404 = httpx.Response(404, content=b"not found")
    assert _is_invalid_session(resp_404, {}) is False
    assert _is_invalid_session(resp_404, {"status": 27}) is False
    assert _is_invalid_session(resp_404, {"value": {"status": 27}}) is False
    assert _is_invalid_session(
        resp_404, {"value": {"error": "invalid session id", "message": "expired"}}
    ) is True
    assert _is_invalid_session(resp_404, {"status": 6}) is True

