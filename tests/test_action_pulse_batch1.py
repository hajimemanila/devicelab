"""Tests for Phase 8.2 Batch 1: action_pulse store, Fleet emission, and WS relay."""

from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.automations.ocr_vision import OcrBox
from backend.core.action_pulse_store import (
    ActionPulseStore,
    build_action_pulse_payload,
    clamp_pct,
    resolve_action_pulse_db_path,
)
from backend.core.drivers.android_adb import AndroidAdbDriver
from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.core.drivers.mock_driver import MockFleetDriver
from backend.core.fleet import Fleet
from backend.core.models import DeviceInfo

_ALLOWED_PULSE_KEYS = {
    "type",
    "seq",
    "serial",
    "kind",
    "source",
    "x_pct",
    "y_pct",
    "x2_pct",
    "y2_pct",
    "duration_ms",
    "ok",
    "ts",
}


class _FakeWindowPickerWda:
    def __init__(self, values: list[str]) -> None:
        self.wheel_values = list(values)
        self.wheel_ids = [f"w-{i}" for i in range(len(values))]

    async def find_elements(self, using: str, value: str) -> list[str]:
        return list(self.wheel_ids)

    async def get_element_rect(self, element_id: str) -> dict[str, float]:
        idx = self.wheel_ids.index(element_id)
        return {"x": 100.0 + idx * 80.0, "y": 200.0, "width": 60.0, "height": 200.0}

    async def get_window_size(self) -> dict[str, float]:
        return {"width": 400.0, "height": 800.0}

    async def get_element_attribute(self, element_id: str, name: str) -> str | None:
        return self.wheel_values[self.wheel_ids.index(element_id)]

    async def set_element_value(self, element_id: str, value: str) -> dict[str, Any]:
        self.wheel_values[self.wheel_ids.index(element_id)] = value
        return {"status": "ok"}


class _FakeRegistry:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def resolve(self, serial: str) -> Any:
        return self._mapping[serial]


def test_action_pulse_store_wal_expiry_pruning_and_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "action_pulses.db"
    store = ActionPulseStore(db_path, max_rows=3)
    now = time.time()

    # Old expired row + disallowed raw text keys must be stripped
    seq1 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_ocr_text",
            "x_pct": 123.456,
            "y_pct": -5.0,
            "text": "SECRET OTP 999999",
            "pattern": "SECRET",
            "ts": now - 10.0,
        }
    )
    assert seq1 == 1

    # Fresh rows trigger pruning to max_rows=3
    seq2 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "swipe",
            "source": "swipe",
            "x_pct": 50.129,
            "y_pct": 80.0,
            "x2_pct": 50.0,
            "y2_pct": 20.0,
            "duration_ms": 300,
            "ok": True,
            "ts": now - 1.0,
        }
    )
    seq3 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_coordinates",
            "x_pct": 10.0,
            "y_pct": 20.0,
            "ok": True,
            "ts": now - 0.5,
        }
    )
    seq4 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "picker",
            "source": "set_picker_value",
            "x_pct": 32.5,
            "y_pct": 37.5,
            "ok": True,
            "ts": now,
        }
    )
    assert seq2 is not None and seq3 is not None and seq4 is not None
    assert store.latest_seq() == seq4

    # Fetch from seq=0 excludes expired seq1, returns fresh 3 rows in ascending order
    fresh, last_seq = store.fetch_since(0, limit=50, max_age_sec=5.0, now=now)
    assert last_seq == seq4
    assert [p["seq"] for p in fresh] == [seq2, seq3, seq4]
    for ev in fresh:
        assert set(ev.keys()) == _ALLOWED_PULSE_KEYS
        assert ev["type"] == "action_pulse"
    assert fresh[0]["x_pct"] == 50.13
    assert fresh[0]["x2_pct"] == 50.0
    assert fresh[0]["y2_pct"] == 20.0
    assert fresh[0]["duration_ms"] == 300


async def test_fleet_direct_mode_emits_once_per_action_without_raw_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = MockFleetDriver()
    fleet = Fleet(mock)
    fleet.configure_action_pulse(mode="direct")
    emitted: list[dict[str, Any]] = []

    async def _spy_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "action_pulse":
            emitted.append(dict(payload))

    monkeypatch.setattr(fleet, "broadcast", _spy_broadcast)

    # 1. tap_coordinates
    await fleet.tap_coordinates("mock-ios-01", 42.346, 67.891)
    assert len(emitted) == 1
    assert emitted[-1]["type"] == "action_pulse"
    assert emitted[-1]["source"] == "tap_coordinates"
    assert emitted[-1]["kind"] == "tap"
    assert emitted[-1]["x_pct"] == 42.35
    assert emitted[-1]["y_pct"] == 67.89

    # 2. swipe
    await fleet.swipe("mock-ios-01", 50.0, 80.0, 50.0, 20.0, duration_ms=300)
    assert len(emitted) == 2
    assert emitted[-1]["kind"] == "swipe"
    assert emitted[-1]["source"] == "swipe"
    assert (emitted[-1]["x2_pct"], emitted[-1]["y2_pct"]) == (50.0, 20.0)
    assert emitted[-1]["duration_ms"] == 300

    # 3. tap_ocr_text (must emit ONCE with source="tap_ocr_text", NOT twice with tap_coordinates)
    async def _fake_capture(*args: Any, **kwargs: Any) -> tuple[Any, ...]:
        box = OcrBox(
            id=1,
            text="Secret OTP 123456",
            confidence=0.99,
            bbox_norm=(0.1, 0.2, 0.3, 0.4),
        )
        return (True, [box], "portrait", 0, None)

    monkeypatch.setattr(fleet, "_capture_ocr_frame", _fake_capture)
    ocr_res = await fleet.tap_ocr_text(
        "mock-ios-01", "Secret", hitl_on_not_found=False, observe_delta=False
    )
    assert ocr_res["ok"] is True
    assert len(emitted) == 3
    assert emitted[-1]["source"] == "tap_ocr_text"
    assert (emitted[-1]["x_pct"], emitted[-1]["y_pct"]) == (20.0, 30.0)
    assert "Secret" not in str(emitted[-1])

    # 4. tap_element returning x_norm/y_norm (iOS-style driver direct return)
    async def _fake_tap_el(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"status": "ok", "ok": True, "x_norm": 0.75, "y_norm": 0.25}

    monkeypatch.setattr(mock, "tap_element", _fake_tap_el)
    await fleet.tap_element("mock-ios-01", text="Save")
    assert len(emitted) == 4
    assert emitted[-1]["source"] == "tap_element"
    assert (emitted[-1]["x_pct"], emitted[-1]["y_pct"]) == (75.0, 25.0)
    assert "Save" not in str(emitted[-1])

    # 5. set_picker_value returning x_pct/y_pct
    async def _fake_picker(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "stage": "direct_value", "x_pct": 45.0, "y_pct": 37.5}

    monkeypatch.setattr(mock, "set_picker_value", _fake_picker)
    await fleet.set_picker_value("mock-ios-01", "8", wheel_index=1)
    assert len(emitted) == 5
    assert emitted[-1]["kind"] == "picker"
    assert emitted[-1]["source"] == "set_picker_value"
    assert (emitted[-1]["x_pct"], emitted[-1]["y_pct"]) == (45.0, 37.5)


async def test_ios_set_picker_value_returns_wheel_center_pct() -> None:
    wda = _FakeWindowPickerWda(values=["7", "30"])
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": wda}))
    res = await driver.set_picker_value("mock-ios-01", "8", wheel_index=0)
    assert res["ok"] is True
    # rect x=100, y=200, w=60, h=200 -> center=(130, 300) on 400x800 => (32.5, 37.5)
    assert res["x_pct"] == 32.5
    assert res["y_pct"] == 37.5


def test_ipc_mode_relays_fresh_pulses_to_ws_and_skips_old(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "shared_action_pulses.db"
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setenv("DEVICELAB_ACTION_PULSE_DB_PATH", str(db_path))

    # Pre-seed an old pulse before api_server startup (must be skipped!)
    seed_store = ActionPulseStore(db_path)
    seed_store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_coordinates",
            "x_pct": 1.0,
            "y_pct": 2.0,
            "ts": time.time(),
        }
    )

    token = "test-pulse-token-12345"
    app = create_app(driver_mode="mock", api_token=token, output_dir=tmp_path)
    with TestClient(app) as client, client.websocket_connect(f"/ws/events?token={token}") as ws:
        # Separate IPC Fleet instance writes a new pulse after server startup
        ipc_fleet = Fleet(MockFleetDriver())
        assert ipc_fleet._action_pulse_mode == "ipc"
        writer_store = ActionPulseStore(db_path)
        writer_store.append(
            {
                "serial": "mock-ios-01",
                "kind": "tap",
                "source": "tap_ocr_text",
                "x_pct": 64.25,
                "y_pct": 18.5,
                "ok": True,
            }
        )
        received = None
        for _ in range(10):
            msg = ws.receive_json()
            if msg.get("type") == "action_pulse":
                received = msg
                break
        assert received is not None
        payload = received["payload"]
        assert payload["x_pct"] == 64.25
        assert payload["y_pct"] == 18.5
        assert payload["source"] == "tap_ocr_text"
        assert set(payload.keys()) == _ALLOWED_PULSE_KEYS


def test_mock_mode_without_env_defaults_to_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.delenv("DEVICELAB_ACTION_PULSE_DB_PATH", raising=False)
    monkeypatch.setenv("DEVICELAB_OUTPUT_DIR", str(tmp_path))

    fleet = Fleet(MockFleetDriver())
    assert fleet._action_pulse_mode == "off"
    assert not (tmp_path / "action_pulses.db").exists()


class _FakeU2Element:
    def __init__(
        self,
        *,
        info: dict[str, Any] | None = None,
        raise_info: bool = False,
    ) -> None:
        self._info = info
        self._raise_info = raise_info
        self.clicked = False

    def exists(self, timeout: float = 0.0) -> bool:
        return True

    @property
    def info(self) -> dict[str, Any]:
        if self._raise_info:
            raise RuntimeError("uiautomator2 info unavailable")
        return dict(self._info or {})

    def click(self) -> None:
        self.clicked = True


class _FakeU2Device:
    def __init__(self, element: _FakeU2Element) -> None:
        self._element = element

    def __call__(self, **kwargs: Any) -> _FakeU2Element:
        return self._element


async def test_android_tap_element_returns_bounds_and_emits_pulse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    el = _FakeU2Element(info={"bounds": {"left": 100, "top": 200, "right": 300, "bottom": 400}})
    drv = AndroidAdbDriver()
    monkeypatch.setattr(drv, "_connect_u2", lambda _serial: _FakeU2Device(el))
    monkeypatch.setattr(drv, "_invalidate_qa_cache", lambda _serial: None)

    res = await drv.tap_element("mock-android-01", text="OK")
    assert el.clicked is True
    assert res["status"] == "ok"
    assert res["selector"] == {"text": "OK"}
    assert res["bounds"] == "[100,200][300,400]"
    assert res["x"] == 200
    assert res["y"] == 300

    # Verify Fleet.tap_element emits exactly ONE normalized action_pulse
    fleet = Fleet(drv)
    fleet.configure_action_pulse(mode="direct")
    emitted: list[dict[str, Any]] = []

    async def _fake_get_device(_serial: str) -> DeviceInfo:
        return DeviceInfo(
            serial="mock-android-01",
            name="Mock Android",
            os="Android",
            browser="Chrome",
            viewport="1000x2000",
            width=1000,
            height=2000,
        )

    async def _spy_broadcast(event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "action_pulse":
            emitted.append(dict(payload))

    monkeypatch.setattr(drv, "get_device", _fake_get_device)
    monkeypatch.setattr(fleet, "get_device", _fake_get_device)
    monkeypatch.setattr(fleet, "broadcast", _spy_broadcast)
    await fleet.tap_element("mock-android-01", text="OK")
    assert len(emitted) == 1
    assert emitted[0]["source"] == "tap_element"
    assert emitted[0]["kind"] == "tap"
    assert emitted[0]["x_pct"] == 20.0
    assert emitted[0]["y_pct"] == 15.0


async def test_android_tap_element_survives_el_info_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    el = _FakeU2Element(raise_info=True)
    drv = AndroidAdbDriver()
    monkeypatch.setattr(drv, "_connect_u2", lambda _serial: _FakeU2Device(el))
    monkeypatch.setattr(drv, "_invalidate_qa_cache", lambda _serial: None)

    res = await drv.tap_element("mock-android-01", text="OK")
    assert el.clicked is True
    assert res == {"status": "ok", "selector": {"text": "OK"}}


def test_action_pulse_store_recovers_after_db_unlink_and_replace(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "recoverable_pulses.db"
    store = ActionPulseStore(db_path, max_rows=10)
    now = time.time()

    seq1 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_coordinates",
            "x_pct": 12.0,
            "y_pct": 34.0,
            "ts": now,
        }
    )
    assert seq1 == 1

    # Unlink DB + sidecars and verify same instance recovers without wedging
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()

    assert store.latest_seq() == 0
    seq2 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_element",
            "x_pct": 55.0,
            "y_pct": 66.0,
            "ts": now,
        }
    )
    assert seq2 == 1
    pulses, last_seq = store.fetch_since(0, now=now)
    assert last_seq == 1
    assert len(pulses) == 1
    assert set(pulses[0].keys()) == _ALLOWED_PULSE_KEYS
    assert pulses[0]["source"] == "tap_element"

    # Replace DB file with a brand-new empty SQLite DB (new inode)
    replacement = tmp_path / "replacement_pulses.db"
    with sqlite3.connect(str(replacement)) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        conn.commit()
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()
    replacement.replace(db_path)

    seq3 = store.append(
        {
            "serial": "mock-and-01",
            "kind": "picker",
            "source": "set_picker_value",
            "x_pct": 40.0,
            "y_pct": 50.0,
            "ts": now,
        }
    )
    assert seq3 == 1
    pulses_r, last_seq_r = store.fetch_since(0, now=now)
    assert last_seq_r == 1
    assert len(pulses_r) == 1
    assert set(pulses_r[0].keys()) == _ALLOWED_PULSE_KEYS
    assert pulses_r[0]["source"] == "set_picker_value"


def test_action_pulse_store_recovers_on_inode_reuse_after_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "inode_reuse_pulses.db"
    store = ActionPulseStore(db_path, max_rows=10)
    monkeypatch.setattr(store, "_current_db_file_id", lambda: (1, 1))
    now = time.time()

    seq1 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_coordinates",
            "x_pct": 10.0,
            "y_pct": 20.0,
            "ts": now,
        }
    )
    assert seq1 == 1

    # Simulate Linux ext4 inode reuse: unlink DB + sidecars while file_id stays (1, 1)
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()

    assert store.latest_seq() == 0
    seq2 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_element",
            "x_pct": 30.0,
            "y_pct": 40.0,
            "ts": now,
        }
    )
    assert seq2 == 1
    pulses, last_seq = store.fetch_since(0, now=now)
    assert last_seq == 1
    assert len(pulses) == 1
    assert set(pulses[0].keys()) == _ALLOWED_PULSE_KEYS
    assert pulses[0]["source"] == "tap_element"


def test_clamp_pct_non_finite_values_return_zero() -> None:
    from backend.core.action_pulse_store import clamp_pct

    assert clamp_pct(float("nan")) == 0.0
    assert clamp_pct(float("inf")) == 0.0
    assert clamp_pct(float("-inf")) == 0.0


def test_clamp_pct_and_build_action_pulse_payload_edge_cases() -> None:
    # Coordinate clamping: out-of-range, non-finite, and 2-decimal rounding
    assert clamp_pct(-0.01) == 0.0
    assert clamp_pct(-50.0) == 0.0
    assert clamp_pct(100.01) == 100.0
    assert clamp_pct(123.456) == 100.0
    assert clamp_pct(0) == 0.0
    assert clamp_pct(100) == 100.0
    assert clamp_pct(42.346) == 42.35
    assert clamp_pct(float("nan")) == 0.0
    assert clamp_pct(float("inf")) == 0.0
    assert clamp_pct(float("-inf")) == 0.0

    # Unknown kind/source fallbacks, duration_ms clamping, coordinate clamping, finite ts
    payload = build_action_pulse_payload(
        serial="mock-ios-01",
        kind="unknown_gesture",
        source="unknown_source",
        x_pct=150.5,
        y_pct=-12.3,
        x2_pct=float("nan"),
        y2_pct=float("inf"),
        duration_ms=9999,
        ok=False,
        ts=1700000000.25,
        seq=7,
    )
    assert set(payload.keys()) == _ALLOWED_PULSE_KEYS
    assert payload["type"] == "action_pulse"
    assert payload["seq"] == 7
    assert payload["serial"] == "mock-ios-01"
    assert payload["kind"] == "tap"
    assert payload["source"] == "tap_coordinates"
    assert payload["x_pct"] == 100.0
    assert payload["y_pct"] == 0.0
    assert payload["x2_pct"] == 0.0
    assert payload["y2_pct"] == 0.0
    assert payload["duration_ms"] == 3000
    assert payload["ok"] is False
    assert payload["ts"] == 1700000000.25

    # Negative duration_ms clamps to 0; optional x2_pct/y2_pct stay None
    neg_dur = build_action_pulse_payload(
        serial="mock-ios-01",
        kind="picker",
        source="set_picker_value",
        x_pct=float("-inf"),
        y_pct=50.129,
        duration_ms=-250,
        ts=1700000001.0,
    )
    assert neg_dur["kind"] == "picker"
    assert neg_dur["source"] == "set_picker_value"
    assert neg_dur["x_pct"] == 0.0
    assert neg_dur["y_pct"] == 50.13
    assert neg_dur["x2_pct"] is None
    assert neg_dur["y2_pct"] is None
    assert neg_dur["duration_ms"] == 0
    assert neg_dur["seq"] is None

    # Non-finite or None ts falls back to a finite current timestamp
    before = time.time()
    for bad_ts in (None, float("nan"), float("inf"), float("-inf")):
        p = build_action_pulse_payload(
            serial="mock-ios-01",
            kind="swipe",
            source="swipe",
            x_pct=10.0,
            y_pct=20.0,
            ts=bad_ts,
        )
        assert math.isfinite(p["ts"])
        assert before - 1.0 <= p["ts"] <= time.time() + 1.0

    # Unknown keyword arguments must raise TypeError to protect the 12-key contract
    with pytest.raises(TypeError):
        build_action_pulse_payload(
            serial="mock-ios-01",
            kind="tap",
            source="tap_ocr_text",
            x_pct=10.0,
            y_pct=20.0,
            text="SECRET OTP 123456",  # type: ignore[call-arg]
        )


def test_resolve_action_pulse_db_path_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "DEVICELAB_ACTION_PULSE_DB_PATH",
        "DEVICELAB_AUTOMATION_STATE_PATH",
        "DEVICELAB_OUTPUT_DIR",
    ):
        monkeypatch.delenv(var, raising=False)

    explicit_db = tmp_path / "explicit" / "custom_pulses.db"
    state_file = tmp_path / "state_dir" / "automations_state.json"
    default_dir = tmp_path / "default_dir"
    output_dir = tmp_path / "output_dir"

    # 1. DEVICELAB_ACTION_PULSE_DB_PATH wins over all other sources
    monkeypatch.setenv("DEVICELAB_ACTION_PULSE_DB_PATH", str(explicit_db))
    monkeypatch.setenv("DEVICELAB_AUTOMATION_STATE_PATH", str(state_file))
    monkeypatch.setenv("DEVICELAB_OUTPUT_DIR", str(output_dir))
    assert resolve_action_pulse_db_path(default_dir=default_dir) == explicit_db

    # 2. Whitespace-only pulse path falls through to DEVICELAB_AUTOMATION_STATE_PATH parent
    monkeypatch.setenv("DEVICELAB_ACTION_PULSE_DB_PATH", "   ")
    assert (
        resolve_action_pulse_db_path(default_dir=default_dir)
        == state_file.parent / "action_pulses.db"
    )

    # 3. default_dir wins over DEVICELAB_OUTPUT_DIR when pulse/state env vars are unset
    monkeypatch.delenv("DEVICELAB_ACTION_PULSE_DB_PATH", raising=False)
    monkeypatch.delenv("DEVICELAB_AUTOMATION_STATE_PATH", raising=False)
    assert resolve_action_pulse_db_path(default_dir=default_dir) == default_dir / "action_pulses.db"

    # 4. DEVICELAB_OUTPUT_DIR applies when default_dir is None
    assert resolve_action_pulse_db_path() == output_dir / "action_pulses.db"

    # 5. Repo default audit_output/action_pulses.db when all env vars are unset
    monkeypatch.delenv("DEVICELAB_OUTPUT_DIR", raising=False)
    repo_default = resolve_action_pulse_db_path()
    assert repo_default.name == "action_pulses.db"
    assert repo_default.parent.name == "audit_output"


def test_action_pulse_store_fresh_row_clamping_and_12_key_stripping(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh_sanitized.db"
    store = ActionPulseStore(db_path, max_rows=10)
    now = time.time()

    seq1 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "invalid_kind",
            "source": "invalid_source",
            "x_pct": 123.456,
            "y_pct": -5.0,
            "x2_pct": float("nan"),
            "y2_pct": float("inf"),
            "duration_ms": 9999,
            "ok": True,
            "ts": now,
            "text": "SECRET OTP 999999",
            "pattern": "SECRET",
            "otp": "999999",
            "type": "spoofed_type",
            "seq": 999,
        }
    )
    seq2 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "swipe",
            "source": "swipe",
            "x_pct": float("-inf"),
            "y_pct": float("nan"),
            "x2_pct": 200.0,
            "y2_pct": -10.0,
            "duration_ms": -50,
            "ok": False,
            "ts": now,
            "text": "do-not-leak",
            "otp": "123456",
        }
    )
    assert seq1 == 1
    assert seq2 == 2

    pulses, last_seq = store.fetch_since(0, now=now)
    assert last_seq == 2
    assert len(pulses) == 2

    first, second = pulses
    for ev in pulses:
        assert set(ev.keys()) == _ALLOWED_PULSE_KEYS
        assert ev["type"] == "action_pulse"
        for forbidden in ("text", "pattern", "otp"):
            assert forbidden not in ev

    assert first["seq"] == 1
    assert first["kind"] == "tap"
    assert first["source"] == "tap_coordinates"
    assert first["x_pct"] == 100.0
    assert first["y_pct"] == 0.0
    assert first["x2_pct"] == 0.0
    assert first["y2_pct"] == 0.0
    assert first["duration_ms"] == 3000
    assert first["ok"] is True

    assert second["seq"] == 2
    assert second["kind"] == "swipe"
    assert second["source"] == "swipe"
    assert second["x_pct"] == 0.0
    assert second["y_pct"] == 0.0
    assert second["x2_pct"] == 100.0
    assert second["y2_pct"] == 0.0
    assert second["duration_ms"] == 0
    assert second["ok"] is False


def test_action_pulse_store_append_validation_and_fetch_since_bounds(tmp_path: Path) -> None:
    db_path = tmp_path / "bounds_pulses.db"
    store = ActionPulseStore(db_path, max_rows=205)
    now = time.time()

    # Empty/missing serial or invalid duration_ms must return None without persisting
    assert store.append({"serial": "", "x_pct": 10.0, "y_pct": 20.0, "ts": now}) is None
    assert store.append({"x_pct": 10.0, "y_pct": 20.0, "ts": now}) is None
    assert (
        store.append(
            {
                "serial": "mock-ios-01",
                "x_pct": 10.0,
                "y_pct": 20.0,
                "duration_ms": "not-an-int",
                "ts": now,
            }
        )
        is None
    )
    assert (
        store.append(
            {
                "serial": "mock-ios-01",
                "x_pct": 10.0,
                "y_pct": 20.0,
                "duration_ms": None,
                "ts": now,
            }
        )
        is None
    )
    assert (
        store.append(
            {
                "serial": "mock-ios-01",
                "x_pct": 10.0,
                "y_pct": 20.0,
                "duration_ms": float("nan"),
                "ts": now,
            }
        )
        is None
    )
    assert store.latest_seq() == 0

    # Empty store with negative since_seq clamps since_seq to 0
    assert store.fetch_since(-10, now=now) == ([], 0)

    # Seed 205 fresh rows (first row slightly older to test max_age_sec floor)
    for idx in range(205):
        row_ts = now - 0.1 if idx == 0 else now
        seq = store.append(
            {
                "serial": "mock-ios-01",
                "kind": "tap",
                "source": "tap_coordinates",
                "x_pct": 10.0,
                "y_pct": 20.0,
                "ts": row_ts,
            }
        )
        assert seq == idx + 1

    # Negative since_seq clamps to 0; limit <= 0 clamps to 1
    one_row, last_one = store.fetch_since(-5, limit=0, max_age_sec=5.0, now=now)
    assert len(one_row) == 1
    assert one_row[0]["seq"] == 1
    assert last_one == 1

    one_row_neg, last_one_neg = store.fetch_since(-1, limit=-20, max_age_sec=5.0, now=now)
    assert len(one_row_neg) == 1
    assert one_row_neg[0]["seq"] == 1
    assert last_one_neg == 1

    # limit > 200 clamps to 200
    capped, last_capped = store.fetch_since(0, limit=500, max_age_sec=5.0, now=now)
    assert len(capped) == 200
    assert capped[0]["seq"] == 1
    assert capped[-1]["seq"] == 200
    assert last_capped == 200

    # Negative max_age_sec clamps to 0.0: ts == now - 0.1 is excluded, ts == now is included
    zero_age, last_zero_age = store.fetch_since(0, limit=2, max_age_sec=-5.0, now=now)
    assert [ev["seq"] for ev in zero_age] == [2]
    assert last_zero_age == 2


def test_action_pulse_store_deleted_db_reads_and_fresh_recreation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "deleted_pulses.db"
    store = ActionPulseStore(db_path, max_rows=10)
    now = time.time()

    seq1 = store.append(
        {
            "serial": "mock-ios-01",
            "kind": "tap",
            "source": "tap_coordinates",
            "x_pct": 25.0,
            "y_pct": 75.0,
            "ts": now,
        }
    )
    assert seq1 == 1

    # Delete DB file and any WAL/SHM sidecars on disk
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()

    # Existing store must return ([], 0) without crashing on fetch_since(0)
    assert store.fetch_since(0, now=now) == ([], 0)

    # Fresh ActionPulseStore on the same path recreates schema and persists cleanly
    fresh_store = ActionPulseStore(db_path, max_rows=10)
    seq_fresh = fresh_store.append(
        {
            "serial": "mock-ios-01",
            "kind": "picker",
            "source": "set_picker_value",
            "x_pct": 40.0,
            "y_pct": 60.0,
            "ts": now,
        }
    )
    assert seq_fresh == 1
    pulses, last_seq = fresh_store.fetch_since(0, now=now)
    assert last_seq == 1
    assert len(pulses) == 1
    assert set(pulses[0].keys()) == _ALLOWED_PULSE_KEYS
    assert pulses[0]["source"] == "set_picker_value"

    # Fail-safe exception handling in fetch_since returns ([], clean_since) on SQLite errors
    def _boom() -> sqlite3.Connection:
        raise sqlite3.OperationalError("no such table: action_pulses")

    monkeypatch.setattr(fresh_store, "_connect", _boom)
    assert fresh_store.fetch_since(5, now=now) == ([], 5)
    assert fresh_store.fetch_since(-3, now=now) == ([], 0)
