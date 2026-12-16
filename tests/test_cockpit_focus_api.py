"""Contract tests for POST /api/cockpit/focus and WS cockpit_focus broadcasts."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.api_server import create_app

TOKEN = "test-focus-token"


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def test_cockpit_focus_requires_bearer_auth(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=TOKEN)
    client = TestClient(app)

    res_no_auth = client.post("/api/cockpit/focus", json={"action": "live_touch", "slot": 1})
    assert res_no_auth.status_code == 401

    res_bad_auth = client.post(
        "/api/cockpit/focus",
        json={"action": "live_touch", "slot": 1},
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert res_bad_auth.status_code == 401


def test_cockpit_focus_resolves_slot_and_broadcasts_ws_event(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=TOKEN)
    client = TestClient(app)

    devices = client.get("/api/devices").json()
    assert len(devices) >= 2
    first_serial = devices[0]["serial"]
    second_serial = devices[1]["serial"]

    with client.websocket_connect(f"/ws/events?token={TOKEN}") as ws:
        # 1. slot=1 resolves to devices[0].serial and broadcasts cockpit_focus
        res1 = client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "slot": 1},
            headers=_auth_headers(),
        )
        assert res1.status_code == 200
        body1 = res1.json()
        assert body1 == {
            "ok": True,
            "action": "live_touch",
            "serial": first_serial,
            "slot": 1,
            "mode": None,
            "layout": None,
        }
        ev1 = ws.receive_json()
        assert ev1["type"] == "cockpit_focus"
        assert "timestamp" in ev1
        assert ev1["payload"] == {
            "action": "live_touch",
            "serial": first_serial,
            "slot": 1,
            "mode": None,
            "layout": None,
        }

        # 2. serial + mode + layout selection
        res2 = client.post(
            "/api/cockpit/focus",
            json={
                "action": "select",
                "serial": second_serial,
                "mode": "qa",
                "layout": "grid-2x2",
            },
            headers=_auth_headers(),
        )
        assert res2.status_code == 200
        assert res2.json()["serial"] == second_serial
        ev2 = ws.receive_json()
        assert ev2["type"] == "cockpit_focus"
        assert "timestamp" in ev2
        assert ev2["payload"] == {
            "action": "select",
            "serial": second_serial,
            "slot": None,
            "mode": "qa",
            "layout": "grid-2x2",
        }

        # 3. close_live_touch, mode, and layout actions without serial/slot
        for req_body in (
            {"action": "close_live_touch"},
            {"action": "mode", "mode": "fleet"},
            {"action": "layout", "layout": "row-scroll"},
        ):
            res = client.post("/api/cockpit/focus", json=req_body, headers=_auth_headers())
            assert res.status_code == 200
            assert res.json()["ok"] is True
            ev = ws.receive_json()
            assert ev["type"] == "cockpit_focus"
            assert ev["payload"]["action"] == req_body["action"]


def test_cockpit_focus_mode_overview_and_ws_reconnect_no_subscriber_leak(
    tmp_path: Path,
) -> None:
    """mode=overview broadcasts cleanly and sequential WS reconnect leaks no subscribers."""
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=TOKEN)
    client = TestClient(app)
    fleet = app.state.runtime.fleet

    devices = client.get("/api/devices").json()
    assert len(devices) >= 1
    first_serial = devices[0]["serial"]
    assert len(fleet._subscribers) == 0

    # Invalid token closes with 1008 and leaves no subscriber behind
    with (
        pytest.raises(WebSocketDisconnect) as exc_info,
        client.websocket_connect("/ws/events?token=wrong-token"),
    ):
        pass
    assert exc_info.value.code == 1008
    assert len(fleet._subscribers) == 0

    # First connection receives qa -> overview transitions
    with client.websocket_connect(f"/ws/events?token={TOKEN}") as ws1:
        assert len(fleet._subscribers) == 1

        res_qa = client.post(
            "/api/cockpit/focus",
            json={"action": "mode", "mode": "qa", "layout": "grid-2x2"},
            headers=_auth_headers(),
        )
        assert res_qa.status_code == 200
        ev_qa = ws1.receive_json()
        assert ev_qa["type"] == "cockpit_focus"
        assert ev_qa["payload"] == {
            "action": "mode",
            "serial": None,
            "slot": None,
            "mode": "qa",
            "layout": "grid-2x2",
        }

        res_overview = client.post(
            "/api/cockpit/focus",
            json={"action": "mode", "mode": "overview"},
            headers=_auth_headers(),
        )
        assert res_overview.status_code == 200
        assert res_overview.json() == {
            "ok": True,
            "action": "mode",
            "serial": None,
            "slot": None,
            "mode": "overview",
            "layout": None,
        }
        ev_overview = ws1.receive_json()
        assert ev_overview["type"] == "cockpit_focus"
        assert "timestamp" in ev_overview
        assert ev_overview["payload"] == {
            "action": "mode",
            "serial": None,
            "slot": None,
            "mode": "overview",
            "layout": None,
        }

    # After disconnect, subscriber queue is cleaned up and broadcasts while disconnected do not leak
    assert len(fleet._subscribers) == 0
    res_while_disconnected = client.post(
        "/api/cockpit/focus",
        json={"action": "mode", "mode": "fleet"},
        headers=_auth_headers(),
    )
    assert res_while_disconnected.status_code == 200
    assert len(fleet._subscribers) == 0

    # Sequential reconnect subscribes cleanly and receives subsequent cockpit_focus broadcasts
    with client.websocket_connect(f"/ws/events?token={TOKEN}") as ws2:
        assert len(fleet._subscribers) == 1

        res_post_reconnect = client.post(
            "/api/cockpit/focus",
            json={"action": "mode", "mode": "overview"},
            headers=_auth_headers(),
        )
        assert res_post_reconnect.status_code == 200
        ev_post_reconnect = ws2.receive_json()
        assert ev_post_reconnect["type"] == "cockpit_focus"
        assert ev_post_reconnect["payload"] == {
            "action": "mode",
            "serial": None,
            "slot": None,
            "mode": "overview",
            "layout": None,
        }

        res_focus = client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "slot": 1},
            headers=_auth_headers(),
        )
        assert res_focus.status_code == 200
        ev_focus = ws2.receive_json()
        assert ev_focus["type"] == "cockpit_focus"
        assert ev_focus["payload"] == {
            "action": "live_touch",
            "serial": first_serial,
            "slot": 1,
            "mode": None,
            "layout": None,
        }

    assert len(fleet._subscribers) == 0


def test_cockpit_focus_validation_and_error_codes(tmp_path: Path) -> None:
    app = create_app(driver_mode="mock", output_dir=tmp_path, api_token=TOKEN)
    client = TestClient(app)
    headers = _auth_headers()

    # Out-of-range slot (0, 10) -> 422
    assert (
        client.post(
            "/api/cockpit/focus", json={"action": "live_touch", "slot": 0}, headers=headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/cockpit/focus", json={"action": "live_touch", "slot": 10}, headers=headers
        ).status_code
        == 422
    )

    # Missing required params for live_touch / select / mode / layout -> 422
    for invalid_body in (
        {"action": "live_touch"},
        {"action": "select"},
        {"action": "mode"},
        {"action": "layout"},
    ):
        assert (
            client.post("/api/cockpit/focus", json=invalid_body, headers=headers).status_code == 422
        )

    # Unknown serial or unavailable slot -> 404
    assert (
        client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "serial": "nonexistent-device-01"},
            headers=headers,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "slot": 9},
            headers=headers,
        ).status_code
        == 404
    )

    # Invalid serial syntax -> 400
    assert (
        client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "serial": "bad serial!"},
            headers=headers,
        ).status_code
        == 400
    )

    # Bool slot must be rejected with 422 rather than coerced to 1
    assert (
        client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "slot": True},
            headers=headers,
        ).status_code
        == 422
    )

    # Conflicting serial + slot rejected with 422; matching serial + slot succeeds with 200
    devices = client.get("/api/devices").json()
    assert len(devices) >= 2
    assert (
        client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "serial": devices[0]["serial"], "slot": 2},
            headers=headers,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/cockpit/focus",
            json={"action": "live_touch", "serial": devices[0]["serial"], "slot": 9},
            headers=headers,
        ).status_code
        == 404
    )
    ok_both = client.post(
        "/api/cockpit/focus",
        json={"action": "live_touch", "serial": devices[0]["serial"], "slot": 1},
        headers=headers,
    )
    assert ok_both.status_code == 200
    assert ok_both.json()["serial"] == devices[0]["serial"]
