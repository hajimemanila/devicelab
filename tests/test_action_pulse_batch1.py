"""Tests for Phase 8.2 Batch 1: action_pulse store, Fleet emission, and WS relay."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.api_server import create_app
from backend.automations.ocr_vision import OcrBox
from backend.core.action_pulse_store import ActionPulseStore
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



