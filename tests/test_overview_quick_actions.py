"""Backend API tests for Overview quick-action keyevent handling and 501 guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app


def test_keyevent_requires_auth_and_accepts_overview_quick_keys(tmp_path: Path) -> None:
    """POST /api/devices/{serial}/keyevent requires Bearer auth and accepts F5/PgUp/PgDn."""
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    token = app.state.api_token
    headers = {"Authorization": f"Bearer {token}"}
    serial = "mock-android-01"

    with TestClient(app) as client:
        unauth = client.post(
            f"/api/devices/{serial}/keyevent",
            json={"keycode": "KEYCODE_F5"},
        )
        assert unauth.status_code == 401

        for keycode in ("KEYCODE_F5", "KEYCODE_PAGE_UP", "KEYCODE_PAGE_DOWN"):
            resp = client.post(
                f"/api/devices/{serial}/keyevent",
                headers=headers,
                json={"keycode": keycode},
            )
            assert resp.status_code == 200, (keycode, resp.text)
            payload = resp.json()
            assert payload["status"] == "ok"
            assert payload["serial"] == serial
            assert payload["keycode"] == keycode

    history = app.state.runtime.fleet.driver._tap_history[serial]
    assert history[-3:] == [
        {"keyevent": "KEYCODE_F5"},
        {"keyevent": "KEYCODE_PAGE_UP"},
        {"keyevent": "KEYCODE_PAGE_DOWN"},
    ]


@pytest.mark.parametrize(
    "status_value",
    ["unsupported_tier2_keyevent", "unsupported_platform"],
)
def test_keyevent_unsupported_driver_status_returns_501(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_value: str,
) -> None:
    """Unsupported driver responses (e.g. IosWebKitDriver) must return HTTP 501, not 200."""
    app = create_app(driver_mode="mock", output_dir=tmp_path)
    token = app.state.api_token
    headers = {"Authorization": f"Bearer {token}"}
    serial = "mock-ios-01"

    async def _fake_keyevent(target_serial: str, keycode: str | int) -> dict[str, Any]:
        assert target_serial == serial
        return {"status": status_value}

    monkeypatch.setattr(app.state.runtime.fleet, "keyevent", _fake_keyevent)

    with TestClient(app) as client:
        resp = client.post(
            f"/api/devices/{serial}/keyevent",
            headers=headers,
            json={"keycode": "KEYCODE_F5"},
        )

    assert resp.status_code == 501, resp.text
    detail = resp.json()["detail"]
    assert status_value in detail
    assert serial in detail
