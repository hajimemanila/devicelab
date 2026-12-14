"""Tests verifying DeviceLab Standalone PWA assets, headers, manifest, and HTML tags."""

from __future__ import annotations

import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend.api_server import create_app


def _make_client(tmp_path: Path) -> TestClient:
    app = create_app(driver_mode="mock", api_token="pwa-test-token", output_dir=tmp_path)
    return TestClient(app)


def test_pwa_manifest_endpoint_and_schema(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.get("/manifest.webmanifest")
    assert resp.status_code == 200

    content_type = resp.headers["content-type"].split(";")[0].strip().lower()
    assert content_type in {"application/manifest+json", "application/json"}

    data = resp.json()
    assert data["name"] == "DeviceLab"
    assert data["short_name"] == "DeviceLab"
    assert data["start_url"] == "/"
    assert data["scope"] == "/"
    assert data["display"] == "standalone"
    assert data["background_color"] == "#0b0e14"
    assert data["theme_color"] == "#0b0e14"

    icons = data["icons"]
    assert isinstance(icons, list) and len(icons) >= 2

    purposes_by_size: dict[str, set[str]] = {}
    for entry in icons:
        assert entry["type"] == "image/png"
        assert entry["src"].startswith("/icons/")
        size = entry["sizes"]
        purposes = set(entry.get("purpose", "any").split())
        purposes_by_size.setdefault(size, set()).update(purposes)

    for required_size in ("192x192", "512x512"):
        assert required_size in purposes_by_size
        assert "any" in purposes_by_size[required_size]
        assert "maskable" in purposes_by_size[required_size]


def test_pwa_service_worker_endpoint_and_headers(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.get("/sw.js")
    assert resp.status_code == 200

    content_type = resp.headers["content-type"].split(";")[0].strip().lower()
    assert content_type in {"application/javascript", "text/javascript"}
    assert resp.headers.get("cache-control") == "no-cache"

    body = resp.text
    assert "skipWaiting" in body
    assert "clients.claim" in body
    assert "/api/" in body
    assert "fetch(request)" in body


def test_pwa_icons_served_as_valid_pngs(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    for filename, expected_size in (
        ("icon-192.png", (192, 192)),
        ("icon-512.png", (512, 512)),
    ):
        resp = client.get(f"/icons/{filename}")
        assert resp.status_code == 200
        content_type = resp.headers["content-type"].split(";")[0].strip().lower()
        assert content_type == "image/png"

        with Image.open(io.BytesIO(resp.content)) as img:
            assert img.format == "PNG"
            assert img.size == expected_size


def test_index_html_contains_pwa_meta_and_link_tags(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert '<link rel="manifest" href="/manifest.webmanifest"' in html
    assert '<meta name="theme-color" content="#0b0e14"' in html
    assert '<meta name="apple-mobile-web-app-capable" content="yes"' in html
    assert (
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"'
        in html
    )
    assert '<link rel="apple-touch-icon" href="/icons/icon-192.png"' in html
