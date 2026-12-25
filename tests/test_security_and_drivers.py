"""Security, UI compression, black screen, API routes, and static repo hygiene tests."""

from __future__ import annotations

import gc
import io
import logging
import re
import secrets
import subprocess
import sys
import threading
import time
import tracemalloc
import types
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from PIL import Image

import backend.api_server as api_server
from backend.api_server import create_app, encode_preview_image
from backend.core.drivers.android_adb import (
    AndroidAdbDriver,
    _build_qa_issues,
    build_cdp_forward_cmd,
    build_cdp_remove_cmd,
    classify_form_factor,
    parse_display_info,
    parse_thermal_headroom,
    resolve_adb_bin,
)
from backend.core.drivers.base import compress_ui_xml, is_black_screen
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.models import DeviceFormFactor
from backend.core.security import (
    MAX_SERIALS_PER_REQUEST,
    MAX_XPATH_LENGTH,
    validate_keycode,
    validate_serial,
    validate_serials,
    validate_url,
    validate_xpath,
)
from tests.conftest import ApiClientFactory, MockApiClient
from tests.helpers import FakeMonotonicClock
from tests.helpers import make_solid_png as _make_solid_png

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


def test_validate_xpath_bounds_and_rejections() -> None:
    assert validate_xpath(None) is None
    assert validate_xpath("") is None
    assert validate_xpath("   ") is None
    assert validate_xpath("node/node") == "node/node"
    assert validate_xpath("  .//node[@clickable='true']  ") == ".//node[@clickable='true']"
    assert validate_xpath("/".join(["node"] * 16)) == "/".join(["node"] * 16)
    assert validate_xpath(".//node//node") == ".//node//node"
    # Quoted literals containing '..' or '//' do not trip structural checks
    assert validate_xpath(".//node[@text='Loading...']") == ".//node[@text='Loading...']"

    invalid_xpaths = [
        "node\nnode",
        "node\x00node",
        "node\x7f",
        "a" * (MAX_XPATH_LENGTH + 1),
        "/hierarchy/node",
        "//node",
        "..",
        "node/node/../node",
        ".//node//node//node",
        "/".join(["node"] * 17),
        ("./" * 1000) + "node",
    ]
    for bad in invalid_xpaths:
        with pytest.raises(ValueError, match="Invalid XPath expression"):
            validate_xpath(bad)


def test_compress_ui_xml_validates_and_bounds_xpath() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <hierarchy>
      <node class="android.widget.FrameLayout" text="" content-desc="" clickable="false">
        <node class="android.widget.EditText" text="" content-desc="" clickable="true" />
        <node class="android.widget.Button" text="Pay Now" content-desc="" clickable="true" />
        <node class="android.widget.TextView" text="Checkout" content-desc="" clickable="false" />
      </node>
    </hierarchy>
    """
    full_nodes = compress_ui_xml(xml)
    assert len(full_nodes) == 3
    assert compress_ui_xml(xml, xpath="") == full_nodes
    assert compress_ui_xml(xml, xpath="   ") == full_nodes

    child_nodes = compress_ui_xml(xml, xpath="node/node")
    assert len(child_nodes) == 3

    clickable_nodes = compress_ui_xml(xml, xpath=".//node[@clickable='true']")
    assert [n.cls for n in clickable_nodes] == [
        "android.widget.EditText",
        "android.widget.Button",
    ]

    for bad_xpath in (
        "[",
        ("./" * 1000) + "node",
        "node/node/../node",
        ".//node//node//node",
        "/hierarchy/node",
    ):
        with pytest.raises(ValueError, match="Invalid XPath expression"):
            compress_ui_xml(xml, xpath=bad_xpath)


async def test_get_ui_tree_offloads_compress_ui_xml_to_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread_id = threading.get_ident()
    observed_threads: list[int] = []

    def tracking_compress(xml_str: str, xpath: str | None = None) -> list[Any]:
        observed_threads.append(threading.get_ident())
        return compress_ui_xml(xml_str, xpath=xpath)

    import backend.core.drivers.android_adb as android_adb_mod
    import backend.core.drivers.mock_driver as mock_driver_mod

    monkeypatch.setattr(mock_driver_mod, "compress_ui_xml", tracking_compress)
    mock_driver = MockFleetDriver()
    mock_nodes = await mock_driver.get_ui_tree(
        "mock-android-01", xpath=".//node[@clickable='true']"
    )
    assert len(mock_nodes) >= 1
    assert observed_threads and observed_threads[-1] != loop_thread_id

    observed_threads.clear()
    monkeypatch.setattr(android_adb_mod, "compress_ui_xml", tracking_compress)
    adb_driver = AndroidAdbDriver(adb_bin="adb")

    class _FakeU2:
        def dump_hierarchy(self) -> str:
            return (
                '<hierarchy><node class="android.widget.Button" text="OK" '
                'clickable="true" /></hierarchy>'
            )

    monkeypatch.setattr(adb_driver, "_connect_u2", lambda _serial: _FakeU2())
    adb_nodes = await adb_driver.get_ui_tree("mock-android-01", xpath=".//node[@clickable='true']")
    assert len(adb_nodes) == 1
    assert observed_threads and observed_threads[-1] != loop_thread_id


def test_is_black_screen_detection() -> None:
    assert is_black_screen(_make_solid_png((0, 0, 0), width=60, height=100)) is True
    assert is_black_screen(_make_solid_png((30, 60, 120), width=60, height=100)) is False


def test_input_validation_rejects_injection_and_unsafe_urls() -> None:
    assert validate_serial("mock-android-01") == "mock-android-01"
    for bad_serial in ["abc;rm -rf /", "../etc/passwd", "dev$(whoami)", ""]:
        with pytest.raises(ValueError):
            validate_serial(bad_serial)

    assert validate_url("http://localhost:3000/checkout") == "http://localhost:3000/checkout"
    for bad_url in ["file:///etc/passwd", "javascript:alert(1)", "http://localhost:3000\nbad", ""]:
        with pytest.raises(ValueError):
            validate_url(bad_url)


def test_validators_do_not_echo_raw_inputs_or_tokens() -> None:
    from backend.core.security import validate_deep_link

    secret_serial = "mock-secret-serial;rm -rf /"
    with pytest.raises(ValueError, match="^Invalid device serial$") as serial_exc:
        validate_serial(secret_serial)
    assert "mock-secret-serial" not in str(serial_exc.value)

    secret_token = "tok_secret_value_12345"
    with pytest.raises(ValueError, match="^Invalid URL$") as url_ctrl_exc:
        validate_url(f"https://example.com/cb?token={secret_token}\nnext")
    assert secret_token not in str(url_ctrl_exc.value)

    with pytest.raises(
        ValueError, match="^Only http/https URLs with a host are allowed$"
    ) as url_scheme_exc:
        validate_url(f"ftp://user:secretpass@example.com/?token={secret_token}")
    assert secret_token not in str(url_scheme_exc.value)
    assert "secretpass" not in str(url_scheme_exc.value)

    with pytest.raises(ValueError, match="^Invalid deep link URI$") as dl_type_exc:
        validate_deep_link({"token": secret_token})  # type: ignore[arg-type]
    assert secret_token not in str(dl_type_exc.value)

    with pytest.raises(ValueError, match="^Invalid deep link URI scheme$") as dl_scheme_exc:
        validate_deep_link(f"123badscheme://open?token={secret_token}")
    assert "123badscheme" not in str(dl_scheme_exc.value)
    assert secret_token not in str(dl_scheme_exc.value)

    with pytest.raises(
        ValueError, match="^Deep link https URI requires a host$"
    ) as dl_host_exc:
        validate_deep_link(f"https://?token={secret_token}")
    assert secret_token not in str(dl_host_exc.value)

    with pytest.raises(
        ValueError, match="^Custom-scheme deep link URI requires netloc or path$"
    ) as dl_custom_exc:
        validate_deep_link(f"myapp://?token={secret_token}")
    assert secret_token not in str(dl_custom_exc.value)



def test_api_auth_and_write_gates(
    api_client: MockApiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, client, token, headers = api_client

    home = client.get("/")
    assert home.status_code == 200
    assert f'meta name="devicelab-token" content="{token}"' in home.text

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/devices").status_code == 200

    # Unauthenticated mutating call must be rejected
    unauth = client.post("/api/qa/sync", json={"url": "http://localhost:3000/checkout"})
    assert unauth.status_code == 401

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


_MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _collect_mutating_routes(app: Any) -> list[tuple[str, str]]:
    """Recursively collect (method, path) for all mutating HTTP routes on a FastAPI app."""
    discovered: list[tuple[str, str]] = []

    def _walk(routes: list[Any], prefix: str = "") -> None:
        for route in routes:
            if isinstance(route, APIRoute):
                full_path = f"{prefix}{route.path}"
                for method in sorted((route.methods or set()) & _MUTATING_HTTP_METHODS):
                    discovered.append((method, full_path))
                continue
            # FastAPI >=0.165 wraps included routers in _IncludedRouter with original_router
            original_router = getattr(route, "original_router", None)
            if original_router is not None:
                include_ctx = getattr(route, "include_context", None)
                inc_prefix = getattr(include_ctx, "prefix", "") or ""
                _walk(list(getattr(original_router, "routes", [])), prefix=f"{prefix}{inc_prefix}")
                continue
            nested_routes = getattr(route, "routes", None)
            if nested_routes:
                nested_prefix = getattr(route, "path", "") or ""
                _walk(list(nested_routes), prefix=f"{prefix}{nested_prefix}")

    _walk(list(app.routes))
    return discovered


def test_all_mutating_routes_require_bearer_auth(api_client: MockApiClient) -> None:
    app, client, secret_token, _ = api_client

    mutating_routes = _collect_mutating_routes(app)
    assert len(mutating_routes) >= 20, (
        f"Expected at least 20 mutating routes, discovered {len(mutating_routes)}: "
        f"{mutating_routes}"
    )

    discovered_paths = {path for _, path in mutating_routes}
    expected_previously_uncovered = {
        "/api/qa/visual/clear",
        "/api/fleet/dispatch",
        "/api/devices/{serial}/keyevent",
        "/api/devices/{serial}/input-text",
        "/api/hardware/{serial}/vbus-cycle",
        "/api/devices/{serial}/wda/swipe",
        "/api/devices/{serial}/wda/keys",
    }
    missing = expected_previously_uncovered - discovered_paths
    assert not missing, f"Expected mutating routes missing from discovery: {sorted(missing)}"

    # MJPEG stream remains GET/HEAD only (browser <img> cannot send Authorization headers)
    assert "/api/devices/{serial}/wda/mjpeg" not in discovered_paths

    auth_cases: list[tuple[str, dict[str, str]]] = [
        ("missing Authorization header", {}),
        ("wrong Bearer token", {"Authorization": "Bearer wrong-secret-token"}),
        ("non-Bearer Basic scheme", {"Authorization": "Basic dXNlcjpwYXNz"}),
        ("non-Bearer Token scheme", {"Authorization": f"Token {secret_token}"}),
    ]

    for method, route_path in mutating_routes:
        concrete_path = re.sub(r"\{[^}]+\}", "mock-android-01", route_path)
        for case_name, headers in auth_cases:
            resp = client.request(method, concrete_path, json={}, headers=headers)
            assert resp.status_code == 401, (
                f"{method} {route_path} ({concrete_path}) with {case_name} returned "
                f"HTTP {resp.status_code} instead of 401"
            )


@pytest.mark.parametrize(
    ("env_value", "expected_status"),
    [
        (None, 403),
        ("", 403),
        ("0", 403),
        ("true", 403),
        ("True", 403),
        ("yes", 403),
        ("on", 403),
        ("2", 403),
        ("1", 200),
    ],
)
def test_hardware_write_gate_env_boundaries(
    make_api_client: ApiClientFactory,
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    expected_status: int,
) -> None:
    if env_value is None:
        monkeypatch.delenv("DEVICELAB_ALLOW_WRITE", raising=False)
    else:
        monkeypatch.setenv("DEVICELAB_ALLOW_WRITE", env_value)

    _, client, _, headers = make_api_client()

    vbus_resp = client.post(
        "/api/hardware/mock-android-01/vbus-cycle",
        json={"delay_sec": 3},
        headers=headers,
    )
    assert vbus_resp.status_code == expected_status, (
        f"vbus-cycle with DEVICELAB_ALLOW_WRITE={env_value!r} returned {vbus_resp.status_code}"
    )

    charge_resp = client.post(
        "/api/hardware/mock-android-01/charge-limit",
        json={"enabled": True},
        headers=headers,
    )
    assert charge_resp.status_code == expected_status, (
        f"charge-limit with DEVICELAB_ALLOW_WRITE={env_value!r} returned {charge_resp.status_code}"
    )

    if expected_status == 200:
        assert vbus_resp.json()["status"] == "ok"
        assert charge_resp.json()["status"] == "ok"


def test_api_startup_logs_redact_bearer_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    short_token = "demo12"
    long_token = "inertprefix987654321"
    random_token = secrets.token_urlsafe(32)

    monkeypatch.delenv("DEVICELAB_API_TOKEN", raising=False)
    with caplog.at_level(logging.INFO, logger="devicelab.api"):
        app_short = create_app(driver_mode="mock", api_token=short_token, output_dir=tmp_path)
        app_long = create_app(driver_mode="mock", api_token=long_token, output_dir=tmp_path)
        app_random = create_app(driver_mode="mock", api_token=random_token, output_dir=tmp_path)
        app_ephemeral = create_app(driver_mode="mock", output_dir=tmp_path)

    ephemeral_token = app_ephemeral.state.api_token
    assert app_short.state.api_token == short_token
    assert app_long.state.api_token == long_token
    assert app_random.state.api_token == random_token
    assert ephemeral_token

    log_output = caplog.text
    assert "DeviceLab API ready (driver=mock, token=configured)" in log_output
    assert "DeviceLab API ready (driver=mock, token=ephemeral)" in log_output
    for secret_value in (short_token, long_token, random_token, ephemeral_token):
        assert secret_value not in log_output
        assert secret_value[:6] not in log_output
    assert "token=demo12" not in log_output
    assert "token=inertp" not in log_output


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


@dataclass
class _MockAdbProp:
    model: str
    sdk: str = "35"
    characteristics: str = ""

    def get(self, key: str) -> str | None:
        if key == "ro.build.version.sdk":
            return self.sdk
        if key == "ro.build.characteristics":
            return self.characteristics
        return None


@dataclass
class _MockAdbDevice:
    serial: str
    prop: _MockAdbProp


def _install_mock_adbutils(
    monkeypatch: pytest.MonkeyPatch, devices: list[_MockAdbDevice]
) -> None:
    class _MockAdbClient:
        def __init__(self, host: str = "127.0.0.1", port: int = 5037) -> None:
            self.host = host
            self.port = port

        def device_list(self) -> list[_MockAdbDevice]:
            return list(devices)

    fake_mod = types.ModuleType("adbutils")
    fake_mod.AdbClient = _MockAdbClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "adbutils", fake_mod)


async def test_android_adb_list_devices_parallel_bounded_and_preserves_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_devices = [
        _MockAdbDevice(
            serial=f"mock-android-{i:02d}",
            prop=_MockAdbProp(
                model=f"Mock Device {i:02d}" if i != 2 else "",
                sdk="37" if i == 1 else "",
            ),
        )
        for i in range(1, 11)
    ]
    _install_mock_adbutils(monkeypatch, mock_devices)

    driver = AndroidAdbDriver(adb_bin="adb", max_concurrent_adb=6)
    lock = threading.Lock()
    active = 0
    peak_active = 0
    calls: list[tuple[str, tuple[str, ...]]] = []
    latency_sec = 0.03

    def fake_run_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            calls.append((serial, args))
        try:
            time.sleep(latency_sec)
            joined = " ".join(args)
            if serial == "mock-android-02":
                # Exercise all default fallbacks for device 02
                return subprocess.CompletedProcess(
                    args=["adb", "-s", serial, *args], returncode=1, stdout="", stderr=""
                )
            if "wm size" in joined:
                stdout = (
                    "Physical size: 2560x1600\n"
                    if serial == "mock-android-03"
                    else "Physical size: 1080x2400\n"
                )
            elif "dumpsys battery" in joined:
                idx = int(serial.rsplit("-", 1)[-1])
                stdout = f"  level: {60 + idx}\n"
            elif "thermalservice headroom" in joined:
                stdout = "Headroom in 10 seconds: 0.41234\n"
            elif "pm list packages" in joined:
                stdout = "package:moe.shizuku.privileged.api\n"
            else:
                stdout = ""
            return subprocess.CompletedProcess(
                args=["adb", "-s", serial, *args], returncode=0, stdout=stdout, stderr=""
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(driver, "_run_adb", fake_run_adb)

    devices = await driver.list_devices()

    assert [d.serial for d in devices] == [f"mock-android-{i:02d}" for i in range(1, 11)]
    assert len(calls) == 50
    assert 2 <= peak_active <= 6

    # Device 01: normal phone
    assert devices[0].name == "Mock Device 01"
    assert devices[0].os == "Android SDK 37"
    assert devices[0].viewport == "1080x2400"
    assert devices[0].form_factor == DeviceFormFactor.PHONE
    assert devices[0].battery_pct == 61
    assert devices[0].thermal_headroom == 0.4123
    assert devices[0].shizuku_status == "ShizukuPlus / Shizuku-Next installed"

    # Device 02: default fallbacks preserved
    assert devices[1].name == "mock-android-02"
    assert devices[1].os == "Android SDK 35"
    assert devices[1].viewport == "1080x2400"
    assert devices[1].width == 1080
    assert devices[1].height == 2400
    assert devices[1].battery_pct == 75
    assert devices[1].thermal_headroom == 1.0
    assert devices[1].shizuku_status == "Shizuku not installed"

    # Device 03: tablet form factor preserved
    assert devices[2].viewport == "2560x1600"
    assert devices[2].form_factor == DeviceFormFactor.TABLET


async def test_android_adb_get_device_targets_single_serial_and_raises_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_devices = [
        _MockAdbDevice(
            serial=f"mock-android-{i:02d}",
            prop=_MockAdbProp(model=f"Mock Device {i:02d}", sdk="35"),
        )
        for i in range(1, 11)
    ]
    _install_mock_adbutils(monkeypatch, mock_devices)

    driver = AndroidAdbDriver(adb_bin="adb")
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_run_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        calls.append((serial, args))
        time.sleep(0.02)
        joined = " ".join(args)
        if "wm size" in joined:
            stdout = "Physical size: 1200x2670\n"
        elif "dumpsys battery" in joined:
            stdout = "  level: 91\n"
        elif "thermalservice headroom" in joined:
            stdout = "Headroom in 10 seconds: 0.25\n"
        elif "pm list packages" in joined:
            stdout = "package:moe.shizuku.privileged.api\n"
        else:
            stdout = ""
        return subprocess.CompletedProcess(
            args=["adb", "-s", serial, *args], returncode=0, stdout=stdout, stderr=""
        )

    monkeypatch.setattr(driver, "_run_adb", fake_run_adb)

    dev = await driver.get_device("mock-android-07")
    assert dev.serial == "mock-android-07"
    assert dev.width == 1200
    assert dev.height == 2670
    assert dev.battery_pct == 91
    assert dev.thermal_headroom == 0.25
    assert len(calls) == 5
    assert {serial for serial, _ in calls} == {"mock-android-07"}

    calls.clear()
    with pytest.raises(KeyError, match="Android device not connected") as exc_missing:
        await driver.get_device("mock-android-99")
    assert "mock-android-99" not in str(exc_missing.value)
    assert calls == []


async def test_android_adb_tap_and_swipe_issue_two_targeted_calls_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_devices = [
        _MockAdbDevice(
            serial=f"mock-android-{i:02d}",
            prop=_MockAdbProp(model=f"Mock Device {i:02d}", sdk="35"),
        )
        for i in range(1, 11)
    ]
    _install_mock_adbutils(monkeypatch, mock_devices)

    driver = AndroidAdbDriver(adb_bin="adb")
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_run_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        calls.append((serial, args))
        if serial == "mock-android-99":
            return subprocess.CompletedProcess(
                args=["adb", "-s", serial, *args],
                returncode=1,
                stdout="",
                stderr="error: device 'mock-android-99' not found\n",
            )
        joined = " ".join(args)
        stdout = "Physical size: 1000x2000\n" if "wm size" in joined else ""
        return subprocess.CompletedProcess(
            args=["adb", "-s", serial, *args], returncode=0, stdout=stdout, stderr=""
        )

    monkeypatch.setattr(driver, "_run_adb", fake_run_adb)

    tap_res = await driver.tap_coordinates("mock-android-05", 50.0, 25.0)
    assert tap_res == {"status": "ok", "serial": "mock-android-05", "x": 500, "y": 500}
    assert calls == [
        ("mock-android-05", ("shell", "wm", "size")),
        ("mock-android-05", ("shell", "input", "tap", "500", "500")),
    ]

    calls.clear()
    swipe_res = await driver.swipe("mock-android-08", 50.0, 80.0, 50.0, 20.0, duration_ms=300)
    assert swipe_res == {
        "status": "ok",
        "serial": "mock-android-08",
        "x1": 500,
        "y1": 1600,
        "x2": 500,
        "y2": 400,
        "duration_ms": 300,
    }
    assert calls == [
        ("mock-android-08", ("shell", "wm", "size")),
        ("mock-android-08", ("shell", "input", "swipe", "500", "1600", "500", "400", "300")),
    ]

    calls.clear()
    with pytest.raises(KeyError, match="Android device not connected") as exc_tap:
        await driver.tap_coordinates("mock-android-99", 50.0, 50.0)
    assert "mock-android-99" not in str(exc_tap.value)
    assert calls == [("mock-android-99", ("shell", "wm", "size"))]

    calls.clear()
    with pytest.raises(KeyError, match="Android device not connected") as exc_swipe:
        await driver.swipe("mock-android-99", 50.0, 70.0, 50.0, 30.0)
    assert "mock-android-99" not in str(exc_swipe.value)
    assert calls == [("mock-android-99", ("shell", "wm", "size"))]


def test_screenshot_preview_resize_and_cache(api_client: MockApiClient) -> None:
    client = api_client.client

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
    large_png = _make_solid_png((24, 48, 96), width=1200, height=2670)
    encoded, mime = encode_preview_image(large_png, max_edge=480, fmt="webp", quality=75)
    assert mime == "image/webp"
    with Image.open(io.BytesIO(encoded)) as thumb:
        assert max(thumb.width, thumb.height) == 480


def test_live_screenshot_decoupled_from_inspect_cache_after_qa_sync(
    api_client: MockApiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, _, headers = api_client
    serial = "mock-android-01"

    driver = app.state.runtime.fleet.driver
    screenshot_calls: list[str] = []
    live_colors = [
        (220, 40, 40),
        (40, 200, 80),
        (40, 120, 220),
        (220, 180, 40),
        (180, 60, 220),
        (40, 200, 200),
        (240, 120, 60),
    ]

    async def fake_take_screenshot(target_serial: str) -> bytes:
        screenshot_calls.append(target_serial)
        color = live_colors[(len(screenshot_calls) - 1) % len(live_colors)]
        return _make_solid_png(color)

    monkeypatch.setattr(driver, "take_screenshot", fake_take_screenshot)
    fake_clock = FakeMonotonicClock.install(monkeypatch, api_server)

    # 1. QA sync populates Fleet._inspect_cache and seeds preview_cache for default preview key
    sync_resp = client.post(
        "/api/qa/sync",
        json={"url": "http://localhost:3000/checkout", "serials": [serial]},
        headers=headers,
    )
    assert sync_resp.status_code == 200
    assert len(screenshot_calls) == 0

    # Immediate non-fresh screenshot inside TTL hits seeded preview_cache (no duplicate capture)
    seeded_resp = client.get(f"/api/devices/{serial}/screenshot")
    assert seeded_resp.status_code == 200
    assert seeded_resp.headers["cache-control"] == "no-store"
    assert len(screenshot_calls) == 0
    sync_frame_bytes = seeded_resp.content

    # 1b. Once PREVIEW_CACHE_TTL_SEC elapses after QA sync, fresh=false calls take_screenshot
    fake_clock.advance(api_server.PREVIEW_CACHE_TTL_SEC + 0.05)

    post_ttl_resp = client.get(f"/api/devices/{serial}/screenshot")
    assert post_ttl_resp.status_code == 200
    assert post_ttl_resp.headers["cache-control"] == "no-store"
    assert len(screenshot_calls) == 1
    assert post_ttl_resp.content != sync_frame_bytes

    # 2. Mutating device actions invalidate preview_cache immediately even inside 0.8s TTL
    mutations = [
        (f"/api/devices/{serial}/touch", {"x_pct": 50, "y_pct": 50}),
        (
            f"/api/devices/{serial}/swipe",
            {"x1_pct": 50, "y1_pct": 70, "x2_pct": 50, "y2_pct": 30, "duration_ms": 200},
        ),
        (f"/api/devices/{serial}/keyevent", {"keycode": "KEYCODE_BACK"}),
        (f"/api/devices/{serial}/input-text", {"text": "hello", "clear_first": False}),
    ]
    for path, payload in mutations:
        before_calls = len(screenshot_calls)
        mut_resp = client.post(path, json=payload, headers=headers)
        assert mut_resp.status_code == 200
        shot_resp = client.get(f"/api/devices/{serial}/screenshot")
        assert shot_resp.status_code == 200
        assert shot_resp.headers["cache-control"] == "no-store"
        assert len(screenshot_calls) == before_calls + 1
        assert shot_resp.content != sync_frame_bytes

    # 3. After PREVIEW_CACHE_TTL_SEC elapses, fresh=false calls take_screenshot and never reverts
    fresh_calls_before = len(screenshot_calls)
    fresh_resp = client.get(f"/api/devices/{serial}/screenshot?fresh=true")
    assert fresh_resp.status_code == 200
    assert len(screenshot_calls) == fresh_calls_before + 1
    assert fresh_resp.content != sync_frame_bytes

    fake_clock.advance(api_server.PREVIEW_CACHE_TTL_SEC + 0.05)

    poll_resp = client.get(f"/api/devices/{serial}/screenshot")
    assert poll_resp.status_code == 200
    assert len(screenshot_calls) == fresh_calls_before + 2
    assert poll_resp.content != sync_frame_bytes

    # 4. Audit bundle still reads intact screenshot_b64 from Fleet._inspect_cache after touch
    cached_inspect = app.state.runtime.fleet.get_cached_inspect(serial)
    assert cached_inspect is not None
    assert cached_inspect.screenshot_b64

    bundle_resp = client.post(
        "/api/audit-bundle",
        json={
            "url": "http://localhost:3000/checkout",
            "scope": "all",
            "sheet_mode": "single",
            "serials": [serial],
        },
        headers=headers,
    )
    assert bundle_resp.status_code == 200
    bundle_data = bundle_resp.json()
    sheet_resp = client.get(
        f"/api/audit-bundle/{bundle_data['bundle_id']}/file/{bundle_data['contact_sheet_files'][0]}"
    )
    assert sheet_resp.status_code == 200
    assert sheet_resp.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(sheet_resp.content)) as sheet_img:
        assert sheet_img.width > 0 and sheet_img.height > 0


def test_preview_cache_lru_and_byte_bounds(
    api_client: MockApiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, _, headers = api_client
    serial = "mock-android-01"
    other_serial = "mock-ios-01"

    driver = app.state.runtime.fleet.driver
    screenshot_calls: list[str] = []
    solid_png = _make_solid_png((80, 140, 210))

    async def fake_take_screenshot(target_serial: str) -> bytes:
        screenshot_calls.append(target_serial)
        return solid_png

    monkeypatch.setattr(driver, "take_screenshot", fake_take_screenshot)
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_TTL_SEC", 10.0)
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_MAX_ENTRIES", 3)
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_MAX_BYTES", 16 * 1024 * 1024)

    # Fill cache to max entries (3)
    for edge in (200, 201, 202):
        resp = client.get(f"/api/devices/{serial}/screenshot?max_edge={edge}&format=webp")
        assert resp.status_code == 200
    assert len(screenshot_calls) == 3
    assert len(app.state.preview_cache) == 3

    # Touch max_edge=200 so it becomes MRU; max_edge=201 is now LRU
    hit_resp = client.get(f"/api/devices/{serial}/screenshot?max_edge=200&format=webp")
    assert hit_resp.status_code == 200
    assert len(screenshot_calls) == 3

    # Adding max_edge=203 evicts LRU entry (201) while keeping 200
    resp_203 = client.get(f"/api/devices/{serial}/screenshot?max_edge=203&format=webp")
    assert resp_203.status_code == 200
    assert len(app.state.preview_cache) == 3
    assert (serial, 201, "webp") not in app.state.preview_cache
    assert (serial, 200, "webp") in app.state.preview_cache

    # Re-reading 200 is still a cache hit
    hit_again = client.get(f"/api/devices/{serial}/screenshot?max_edge=200&format=webp")
    assert hit_again.status_code == 200
    assert len(screenshot_calls) == 4

    # Enforce PREVIEW_CACHE_MAX_BYTES cap
    single_len = len(resp_203.content)
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_MAX_ENTRIES", 64)
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_MAX_BYTES", single_len * 2 + 16)
    for edge in range(300, 305):
        r = client.get(f"/api/devices/{serial}/screenshot?max_edge={edge}&format=webp")
        assert r.status_code == 200
    total_cached_bytes = sum(len(v[1]) for v in app.state.preview_cache.values())
    assert total_cached_bytes <= api_server.PREVIEW_CACHE_MAX_BYTES
    assert len(app.state.preview_cache) <= 2

    # Single image larger than PREVIEW_CACHE_MAX_BYTES is served (200) but not cached
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_MAX_BYTES", max(1, single_len - 1))
    oversized = client.get(f"/api/devices/{serial}/screenshot?max_edge=310&format=webp")
    assert oversized.status_code == 200
    assert len(oversized.content) > api_server.PREVIEW_CACHE_MAX_BYTES
    assert (serial, 310, "webp") not in app.state.preview_cache

    # Invalidation subtracts removed entry bytes so another device can fill up to the byte limit
    probe = client.get(f"/api/devices/{serial}/screenshot?max_edge=400&format=webp")
    assert probe.status_code == 200
    edge400_len = len(probe.content)
    monkeypatch.setattr(api_server, "PREVIEW_CACHE_MAX_BYTES", edge400_len * 2 + 64)
    for edge in (400, 401):
        assert (
            client.get(f"/api/devices/{serial}/screenshot?max_edge={edge}&format=webp").status_code
            == 200
        )
    assert len(app.state.preview_cache) == 2

    mut = client.post(
        f"/api/devices/{serial}/touch",
        json={"x_pct": 50, "y_pct": 50},
        headers=headers,
    )
    assert mut.status_code == 200
    assert all(k[0] != serial for k in app.state.preview_cache)

    for edge in (400, 401):
        assert (
            client.get(
                f"/api/devices/{other_serial}/screenshot?max_edge={edge}&format=webp"
            ).status_code
            == 200
        )
    assert len(app.state.preview_cache) == 2


def test_preview_cache_bounds_memory_and_prunes_expired_entries(
    api_client: MockApiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client, _, _ = api_client
    driver = app.state.runtime.fleet.driver

    # Build a detailed 256x256 PNG so encoded PNG payloads are non-trivial (~30-60KB each)
    img = Image.new("RGB", (256, 256))
    pixels = [
        ((x * 7 + y * 13) % 256, (x * 11 ^ y * 5) % 256, (x * 3 + y * 17) % 256)
        for y in range(256)
        for x in range(256)
    ]
    img.putdata(pixels)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    detailed_png = buf.getvalue()

    async def fake_take_screenshot(target_serial: str) -> bytes:
        return detailed_png

    monkeypatch.setattr(driver, "take_screenshot", fake_take_screenshot)
    fake_clock = FakeMonotonicClock.install(monkeypatch, api_server)

    serials = [d["serial"] for d in client.get("/api/devices").json()]
    assert len(serials) >= 2
    per_device = (api_server.PREVIEW_CACHE_MAX_ENTRIES // len(serials)) + 4

    tracemalloc.start()
    try:
        gc.collect()
        before_bytes, _ = tracemalloc.get_traced_memory()
        total_payload_bytes = 0

        for serial in serials:
            for edge in range(500, 500 + per_device):
                r = client.get(f"/api/devices/{serial}/screenshot?max_edge={edge}&format=png")
                assert r.status_code == 200
                total_payload_bytes += len(r.content)

        assert len(app.state.preview_cache) <= api_server.PREVIEW_CACHE_MAX_ENTRIES
        cached_bytes = sum(len(v[1]) for v in app.state.preview_cache.values())
        assert cached_bytes <= api_server.PREVIEW_CACHE_MAX_BYTES

        fake_clock.advance(api_server.PREVIEW_CACHE_TTL_SEC + 0.15)
        r = client.get(f"/api/devices/{serials[0]}/screenshot?max_edge=480&format=webp")
        assert r.status_code == 200
        assert len(app.state.preview_cache) == 1

        gc.collect()
        after_bytes, _ = tracemalloc.get_traced_memory()
        assert (after_bytes - before_bytes) < int(total_payload_bytes * 0.65)
    finally:
        tracemalloc.stop()


def test_swipe_keyevent_and_health_embed_url(
    make_api_client: ApiClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVICELAB_SCRCPY_EMBED_BASE_URL", "https://example.local:8450")
    _, client, _, headers = make_api_client()

    health = client.get("/api/health").json()
    assert health["scrcpy_embed_base_url"] == "https://example.local:8450"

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

    assert validate_keycode("KEYCODE_HOME") == "KEYCODE_HOME"
    with pytest.raises(ValueError):
        validate_keycode("HOME;rm -rf /")


def test_audit_bundle_archive_and_history_endpoints(
    api_client: MockApiClient, tmp_path: Path
) -> None:
    _, client, _, headers = api_client

    forbidden_path_keys = ("bundle_dir", "json_path", "markdown_path", "archive_path")

    first = client.post(
        "/api/audit-bundle",
        json={"url": "http://localhost:3000/checkout", "scope": "issues", "sheet_mode": "single"},
        headers=headers,
    )
    assert first.status_code == 200
    first_data = first.json()
    assert not any(key in first_data for key in forbidden_path_keys)

    second = client.post(
        "/api/audit-bundle",
        json={
            "url": "http://localhost:3000/pricing",
            "scope": "all",
            "sheet_mode": "per_device",
            "serials": ["mock-ios-01", "mock-android-02"],
        },
        headers=headers,
    )
    assert second.status_code == 200
    second_data = second.json()
    assert not any(key in second_data for key in forbidden_path_keys)

    # Archive endpoint returns valid ZIP with all PNG sheets, JSON, and Markdown
    zip_resp = client.get(f"/api/audit-bundle/{second_data['bundle_id']}/archive")
    assert zip_resp.status_code == 200
    assert zip_resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
        names = set(zf.namelist())
        expected = set(second_data["contact_sheet_files"]) | {"audit-bundle.json", "fix-plan.md"}
        assert names == expected

    # Path traversal and invalid bundle_id must be rejected with HTTP 400
    assert client.get("/api/audit-bundle/bad..id/archive").status_code == 400
    assert client.get("/api/audit-bundle/bad;id/archive").status_code == 400
    assert client.get("/api/audit-bundle/nonexistent-bundle/archive").status_code == 404

    # History endpoint returns bundles newest first with required metadata and file counts
    # Also verify a legacy bundle on disk without scope/serials loads cleanly with safe defaults
    legacy_dir = tmp_path / "bundle-legacy-api"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "audit-bundle.json").write_text(
        '{"schema": "devicelab.audit_bundle.v1", "generatedAt": "2024-01-01T00:00:00+00:00", '
        '"targetUrl": "http://localhost:3000/legacy", "route": "/legacy", '
        '"sheetMode": "single", "contactSheetFiles": [], "devices": []}',
        encoding="utf-8",
    )

    assert second_data["audit_json"]["scope"] == "all"
    assert second_data["audit_json"]["serials"] == ["mock-ios-01", "mock-android-02"]
    assert first_data["audit_json"]["scope"] == "issues"
    assert first_data["audit_json"]["serials"] is None

    hist_resp = client.get("/api/audit-bundles")
    assert hist_resp.status_code == 200
    history = hist_resp.json()
    assert len(history) == 3
    for item in history:
        assert not any(key in item for key in forbidden_path_keys)
    assert history[0]["bundle_id"] == second_data["bundle_id"]
    assert history[0]["route"] == "/pricing"
    assert history[0]["scope"] == "all"
    assert history[0]["sheetMode"] == "per_device"
    assert history[0]["serials"] == ["mock-ios-01", "mock-android-02"]
    assert history[0]["deviceCount"] == 2
    assert history[0]["contactSheetCount"] == 2
    assert history[0]["fileCount"] == 5
    assert history[0]["hasArchive"] is True
    assert history[0]["generatedAt"]
    assert history[1]["bundle_id"] == first_data["bundle_id"]
    assert history[1]["route"] == "/checkout"
    assert history[1]["scope"] == "issues"
    assert history[1]["sheetMode"] == "single"
    assert history[1]["serials"] is None
    assert history[1]["hasArchive"] is True
    assert history[2]["bundle_id"] == "bundle-legacy-api"
    assert history[2]["scope"] == "issues"
    assert history[2]["serials"] is None
    assert history[2]["contactSheetFiles"] == []
    assert history[2]["hasArchive"] is False


def test_sync_and_inspect_omit_screenshot_b64_by_default(api_client: MockApiClient) -> None:
    app, client, _, headers = api_client
    url = "http://localhost:3000/checkout"
    serial = "mock-android-01"

    # 1. Default GET /api/devices/{serial}/inspect (cache miss + cache hit) omits screenshot_b64
    inspect_miss = client.get(f"/api/devices/{serial}/inspect", params={"url": url})
    assert inspect_miss.status_code == 200
    assert len(inspect_miss.content) < 10 * 1024
    assert "screenshot_b64" not in inspect_miss.json()

    inspect_hit = client.get(f"/api/devices/{serial}/inspect", params={"url": url})
    assert inspect_hit.status_code == 200
    assert len(inspect_hit.content) < 10 * 1024
    assert "screenshot_b64" not in inspect_hit.json()

    # Opt-in include_screenshot=true on cache hit returns non-empty screenshot_b64
    inspect_hit_with_shot = client.get(
        f"/api/devices/{serial}/inspect",
        params={"url": url, "include_screenshot": "true"},
    )
    assert inspect_hit_with_shot.status_code == 200
    assert inspect_hit_with_shot.json().get("screenshot_b64")
    assert len(inspect_hit_with_shot.content) > len(inspect_hit.content)

    # Subsequent default cache hit still omits screenshot_b64 without mutating _inspect_cache
    inspect_hit_again = client.get(f"/api/devices/{serial}/inspect", params={"url": url})
    assert inspect_hit_again.status_code == 200
    assert "screenshot_b64" not in inspect_hit_again.json()
    cached = app.state.runtime.fleet.get_cached_inspect(serial)
    assert cached is not None
    assert cached.screenshot_b64

    # Opt-in include_screenshot=true on cache miss returns non-empty screenshot_b64
    inspect_miss_with_shot = client.get(
        "/api/devices/mock-ios-01/inspect",
        params={"url": "http://localhost:3000/pricing", "include_screenshot": "true"},
    )
    assert inspect_miss_with_shot.status_code == 200
    assert inspect_miss_with_shot.json().get("screenshot_b64")

    # 2. Default POST /api/qa/sync omits screenshot_b64 and stays below 10 KiB in mock mode
    sync_default = client.post("/api/qa/sync", json={"url": url}, headers=headers)
    assert sync_default.status_code == 200
    assert len(sync_default.content) < 10 * 1024
    sync_items = sync_default.json()
    assert len(sync_items) == 4
    assert all("screenshot_b64" not in item for item in sync_items)

    # 3. Preview screenshot and audit bundle still work after default sync
    shot_resp = client.get(f"/api/devices/{serial}/screenshot")
    assert shot_resp.status_code == 200
    assert shot_resp.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(shot_resp.content)) as im:
        assert im.format == "WEBP"
        assert im.width > 0 and im.height > 0

    bundle_resp = client.post(
        "/api/audit-bundle",
        json={"url": url, "scope": "all", "sheet_mode": "single"},
        headers=headers,
    )
    assert bundle_resp.status_code == 200
    bundle_data = bundle_resp.json()
    sheet_resp = client.get(
        f"/api/audit-bundle/{bundle_data['bundle_id']}/file/{bundle_data['contact_sheet_files'][0]}"
    )
    assert sheet_resp.status_code == 200
    assert sheet_resp.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(sheet_resp.content)) as sheet_img:
        assert sheet_img.width > 0 and sheet_img.height > 0

    # 4. Opt-in POST /api/qa/sync with include_screenshot=true returns non-empty screenshot_b64
    sync_with_shot = client.post(
        "/api/qa/sync",
        json={"url": url, "include_screenshot": True},
        headers=headers,
    )
    assert sync_with_shot.status_code == 200
    sync_with_shot_items = sync_with_shot.json()
    assert len(sync_with_shot_items) == 4
    assert all(item.get("screenshot_b64") for item in sync_with_shot_items)
    assert len(sync_with_shot.content) > len(sync_default.content)


def test_build_qa_issues_prioritizes_errors_and_clamps_bboxes() -> None:
    raw = [
        {
            "kind": "small-tap-target",
            "severity": "warn",
            "title": "タップ領域過小 (< 44px)",
            "selector": "button.tiny",
            "bbox": {"left": 10.0, "top": 20.0, "width": 8.0, "height": 4.0},
            "suggestion": "Increase tap area",
        },
        {
            "kind": "horizontal-overflow",
            "severity": "error",
            "title": "横スクロール溢れ (Horizontal Overflow)",
            "selector": ".wide-card",
            "bbox": {"left": 95.0, "top": 12.0, "width": 25.0, "height": 15.0},
            "suggestion": "Set max-width: 100%",
        },
    ]
    issues = _build_qa_issues(raw)
    assert len(issues) == 2
    assert issues[0].severity == "error"
    assert issues[0].label == "QA-01"
    assert issues[0].selector == ".wide-card"
    assert issues[0].bbox.left + issues[0].bbox.width <= 100.0
    assert issues[1].severity == "warn"
    assert issues[1].label == "QA-02"


async def test_android_driver_visual_qa_evaluates_cdp_and_reuses_recent_inspect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    driver = AndroidAdbDriver()
    cdp_calls = 0

    class _FakePage:
        async def evaluate(self, script: str):
            if "document.querySelector('body')" in script:
                return True
            return [
                {
                    "kind": "horizontal-overflow",
                    "severity": "error",
                    "title": "横スクロール溢れ (Horizontal Overflow)",
                    "selector": ".promo-banner",
                    "bbox": {"left": 0.0, "top": 10.0, "width": 100.0, "height": 8.0},
                    "suggestion": "Constrain width to 100%",
                }
            ]

        async def screenshot(self) -> bytes:
            return _make_solid_png((40, 80, 120), width=60, height=100)

    @asynccontextmanager
    async def _fake_cdp_session(serial: str, url: str, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal cdp_calls
        cdp_calls += 1
        yield _FakePage()

    monkeypatch.setattr(driver, "_cdp_page_session", _fake_cdp_session)

    res = await driver.web_open_and_inspect("mock-android-01", "http://localhost:3000/checkout")
    assert cdp_calls == 1
    assert len(res.qa_issues) == 1
    assert res.qa_issues[0].selector == ".promo-banner"

    # Subsequent run_visual_qa for the same URL reuses recent inspection without reopening CDP
    issues = await driver.run_visual_qa("mock-android-01", "http://localhost:3000/checkout")
    assert cdp_calls == 1
    assert len(issues) == 1
    assert issues[0].id == res.qa_issues[0].id
    assert driver._current_urls["mock-android-01"] == "http://localhost:3000/checkout"

    # Different URL opens a fresh CDP session and updates tracked current_url
    issues_other = await driver.run_visual_qa("mock-android-01", "http://localhost:3000/pricing")
    assert cdp_calls == 2
    assert len(issues_other) == 1
    assert driver._current_urls["mock-android-01"] == "http://localhost:3000/pricing"


async def test_android_driver_perform_action_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = AndroidAdbDriver()
    adb_calls: list[tuple[str, ...]] = []
    unlock_calls: list[str] = []
    power_state = {"asleep": True, "user_rotation": "0"}

    async def _fake_adb(serial: str, *args: str, timeout: float = 15.0):
        adb_calls.append((serial, *args))
        if args == ("shell", "dumpsys", "power"):
            wake_val = "Asleep" if power_state["asleep"] else "Awake"
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=f"mWakefulness={wake_val}\n", stderr=""
            )
        if args == ("shell", "settings", "get", "system", "user_rotation"):
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=f"{power_state['user_rotation']}\n", stderr=""
            )
        if args == ("shell", "wm", "size"):
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout="Physical size: 1080x2400\n", stderr=""
            )
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    async def _fake_unlock(serial: str) -> None:
        unlock_calls.append(serial)

    monkeypatch.setattr(driver, "_adb", _fake_adb)
    monkeypatch.setattr(driver, "unlock", _fake_unlock)

    # wake_or_power when asleep -> calls safe unlock()
    woke_res = await driver.perform_action("mock-android-01", "wake_or_power")
    assert woke_res["woke"] is True
    assert unlock_calls == ["mock-android-01"]

    # wake_or_power when awake -> sends KEYCODE_POWER
    power_state["asleep"] = False
    sleep_res = await driver.perform_action("mock-android-01", "wake_or_power")
    assert sleep_res["woke"] is False
    assert ("mock-android-01", "shell", "input", "keyevent", "KEYCODE_POWER") in adb_calls

    # statusbar & settings
    await driver.perform_action("mock-android-01", "open_notifications")
    await driver.perform_action("mock-android-01", "open_quick_settings")
    await driver.perform_action("mock-android-01", "close_statusbar")
    await driver.perform_action("mock-android-01", "open_settings")
    assert ("mock-android-01", "shell", "cmd", "statusbar", "expand-notifications") in adb_calls
    assert ("mock-android-01", "shell", "cmd", "statusbar", "expand-settings") in adb_calls
    assert ("mock-android-01", "shell", "cmd", "statusbar", "collapse") in adb_calls
    assert (
        "mock-android-01",
        "shell",
        "am",
        "start",
        "-a",
        "android.settings.SETTINGS",
    ) in adb_calls

    # rotate_toggle: 0 -> 1, then 1 -> 0
    rot1 = await driver.perform_action("mock-android-01", "rotate_toggle")
    assert rot1["user_rotation"] == 1
    assert rot1["accelerometer_rotation"] == 0
    power_state["user_rotation"] = "1"
    rot2 = await driver.perform_action("mock-android-01", "rotate_toggle")
    assert rot2["user_rotation"] == 0
    assert rot2["accelerometer_rotation"] == 1

    # swipe_prev / swipe_next
    await driver.perform_action("mock-android-01", "swipe_prev")
    await driver.perform_action("mock-android-01", "swipe_next")
    assert (
        "mock-android-01", "shell", "input", "swipe", "216", "1200", "864", "1200", "220"
    ) in adb_calls
    assert (
        "mock-android-01", "shell", "input", "swipe", "864", "1200", "216", "1200", "220"
    ) in adb_calls


def test_api_serials_deduplication_and_bounds(api_client: MockApiClient) -> None:
    assert validate_serials(["mock-ios-01", "mock-android-01", "mock-ios-01"]) == [
        "mock-ios-01",
        "mock-android-01",
    ]
    with pytest.raises(ValueError, match="Too many serials"):
        validate_serials(["mock-android-01"] * (MAX_SERIALS_PER_REQUEST + 1))

    app, client, _, headers = api_client
    url = "http://localhost:3000/checkout"

    # Oversized serials lists fail fast with HTTP 422 before acquiring any device lock
    oversized = ["mock-android-01"] * (MAX_SERIALS_PER_REQUEST + 1)
    for path, payload in (
        ("/api/qa/sync", {"url": url, "serials": oversized}),
        ("/api/qa/visual", {"url": url, "serials": oversized}),
        (
            "/api/audit-bundle",
            {"url": url, "scope": "issues", "sheet_mode": "single", "serials": oversized},
        ),
    ):
        resp = client.post(path, json=payload, headers=headers)
        assert resp.status_code == 422, f"Expected 422 for {path}, got {resp.status_code}"
    assert app.state.runtime.fleet._locks == {}

    # Invalid serials return HTTP 400 on QA and audit-bundle routes
    for path, payload in (
        ("/api/qa/sync", {"url": url, "serials": ["bad;serial"]}),
        ("/api/qa/visual", {"url": url, "serials": ["bad;serial"]}),
        (
            "/api/audit-bundle",
            {"url": url, "scope": "issues", "sheet_mode": "single", "serials": ["bad;serial"]},
        ),
    ):
        resp = client.post(path, json=payload, headers=headers)
        assert resp.status_code == 400, f"Expected 400 for {path}, got {resp.status_code}"
    assert app.state.runtime.fleet._locks == {}

    # Duplicate serials in POST /api/qa/sync execute once per unique device
    sync_dup = client.post(
        "/api/qa/sync",
        json={"url": url, "serials": ["mock-android-01"] * 5},
        headers=headers,
    )
    assert sync_dup.status_code == 200
    body = sync_dup.json()
    assert len(body) == 1
    assert body[0]["serial"] == "mock-android-01"

    # Duplicate serials in POST /api/qa/visual return unique entries
    visual_dup = client.post(
        "/api/qa/visual",
        json={"url": url, "serials": ["mock-ios-01", "mock-android-02", "mock-ios-01"]},
        headers=headers,
    )
    assert visual_dup.status_code == 200
    assert list(visual_dup.json().keys()) == ["mock-ios-01", "mock-android-02"]


def test_http_security_headers_middleware(
    make_api_client: ApiClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEVICELAB_SCRCPY_EMBED_BASE_URL", raising=False)
    app, client, token, auth_headers = make_api_client()

    @app.get("/api/_test-custom-csp")
    async def _custom_csp() -> api_server.Response:
        return api_server.Response(
            content="ok",
            media_type="text/plain",
            headers={"Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'"},
        )

    def _parse_csp(header_value: str) -> dict[str, list[str]]:
        return {
            parts[0].lower(): [tok.lower() for tok in parts[1:]]
            for directive in header_value.split(";")
            if (parts := directive.strip().split())
        }

    def _assert_security_headers(
        resp: Any,
        *,
        expected_csp: str | None = None,
        expected_frame_src: list[str] | None = None,
    ) -> None:
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        csp = resp.headers.get("content-security-policy") or ""
        if expected_csp is not None:
            assert csp == expected_csp
            return
        directives = _parse_csp(csp)
        assert directives["default-src"] == ["'self'"]
        assert directives["script-src"] == ["'self'"]
        assert directives["style-src"] == ["'self'", "'unsafe-inline'"]
        assert directives["img-src"] == ["'self'", "blob:", "data:"]
        assert directives["connect-src"] == ["'self'", "ws:", "wss:"]
        assert directives["frame-src"] == (expected_frame_src or ["'self'", "https:"])
        assert directives["object-src"] == ["'none'"]
        assert directives["base-uri"] == ["'none'"]
        assert directives["frame-ancestors"] == ["'none'"]
        for key in ("default-src", "script-src"):
            assert "'unsafe-inline'" not in directives[key]
            assert "'unsafe-eval'" not in directives[key]

    # Dashboard HTML, JSON API health, and static JS asset
    for route in ("/", "/api/health", "/static/app.js"):
        resp = client.get(route)
        assert resp.status_code == 200
        _assert_security_headers(resp)

    # Configured DEVICELAB_SCRCPY_EMBED_BASE_URL narrows frame-src to its origin
    monkeypatch.setenv(
        "DEVICELAB_SCRCPY_EMBED_BASE_URL", "https://example.local:8450/scrcpy/?toolbar=0"
    )
    embed_https_resp = client.get("/")
    assert embed_https_resp.status_code == 200
    _assert_security_headers(
        embed_https_resp, expected_frame_src=["'self'", "https://example.local:8450"]
    )

    monkeypatch.setenv("DEVICELAB_SCRCPY_EMBED_BASE_URL", "http://127.0.0.1:8450")
    embed_http_resp = client.get("/api/health")
    assert embed_http_resp.status_code == 200
    _assert_security_headers(
        embed_http_resp, expected_frame_src=["'self'", "http://127.0.0.1:8450"]
    )

    # Malformed or injection-attempt embed URLs safely fall back to https:
    for bad_embed in (
        "javascript:alert(1)",
        "https://example.local:8450; script-src 'unsafe-inline'",
        "not-a-valid-url",
    ):
        monkeypatch.setenv("DEVICELAB_SCRCPY_EMBED_BASE_URL", bad_embed)
        fallback_resp = client.get("/")
        assert fallback_resp.status_code == 200
        _assert_security_headers(fallback_resp, expected_frame_src=["'self'", "https:"])

    monkeypatch.delenv("DEVICELAB_SCRCPY_EMBED_BASE_URL", raising=False)

    # Audit bundle archive and file downloads
    bundle_resp = client.post(
        "/api/audit-bundle",
        json={"url": "http://localhost:3000/checkout", "scope": "issues", "sheet_mode": "single"},
        headers=auth_headers,
    )
    assert bundle_resp.status_code == 200
    _assert_security_headers(bundle_resp)
    bundle_data = bundle_resp.json()

    archive_resp = client.get(f"/api/audit-bundle/{bundle_data['bundle_id']}/archive")
    assert archive_resp.status_code == 200
    _assert_security_headers(archive_resp)

    file_resp = client.get(
        f"/api/audit-bundle/{bundle_data['bundle_id']}/file/{bundle_data['contact_sheet_files'][0]}"
    )
    assert file_resp.status_code == 200
    _assert_security_headers(file_resp)

    # 4xx error responses (401 unauthorized, 404 not found, 400 invalid serial, 422 validation)
    unauth_resp = client.post("/api/qa/sync", json={"url": "http://localhost:3000/checkout"})
    assert unauth_resp.status_code == 401
    _assert_security_headers(unauth_resp)

    not_found_resp = client.get("/api/does-not-exist")
    assert not_found_resp.status_code == 404
    _assert_security_headers(not_found_resp)

    bad_serial_resp = client.get("/api/devices/bad;serial/screenshot")
    assert bad_serial_resp.status_code == 400
    _assert_security_headers(bad_serial_resp)

    validation_resp = client.post(
        "/api/devices/mock-android-01/scroll",
        json={"percent": 999},
        headers=auth_headers,
    )
    assert validation_resp.status_code == 422
    _assert_security_headers(validation_resp)

    # Screenshot preview preserves Cache-Control and ETag on both 200 and 304 responses
    shot_resp = client.get("/api/devices/mock-android-01/screenshot")
    assert shot_resp.status_code == 200
    assert shot_resp.headers.get("cache-control") == "no-store"
    etag = shot_resp.headers.get("etag")
    assert etag
    _assert_security_headers(shot_resp)

    not_modified_resp = client.get(
        "/api/devices/mock-android-01/screenshot", headers={"If-None-Match": etag}
    )
    assert not_modified_resp.status_code == 304
    assert not_modified_resp.headers.get("cache-control") == "no-store"
    assert not_modified_resp.headers.get("etag") == etag
    _assert_security_headers(not_modified_resp)

    # Route-specific Content-Security-Policy header is preserved
    custom_csp_resp = client.get("/api/_test-custom-csp")
    assert custom_csp_resp.status_code == 200
    _assert_security_headers(
        custom_csp_resp, expected_csp="default-src 'self'; frame-ancestors 'none'"
    )

    # WebSocket upgrade on /ws/events remains unaffected
    with client.websocket_connect(f"/ws/events?token={token}") as ws:
        assert ws is not None


def test_parse_display_info_and_classify_form_factor() -> None:
    # 1. Phone profile (1200x2670, 520dpi, nosdcard) -> PHONE, portrait kept
    phone_dumpsys = (
        "    init=1200x2670 520dpi cur=1200x2670 app=1200x2670\n"
        "    mRotation=0\n"
        "      mCurrentRotation=ROTATION_0\n"
    )
    w, h, density, landscape = parse_display_info(phone_dumpsys, "Physical size: 1200x2670\n")
    assert (w, h, density, landscape) == (1200, 2670, 520, False)
    assert classify_form_factor(w, h, density=density, characteristics="nosdcard") == (
        DeviceFormFactor.PHONE
    )

    # Emulator profile (1080x2400, 420dpi, emulator) -> PHONE
    emu_dumpsys = "init=1080x2400 420dpi cur=1080x2400 mRotation=0\n"
    ew, eh, edensity, eland = parse_display_info(emu_dumpsys, "Physical size: 1080x2400\n")
    assert (ew, eh, edensity, eland) == (1080, 2400, 420, False)
    assert classify_form_factor(ew, eh, density=edensity, characteristics="emulator") == (
        DeviceFormFactor.PHONE
    )

    # 2. Compact tablet portrait (1880x3008, 403dpi, mRotation=0) -> TABLET, (1880, 3008)
    tab_port_dumpsys = (
        "    init=1880x3008 403dpi cur=1880x3008 app=1880x3008\n"
        "    mRotation=0\n"
    )
    tw, th, tdpi, tland = parse_display_info(tab_port_dumpsys, "Physical size: 1880x3008\n")
    assert (tw, th, tdpi, tland) == (1880, 3008, 403, False)
    assert classify_form_factor(tw, th, density=tdpi, characteristics="nosdcard") == (
        DeviceFormFactor.TABLET
    )

    # 3. Compact tablet landscape (cur=3008x1880, init=1880x3008 403dpi, mRotation=1) -> TABLET
    tab_land_dumpsys = (
        "    init=1880x3008 403dpi cur=3008x1880 app=3008x1880\n"
        "    mRotation=1\n"
    )
    lw, lh, ldpi, lland = parse_display_info(tab_land_dumpsys, "Physical size: 1880x3008\n")
    assert (lw, lh, ldpi, lland) == (3008, 1880, 403, True)
    assert classify_form_factor(lw, lh, density=ldpi, characteristics="nosdcard") == (
        DeviceFormFactor.TABLET
    )

    # 4. Fallback when cur= is absent (wm size 1880x3008 + mRotation=ROTATION_270 -> 3008x1880)
    fallback_dumpsys = "mRotation=ROTATION_270\n"
    fw, fh, fdpi, fland = parse_display_info(fallback_dumpsys, "Physical size: 1880x3008\n")
    assert (fw, fh, fdpi, fland) == (3008, 1880, 420, True)
    assert classify_form_factor(fw, fh, density=fdpi, characteristics="") == (
        DeviceFormFactor.TABLET
    )

    # 5. characteristics="tablet" always yields TABLET
    assert classify_form_factor(800, 1280, density=320, characteristics="tablet,nosdcard") == (
        DeviceFormFactor.TABLET
    )


async def test_android_adb_get_device_tablet_rotation_and_sw600dp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_devices = [
        _MockAdbDevice(
            serial="mock-tablet-01",
            prop=_MockAdbProp(model="Mock Compact Tablet", sdk="37", characteristics="nosdcard"),
        )
    ]
    _install_mock_adbutils(monkeypatch, mock_devices)

    driver = AndroidAdbDriver(adb_bin="adb")

    def fake_run_adb(
        serial: str, *args: str, timeout: float = 15.0
    ) -> subprocess.CompletedProcess[str]:
        joined = " ".join(args)
        if "wm size" in joined:
            stdout = "Physical size: 1880x3008\n"
        elif "dumpsys window displays" in joined:
            stdout = "init=1880x3008 403dpi cur=3008x1880 mRotation=1\n"
        elif "dumpsys battery" in joined:
            stdout = "  level: 85\n"
        else:
            stdout = ""
        return subprocess.CompletedProcess(
            args=["adb", "-s", serial, *args], returncode=0, stdout=stdout, stderr=""
        )

    monkeypatch.setattr(driver, "_run_adb", fake_run_adb)

    dev = await driver.get_device("mock-tablet-01")
    assert dev.width == 3008
    assert dev.height == 1880
    assert dev.viewport == "3008x1880"
    assert dev.form_factor == DeviceFormFactor.TABLET


def test_static_repo_hygiene() -> None:
    forbidden_serial = "".join(["b279", "5d00"])
    forbidden_port = "".join(["87", "99"])
    binary_suffixes = {".png", ".jpg", ".jpeg", ".webp", ".ico"}
    for folder in ("backend", "frontend", "tests"):
        for file_path in (REPO_ROOT / folder).rglob("*"):
            if (
                not file_path.is_file()
                or "__pycache__" in file_path.parts
                or file_path.suffix.lower() in binary_suffixes
            ):
                continue
            content = file_path.read_text(encoding="utf-8")
            assert forbidden_serial not in content, f"Real serial leaked in {file_path}"
            assert forbidden_port not in content, f"Forbidden port referenced in {file_path}"
            if folder == "backend":
                assert "shell=True" not in content, f"shell=True forbidden in {file_path}"


@pytest.mark.parametrize(
    "uri",
    [
        "https://example.com/checkout?tab=pay",
        "http://localhost:3000/items/42",
        "x://status/123",
        "myapp://settings/profile",
        "  https://example.com/path  ",
    ],
)
def test_validate_deep_link_accepts_safe_uris(uri: str) -> None:
    from backend.core.security import validate_deep_link

    assert validate_deep_link(uri) == uri.strip()


@pytest.mark.parametrize(
    "bad_uri",
    [
        "",
        "   ",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "intent://scan/#Intent;scheme=zxing;end",
        "data:text/html,hi",
        "content://settings/secure",
        "https://example.com/a;id",
        "https://example.com/a?x=1&y=2",
        "https://example.com/has space",
        "https://example.com/ctrl\nline",
        "https://example.com/" + ("a" * 2048),
        "https://",
        "myapp://",
    ],
)
def test_validate_deep_link_rejects_unsafe_uris(bad_uri: str) -> None:
    from backend.core.security import validate_deep_link

    with pytest.raises(ValueError):
        validate_deep_link(bad_uri)


async def test_open_deep_link_mock_fleet_and_android(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shlex

    from backend.core.drivers.mock_driver import MockFleetDriver
    from backend.core.fleet import Fleet

    mock_driver = MockFleetDriver()
    fleet = Fleet(mock_driver)

    mock_res = await mock_driver.open_deep_link("mock-android-01", "x://status/123")
    assert mock_res == {
        "ok": True,
        "serial": "mock-android-01",
        "uri": "x://status/123",
        "driver": "mock",
    }
    assert mock_driver._last_deep_links["mock-android-01"] == "x://status/123"

    fleet_res = await fleet.open_deep_link("mock-android-01", "myapp://settings/profile")
    assert fleet_res["ok"] is True
    assert fleet_res["uri"] == "myapp://settings/profile"
    assert mock_driver._last_deep_links["mock-android-01"] == "myapp://settings/profile"

    with pytest.raises(ValueError):
        await fleet.open_deep_link("mock-android-01", "file:///etc/passwd")

    android = AndroidAdbDriver()
    recorded_cmds: list[tuple[str, ...]] = []

    async def _fake_adb(serial: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append((serial, *args))
        return subprocess.CompletedProcess(["adb", *args], 0, "Status: ok\n", "")

    monkeypatch.setattr(android, "_adb", _fake_adb)
    uri = "myapp://settings/profile?tab=1"
    adb_res = await android.open_deep_link("mock-android-01", uri)
    assert adb_res == {
        "ok": True,
        "serial": "mock-android-01",
        "uri": uri,
        "driver": "android_adb",
    }
    assert recorded_cmds == [
        (
            "mock-android-01",
            "shell",
            "am",
            "start",
            "-W",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            shlex.quote(uri),
        )
    ]
