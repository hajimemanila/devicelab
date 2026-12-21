"""Deterministic tests for keyboard dismiss wiring (WDA, iOS driver, MCP, scroll retry)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from backend.core.drivers.ios_webkit import IosWebKitDriver
from backend.wda_proxy import WdaProxyClient, WdaUnavailableError
from tests.helpers import make_mcp_stack


def _make_striped_png() -> bytes:
    import io

    img = Image.new("RGB", (240, 460), (20, 20, 20))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 120, 119, 340], fill=(40, 80, 160))
    draw.rectangle([120, 120, 239, 340], fill=(210, 220, 230))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeRegistry:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def resolve(self, serial: str) -> Any:
        return self._mapping.get(serial)


async def test_wda_proxy_dismiss_keyboard_success_noop_and_error() -> None:
    def _make_client(handler: Any) -> WdaProxyClient:
        transport = httpx.MockTransport(handler)
        client = WdaProxyClient(wda_url="http://127.0.0.1:8100", transport=transport)
        client._session_id = "sess-1"
        client._settings_applied = True
        return client

    def _settings_resp() -> httpx.Response:
        return httpx.Response(200, json={"value": {}, "sessionId": "sess-1"})

    # 1. Keyboard present -> /wda/keyboard/dismiss closes it cleanly.
    kb_state = {"present": True}
    seen_paths: list[str] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        path = f"{request.method} {request.url.path}"
        seen_paths.append(path)
        if request.url.path.endswith("/appium/settings"):
            return _settings_resp()
        if request.url.path.endswith("/elements"):
            return httpx.Response(
                200,
                json={"value": ([{"ELEMENT": "kb-1"}] if kb_state["present"] else [])},
            )
        if request.url.path.endswith("/wda/keyboard/dismiss"):
            kb_state["present"] = False
            return httpx.Response(200, json={"value": None, "sessionId": "sess-1"})
        return httpx.Response(404, json={"value": {"message": "unexpected"}})

    c_ok = _make_client(_ok_handler)
    res_ok = await c_ok.dismiss_keyboard()
    assert res_ok == {
        "ok": True,
        "dismissed": True,
        "already_hidden": False,
        "soft_keyboard_visible": False,
        "method": "wda_dismiss",
    }
    assert "POST /session/sess-1/wda/keyboard/dismiss" in seen_paths
    await c_ok._http_client.aclose()

    # 2. Keyboard already absent -> already_hidden=True, dismissed=False without calling dismiss.
    seen_hidden: list[str] = []

    def _already_hidden_handler(request: httpx.Request) -> httpx.Response:
        seen_hidden.append(f"{request.method} {request.url.path}")
        if request.url.path.endswith("/appium/settings"):
            return _settings_resp()
        if request.url.path.endswith("/elements"):
            return httpx.Response(200, json={"value": []})
        return httpx.Response(500, json={"value": {"message": "should not be called"}})

    c_hidden = _make_client(_already_hidden_handler)
    res_hidden = await c_hidden.dismiss_keyboard()
    assert res_hidden == {
        "ok": True,
        "dismissed": False,
        "already_hidden": True,
        "soft_keyboard_visible": False,
    }
    assert not any(p.endswith("/wda/keyboard/dismiss") for p in seen_hidden)
    await c_hidden._http_client.aclose()

    # 3. Real WDA 500 error still raises WdaUnavailableError.
    def _err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/appium/settings"):
            return _settings_resp()
        if request.url.path.endswith("/elements"):
            return httpx.Response(200, json={"value": [{"ELEMENT": "kb-1"}]})
        return httpx.Response(500, json={"value": {"message": "internal server error"}})

    c_err = _make_client(_err_handler)
    with pytest.raises(WdaUnavailableError):
        await c_err.dismiss_keyboard()
    await c_err._http_client.aclose()


async def test_wda_proxy_dismiss_keyboard_toolbar_done_fallback() -> None:
    import json

    transport_state = {"kb_present": True, "tapped_xy": None}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/appium/settings"):
            return httpx.Response(200, json={"value": {}})
        if path.endswith("/elements"):
            body = json.loads(request.content.decode())
            if body.get("value") == "XCUIElementTypeKeyboard":
                kb_val = [{"ELEMENT": "kb-1"}] if transport_state["kb_present"] else []
                return httpx.Response(200, json={"value": kb_val})
            return httpx.Response(200, json={"value": [{"ELEMENT": "btn-done"}]})
        if path.endswith("/wda/keyboard/dismiss"):
            # Simulate iOS 27.2.1 Safari silent no-op HTTP 200
            return httpx.Response(200, json={"value": None})
        if path.endswith("/btn-done/attribute/name"):
            return httpx.Response(200, json={"value": "完了"})
        if path.endswith("/btn-done/attribute/label"):
            return httpx.Response(200, json={"value": "完了"})
        if path.endswith("/btn-done/attribute/visible"):
            return httpx.Response(200, json={"value": "false"})
        if path.endswith("/btn-done/rect"):
            return httpx.Response(
                200, json={"value": {"x": 320, "y": 490, "width": 50, "height": 38}}
            )
        if path.endswith("/actions"):
            body = json.loads(request.content.decode())
            move = body["actions"][0]["actions"][0]
            transport_state["tapped_xy"] = (move["x"], move["y"])
            transport_state["kb_present"] = False
            return httpx.Response(200, json={"value": None})
        return httpx.Response(404, json={"value": {"message": f"unexpected {path}"}})

    client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        transport=httpx.MockTransport(_handler),
    )
    client._session_id = "sess-1"
    client._settings_applied = True
    try:
        res = await client.dismiss_keyboard()
    finally:
        await client._http_client.aclose()

    assert transport_state["tapped_xy"] == (345, 509)
    assert res == {
        "ok": True,
        "dismissed": True,
        "already_hidden": False,
        "soft_keyboard_visible": False,
        "method": "toolbar_tap",
    }


async def test_wda_proxy_dismiss_keyboard_stays_visible_reports_honest_failure() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/appium/settings"):
            return httpx.Response(200, json={"value": {}})
        if path.endswith("/elements"):
            import json

            body = json.loads(request.content.decode())
            if body.get("value") == "XCUIElementTypeKeyboard":
                return httpx.Response(200, json={"value": [{"ELEMENT": "kb-1"}]})
            return httpx.Response(200, json={"value": []})
        if path.endswith("/wda/keyboard/dismiss"):
            return httpx.Response(200, json={"value": None})
        return httpx.Response(404, json={"value": {"message": f"unexpected {path}"}})

    client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        transport=httpx.MockTransport(_handler),
    )
    client._session_id = "sess-1"
    client._settings_applied = True
    try:
        res = await client.dismiss_keyboard()
    finally:
        await client._http_client.aclose()

    assert res["ok"] is False
    assert res["dismissed"] is False
    assert res["soft_keyboard_visible"] is True


async def test_wda_proxy_dismiss_keyboard_http_400_falls_through_to_toolbar() -> None:
    import json

    transport_state = {"kb_present": True, "tapped_xy": None}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/appium/settings"):
            return httpx.Response(200, json={"value": {}})
        if path.endswith("/elements"):
            body = json.loads(request.content.decode())
            if body.get("value") == "XCUIElementTypeKeyboard":
                kb_val = [{"ELEMENT": "kb-1"}] if transport_state["kb_present"] else []
                return httpx.Response(200, json={"value": kb_val})
            return httpx.Response(200, json={"value": [{"ELEMENT": "btn-done"}]})
        if path.endswith("/wda/keyboard/dismiss"):
            return httpx.Response(
                400,
                json={
                    "value": {
                        "error": "invalid element state",
                        "message": "Did not know how to dismiss the keyboard.",
                    }
                },
            )
        if path.endswith("/btn-done/attribute/name"):
            return httpx.Response(200, json={"value": "完了"})
        if path.endswith("/btn-done/attribute/label"):
            return httpx.Response(200, json={"value": "完了"})
        if path.endswith("/btn-done/rect"):
            return httpx.Response(
                200, json={"value": {"x": 320, "y": 490, "width": 50, "height": 38}}
            )
        if path.endswith("/actions"):
            body = json.loads(request.content.decode())
            move = body["actions"][0]["actions"][0]
            transport_state["tapped_xy"] = (move["x"], move["y"])
            transport_state["kb_present"] = False
            return httpx.Response(200, json={"value": None})
        return httpx.Response(404, json={"value": {"message": f"unexpected {path}"}})

    client = WdaProxyClient(
        wda_url="http://127.0.0.1:8100",
        transport=httpx.MockTransport(_handler),
    )
    client._session_id = "sess-1"
    client._settings_applied = True
    try:
        res = await client.dismiss_keyboard()
    finally:
        await client._http_client.aclose()

    assert transport_state["tapped_xy"] == (345, 509)
    assert res == {
        "ok": True,
        "dismissed": True,
        "already_hidden": False,
        "soft_keyboard_visible": False,
        "method": "toolbar_tap",
    }


async def test_ios_driver_set_soft_keyboard() -> None:
    calls: list[str] = []
    next_res: dict[str, Any] = {"ok": True, "dismissed": True, "already_hidden": False}

    class _FakeWda:
        async def dismiss_keyboard(self) -> dict[str, Any]:
            calls.append("dismiss")
            return dict(next_res)

    drv = IosWebKitDriver(wda_client=None, wda_registry=_FakeRegistry({"mock-ios-01": _FakeWda()}))

    r_show = await drv.set_soft_keyboard("mock-ios-01", visible=True)
    assert r_show["ok"] is False
    assert r_show["status"] == "unsupported"
    assert calls == []

    r_hide = await drv.set_soft_keyboard("mock-ios-01", visible=False)
    assert r_hide["ok"] is True
    assert r_hide["action"] == "hide"
    assert r_hide["soft_keyboard_visible"] is False
    assert r_hide["dismissed"] is True

    next_res = {"ok": True, "dismissed": False, "already_hidden": True}
    r_none = await drv.set_soft_keyboard("mock-ios-01", visible=None)
    assert r_none["ok"] is True
    assert r_none["action"] == "noop"
    assert r_none["already_hidden"] is True
    assert r_none["dismissed"] is False
    next_res = {
        "ok": False,
        "dismissed": False,
        "already_hidden": False,
        "soft_keyboard_visible": True,
        "error": "still visible",
    }
    r_fail = await drv.set_soft_keyboard("mock-ios-01", visible=False)
    assert r_fail["ok"] is False
    assert r_fail["status"] == "error"
    assert r_fail["soft_keyboard_visible"] is True
    assert r_fail["dismissed"] is False
    assert r_fail["action"] == "hide_failed"
    assert calls == ["dismiss", "dismiss", "dismiss"]


async def test_mcp_dismiss_keyboard_forwards_and_tag_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fleet, mcp = make_mcp_stack(tmp_path, include_tags={"fleet", "vision", "native"})
    tool_names = {t.name for t in await mcp.list_tools()}
    assert len(tool_names) == 20
    assert "dismiss_keyboard" in tool_names

    recorded: list[tuple[str, bool | None]] = []

    async def _spy_kbd(serial: str, visible: bool | None = None) -> dict[str, Any]:
        recorded.append((serial, visible))
        return {
            "ok": True,
            "serial": serial,
            "soft_keyboard_visible": False,
            "action": "hide",
        }

    monkeypatch.setattr(fleet, "set_soft_keyboard", _spy_kbd)
    _, structured = await mcp.call_tool("dismiss_keyboard", {"serial": "mock-android-01"})
    assert structured["ok"] is True
    assert recorded == [("mock-android-01", False)]


async def test_scroll_to_ocr_anchor_dismiss_keyboard_on_stall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fleet, _ = make_mcp_stack(tmp_path)
    serial = "mock-android-01"
    frame = _make_striped_png()
    kbd_calls: list[bool | None] = []
    swipes: list[tuple[float, float]] = []

    async def _fake_screenshot(target: str) -> bytes:
        return frame

    async def _fake_swipe(
        target: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 300,
    ) -> dict[str, Any]:
        swipes.append((y1, y2))
        return {"ok": True}

    async def _fake_settled(target: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "settled": True}

    async def _fake_kbd(target: str, visible: bool | None = None) -> dict[str, Any]:
        kbd_calls.append(visible)
        return {"ok": True, "soft_keyboard_visible": False, "action": "hide"}

    monkeypatch.setenv("DEVICELAB_DRIVER", "mock")
    monkeypatch.setattr(fleet, "take_screenshot", _fake_screenshot)
    monkeypatch.setattr(fleet, "swipe", _fake_swipe)
    monkeypatch.setattr(fleet, "wait_for_screen_settled", _fake_settled)
    monkeypatch.setattr(fleet, "set_soft_keyboard", _fake_kbd)

    # Default dismiss_keyboard_on_stall=False keeps swipes==1 and never calls set_soft_keyboard.
    res_default = await fleet.scroll_to_ocr_anchor(
        serial, r"NeverAppears", max_swipes=4, hitl_on_not_found=False
    )
    assert res_default["ok"] is False
    assert res_default["reached_end"] is True
    assert res_default["swipes"] == 1
    assert "keyboard_dismissed" not in res_default
    assert kbd_calls == []

    # Opt-in dismiss_keyboard_on_stall=True calls set_soft_keyboard(visible=False) once and retries.
    swipes.clear()
    res_opt = await fleet.scroll_to_ocr_anchor(
        serial,
        r"NeverAppears",
        max_swipes=4,
        hitl_on_not_found=False,
        dismiss_keyboard_on_stall=True,
    )
    assert res_opt["ok"] is False
    assert res_opt["reached_end"] is True
    assert res_opt["swipes"] == 2
    assert res_opt["keyboard_dismissed"] is True
    assert len(swipes) == 2
    assert kbd_calls == [False]
