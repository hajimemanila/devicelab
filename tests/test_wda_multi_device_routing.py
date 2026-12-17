"""Tests for per-UDID WDA routing isolation and fail-closed multi-device behavior."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.wda_proxy import (
    WdaDeviceNotConfiguredError,
    WdaProxyRegistry,
    resolve_wda_client,
)


def _make_port_recording_transport(recorded_urls: list[str]) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        recorded_urls.append(str(request.url))
        if request.url.path == "/status":
            return httpx.Response(
                200,
                json={"value": {"ready": True, "os": {"name": "iOS", "version": "18.0"}}},
            )
        if request.url.path == "/session":
            return httpx.Response(
                200,
                json={"value": {"sessionId": f"sess-{request.url.port}"}},
            )
        if request.url.path.endswith("/window/size"):
            return httpx.Response(200, json={"value": {"width": 390, "height": 844}})
        if request.url.path.endswith("/appium/settings"):
            return httpx.Response(200, json={"value": {}})
        if request.url.path.endswith("/wda/tap/0") or request.url.path.endswith("/wda/homescreen"):
            return httpx.Response(200, json={"value": None})
        return httpx.Response(200, json={"value": {}})

    return httpx.MockTransport(_handler)


def test_two_udid_routing_isolation_across_wda_and_action_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    endpoints = {
        "udid-12pro": {
            "wda_url": "http://127.0.0.1:8100",
            "mjpeg_url": "http://127.0.0.1:9100",
        },
        "udid-ipad": {
            "wda_url": "http://127.0.0.1:8101",
            "mjpeg_url": "http://127.0.0.1:9101",
        },
    }
    monkeypatch.setenv("DEVICELAB_WDA_ENDPOINTS", json.dumps(endpoints))
    monkeypatch.setenv("DEVICELAB_WDA_MAP_FILE", str(tmp_path / "unused_map.json"))

    recorded: list[str] = []
    registry = WdaProxyRegistry(transport=_make_port_recording_transport(recorded))
    app = create_app(
        driver_mode="mock",
        api_token="test-token",
        output_dir=tmp_path,
        wda_registry=registry,
    )
    headers = {"Authorization": "Bearer test-token"}

    with TestClient(app) as client:
        r1 = client.get("/api/devices/udid-12pro/wda/status")
        assert r1.status_code == 200
        assert r1.json()["serial"] == "udid-12pro"

        r2 = client.get("/api/devices/udid-ipad/wda/status")
        assert r2.status_code == 200
        assert r2.json()["serial"] == "udid-ipad"

        t1 = client.post(
            "/api/devices/udid-12pro/wda/tap",
            json={"x": 0.5, "y": 0.5},
            headers=headers,
        )
        assert t1.status_code == 200

        t2 = client.post(
            "/api/devices/udid-ipad/wda/tap",
            json={"x": 0.25, "y": 0.75},
            headers=headers,
        )
        assert t2.status_code == 200

        a1 = client.get(
            "/api/devices/mock-ipad-01/wda/status",
        )
        # mock-ipad-01 is not in the active WDA map -> fail-closed 503
        assert a1.status_code == 503
        assert "WDA is not running for device mock-ipad-01" in a1.json()["detail"]

    urls_12pro = [u for u in recorded if ":8100/" in u]
    urls_ipad = [u for u in recorded if ":8101/" in u]
    assert any(u.endswith("/actions") for u in urls_12pro)
    assert any(u.endswith("/actions") for u in urls_ipad)


def test_action_route_uses_per_serial_wda_registry_for_ios_devices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    endpoints = {
        "mock-ipad-01": {
            "wda_url": "http://127.0.0.1:8102",
            "mjpeg_url": "http://127.0.0.1:9102",
        },
    }
    monkeypatch.setenv("DEVICELAB_WDA_ENDPOINTS", json.dumps(endpoints))

    recorded: list[str] = []
    registry = WdaProxyRegistry(transport=_make_port_recording_transport(recorded))
    app = create_app(
        driver_mode="mock",
        api_token="test-token",
        output_dir=tmp_path,
        wda_registry=registry,
    )
    headers = {"Authorization": "Bearer test-token"}

    with TestClient(app) as client:
        resp = client.post(
            "/api/devices/mock-ipad-01/action",
            json={"action": "nav_home"},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["serial"] == "mock-ipad-01"

    assert any(":8102/wda/homescreen" in u for u in recorded)
    assert not any(":8100/" in u for u in recorded)


def test_fail_closed_when_map_active_and_udid_missing_no_8100_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    map_file = tmp_path / "wda_map.json"
    map_file.write_text(
        json.dumps(
            {
                "udid-12pro": {
                    "wda_url": "http://127.0.0.1:8100",
                    "mjpeg_url": "http://127.0.0.1:9100",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("DEVICELAB_WDA_ENDPOINTS", raising=False)
    monkeypatch.setenv("DEVICELAB_WDA_MAP_FILE", str(map_file))

    recorded: list[str] = []
    registry = WdaProxyRegistry(transport=_make_port_recording_transport(recorded))
    app = create_app(
        driver_mode="mock",
        api_token="test-token",
        output_dir=tmp_path,
        wda_registry=registry,
    )

    with TestClient(app) as client:
        resp = client.get("/api/devices/udid-ipad/wda/status")
        assert resp.status_code == 503
        assert resp.json()["detail"] == "WDA is not running for device udid-ipad"

        tap_resp = client.post(
            "/api/devices/udid-ipad/wda/tap",
            json={"x": 0.5, "y": 0.5},
            headers={"Authorization": "Bearer test-token"},
        )
        assert tap_resp.status_code == 503
        assert tap_resp.json()["detail"] == "WDA is not running for device udid-ipad"

    assert recorded == []


def test_single_device_fallback_when_no_map_or_env_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DEVICELAB_WDA_ENDPOINTS", raising=False)
    monkeypatch.delenv("DEVICELAB_WDA_URL", raising=False)
    monkeypatch.delenv("DEVICELAB_WDA_MJPEG_URL", raising=False)
    monkeypatch.setenv("DEVICELAB_WDA_MAP_FILE", str(tmp_path / "nonexistent.json"))

    registry = WdaProxyRegistry()
    client = resolve_wda_client("udid-solo", registry=registry)
    assert client.wda_url == "http://127.0.0.1:8100"
    assert client.mjpeg_url == "http://127.0.0.1:9100"


def test_wda_map_file_mtime_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    map_file = tmp_path / "wda_map.json"
    map_file.write_text(
        json.dumps(
            {
                "udid-a": {
                    "wda_url": "http://127.0.0.1:8100",
                    "mjpeg_url": "http://127.0.0.1:9100",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("DEVICELAB_WDA_ENDPOINTS", raising=False)
    monkeypatch.setenv("DEVICELAB_WDA_MAP_FILE", str(map_file))

    registry = WdaProxyRegistry()
    c1 = registry.resolve("udid-a")
    assert c1.wda_url == "http://127.0.0.1:8100"

    with pytest.raises(WdaDeviceNotConfiguredError, match="WDA is not running for device udid-b"):
        registry.resolve("udid-b")

    # Update map file with a bumped mtime (no sleep needed)
    updated_payload = json.dumps(
        {
            "udid-a": {
                "wda_url": "http://127.0.0.1:8105",
                "mjpeg_url": "http://127.0.0.1:9105",
            },
            "udid-b": {
                "wda_url": "http://127.0.0.1:8106",
                "mjpeg_url": "http://127.0.0.1:9106",
            },
        }
    )
    old_stat = map_file.stat()
    map_file.write_text(updated_payload, encoding="utf-8")
    os.utime(
        map_file,
        ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000),
    )

    c1_new = registry.resolve("udid-a")
    c2 = registry.resolve("udid-b")
    assert c1_new.wda_url == "http://127.0.0.1:8105"
    assert c1_new.mjpeg_url == "http://127.0.0.1:9105"
    assert c2.wda_url == "http://127.0.0.1:8106"
    assert c2.mjpeg_url == "http://127.0.0.1:9106"


def test_ios_webkit_driver_resolves_wda_client_per_serial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    endpoints = {
        "udid-1": {"wda_url": "http://127.0.0.1:8100", "mjpeg_url": "http://127.0.0.1:9100"},
        "udid-2": {"wda_url": "http://127.0.0.1:8101", "mjpeg_url": "http://127.0.0.1:9101"},
    }
    monkeypatch.setenv("DEVICELAB_WDA_ENDPOINTS", json.dumps(endpoints))
    monkeypatch.setenv("DEVICELAB_WDA_MAP_FILE", str(tmp_path / "unused.json"))

    driver = IosWebKitDriver()
    c1: Any = driver._get_wda_client("udid-1")
    c2: Any = driver._get_wda_client("udid-2")
    assert c1.wda_url == "http://127.0.0.1:8100"
    assert c2.wda_url == "http://127.0.0.1:8101"

    with pytest.raises(WdaDeviceNotConfiguredError, match="WDA is not running for device udid-3"):
        driver._get_wda_client("udid-3")
