"""Async WebDriverAgent (WDA) HTTP + MJPEG proxy endpoints for iOS Live Touch."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.core.security import validate_serial


class WdaUnavailableError(RuntimeError):
    """Raised when WDA or its MJPEG server is unreachable or returns a fatal error."""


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


def _is_invalid_session(resp: httpx.Response, payload: dict[str, Any] | None) -> bool:
    if resp.status_code == 404:
        return True
    if not payload:
        return False
    if payload.get("status") == 6:
        return True
    value = payload.get("value")
    if isinstance(value, dict):
        err = str(value.get("error") or "").lower()
        if err in {"invalid session id", "no such session"}:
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
        self._session_id: str | None = None
        self._window_size: dict[str, int] | None = None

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

    async def _create_session(self, client: httpx.AsyncClient) -> str:
        try:
            resp = await client.post(
                f"{self.wda_url}/session",
                json={"capabilities": {"alwaysMatch": {}, "firstMatch": [{}]}},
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
    ) -> dict[str, Any]:
        async with self._make_client() as client:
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
                    continue

                if resp.status_code >= 400:
                    raise WdaUnavailableError(
                        f"WDA command failed (HTTP {resp.status_code})"
                    )
                return payload

        raise WdaUnavailableError("WDA session retry exhausted")

    async def get_window_size(self) -> dict[str, int] | None:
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
        async with self._make_client() as client:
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
            "windowSize": window_size,
            "wda": value,
        }

    async def tap(self, x: float, y: float) -> dict[str, Any]:
        px, py = await self.resolve_coords(x, y)
        await self._request_with_session(
            "POST",
            "/session/{sid}/wda/tap",
            json_body={"x": px, "y": py},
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
            "/session/{sid}/wda/dragfromtoforduration",
            json_body={
                "fromX": fx,
                "fromY": fy,
                "toX": tx,
                "toY": ty,
                "duration": duration,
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

    async def home(self) -> dict[str, Any]:
        async with self._make_client() as client:
            try:
                resp = await client.post(f"{self.wda_url}/wda/homescreen", json={})
            except (httpx.HTTPError, OSError) as exc:
                raise WdaUnavailableError(f"WDA homescreen request failed: {exc}") from exc
        if resp.status_code >= 400:
            raise WdaUnavailableError(f"WDA homescreen returned HTTP {resp.status_code}")
        return {"status": "ok", "action": "home"}

    async def keys(self, text: str) -> dict[str, Any]:
        await self._request_with_session(
            "POST",
            "/session/{sid}/wda/keys",
            json_body={"value": list(text)},
        )
        return {"status": "ok", "length": len(text)}


def _safe_serial(serial: str) -> str:
    try:
        return validate_serial(serial)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def create_wda_router(
    *,
    require_auth: Callable[..., Any],
    client: WdaProxyClient | None = None,
    invalidate_cache: Callable[[str], None] | None = None,
) -> APIRouter:
    """Create FastAPI router for WebDriverAgent iOS Live Touch proxy endpoints."""
    wda = client or WdaProxyClient()
    router = APIRouter()

    @router.get("/api/devices/{serial}/wda/status")
    async def wda_status(serial: str) -> dict[str, Any]:
        clean = _safe_serial(serial)
        try:
            status = await wda.get_status()
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"serial": clean, **status}

    @router.api_route("/api/devices/{serial}/wda/mjpeg", methods=["GET", "HEAD"])
    async def wda_mjpeg(serial: str, request: Request) -> Response:
        _safe_serial(serial)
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
        try:
            res = await wda.keys(body.text)
        except WdaUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if invalidate_cache is not None:
            invalidate_cache(clean)
        return {"serial": clean, **res}

    return router
