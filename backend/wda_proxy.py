"""Async WebDriverAgent (WDA) HTTP + MJPEG proxy endpoints for iOS Live Touch."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.core.security import validate_serial, validate_url

logger = logging.getLogger("devicelab.wda")

WDA_TREE_SNAPSHOT_MAX_DEPTH = 50
WDA_LOW_LATENCY_SETTINGS: dict[str, Any] = {
    "waitForIdleTimeout": 0,
    "animationCoolOffTimeout": 0,
    "shouldUseCompactResponses": True,
    "snapshotMaxDepth": 1,
    "customSnapshotTimeout": 2,
    "mjpegServerFramerate": 8,
    "mjpegScalingFactor": 40,
    "mjpegServerScreenshotQuality": 25,
}

WDA_IOS_CAPABILITIES: tuple[str, ...] = (
    "live_touch",
    "swipe",
    "keyevent",
    "input_text",
    "statusbar",
    "rotation",
    "wake",
    "visual_qa",
)


class WdaUnavailableError(RuntimeError):
    """Raised when WDA or its MJPEG server is unreachable or returns a fatal error."""


class WdaDeviceNotConfiguredError(WdaUnavailableError):
    """Raised when a multi-device WDA map is active and lacks an entry for the UDID."""


DEFAULT_WDA_MAP_FILE = "/tmp/devicelab_wda_map.json"


class WdaTapRequest(BaseModel):
    x: float = Field(ge=0.0)
    y: float = Field(ge=0.0)


class WdaSwipeRequest(BaseModel):
    from_x: float = Field(ge=0.0)
    from_y: float = Field(ge=0.0)
    to_x: float = Field(ge=0.0)
    to_y: float = Field(ge=0.0)
    duration: float = Field(default=0.25, ge=0.05, le=5.0)


class WdaKeysRequest(BaseModel):
    text: str = Field(min_length=1)


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


_NON_SESSION_404_MARKERS: tuple[str, ...] = (
    "no such element",
    "stale element reference",
    "invalid selector",
    "unknown command",
    "element not interactable",
)


def _is_invalid_session(resp: httpx.Response, payload: dict[str, Any] | None) -> bool:
    del resp
    err = ""
    msg = ""
    if payload:
        if payload.get("status") == 6:
            return True
        if payload.get("status") == 27:
            return False
        value = payload.get("value")
        if isinstance(value, dict):
            if value.get("status") == 27:
                return False
            err = str(value.get("error") or "").lower()
            msg = str(value.get("message") or "").lower()
    if "invalid session id" in err or "session not created" in err or "no such session" in err:
        return True
    if "session does not exist" in msg or "invalid session" in msg:
        return True
    if any(marker in err or marker in msg for marker in _NON_SESSION_404_MARKERS):
        return False
    return False


def _is_no_such_alert_payload(payload: dict[str, Any]) -> bool:
    """Return True only when WDA explicitly reports no active alert (status 27 / no such alert)."""
    if payload.get("status") == 27:
        return True
    val = payload.get("value")
    if isinstance(val, dict):
        if val.get("status") == 27:
            return True
        err = str(val.get("error") or "").lower()
        msg = str(val.get("message") or "").lower()
        if (
            "invalid session id" in err
            or "session not created" in err
            or "no such session" in err
            or "session does not exist" in msg
            or "invalid session" in msg
        ):
            return False
        if "no such alert" in err or "no such alert" in msg:
            return True
    return False


class WdaProxyClient:
    """Async client managing WDA session lifecycle and coordinate scaling."""

    def __init__(
        self,
        *,
        wda_url: str | None = None,
        mjpeg_url: str | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._wda_url_override = wda_url
        self._mjpeg_url_override = mjpeg_url
        self.timeout = timeout
        self._transport = transport
        self._lock = asyncio.Lock()
        self._settings_lock = asyncio.Lock()
        self._tree_depth_refcount: int = 0
        self._session_id: str | None = None
        self._window_size: dict[str, int] | None = None
        self._settings_applied: bool = False
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop: asyncio.AbstractEventLoop | None = None

    @property
    def wda_url(self) -> str:
        raw = self._wda_url_override or os.environ.get("DEVICELAB_WDA_URL", "http://127.0.0.1:8100")
        return raw.rstrip("/")

    @property
    def mjpeg_url(self) -> str:
        raw = self._mjpeg_url_override or os.environ.get(
            "DEVICELAB_WDA_MJPEG_URL", "http://127.0.0.1:9100"
        )
        return raw.rstrip("/")

    def _make_client(self, timeout: httpx.Timeout | float | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=timeout if timeout is not None else self.timeout,
            transport=self._transport,
        )

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or self._http_client_loop is not loop
        ):
            self._http_client = httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
            self._http_client_loop = loop
        return self._http_client

    async def _apply_low_latency_settings(self, client: httpx.AsyncClient, sid: str) -> None:
        try:
            resp = await client.post(
                f"{self.wda_url}/session/{sid}/appium/settings",
                json={"settings": WDA_LOW_LATENCY_SETTINGS},
            )
            if resp.status_code < 400:
                self._settings_applied = True
            else:
                self._settings_applied = False
                logger.warning("WDA /appium/settings returned HTTP %s", resp.status_code)
        except (httpx.HTTPError, OSError) as exc:
            self._settings_applied = False
            logger.warning("Failed to apply WDA low-latency settings: %s", exc)

    async def _update_settings(self, sid: str, settings: dict[str, Any]) -> None:
        client = self._get_http_client()
        try:
            resp = await client.post(
                f"{self.wda_url}/session/{sid}/appium/settings",
                json={"settings": settings},
            )
            if resp.status_code >= 400:
                logger.warning(
                    "WDA /appium/settings update returned HTTP %s", resp.status_code
                )
        except (httpx.HTTPError, OSError) as exc:
            logger.warning("Failed to update WDA settings: %s", exc)

    @asynccontextmanager
    async def tree_snapshot_scope(
        self, depth: int = WDA_TREE_SNAPSHOT_MAX_DEPTH
    ) -> AsyncIterator[None]:
        """Re-entrant scope keeping snapshotMaxDepth elevated until outermost exit."""
        client = self._get_http_client()
        sid = await self._ensure_session(client)
        async with self._settings_lock:
            self._tree_depth_refcount += 1
            entered_outer = self._tree_depth_refcount == 1
            if entered_outer:
                try:
                    await self._update_settings(sid, {"snapshotMaxDepth": depth})
                except BaseException:
                    self._tree_depth_refcount = max(0, self._tree_depth_refcount - 1)
                    raise
        try:
            yield
        finally:
            async with self._settings_lock:
                self._tree_depth_refcount = max(0, self._tree_depth_refcount - 1)
                leaving_outer = self._tree_depth_refcount == 0
                if leaving_outer:
                    restore_sid = self._session_id or sid
                    with suppress(Exception):
                        await self._update_settings(
                            restore_sid,
                            {
                                "snapshotMaxDepth": int(
                                    WDA_LOW_LATENCY_SETTINGS["snapshotMaxDepth"]
                                )
                            },
                        )

    @asynccontextmanager
    async def _with_tree_snapshot_depth(
        self, sid: str, depth: int = WDA_TREE_SNAPSHOT_MAX_DEPTH
    ) -> AsyncIterator[None]:
        del sid
        async with self.tree_snapshot_scope(depth=depth):
            yield

    async def _create_session(self, client: httpx.AsyncClient) -> str:
        try:
            resp = await client.post(
                f"{self.wda_url}/session",
                json={
                    "capabilities": {
                        "alwaysMatch": {"shouldWaitForQuiescence": False},
                        "firstMatch": [{}],
                    }
                },
            )
        except (httpx.HTTPError, OSError) as exc:
            raise WdaUnavailableError(f"WDA connection failed: {exc}") from exc

        payload = _safe_json(resp)
        if resp.status_code >= 400:
            raise WdaUnavailableError(f"WDA session creation failed (HTTP {resp.status_code})")

        sid = payload.get("sessionId")
        if not sid and isinstance(payload.get("value"), dict):
            sid = payload["value"].get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise WdaUnavailableError("WDA did not return a sessionId")
        self._session_id = sid
        self._window_size = None
        await self._apply_low_latency_settings(client, sid)
        return sid

    async def _ensure_session(self, client: httpx.AsyncClient, *, force_new: bool = False) -> str:
        async with self._lock:
            if force_new or not self._session_id:
                return await self._create_session(client)
            return self._session_id

    async def _request_with_session(
        self,
        method: str,
        path_template: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_error_payload: bool = False,
    ) -> dict[str, Any]:
        client = self._get_http_client()
        for attempt in range(2):
            sid = await self._ensure_session(client, force_new=attempt > 0)
            url = f"{self.wda_url}{path_template.format(sid=sid)}"
            try:
                resp = await client.request(method, url, json=json_body)
            except (httpx.HTTPError, OSError) as exc:
                raise WdaUnavailableError(f"WDA request failed: {exc}") from exc

            payload = _safe_json(resp)
            if attempt == 0 and _is_invalid_session(resp, payload):
                async with self._lock:
                    if self._session_id == sid:
                        self._session_id = None
                        self._window_size = None
                        self._settings_applied = False
                continue

            if resp.status_code >= 400:
                if allow_error_payload:
                    return {"_http_status": resp.status_code, **payload}
                raise WdaUnavailableError(
                    f"WDA command failed (HTTP {resp.status_code})"
                )
            return payload

        raise WdaUnavailableError("WDA session retry exhausted")

    async def get_window_size(self, *, force: bool = False) -> dict[str, int] | None:
        if not force and self._window_size is not None:
            return self._window_size
        payload = await self._request_with_session("GET", "/session/{sid}/window/size")
        value = payload.get("value")
        if isinstance(value, dict):
            width = value.get("width")
            height = value.get("height")
            if (
                isinstance(width, (int, float))
                and isinstance(height, (int, float))
                and width > 0
                and height > 0
            ):
                self._window_size = {"width": int(width), "height": int(height)}
                return self._window_size
        return None

    async def resolve_coords(self, x: float, y: float) -> tuple[float, float]:
        if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
            win = self._window_size or await self.get_window_size()
            if win and win["width"] > 0 and win["height"] > 0:
                return round(x * win["width"], 1), round(y * win["height"], 1)
        return round(x, 1), round(y, 1)

    async def get_status(self) -> dict[str, Any]:
        client = self._get_http_client()
        try:
            resp = await client.get(f"{self.wda_url}/status")
        except (httpx.HTTPError, OSError) as exc:
            raise WdaUnavailableError(f"WDA unreachable: {exc}") from exc

        if resp.status_code >= 400:
            raise WdaUnavailableError(f"WDA /status returned HTTP {resp.status_code}")

        payload = _safe_json(resp)
        value = payload.get("value") if isinstance(payload.get("value"), dict) else {}
        ready = bool(value.get("ready", False))
        sid = payload.get("sessionId") or self._session_id
        window_size = self._window_size

        if ready:
            with suppress(WdaUnavailableError):
                window_size = await self.get_window_size()
            sid = self._session_id or sid

        return {
            "ready": ready,
            "has_session": bool(self._session_id or sid),
            "session_id": self._session_id or sid,
            "settings_applied": self._settings_applied,
            "windowSize": window_size,
            "wda": value,
        }

    async def tap(self, x: float, y: float) -> dict[str, Any]:
        px, py = await self.resolve_coords(x, y)
        await self._request_with_session(
            "POST",
            "/session/{sid}/actions",
            json_body={
                "actions": [
                    {
                        "type": "pointer",
                        "id": "finger1",
                        "parameters": {"pointerType": "touch"},
                        "actions": [
                            {
                                "type": "pointerMove",
                                "duration": 0,
                                "x": int(round(px)),
                                "y": int(round(py)),
                            },
                            {"type": "pointerDown", "button": 0},
                            {"type": "pause", "duration": 20},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ]
            },
        )
        return {"status": "ok", "x": px, "y": py}

    async def swipe(
        self,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        duration: float = 0.25,
    ) -> dict[str, Any]:
        if (
            0.0 <= from_x <= 1.0
            and 0.0 <= from_y <= 1.0
            and 0.0 <= to_x <= 1.0
            and 0.0 <= to_y <= 1.0
        ):
            win = self._window_size or await self.get_window_size()
            if win and win["width"] > 0 and win["height"] > 0:
                fx = round(from_x * win["width"], 1)
                fy = round(from_y * win["height"], 1)
                tx = round(to_x * win["width"], 1)
                ty = round(to_y * win["height"], 1)
            else:
                fx, fy, tx, ty = (
                    round(from_x, 1),
                    round(from_y, 1),
                    round(to_x, 1),
                    round(to_y, 1),
                )
        else:
            fx, fy, tx, ty = (
                round(from_x, 1),
                round(from_y, 1),
                round(to_x, 1),
                round(to_y, 1),
            )

        await self._request_with_session(
            "POST",
            "/session/{sid}/actions",
            json_body={
                "actions": [
                    {
                        "type": "pointer",
                        "id": "finger1",
                        "parameters": {"pointerType": "touch"},
                        "actions": [
                            {
                                "type": "pointerMove",
                                "duration": 0,
                                "x": int(round(fx)),
                                "y": int(round(fy)),
                            },
                            {"type": "pointerDown", "button": 0},
                            {
                                "type": "pointerMove",
                                "duration": max(1, int(round(duration * 1000))),
                                "x": int(round(tx)),
                                "y": int(round(ty)),
                            },
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ]
            },
        )
        return {
            "status": "ok",
            "from_x": fx,
            "from_y": fy,
            "to_x": tx,
            "to_y": ty,
            "duration": duration,
        }

    async def get_source(self, *, format: str = "xml") -> str:
        """Fetch raw UI hierarchy source from WDA with temporary expanded snapshotMaxDepth."""
        fmt = (format or "xml").strip().lower()
        suffix = "" if fmt == "xml" else f"?format={fmt}"
        try:
            async with self.tree_snapshot_scope():
                payload = await self._request_with_session(
                    "GET", f"/session/{{sid}}/source{suffix}"
                )
        except WdaUnavailableError:
            payload = await self._request_no_session("GET", f"/source{suffix}")
        value = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(value, str):
            raise WdaUnavailableError("WDA /source did not return a string value")
        return value

    async def find_elements(self, using: str, value: str) -> list[str]:
        """Find elements via WDA with temporary expanded snapshotMaxDepth."""
        async with self.tree_snapshot_scope():
            payload = await self._request_with_session(
                "POST",
                "/session/{sid}/elements",
                json_body={"using": using, "value": value},
            )
        raw_items = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(raw_items, list):
            return []
        ids: list[str] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            eid = item.get("ELEMENT") or item.get("element-6066-11e4-a52e-4f735466cecf")
            if isinstance(eid, str) and eid.strip():
                ids.append(eid.strip())
        return ids

    async def get_element_attribute(self, element_id: str, name: str) -> str | None:
        """Read a single element attribute value from WDA."""
        async with self.tree_snapshot_scope():
            payload = await self._request_with_session(
                "GET",
                f"/session/{{sid}}/element/{element_id}/attribute/{name}",
            )
        value = payload.get("value") if isinstance(payload, dict) else None
        if value is None:
            return None
        return str(value)

    async def get_element_rect(self, element_id: str) -> dict[str, float]:
        """Return element rectangle {x, y, width, height} from WDA."""
        async with self.tree_snapshot_scope():
            payload = await self._request_with_session(
                "GET",
                f"/session/{{sid}}/element/{element_id}/rect",
            )
        val = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(val, dict):
            return {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}
        return {
            "x": float(val.get("x") or 0.0),
            "y": float(val.get("y") or 0.0),
            "width": float(val.get("width") or 0.0),
            "height": float(val.get("height") or 0.0),
        }

    async def set_element_value(self, element_id: str, value: str) -> dict[str, Any]:
        """Attempt direct value assignment on a WDA element."""
        async with self.tree_snapshot_scope():
            await self._request_with_session(
                "POST",
                f"/session/{{sid}}/element/{element_id}/value",
                json_body={"value": list(value), "text": value},
            )
        return {"status": "ok", "element_id": element_id, "value": value}

    async def select_picker_wheel_value(
        self, element_id: str, order: str = "next", offset: float = 0.12
    ) -> dict[str, Any]:
        """Step an iOS XCUIElementTypePickerWheel via WDA pickerwheel/select."""
        clean_order = str(order).strip().lower()
        if clean_order not in {"next", "previous"}:
            raise ValueError(f"Invalid picker wheel order: {order!r} (must be next or previous)")
        clamped_offset = max(0.05, min(0.5, float(offset)))
        async with self.tree_snapshot_scope():
            await self._request_with_session(
                "POST",
                f"/session/{{sid}}/wda/pickerwheel/{element_id}/select",
                json_body={"order": clean_order, "offset": clamped_offset},
            )
        return {
            "status": "ok",
            "element_id": element_id,
            "order": clean_order,
            "offset": clamped_offset,
        }

    async def home(self) -> dict[str, Any]:
        client = self._get_http_client()
        try:
            resp = await client.post(f"{self.wda_url}/wda/homescreen", json={})
        except (httpx.HTTPError, OSError) as exc:
            raise WdaUnavailableError(f"WDA homescreen request failed: {exc}") from exc
        if resp.status_code >= 400:
            raise WdaUnavailableError(f"WDA homescreen returned HTTP {resp.status_code}")
        return {"status": "ok", "action": "home"}

    async def keys(self, text: str) -> dict[str, Any]:
        await self.execute_input_text(text, clear_first=False)
        return {"status": "ok", "length": len(text)}

    async def _request_no_session(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._get_http_client()
        try:
            resp = await client.request(method, f"{self.wda_url}{path}", json=json_body)
        except (httpx.HTTPError, OSError) as exc:
            raise WdaUnavailableError(f"WDA request failed: {exc}") from exc
        if resp.status_code >= 400:
            raise WdaUnavailableError(f"WDA returned HTTP {resp.status_code}")
        return _safe_json(resp)

    async def wake_or_power(self) -> dict[str, Any]:
        locked_payload = await self._request_no_session("GET", "/wda/locked")
        is_locked = bool(locked_payload.get("value"))
        if is_locked:
            await self._request_no_session("POST", "/wda/unlock", json_body={})
            return {"status": "ok", "action": "wake_or_power", "unlocked": True}
        await self._request_no_session("POST", "/wda/lock", json_body={})
        return {"status": "ok", "action": "wake_or_power", "locked": True}

    async def rotate_toggle(self) -> dict[str, Any]:
        payload = await self._request_with_session("GET", "/session/{sid}/orientation")
        current = str(payload.get("value") or "PORTRAIT").upper()
        target = "LANDSCAPE" if current == "PORTRAIT" else "PORTRAIT"
        await self._request_with_session(
            "POST",
            "/session/{sid}/orientation",
            json_body={"orientation": target},
        )
        self._window_size = None
        return {"status": "ok", "action": "rotate_toggle", "orientation": target}

    async def press_button(self, name: str) -> dict[str, Any]:
        await self._request_with_session(
            "POST",
            "/session/{sid}/wda/pressButton",
            json_body={"name": name},
        )
        return {"status": "ok", "button": name}

    async def _is_keyboard_present(self) -> bool:
        ids = await self.find_elements("class name", "XCUIElementTypeKeyboard")
        return bool(ids)

    async def _find_toolbar_dismiss_rect(self) -> dict[str, float] | None:
        dismiss_tokens = {"完了", "done", "dismiss", "hide keyboard", "hide"}
        btn_ids = await self.find_elements(
            "xpath", "//XCUIElementTypeToolbar//XCUIElementTypeButton"
        )
        for bid in btn_ids:
            try:
                name = (await self.get_element_attribute(bid, "name") or "").strip().lower()
                label = (await self.get_element_attribute(bid, "label") or "").strip().lower()
            except WdaUnavailableError:
                continue
            if name not in dismiss_tokens and label not in dismiss_tokens:
                continue
            try:
                rect = await self.get_element_rect(bid)
            except WdaUnavailableError:
                continue
            if rect.get("width", 0.0) > 0.0 and rect.get("height", 0.0) > 0.0:
                return rect
        return None

    async def dismiss_keyboard(self) -> dict[str, Any]:
        async with self.tree_snapshot_scope():
            if not await self._is_keyboard_present():
                return {
                    "ok": True,
                    "dismissed": False,
                    "already_hidden": True,
                    "soft_keyboard_visible": False,
                }

            payload = await self._request_with_session(
                "POST",
                "/session/{sid}/wda/keyboard/dismiss",
                json_body={},
                allow_error_payload=True,
            )
            http_status = payload.get("_http_status")
            dismiss_rejected = False
            if isinstance(http_status, int) and http_status >= 400:
                value = payload.get("value")
                err_parts = [str(payload.get("error") or ""), str(payload.get("message") or "")]
                if isinstance(value, dict):
                    err_parts.extend(
                        [str(value.get("error") or ""), str(value.get("message") or "")]
                    )
                elif isinstance(value, str):
                    err_parts.append(value)
                err_text = " ".join(err_parts).lower()
                if "keyboard" in err_text and any(
                    token in err_text
                    for token in (
                        "not present",
                        "no keyboard",
                        "not visible",
                        "not shown",
                        "not active",
                    )
                ):
                    return {
                        "ok": True,
                        "dismissed": False,
                        "already_hidden": True,
                        "soft_keyboard_visible": False,
                    }
                if http_status == 400 and (
                    "invalid element state" in err_text
                    or "did not know how to dismiss" in err_text
                ):
                    dismiss_rejected = True
                else:
                    raise WdaUnavailableError(f"WDA command failed (HTTP {http_status})")

            if not dismiss_rejected:
                await asyncio.sleep(0.2)
                if not await self._is_keyboard_present():
                    return {
                        "ok": True,
                        "dismissed": True,
                        "already_hidden": False,
                        "soft_keyboard_visible": False,
                        "method": "wda_dismiss",
                    }

            # Fallback for iOS Safari where /wda/keyboard/dismiss returns HTTP 200 as a no-op
            # and toolbar '完了'/'Done' button may report visible='false' with a valid rect.
            rect = await self._find_toolbar_dismiss_rect()
            if rect is not None:
                cx = rect["x"] + rect["width"] / 2.0
                cy = rect["y"] + rect["height"] / 2.0
                await self.tap(cx, cy)
                await asyncio.sleep(0.35)
                if not await self._is_keyboard_present():
                    return {
                        "ok": True,
                        "dismissed": True,
                        "already_hidden": False,
                        "soft_keyboard_visible": False,
                        "method": "toolbar_tap",
                    }

            return {
                "ok": False,
                "dismissed": False,
                "already_hidden": False,
                "soft_keyboard_visible": True,
                "error": "Keyboard remained visible after dismiss and toolbar fallback",
            }

    async def get_alert_text(self) -> dict[str, Any]:
        payload = await self._request_with_session(
            "GET",
            "/session/{sid}/alert/text",
            allow_error_payload=True,
        )
        if _is_no_such_alert_payload(payload):
            return {"ok": False, "status": "no_alert"}
        http_status = int(payload.get("_http_status", 200) or 200)
        if http_status >= 400:
            raise WdaUnavailableError(f"WDA command failed (HTTP {http_status})")
        raw_val = payload.get("value")
        text = str(raw_val) if raw_val is not None else ""
        return {"ok": True, "status": "ok", "text": text}

    async def accept_alert(self) -> dict[str, Any]:
        payload = await self._request_with_session(
            "POST",
            "/session/{sid}/alert/accept",
            json_body={},
            allow_error_payload=True,
        )
        if _is_no_such_alert_payload(payload):
            return {"ok": False, "status": "no_alert"}
        http_status = int(payload.get("_http_status", 200) or 200)
        if http_status >= 400:
            raise WdaUnavailableError(f"WDA command failed (HTTP {http_status})")
        return {"ok": True, "status": "ok", "action": "accept"}

    async def dismiss_alert(self) -> dict[str, Any]:
        payload = await self._request_with_session(
            "POST",
            "/session/{sid}/alert/dismiss",
            json_body={},
            allow_error_payload=True,
        )
        if _is_no_such_alert_payload(payload):
            return {"ok": False, "status": "no_alert"}
        http_status = int(payload.get("_http_status", 200) or 200)
        if http_status >= 400:
            raise WdaUnavailableError(f"WDA command failed (HTTP {http_status})")
        return {"ok": True, "status": "ok", "action": "dismiss"}

    async def launch_app(self, bundle_id: str) -> dict[str, Any]:
        await self._request_with_session(
            "POST",
            "/session/{sid}/wda/apps/launch",
            json_body={"bundleId": bundle_id},
        )
        return {"status": "ok", "bundle_id": bundle_id}

    async def activate_app(self, bundle_id: str) -> dict[str, Any]:
        await self._request_with_session(
            "POST",
            "/session/{sid}/wda/apps/activate",
            json_body={"bundleId": bundle_id},
        )
        return {"status": "ok", "bundle_id": bundle_id}

    async def open_url(self, url: str) -> dict[str, Any]:
        clean_url = validate_url(url)
        await self._request_with_session(
            "POST",
            "/session/{sid}/url",
            json_body={"url": clean_url},
        )
        return {"status": "ok", "action": "open_url", "url": clean_url}

    async def nav_recents(self) -> dict[str, Any]:
        start_x, start_y = await self.resolve_coords(0.50, 0.99)
        end_x, end_y = await self.resolve_coords(0.50, 0.55)
        await self._request_with_session(
            "POST",
            "/session/{sid}/actions",
            json_body={
                "actions": [
                    {
                        "type": "pointer",
                        "id": "finger1",
                        "parameters": {"pointerType": "touch"},
                        "actions": [
                            {
                                "type": "pointerMove",
                                "duration": 0,
                                "x": int(round(start_x)),
                                "y": int(round(start_y)),
                            },
                            {"type": "pointerDown", "button": 0},
                            {
                                "type": "pointerMove",
                                "duration": 250,
                                "x": int(round(end_x)),
                                "y": int(round(end_y)),
                            },
                            {"type": "pause", "duration": 350},
                            {"type": "pointerUp", "button": 0},
                        ],
                    }
                ]
            },
        )
        return {"status": "ok", "action": "nav_recents"}

    async def execute_input_text(self, text: str, *, clear_first: bool = False) -> dict[str, Any]:
        if clear_first:
            await self._request_with_session(
                "POST",
                "/session/{sid}/wda/keys",
                json_body={"value": ["\b"] * 32},
            )
        if text:
            await self._request_with_session(
                "POST",
                "/session/{sid}/wda/keys",
                json_body={"value": list(text)},
            )
        return {"status": "ok", "length": len(text), "clear_first": clear_first}

    async def execute_action(
        self, action: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        p = params or {}
        if action == "nav_home":
            await self.home()
            return {"status": "ok", "action": "nav_home"}
        if action == "wake_or_power":
            return await self.wake_or_power()
        if action == "rotate_toggle":
            return await self.rotate_toggle()
        if action == "volume_up":
            await self.press_button("volumeUp")
            return {"status": "ok", "action": "volume_up"}
        if action == "volume_down":
            await self.press_button("volumeDown")
            return {"status": "ok", "action": "volume_down"}
        if action == "open_settings":
            await self.launch_app("com.apple.Preferences")
            return {"status": "ok", "action": "open_settings"}
        if action == "open_url":
            raw_url = p.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise ValueError("Missing required param: url")
            return await self.open_url(raw_url)
        if action == "nav_back":
            await self.swipe(0.01, 0.50, 0.60, 0.50, duration=0.18)
            return {"status": "ok", "action": "nav_back"}
        if action == "nav_recents":
            return await self.nav_recents()
        if action == "open_notifications":
            await self.swipe(0.35, 0.01, 0.35, 0.70, duration=0.2)
            return {"status": "ok", "action": "open_notifications"}
        if action == "open_quick_settings":
            await self.swipe(0.90, 0.01, 0.90, 0.60, duration=0.2)
            return {"status": "ok", "action": "open_quick_settings"}
        if action == "close_statusbar":
            await self.swipe(0.50, 0.95, 0.50, 0.20, duration=0.15)
            return {"status": "ok", "action": "close_statusbar"}
        if action == "swipe_prev":
            await self.swipe(0.20, 0.50, 0.80, 0.50, duration=0.18)
            return {"status": "ok", "action": "swipe_prev"}
        if action == "swipe_next":
            await self.swipe(0.80, 0.50, 0.20, 0.50, duration=0.18)
            return {"status": "ok", "action": "swipe_next"}
        raise ValueError(f"Unsupported action: {action}")


def _safe_serial(serial: str) -> str:
    try:
        return validate_serial(serial)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class WdaProxyRegistry:
    """Resolve per-UDID WdaProxyClient instances with fail-closed multi-device routing."""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout = timeout
        self._transport = transport
        self._clients: dict[tuple[str, str, str], WdaProxyClient] = {}
        self._map_cache_path: str | None = None
        self._map_cache_mtime_ns: int | None = None
        self._map_cache_size: int | None = None
        self._map_cache_data: dict[str, dict[str, Any]] = {}

    def _load_active_map(self) -> dict[str, dict[str, Any]] | None:
        raw_env = os.environ.get("DEVICELAB_WDA_ENDPOINTS", "").strip()
        if raw_env:
            try:
                parsed = json.loads(raw_env)
            except ValueError as exc:
                raise WdaDeviceNotConfiguredError(
                    "Invalid DEVICELAB_WDA_ENDPOINTS JSON configuration"
                ) from exc
            if not isinstance(parsed, dict):
                raise WdaDeviceNotConfiguredError(
                    "DEVICELAB_WDA_ENDPOINTS must be a JSON object mapping UDIDs to endpoints"
                )
            return {
                str(k): v for k, v in parsed.items() if isinstance(v, dict)
            }

        map_path = (
            os.environ.get("DEVICELAB_WDA_MAP_FILE", DEFAULT_WDA_MAP_FILE).strip()
            or DEFAULT_WDA_MAP_FILE
        )
        try:
            st = os.stat(map_path)
        except FileNotFoundError:
            self._map_cache_path = None
            self._map_cache_mtime_ns = None
            self._map_cache_size = None
            self._map_cache_data = {}
            return None

        if (
            map_path != self._map_cache_path
            or st.st_mtime_ns != self._map_cache_mtime_ns
            or st.st_size != self._map_cache_size
        ):
            try:
                raw_file = Path(map_path).read_text(encoding="utf-8")
                parsed = json.loads(raw_file)
            except (OSError, ValueError) as exc:
                raise WdaDeviceNotConfiguredError(
                    f"Failed to read WDA endpoint map {map_path}: {exc}"
                ) from exc
            if not isinstance(parsed, dict):
                raise WdaDeviceNotConfiguredError(
                    f"WDA endpoint map {map_path} must be a JSON object"
                )
            self._map_cache_path = map_path
            self._map_cache_mtime_ns = st.st_mtime_ns
            self._map_cache_size = st.st_size
            self._map_cache_data = {
                str(k): v for k, v in parsed.items() if isinstance(v, dict)
            }

        return self._map_cache_data

    def resolve(self, serial: str) -> WdaProxyClient:
        clean = validate_serial(serial)
        active_map = self._load_active_map()
        if active_map is not None:
            entry = active_map.get(clean)
            if not isinstance(entry, dict) or not str(entry.get("wda_url") or "").strip():
                raise WdaDeviceNotConfiguredError(
                    f"WDA is not running for device {clean}"
                )
            wda_url = str(entry["wda_url"]).strip().rstrip("/")
            mjpeg_raw = str(entry.get("mjpeg_url") or "").strip()
            mjpeg_url = (
                mjpeg_raw.rstrip("/")
                if mjpeg_raw
                else os.environ.get("DEVICELAB_WDA_MJPEG_URL", "http://127.0.0.1:9100").rstrip("/")
            )
        else:
            wda_url = os.environ.get("DEVICELAB_WDA_URL", "http://127.0.0.1:8100").rstrip("/")
            mjpeg_url = os.environ.get(
                "DEVICELAB_WDA_MJPEG_URL", "http://127.0.0.1:9100"
            ).rstrip("/")

        key = (clean, wda_url, mjpeg_url)
        client = self._clients.get(key)
        if client is None:
            client = WdaProxyClient(
                wda_url=wda_url,
                mjpeg_url=mjpeg_url,
                timeout=self._timeout,
                transport=self._transport,
            )
            self._clients[key] = client
        return client

    async def aclose(self) -> None:
        for client in list(self._clients.values()):
            http_client = getattr(client, "_http_client", None)
            if http_client is not None and not http_client.is_closed:
                with suppress(Exception):
                    await http_client.aclose()
        self._clients.clear()


_DEFAULT_WDA_REGISTRY = WdaProxyRegistry()


def resolve_wda_client(
    serial: str, *, registry: WdaProxyRegistry | None = None
) -> WdaProxyClient:
    """Resolve the WdaProxyClient for a specific iOS UDID."""
    return (registry or _DEFAULT_WDA_REGISTRY).resolve(serial)


def create_wda_router(
    *,
    require_auth: Callable[..., Any],
    client: WdaProxyClient | None = None,
    registry: WdaProxyRegistry | None = None,
    invalidate_cache: Callable[[str], None] | None = None,
) -> APIRouter:
    """Create FastAPI router for WebDriverAgent iOS Live Touch proxy endpoints."""
    reg = registry or WdaProxyRegistry()
    router = APIRouter()

    def _get_client(clean: str) -> WdaProxyClient:
        if client is not None:
            return client
        try:
            return reg.resolve(clean)
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.get("/api/devices/{serial}/wda/status")
    async def wda_status(serial: str) -> dict[str, Any]:
        clean = _safe_serial(serial)
        wda = _get_client(clean)
        try:
            status = await wda.get_status()
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"serial": clean, **status}

    @router.api_route("/api/devices/{serial}/wda/mjpeg", methods=["GET", "HEAD"])
    async def wda_mjpeg(serial: str, request: Request) -> Response:
        clean = _safe_serial(serial)
        wda = _get_client(clean)
        http_client = wda._make_client(
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0)
        )
        try:
            req = http_client.build_request("GET", wda.mjpeg_url)
            upstream_resp = await http_client.send(req, stream=True)
        except (httpx.HTTPError, OSError) as exc:
            await http_client.aclose()
            raise HTTPException(status_code=503, detail=f"WDA MJPEG unavailable: {exc}") from exc

        if upstream_resp.status_code >= 400:
            code = upstream_resp.status_code
            await upstream_resp.aclose()
            await http_client.aclose()
            raise HTTPException(status_code=503, detail=f"WDA MJPEG returned HTTP {code}")

        content_type = upstream_resp.headers.get(
            "content-type", "multipart/x-mixed-replace; boundary=--BoundaryString"
        )
        headers = {"Cache-Control": "no-cache, no-store"}

        if request.method == "HEAD":
            await upstream_resp.aclose()
            await http_client.aclose()
            return Response(status_code=200, media_type=content_type, headers=headers)

        async def _stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream_resp.aiter_bytes(chunk_size=16384):
                    if chunk:
                        yield chunk
            finally:
                await upstream_resp.aclose()
                await http_client.aclose()

        return StreamingResponse(_stream(), media_type=content_type, headers=headers)

    @router.post("/api/devices/{serial}/wda/tap", dependencies=[Depends(require_auth)])
    async def wda_tap(serial: str, body: WdaTapRequest) -> dict[str, Any]:
        clean = _safe_serial(serial)
        wda = _get_client(clean)
        try:
            res = await wda.tap(body.x, body.y)
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if invalidate_cache is not None:
            invalidate_cache(clean)
        return {"serial": clean, **res}

    @router.post("/api/devices/{serial}/wda/swipe", dependencies=[Depends(require_auth)])
    async def wda_swipe(serial: str, body: WdaSwipeRequest) -> dict[str, Any]:
        clean = _safe_serial(serial)
        wda = _get_client(clean)
        try:
            res = await wda.swipe(
                body.from_x, body.from_y, body.to_x, body.to_y, duration=body.duration
            )
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if invalidate_cache is not None:
            invalidate_cache(clean)
        return {"serial": clean, **res}

    @router.post("/api/devices/{serial}/wda/home", dependencies=[Depends(require_auth)])
    async def wda_home(serial: str) -> dict[str, Any]:
        clean = _safe_serial(serial)
        wda = _get_client(clean)
        try:
            res = await wda.home()
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if invalidate_cache is not None:
            invalidate_cache(clean)
        return {"serial": clean, **res}

    @router.post("/api/devices/{serial}/wda/keys", dependencies=[Depends(require_auth)])
    async def wda_keys(serial: str, body: WdaKeysRequest) -> dict[str, Any]:
        clean = _safe_serial(serial)
        wda = _get_client(clean)
        try:
            res = await wda.keys(body.text)
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if invalidate_cache is not None:
            invalidate_cache(clean)
        return {"serial": clean, **res}

    return router
