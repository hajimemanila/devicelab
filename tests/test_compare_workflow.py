"""Deterministic MockFleetDriver API tests for Compare View scroll refresh and scoped audits."""

from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient


def _extract_token(html: str) -> str:
    match = re.search(r'<meta\s+name="devicelab-token"\s+content="([^"]+)"', html)
    assert match is not None, "Expected devicelab-token meta tag in index HTML"
    return match.group(1)


@pytest.fixture()
def mock_client() -> TestClient:
    prev = os.environ.get("DEVICELAB_DRIVER")
    os.environ["DEVICELAB_DRIVER"] = "mock"
    from backend.api_server import create_app

    app = create_app()
    try:
        with TestClient(app) as client:
            yield client
    finally:
        if prev is None:
            os.environ.pop("DEVICELAB_DRIVER", None)
        else:
            os.environ["DEVICELAB_DRIVER"] = prev


def test_scroll_updates_state_and_refreshes_preview_screenshot(mock_client: TestClient) -> None:
    token = _extract_token(mock_client.get("/").text)
    headers = {"Authorization": f"Bearer {token}"}
    compared_serials = ["mock-android-01", "mock-android-02", "mock-ios-01"]

    # Seed inspection state and warm preview cache at 0%
    sync_res = mock_client.post(
        "/api/qa/sync",
        json={"url": "http://localhost:3000/checkout"},
        headers=headers,
    )
    assert sync_res.status_code == 200

    shots_at_0 = {}
    for serial in compared_serials:
        res = mock_client.get(f"/api/devices/{serial}/screenshot?max_edge=480&format=webp")
        assert res.status_code == 200
        assert res.content
        shots_at_0[serial] = res.content

    # Scroll to 50% and verify state + refreshed screenshot bytes
    for serial in compared_serials:
        scroll_res = mock_client.post(
            f"/api/devices/{serial}/scroll",
            json={"percent": 50},
            headers=headers,
        )
        assert scroll_res.status_code == 200
        assert scroll_res.json()["scroll_percent"] == 50

    devices_50 = {d["serial"]: d for d in mock_client.get("/api/devices").json()}
    shots_at_50 = {}
    for serial in compared_serials:
        assert devices_50[serial]["scroll_percent"] == 50
        res = mock_client.get(f"/api/devices/{serial}/screenshot?max_edge=480&format=webp")
        assert res.status_code == 200
        assert res.content != shots_at_0[serial], f"{serial} screenshot did not refresh at 50%"
        shots_at_50[serial] = res.content

    # Scroll to 100% and verify refreshed screenshot bytes differ from both 0% and 50%
    for serial in compared_serials:
        scroll_res = mock_client.post(
            f"/api/devices/{serial}/scroll",
            json={"percent": 100},
            headers=headers,
        )
        assert scroll_res.status_code == 200
        assert scroll_res.json()["scroll_percent"] == 100

    devices_100 = {d["serial"]: d for d in mock_client.get("/api/devices").json()}
    for serial in compared_serials:
        assert devices_100[serial]["scroll_percent"] == 100
        res = mock_client.get(f"/api/devices/{serial}/screenshot?max_edge=480&format=webp")
        assert res.status_code == 200
        assert res.content != shots_at_50[serial], f"{serial} screenshot did not refresh at 100%"
        assert res.content != shots_at_0[serial]


@pytest.mark.parametrize("scope", ["issues", "all"])
@pytest.mark.parametrize("sheet_mode", ["single", "per_device"])
def test_scoped_audit_bundle_across_scope_and_sheet_modes(
    mock_client: TestClient,
    scope: str,
    sheet_mode: str,
) -> None:
    token = _extract_token(mock_client.get("/").text)
    headers = {"Authorization": f"Bearer {token}"}
    # Compare subset of 2 devices: Pixel 8 Pro (PASS) and Xiaomi 15 (ERR + QA-02)
    # Deliberately excludes mock-ios-01 (QA-01) and mock-ios-02 (PASS)
    compared_serials = ["mock-android-01", "mock-android-02"]

    res = mock_client.post(
        "/api/audit-bundle",
        json={
            "url": "http://localhost:3000/checkout",
            "scope": scope,
            "sheet_mode": sheet_mode,
            "serials": compared_serials,
        },
        headers=headers,
    )
    assert res.status_code == 200
    bundle = res.json()
    audit_json = bundle["audit_json"]

    assert audit_json["schema"] == "devicelab.audit_bundle.v1"
    assert audit_json["sheetMode"] == sheet_mode

    included_serials = [d["serial"] for d in audit_json["devices"]]
    if scope == "issues":
        # Only mock-android-02 has issues within the compared subset; mock-ios-01 must stay excluded
        assert included_serials == ["mock-android-02"]
    else:
        assert included_serials == ["mock-android-01", "mock-android-02"]

    assert "mock-ios-01" not in included_serials
    assert "mock-ios-02" not in included_serials

    files = bundle["contact_sheet_files"]
    if sheet_mode == "single":
        assert files == ["contact-sheet-all.png"]
    else:
        assert len(files) == len(included_serials)
        for serial in included_serials:
            assert any(serial in fname for fname in files)
