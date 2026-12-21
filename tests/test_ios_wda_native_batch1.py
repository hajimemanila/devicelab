"""Tests for Phase 8 Batch 1: iOS WDA native wiring, /source parser, and fail-loud Fleet."""

from __future__ import annotations

import io
from typing import Any

import pytest
from PIL import Image

from backend.automations.ocr_vision import OcrBox
from backend.core.drivers.ios_webkit import IosWebKitDriver, parse_wda_source_xml
from backend.core.fleet import Fleet
from backend.core.models import DeviceInfo

SAMPLE_WDA_XML = """<?xml version="1.0" encoding="UTF-8"?>
<AppiumAUT>
  <XCUIElementTypeApplication type="XCUIElementTypeApplication" visible="true"
      x="0" y="0" width="390" height="844">
    <XCUIElementTypeOther type="XCUIElementTypeOther" visible="true"
        x="0" y="0" width="390" height="844">
      <XCUIElementTypeButton type="XCUIElementTypeButton" label="Add" name="Add"
          visible="true" enabled="true" accessible="true"
          x="330" y="54" width="44" height="44" />
      <XCUIElementTypeButton type="XCUIElementTypeButton" label="Hidden"
          visible="false" enabled="true" x="10" y="10" width="50" height="30" />
      <XCUIElementTypePickerWheel type="XCUIElementTypePickerWheel" value="7 o'clock"
          visible="true" enabled="true" x="90" y="180" width="70" height="180" />
      <XCUIElementTypePickerWheel type="XCUIElementTypePickerWheel" value="30 minutes"
          visible="true" enabled="true" x="165" y="180" width="70" height="180" />
      <XCUIElementTypePickerWheel type="XCUIElementTypePickerWheel" value="AM"
          visible="true" enabled="true" x="240" y="180" width="60" height="180" />
      <XCUIElementTypeSwitch type="XCUIElementTypeSwitch" label="Wake Up" name="alarm_switch"
          value="1" visible="true" enabled="true" accessible="true"
          x="320" y="400" width="51" height="31" />
      <XCUIElementTypeTextField type="XCUIElementTypeTextField" label="Label" name="label_field"
          value="Morning" visible="true" enabled="true" accessible="true"
          x="20" y="500" width="350" height="44" />
    </XCUIElementTypeOther>
  </XCUIElementTypeApplication>
</AppiumAUT>
"""


def _solid_png(color: tuple[int, int, int] = (40, 80, 160), size: tuple[int, int] = (120, 240)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeWda:
    def __init__(self, xml: str = SAMPLE_WDA_XML) -> None:
        self.xml = xml
        self.calls: list[tuple[str, Any]] = []

    async def get_source(self, *, format: str = "xml") -> str:
        self.calls.append(("get_source", format))
        return self.xml

    async def get_window_size(self) -> dict[str, int]:
        return {"width": 390, "height": 844}

    async def launch_app(self, bundle_id: str) -> dict[str, Any]:
        self.calls.append(("launch_app", bundle_id))
        return {"status": "ok", "bundle_id": bundle_id}

    async def tap(self, x: float, y: float) -> dict[str, Any]:
        self.calls.append(("tap", (x, y)))
        return {"status": "ok", "x": x, "y": y}

    async def swipe(
        self, fx: float, fy: float, tx: float, ty: float, *, duration: float = 0.25
    ) -> dict[str, Any]:
        self.calls.append(("swipe", (fx, fy, tx, ty, duration)))
        return {"status": "ok"}

    async def execute_input_text(self, text: str, *, clear_first: bool = False) -> dict[str, Any]:
        self.calls.append(("execute_input_text", (text, clear_first)))
        return {"status": "ok", "length": len(text)}


class _FakeRegistry:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def resolve(self, serial: str) -> Any:
        if serial not in self._mapping:
            raise RuntimeError(f"No WDA for {serial}")
        return self._mapping[serial]


# 1. open_app resolves per-serial WDA via registry when wda_client=None
async def test_open_app_uses_registry_when_wda_client_is_none() -> None:
    fake_wda = _FakeWda()
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": fake_wda}))
    res = await driver.open_app("mock-ios-01", "com.example.app")
    assert res["ok"] is True
    assert res["supported"] is True
    assert ("launch_app", "com.example.app") in fake_wda.calls

    missing = await driver.open_app("mock-ios-99", "com.example.app")
    assert missing["ok"] is False
    assert missing["supported"] is False


# 2. WDA XML parser keeps PickerWheel/Switch/TextField values and drops hidden wrappers
def test_parse_wda_source_xml_preserves_values_and_bounds() -> None:
    nodes = parse_wda_source_xml(SAMPLE_WDA_XML)
    classes = [n.cls for n in nodes]
    assert "XCUIElementTypeApplication" not in classes
    assert "XCUIElementTypeOther" not in classes
    assert all(n.text != "Hidden" for n in nodes)

    wheels = [n for n in nodes if n.cls == "XCUIElementTypePickerWheel"]
    assert len(wheels) == 3
    assert [w.text for w in wheels] == ["7 o'clock", "30 minutes", "AM"]
    assert wheels[0].bounds == "[90,180][160,360]"
    assert wheels[0].clickable is True
    assert wheels[0].editable is True

    sw = next(n for n in nodes if n.cls == "XCUIElementTypeSwitch")
    assert sw.text == "Wake Up"
    assert "value=1" in sw.desc
    assert sw.bounds == "[320,400][371,431]"

    filtered = parse_wda_source_xml(SAMPLE_WDA_XML, xpath="//XCUIElementTypeButton[@label='Add']")
    assert len(filtered) == 1
    assert filtered[0].text == "Add"
    assert filtered[0].bounds == "[330,54][374,98]"

    assert parse_wda_source_xml("<broken") == []


# 3. tap_coordinates / swipe / tap_element / input_text_safe delegation and unconfigured fallback
async def test_ios_native_ops_delegate_to_wda_and_fallback_when_unconfigured() -> None:
    fake_wda = _FakeWda()
    driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": fake_wda}))

    tap_res = await driver.tap_coordinates("mock-ios-01", 50.0, 25.0)
    assert tap_res["ok"] is True
    assert ("tap", (0.5, 0.25)) in fake_wda.calls

    swipe_res = await driver.swipe("mock-ios-01", 50.0, 74.0, 50.0, 26.0, duration_ms=650)
    assert swipe_res["ok"] is True
    assert ("swipe", (0.5, 0.74, 0.5, 0.26, 0.65)) in fake_wda.calls

    el_res = await driver.tap_element("mock-ios-01", text="Add")
    assert el_res["ok"] is True
    assert el_res["matched_text"] == "Add"
    tap_x, tap_y = [c[1] for c in fake_wda.calls if c[0] == "tap"][-1]
    assert tap_x == pytest.approx(352.0 / 390.0, abs=0.005)
    assert tap_y == pytest.approx(76.0 / 844.0, abs=0.005)

    not_found = await driver.tap_element("mock-ios-01", text="DoesNotExist")
    assert not_found["ok"] is False
    assert not_found["status"] == "not_found"

    in_res = await driver.input_text_safe(
        "mock-ios-01", "Alarm 1", resource_id="label_field", clear_first=True
    )
    assert in_res["ok"] is True
    assert ("execute_input_text", ("Alarm 1", True)) in fake_wda.calls

    # Unconfigured WDA returns explicit unsupported_tier2_* with ok=False
    empty_driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({}))
    assert await empty_driver.get_ui_tree("mock-ios-01") == []
    assert (await empty_driver.tap_coordinates("mock-ios-01", 10, 10))["ok"] is False
    assert (await empty_driver.tap_coordinates("mock-ios-01", 10, 10))[
        "status"
    ] == "unsupported_tier2_touch"
    assert (await empty_driver.swipe("mock-ios-01", 50, 70, 50, 30))[
        "status"
    ] == "unsupported_tier2_swipe"
    assert (await empty_driver.tap_element("mock-ios-01", text="Add"))[
        "status"
    ] == "unsupported_tier2_native_tap"
    assert (await empty_driver.input_text_safe("mock-ios-01", "hi"))[
        "status"
    ] == "unsupported_tier2_native_input"


# 4. Fleet fail-loud (no silent no-op for unsupported tap/swipe)
async def test_fleet_ocr_actions_fail_loud_on_unsupported_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_driver = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({}))
    fleet = Fleet(empty_driver)
    png_bytes = _solid_png()

    async def _fake_shot(serial: str) -> bytes:
        return png_bytes

    async def _fake_get_device(serial: str) -> DeviceInfo:
        return DeviceInfo(
            serial=serial,
            name="Mock iOS",
            os="iOS 18.0",
            browser="Safari",
            viewport="390x844",
            width=390,
            height=844,
        )

    monkeypatch.setattr(empty_driver, "take_screenshot", _fake_shot)
    monkeypatch.setattr(empty_driver, "get_device", _fake_get_device)
    monkeypatch.setattr(
        "backend.core.fleet.ocr_boxes_from_image",
        lambda img, **kw: [
            OcrBox(id=1, text="Save", confidence=0.95, bbox_norm=(0.2, 0.2, 0.4, 0.3))
        ],
    )

    tap_out = await fleet.tap_ocr_text("mock-ios-01", "Save", hitl_on_not_found=False)
    assert tap_out["ok"] is False
    assert "unsupported_tier2_touch" in tap_out["error"]

    scroll_out = await fleet.scroll_to_ocr_anchor(
        "mock-ios-01", "MissingLabel", max_swipes=3, hitl_on_not_found=False
    )
    assert scroll_out["ok"] is False
    assert scroll_out["reached_end"] is False
    assert scroll_out["swipes"] == 0
    assert "unsupported_tier2_swipe" in scroll_out["error"]


# 5. WDA snapshotMaxDepth raised for get_source/find_elements and restored in finally
async def test_wda_snapshot_max_depth_toggles_and_restores_on_success_and_error() -> None:
    import json

    import httpx

    from backend.wda_proxy import WDA_TREE_SNAPSHOT_MAX_DEPTH, WdaProxyClient, WdaUnavailableError

    events: list[tuple[str, str, Any]] = []
    state = {"fail_elements": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else None
        if path == "/session" and request.method == "POST":
            return httpx.Response(200, json={"sessionId": "sid-1", "value": {"sessionId": "sid-1"}})
        if path == "/session/sid-1/appium/settings" and request.method == "POST":
            depth = (body or {}).get("settings", {}).get("snapshotMaxDepth")
            events.append(("settings", path, depth))
            return httpx.Response(200, json={"value": {}})
        if path == "/session/sid-1/source" and request.method == "GET":
            events.append(("source", path, None))
            return httpx.Response(200, json={"value": "<XCUIElementTypeApplication/>"})
        if path == "/session/sid-1/elements" and request.method == "POST":
            events.append(("elements", path, None))
            if state["fail_elements"]:
                return httpx.Response(500, json={"value": {"error": "unknown error"}})
            return httpx.Response(200, json={"value": [{"ELEMENT": "el-uuid-1"}]})
        return httpx.Response(404, json={"value": {"error": "not found"}})

    client = WdaProxyClient(
        wda_url="http://127.0.0.1:8199",
        transport=httpx.MockTransport(_handler),
    )

    xml = await client.get_source()
    assert xml == "<XCUIElementTypeApplication/>"
    # Initial low-latency apply (depth 1), raise (50), source, restore (1)
    assert events[-3:] == [
        ("settings", "/session/sid-1/appium/settings", WDA_TREE_SNAPSHOT_MAX_DEPTH),
        ("source", "/session/sid-1/source", None),
        ("settings", "/session/sid-1/appium/settings", 1),
    ]

    events.clear()
    ids = await client.find_elements("class name", "XCUIElementTypePickerWheel")
    assert ids == ["el-uuid-1"]
    assert events == [
        ("settings", "/session/sid-1/appium/settings", WDA_TREE_SNAPSHOT_MAX_DEPTH),
        ("elements", "/session/sid-1/elements", None),
        ("settings", "/session/sid-1/appium/settings", 1),
    ]

    # On exception, snapshotMaxDepth MUST still be restored to 1
    events.clear()
    state["fail_elements"] = True
    with pytest.raises(WdaUnavailableError):
        await client.find_elements("class name", "XCUIElementTypePickerWheel")
    assert events == [
        ("settings", "/session/sid-1/appium/settings", WDA_TREE_SNAPSHOT_MAX_DEPTH),
        ("elements", "/session/sid-1/elements", None),
        ("settings", "/session/sid-1/appium/settings", 1),
    ]


# 6. Refined _is_invalid_session (no renew on element 404; renew on invalid session id)
#    and re-entrant tree_snapshot_scope (single raise & single restore)
async def test_wda_404_element_error_does_not_renew_session_and_scope_is_reentrant() -> None:
    import json

    import httpx

    from backend.wda_proxy import WDA_TREE_SNAPSHOT_MAX_DEPTH, WdaProxyClient, WdaUnavailableError

    session_creates = 0
    depth_changes: list[int] = []
    current_mode = {"rect_404": "no_such_element"}

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal session_creates
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else None
        if path == "/session" and request.method == "POST":
            session_creates += 1
            sid = f"sid-{session_creates}"
            return httpx.Response(200, json={"sessionId": sid, "value": {"sessionId": sid}})
        if path.endswith("/appium/settings") and request.method == "POST":
            depth = (body or {}).get("settings", {}).get("snapshotMaxDepth")
            if depth is not None:
                depth_changes.append(depth)
            return httpx.Response(200, json={"value": {}})
        if path.endswith("/elements") and request.method == "POST":
            return httpx.Response(200, json={"value": [{"ELEMENT": "wheel-1"}]})
        if path.endswith("/element/wheel-1/rect") and request.method == "GET":
            if current_mode["rect_404"] == "no_such_element":
                return httpx.Response(
                    404,
                    json={
                        "value": {
                            "error": "no such element",
                            "message": "unable to find an element",
                        }
                    },
                )
            if current_mode["rect_404"] == "invalid_session":
                return httpx.Response(
                    404,
                    json={
                        "value": {
                            "error": "invalid session id",
                            "message": "Session does not exist",
                        }
                    },
                )
            return httpx.Response(
                200, json={"value": {"x": 10, "y": 20, "width": 50, "height": 100}}
            )
        if path.endswith("/element/wheel-1/attribute/value") and request.method == "GET":
            return httpx.Response(200, json={"value": "7時"})
        if path.endswith("/wda/pickerwheel/wheel-1/select") and request.method == "POST":
            return httpx.Response(200, json={"value": {}})
        return httpx.Response(404, json={"value": {"error": "unknown command"}})

    client = WdaProxyClient(
        wda_url="http://127.0.0.1:8199",
        transport=httpx.MockTransport(_handler),
    )

    # 1) Element 404 ('no such element') must NOT recreate session
    with pytest.raises(WdaUnavailableError):
        await client.get_element_rect("wheel-1")
    assert session_creates == 1

    # 2) Session 404 ('invalid session id') MUST recreate session
    current_mode["rect_404"] = "invalid_session"
    with pytest.raises(WdaUnavailableError):
        await client.get_element_rect("wheel-1")
    assert session_creates == 2

    # 3) Re-entrant tree_snapshot_scope raises ONCE (50) and restores ONCE (1)
    current_mode["rect_404"] = "ok"
    depth_changes.clear()
    async with client.tree_snapshot_scope():
        await client.find_elements("class name", "XCUIElementTypePickerWheel")
        await client.get_element_rect("wheel-1")
        val = await client.get_element_attribute("wheel-1", "value")
        await client.select_picker_wheel_value("wheel-1", order="next", offset=0.12)
    assert val == "7時"
    assert depth_changes == [WDA_TREE_SNAPSHOT_MAX_DEPTH, 1]
