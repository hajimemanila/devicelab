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

    assert (
        '<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover"'
        in html
    )
    assert '<link rel="manifest" href="/manifest.webmanifest"' in html
    assert '<meta name="theme-color" content="#0b0e14"' in html
    assert '<meta name="apple-mobile-web-app-capable" content="yes"' in html
    assert (
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"'
        in html
    )
    assert '<link rel="apple-touch-icon" href="/icons/icon-192.png"' in html


def test_styles_css_safe_area_tokens_dvh_fallbacks_and_standalone_mode(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    resp = client.get("/static/styles.css")
    assert resp.status_code == 200
    css = resp.text

    # Safe-area custom properties in :root
    for token in (
        "--sat: env(safe-area-inset-top, 0px);",
        "--sar: env(safe-area-inset-right, 0px);",
        "--sab: env(safe-area-inset-bottom, 0px);",
        "--sal: env(safe-area-inset-left, 0px);",
    ):
        assert token in css

    # Safe-area inset application across bars, workspace, drawer, toasts, and modals
    for expected_rule in (
        "padding: calc(8px + var(--sat)) calc(16px + var(--sar)) 8px calc(16px + var(--sal));",
        "padding: 6px calc(16px + var(--sar)) 6px calc(16px + var(--sal));",
        "padding: 10px calc(14px + var(--sar)) calc(12px + var(--sab)) calc(14px + var(--sal));",
        "padding: 0 var(--sar) var(--sab) var(--sal);",
        "top: calc(104px + var(--sat));",
        "right: calc(16px + var(--sar));",
        "padding: calc(12px + var(--sat)) calc(16px + var(--sar)) 12px calc(16px + var(--sal));",
        "padding: 12px calc(16px + var(--sar)) calc(12px + var(--sab)) calc(16px + var(--sal));",
        "padding: calc(10px + var(--sat)) calc(14px + var(--sar)) 10px calc(14px + var(--sal));",
        "padding: 10px calc(14px + var(--sar)) calc(10px + var(--sab)) calc(14px + var(--sal));",
    ):
        assert expected_rule in css

    # Progressive dvh fallback declarations immediately following vh rules
    for vh_decl, dvh_decl in (
        ("min-height: 100vh;", "min-height: 100dvh;"),
        ("min-height: calc(100vh - 96px);", "min-height: calc(100dvh - 96px);"),
        ("height: 100vh;", "height: 100dvh;"),
        (
            "height: clamp(220px, calc(100vh - 355px), 420px);",
            "height: clamp(220px, calc(100dvh - 355px), 420px);",
        ),
        ("height: calc(100vh - 96px);", "height: calc(100dvh - 96px);"),
        ("max-height: 88vh;", "max-height: 88dvh;"),
        ("height: 90vh;", "height: 90dvh;"),
        ("max-height: 90vh;", "max-height: 90dvh;"),
    ):
        assert f"{vh_decl}\n  {dvh_decl}" in css or f"{vh_decl}\n    {dvh_decl}" in css

    # Standalone PWA display-mode media query
    assert "@media (display-mode: standalone)" in css
    standalone_section = css.split("@media (display-mode: standalone)", 1)[1]
    assert "overscroll-behavior-y: none;" in standalone_section
    assert "-webkit-tap-highlight-color: transparent;" in standalone_section
    assert ".top-bar" in standalone_section


def test_static_assets_return_cache_control_no_cache(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    for path in (
        "/static/styles.css",
        "/static/app.js",
        "/static/styles.css?v=test",
        "/static/app.js?v=test",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"Unexpected status for {path}: {resp.status_code}"
        cache_control = resp.headers.get("cache-control", "")
        assert "no-cache" in cache_control, f"Missing no-cache on {path}: {cache_control!r}"
        assert resp.headers.get("etag"), f"Missing ETag on {path}"


