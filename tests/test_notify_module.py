"""Deterministic tests for Phase 4 notification triage, OTP extraction, Fleet wait, HTTP & MCP."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from backend import mcp_server as mcp_server_module
from backend.api_server import create_app
from backend.core import fleet as fleet_module
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.modules.notifications import (
    MAX_NOTIFICATION_REGEX_TEXT_LENGTH,
    compile_notification_regex,
    extract_otp_codes,
    triage_notifications,
)
from tests.helpers import AsyncGate, FakeMonotonicClock, make_mcp_stack


def test_extract_otp_codes_english_japanese_and_false_positive_suppression() -> None:
    assert extract_otp_codes("Your DeviceLab verification code is 482913. Do not share.") == [
        "482913"
    ]
    assert extract_otp_codes("認証コード: 123-456（有効期限10分）") == ["123456"]
    assert extract_otp_codes("Your 2FA OTP is 9012 for login.") == ["9012"]
    assert extract_otp_codes("876543") == ["876543"]

    # Phone numbers, calendar years (2024-2030), URLs, currency/order IDs must not match
    noisy = (
        "Order #1024 confirmed in 2026 for ¥12000 ($1499). "
        "Support: +81-90-1234-5678 or 03-1234-5678. "
        "See https://example.com/auth/987654/confirm verification code 654321."
    )
    assert extract_otp_codes(noisy) == ["654321"]
    assert extract_otp_codes("2026-12-17 17:30 Your OTP is 2026 or 778899") == ["778899"]
    assert extract_otp_codes("Your order 4821 has shipped at 2026-12-17") == []


def test_triage_notifications_filtering_and_regex_safety() -> None:
    records = [
        {
            "pkg": "com.devicelab.app",
            "title": "Security Code",
            "text": "Your verification code is 314159.",
        },
        {
            "pkg": "com.example.shop",
            "title": "Order Shipped",
            "text": "Order #1024 is on the way.",
        },
        {
            "pkg": "com.bank.auth",
            "title": "ログイン確認",
            "text": "ワンタイムパスワード: 777-888",
        },
    ]

    otp_only = triage_notifications(records, otp_only=True)
    assert otp_only["total"] == 3
    assert otp_only["matched"] == 2
    assert otp_only["otp_candidates"] == ["314159", "777888"]
    assert [item["pkg"] for item in otp_only["items"]] == ["com.devicelab.app", "com.bank.auth"]

    by_pkg = triage_notifications(records, package="DEVICELAB", limit=5)
    assert by_pkg["matched"] == 1
    assert by_pkg["items"][0]["otp_codes"] == ["314159"]

    by_query = triage_notifications(records, query="order #1024")
    assert by_query["matched"] == 1
    assert by_query["items"][0]["otp_codes"] == []

    by_regex = triage_notifications(records, regex=r"777-\d{3}")
    assert by_regex["matched"] == 1
    assert by_regex["otp_candidates"] == ["777888"]

    sliced = triage_notifications(records, limit=1)
    assert sliced["matched"] == 3
    assert len(sliced["items"]) == 1

    with pytest.raises(ValueError, match="regex"):
        triage_notifications(records, regex="[unclosed")
    with pytest.raises(ValueError, match="maximum"):
        triage_notifications(records, regex="a" * 201)
    with pytest.raises(ValueError, match="nested quantifiers"):
        triage_notifications(records, regex="(a+)+$")
    with pytest.raises(ValueError, match="otp_only"):
        triage_notifications(records, otp_only="true")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="limit"):
        triage_notifications(records, limit=101)


@pytest.mark.parametrize(
    ("pattern", "expected_match"),
    [
        ("(a+)+$", "nested quantifiers"),
        ("(([a-zA-Z0-9 ]+))+!", "nested quantifiers"),
        ("([a-zA-Z0-9 ]{1,})+!", "nested quantifiers"),
        ("(a+){2}", "nested quantifiers"),
        ("(a+?)+?", "nested quantifiers"),
        ("(?>a+)+", "nested quantifiers"),
        ("([a-zA-Z0-9 ]|[a-zA-Z0-9 ])+!", "quantified alternations"),
        ("(a|aa)+", "quantified alternations"),
        (".*.*.*.*.*!", "adjacent unbounded wildcards"),
        ("(.*)(.*)(.*)!", "adjacent unbounded wildcards"),
        (r"\w+\w+\w+!", "adjacent unbounded quantifiers"),
        (".*a.*b.*c.*d.*!", "excessive unbounded quantifiers"),
        ("a{1000}", "repetition bound"),
        ("a{1,200}", "repetition bound"),
        (r"(a)\1", "backreferences"),
        (r"(a)(?(1)b|c)", "backreferences"),
        ("(?=abc)a", "lookaround"),
        ("(?!abc)a", "lookaround"),
        ("(?<=a)b", "lookaround"),
        ("(?<!a)b", "lookaround"),
    ],
)
def test_compile_notification_regex_rejects_redos_ast_patterns(
    pattern: str, expected_match: str
) -> None:
    with pytest.raises(ValueError, match=expected_match):
        compile_notification_regex(pattern)


@pytest.mark.parametrize(
    ("pattern", "sample"),
    [
        (r"777-\d{3}", "One-time code: 777-888"),
        ("Build", "Build Complete\nApp ready"),
        (r"verification code \d{6}", "Your verification code 314159"),
        ("foo|bar", "Notification: bar ready"),
        (r"code\s+\d+", "Login code   482913"),
    ],
)
def test_compile_notification_regex_allows_benign_patterns(
    pattern: str, sample: str
) -> None:
    compiled = compile_notification_regex(pattern)
    assert compiled is not None
    assert compiled.search(sample) is not None


def test_triage_notifications_caps_regex_search_text_length() -> None:
    prefix = "x" * MAX_NOTIFICATION_REGEX_TEXT_LENGTH
    records = [
        {
            "pkg": "com.devicelab.app",
            "title": "Large",
            "text": f"{prefix}NEEDLE_BEYOND_CAP",
        },
        {
            "pkg": "com.devicelab.app",
            "title": "Small",
            "text": "NEEDLE_WITHIN_CAP",
        },
    ]
    beyond = triage_notifications(records, regex="NEEDLE_BEYOND_CAP")
    assert beyond["matched"] == 0
    within = triage_notifications(records, regex="NEEDLE_WITHIN_CAP")
    assert within["matched"] == 1
    assert within["items"][0]["title"] == "Small"


async def test_fleet_notification_methods_offload_triage_to_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    calls: list[Any] = []
    orig_to_thread = asyncio.to_thread

    async def _recording_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        calls.append(func)
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(fleet_module.asyncio, "to_thread", _recording_to_thread)

    triaged = await fleet.triage_notifications("mock-android-01", regex="Build")
    assert triaged["matched"] == 1

    waited = await fleet.wait_for_notification(
        "mock-android-01", regex="Build", timeout_s=1.0, poll_interval_s=0.1
    )
    assert waited["found"] is True
    assert len(calls) == 2
    assert all(fn is fleet_module._triage_notifications for fn in calls)


async def test_fleet_wait_for_notification_polls_with_fake_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeMonotonicClock.install(monkeypatch, fleet_module, initial=100.0)
    orig_sleep = asyncio.sleep

    async def _fake_sleep(delay: float) -> None:
        clock.advance(delay)
        await orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    driver, fleet, _ = make_mcp_stack(tmp_path)
    calls = 0

    async def _delayed_notifs(serial: str, *, limit: int = 20) -> dict[str, Any]:
        del limit
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"serial": serial, "supported": True, "notifications": [], "count": 0}
        return {
            "serial": serial,
            "supported": True,
            "notifications": [
                {
                    "pkg": "com.bank.auth",
                    "title": "認証コード",
                    "text": "確認コードは 654-321 です",
                }
            ],
            "count": 1,
        }

    monkeypatch.setattr(driver, "get_notifications", _delayed_notifs)

    res = await fleet.wait_for_notification(
        "mock-android-01",
        package="com.bank.auth",
        otp_only=True,
        timeout_s=2.0,
        poll_interval_s=0.5,
    )
    assert calls == 2
    assert res["found"] is True
    assert res["timed_out"] is False
    assert res["serial"] == "mock-android-01"
    assert res["elapsed_s"] == 0.5
    assert res["otp_codes"] == ["654321"]
    assert res["notification"]["pkg"] == "com.bank.auth"
    assert fleet._locks == {}


async def test_fleet_wait_for_notification_timeout_and_ios_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeMonotonicClock.install(monkeypatch, fleet_module, initial=500.0)
    orig_sleep = asyncio.sleep

    async def _fake_sleep(delay: float) -> None:
        clock.advance(delay)
        await orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    driver, fleet, _ = make_mcp_stack(tmp_path)

    async def _empty_notifs(serial: str, *, limit: int = 20) -> dict[str, Any]:
        del limit
        return {"serial": serial, "supported": True, "notifications": [], "count": 0}

    monkeypatch.setattr(driver, "get_notifications", _empty_notifs)

    missed = await fleet.wait_for_notification(
        "mock-android-01",
        otp_only=True,
        timeout_s=1.0,
        poll_interval_s=0.5,
    )
    assert missed == {
        "found": False,
        "timed_out": True,
        "serial": "mock-android-01",
        "elapsed_s": 1.0,
        "notification": None,
        "otp_codes": [],
    }
    assert fleet._locks == {}

    _, ios_fleet, _ = make_mcp_stack(tmp_path)
    ios_res = await ios_fleet.wait_for_notification(
        "mock-ios-01", timeout_s=5.0, poll_interval_s=0.5
    )
    assert ios_res["found"] is False
    assert ios_res["timed_out"] is False
    assert ios_res["supported"] is False
    assert ios_res["notification"] is None
    assert ios_res["otp_codes"] == []
    assert fleet._locks == {}


async def test_fleet_wait_for_notification_pre_lock_validation(tmp_path: Path) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)

    with pytest.raises(ValueError, match="Invalid device serial"):
        await fleet.wait_for_notification("../evil")
    with pytest.raises(KeyError):
        await fleet.wait_for_notification("unknown-device-99")
    with pytest.raises(ValueError, match="regex"):
        await fleet.wait_for_notification("mock-android-01", regex="[bad")
    with pytest.raises(ValueError, match="otp_only"):
        await fleet.wait_for_notification("mock-android-01", otp_only="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timeout_s"):
        await fleet.wait_for_notification("mock-android-01", timeout_s=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timeout_s"):
        await fleet.wait_for_notification("mock-android-01", timeout_s=61.0)
    with pytest.raises(ValueError, match="poll_interval_s"):
        await fleet.wait_for_notification("mock-android-01", poll_interval_s=0.01)

    assert fleet._locks == {}


async def test_wait_for_notification_releases_lock_during_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeMonotonicClock.install(monkeypatch, fleet_module, initial=10.0)
    orig_sleep = asyncio.sleep
    sleep_entered = asyncio.Event()
    resume_sleep = AsyncGate()

    async def _gated_sleep(delay: float) -> None:
        clock.advance(delay)
        sleep_entered.set()
        await resume_sleep.wait()

    monkeypatch.setattr(asyncio, "sleep", _gated_sleep)

    driver, fleet, _ = make_mcp_stack(tmp_path)
    calls = 0

    async def _notifs(serial: str, *, limit: int = 20) -> dict[str, Any]:
        del limit
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"serial": serial, "supported": True, "notifications": [], "count": 0}
        return {
            "serial": serial,
            "supported": True,
            "notifications": [{"pkg": "com.app", "title": "OTP", "text": "Code 112233"}],
            "count": 1,
        }

    monkeypatch.setattr(driver, "get_notifications", _notifs)

    wait_task = asyncio.create_task(
        fleet.wait_for_notification(
            "mock-android-01", otp_only=True, timeout_s=2.0, poll_interval_s=0.5
        )
    )
    await sleep_entered.wait()

    # While wait_for_notification is sleeping between polls, HITL acquires lock immediately.
    async with fleet.session("mock-android-01", "hitl_intervention"):
        assert fleet.get_lock_state("mock-android-01")["holder_op"] == "hitl_intervention"

    resume_sleep.release()
    res = await wait_task
    assert res["found"] is True
    assert res["otp_codes"] == ["112233"]
    assert fleet._locks == {}
    await orig_sleep(0)


async def test_wait_for_notification_honors_timeout_when_hitl_holds_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeMonotonicClock.install(monkeypatch, fleet_module, initial=20.0)
    driver = MockFleetDriver()
    fleet = Fleet(driver=driver, power_driver=driver)
    hitl_acquired = asyncio.Event()
    release_hitl = AsyncGate()

    orig_wait_for = asyncio.wait_for

    async def _deterministic_wait_for(coro: Any, timeout: float | None = None) -> Any:
        task = asyncio.ensure_future(coro)
        while fleet._lock_waiters.get("mock-android-01", 0) == 0 and not task.done():
            await asyncio.sleep(0)
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            clock.advance(timeout or 0.0)
            raise TimeoutError
        return await orig_wait_for(task, timeout=timeout)

    monkeypatch.setattr(fleet_module.asyncio, "wait_for", _deterministic_wait_for)

    async def _hold_hitl() -> None:
        async with fleet.session("mock-android-01", "hitl_long"):
            hitl_acquired.set()
            await release_hitl.wait()

    hitl_task = asyncio.create_task(_hold_hitl())
    await hitl_acquired.wait()

    res = await fleet.wait_for_notification(
        "mock-android-01", otp_only=True, timeout_s=0.5, poll_interval_s=0.1
    )
    assert res == {
        "found": False,
        "timed_out": True,
        "serial": "mock-android-01",
        "elapsed_s": 0.5,
        "notification": None,
        "otp_codes": [],
    }
    assert fleet.get_lock_state("mock-android-01")["locked"] is True

    release_hitl.release()
    await hitl_task
    assert fleet._locks == {}
    assert fleet._lock_waiters == {}


def test_http_notifications_routes_and_auth_contracts(tmp_path: Path) -> None:
    token = "test-notify-api-token"
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=token)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {token}"}

    # Mutating wait route enforces Bearer auth
    assert (
        client.post(
            "/api/devices/mock-android-01/notifications/wait",
            json={"otp_only": True},
        ).status_code
        == 401
    )

    # GET notifications triage (200), invalid regex (422), unknown serial (404), bad serial (400)
    ok_get = client.get(
        "/api/devices/mock-android-01/notifications",
        params={"package": "com.example.shop", "limit": 10},
    )
    assert ok_get.status_code == 200
    body = ok_get.json()
    assert body["serial"] == "mock-android-01"
    assert body["matched"] == 1
    assert body["items"][0]["pkg"] == "com.example.shop"

    assert (
        client.get(
            "/api/devices/mock-android-01/notifications", params={"regex": "[bad"}
        ).status_code
        == 422
    )
    for bypass_pattern in (
        r"Build Complete\n.{8}(([a-zA-Z0-9 ]+))+!",
        r"Build Complete\n.{8}([a-zA-Z0-9 ]{1,})+!",
        r"Build Complete\n.{8}([a-zA-Z0-9 ]|[a-zA-Z0-9 ])+!",
        ".*.*.*.*.*!",
    ):
        resp = client.get(
            "/api/devices/mock-android-01/notifications",
            params={"regex": bypass_pattern},
        )
        assert resp.status_code == 422, (
            f"Expected 422 for {bypass_pattern!r}, got {resp.status_code}"
        )
    assert client.get("/api/devices/unknown-99/notifications").status_code == 404
    assert client.get("/api/devices/bad serial!/notifications").status_code == 400

    # POST wait validation and 200 match
    assert (
        client.post(
            "/api/devices/mock-android-01/notifications/wait",
            json={"regex": "(a+)+$"},
            headers=auth,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/devices/mock-android-01/notifications/wait",
            json={"timeout_s": True},
            headers=auth,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/devices/unknown-99/notifications/wait",
            json={"query": "Deploy"},
            headers=auth,
        ).status_code
        == 404
    )

    ok_wait = client.post(
        "/api/devices/mock-android-01/notifications/wait",
        json={"package": "com.devicelab.app", "query": "Build Complete", "timeout_s": 1.0},
        headers=auth,
    )
    assert ok_wait.status_code == 200
    wait_body = ok_wait.json()
    assert wait_body["found"] is True
    assert wait_body["notification"]["pkg"] == "com.devicelab.app"


async def test_mcp_notify_tag_isolation_and_tool_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", "0")
    assert mcp_server_module.TOOL_TAGS["triage_notifications"] == "notify"
    assert mcp_server_module.TOOL_TAGS["wait_for_notification"] == "notify"

    _, _, notify_mcp = make_mcp_stack(tmp_path, include_tags={"notify"})
    notify_names = {t.name for t in await notify_mcp.list_tools()}
    assert notify_names == {"list_devices", "triage_notifications", "wait_for_notification"}

    for tag_set in ({"fleet"}, {"qa"}, {"core"}, {"hardware"}):
        _, _, scoped_mcp = make_mcp_stack(tmp_path, include_tags=tag_set)
        scoped_names = {t.name for t in await scoped_mcp.list_tools()}
        assert "triage_notifications" not in scoped_names
        assert "wait_for_notification" not in scoped_names
        with pytest.raises(ToolError, match="Unknown tool"):
            await scoped_mcp.call_tool("triage_notifications", {"serial": "mock-android-01"})

    _, triaged = await notify_mcp.call_tool(
        "triage_notifications",
        {"serial": "mock-android-01", "package": "com.devicelab.app"},
    )
    assert triaged["matched"] == 1
    assert triaged["items"][0]["pkg"] == "com.devicelab.app"

    _, waited = await notify_mcp.call_tool(
        "wait_for_notification",
        {"serial": "mock-android-01", "query": "Order Confirmed", "timeout_s": 1.0},
    )
    assert waited["found"] is True
    assert waited["notification"]["pkg"] == "com.example.shop"
