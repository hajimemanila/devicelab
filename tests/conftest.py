"""Shared pytest fixtures and test harness helpers for DeviceLab tests."""

from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    suppress,
)
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import uvicorn

DEFAULT_API_TEST_TOKEN = "test-api-token"
BrowserPageFactory = Callable[..., AbstractContextManager[Any]]


class MockApiClient(NamedTuple):
    """Container for a test FastAPI app, TestClient, Bearer token, and auth headers."""

    app: Any
    client: Any
    token: str
    auth_headers: dict[str, str]


ApiClientFactory = Callable[..., MockApiClient]


class AsyncApiClient(NamedTuple):
    """Container for a test FastAPI app, async ASGI client, Bearer token, and auth headers."""

    app: Any
    client: Any
    token: str
    auth_headers: dict[str, str]


AsyncApiClientFactory = Callable[..., AbstractAsyncContextManager[AsyncApiClient]]


def bearer_headers(token: str) -> dict[str, str]:
    """Return an Authorization Bearer header dict for API tests."""
    return {"Authorization": f"Bearer {token}"}


def find_free_port(*, min_port: int | None = None) -> int:
    """Find an available ephemeral TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    if min_port is not None:
        assert port >= min_port, f"Expected ephemeral port >= {min_port}, got {port}"
    return port


@contextmanager
def run_uvicorn_server(
    app: Any,
    *,
    port: int | None = None,
    env_overrides: Mapping[str, str | None] | None = None,
    startup_timeout: float = 10.0,
    shutdown_timeout: float = 5.0,
) -> Iterator[str]:
    """Run an ASGI app in a background Uvicorn thread with safe startup and shutdown."""
    previous_env: dict[str, str | None] = {}
    if env_overrides:
        for key, value in env_overrides.items():
            previous_env[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    bound_port = port if port is not None else find_free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=bound_port,
        log_level="error",
        loop="asyncio",
        http="h11",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + startup_timeout
        while not server.started:
            if time.monotonic() > deadline:
                server.should_exit = True
                thread.join(timeout=2.0)
                if thread.is_alive():
                    server.force_exit = True
                    thread.join(timeout=1.0)
                raise RuntimeError("Timed out waiting for DeviceLab test server to start")
            time.sleep(0.05)

        yield f"http://127.0.0.1:{bound_port}"
    finally:
        server.should_exit = True
        thread.join(timeout=shutdown_timeout)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=2.0)
        for key, prev_value in previous_env.items():
            if prev_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev_value


@asynccontextmanager
async def run_asgi_server(
    app: Any,
    port: int | None = None,
    *,
    log_level: str = "error",
    startup_timeout: float = 10.0,
    shutdown_timeout: float = 5.0,
) -> AsyncIterator[str]:
    """Run an ASGI app on the current asyncio loop with startup and force_exit guards."""
    bound_port = port if port is not None else find_free_port(min_port=8801)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=bound_port,
        log_level=log_level,
        loop="asyncio",
        http="h11",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        deadline = time.monotonic() + startup_timeout
        while not server.started:
            if task.done():
                await task
            if time.monotonic() > deadline:
                server.should_exit = True
                raise RuntimeError("Timed out waiting for DeviceLab ASGI server to start")
            await asyncio.sleep(0.02)
        yield f"http://127.0.0.1:{bound_port}"
    finally:
        server.should_exit = True
        if not task.done():
            try:
                await asyncio.wait_for(task, timeout=shutdown_timeout)
            except TimeoutError:
                server.force_exit = True
                await asyncio.wait_for(task, timeout=2.0)


_STANDALONE_INIT_SCRIPT = """
(() => {
  const standaloneRe = /\\(\\s*display-mode\\s*:\\s*standalone\\s*\\)/i;
  const origMatchMedia = window.matchMedia ? window.matchMedia.bind(window) : null;
  window.matchMedia = (query) => {
    const q = String(query);
    if (standaloneRe.test(q)) {
      return {
        matches: true,
        media: q,
        onchange: null,
        addListener() {},
        removeListener() {},
        addEventListener() {},
        removeEventListener() {},
        dispatchEvent() { return false; },
      };
    }
    if (origMatchMedia) {
      return origMatchMedia(q);
    }
    return {
      matches: false,
      media: q,
      onchange: null,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
      dispatchEvent() { return false; },
    };
  };
  try {
    Object.defineProperty(window.navigator, 'standalone', {
      get: () => true,
      configurable: true,
    });
  } catch (_err) {
    // Ignore if navigator.standalone cannot be redefined
  }
})();
"""


@contextmanager
def open_browser_page(
    width: int = 1280,
    height: int = 800,
    *,
    has_touch: bool = False,
    is_mobile: bool = False,
    standalone: bool = False,
    safe_area_insets: Mapping[str, int] | None = None,
) -> Iterator[Any]:
    """Lazily launch headless Chromium, open a page, and close page before browser."""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = None
        cdp_session = None
        try:
            page = browser.new_page(
                viewport={"width": width, "height": height},
                has_touch=has_touch,
                is_mobile=is_mobile,
            )
            if standalone:
                page.add_init_script(_STANDALONE_INIT_SCRIPT)
            if safe_area_insets is not None:
                try:
                    cdp_session = page.context.new_cdp_session(page)
                    cdp_session.send(
                        "Emulation.setSafeAreaInsetsOverride",
                        {
                            "insets": {
                                "top": int(safe_area_insets.get("top", 0)),
                                "right": int(safe_area_insets.get("right", 0)),
                                "bottom": int(safe_area_insets.get("bottom", 0)),
                                "left": int(safe_area_insets.get("left", 0)),
                            }
                        },
                    )
                except Exception:
                    if cdp_session is not None:
                        with suppress(Exception):
                            cdp_session.detach()
                        cdp_session = None
            yield page
        finally:
            if cdp_session is not None:
                with suppress(Exception):
                    cdp_session.detach()
            if page is not None:
                page.close()
            browser.close()


@pytest.fixture(scope="module")
def live_server_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Start a module-scoped FastAPI mock server on an ephemeral 127.0.0.1 port."""
    from backend.api_server import create_app

    audit_dir: Path = tmp_path_factory.mktemp("live_server_audits")
    app = create_app(driver_mode="mock", output_dir=audit_dir)
    with run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as url:
        yield url


@pytest.fixture()
def fresh_server_url(tmp_path: Path) -> Iterator[str]:
    """Start a function-scoped FastAPI mock server on an ephemeral 127.0.0.1 port."""
    from backend.api_server import create_app

    app = create_app(driver_mode="mock", output_dir=tmp_path)
    with run_uvicorn_server(app, env_overrides={"DEVICELAB_DRIVER": "mock"}) as url:
        yield url


@pytest.fixture()
def make_api_client(tmp_path: Path) -> Iterator[ApiClientFactory]:
    """Return a factory creating isolated FastAPI apps and TestClients with automatic teardown."""
    from fastapi.testclient import TestClient

    from backend.api_server import create_app

    created_clients: list[Any] = []

    def _factory(
        *,
        driver_mode: str = "mock",
        api_token: str | None = DEFAULT_API_TEST_TOKEN,
        output_dir: Path | str | None = None,
        raise_server_exceptions: bool = True,
        **app_kwargs: Any,
    ) -> MockApiClient:
        resolved_output_dir = tmp_path if output_dir is None else output_dir
        app = create_app(
            driver_mode=driver_mode,
            api_token=api_token,
            output_dir=resolved_output_dir,
            **app_kwargs,
        )
        client = TestClient(app, raise_server_exceptions=raise_server_exceptions)
        created_clients.append(client)
        resolved_token = str(app.state.api_token)
        return MockApiClient(
            app=app,
            client=client,
            token=resolved_token,
            auth_headers=bearer_headers(resolved_token),
        )

    try:
        yield _factory
    finally:
        for client in reversed(created_clients):
            client.close()


@pytest.fixture()
def api_client(make_api_client: ApiClientFactory) -> MockApiClient:
    """Create a standard mock FastAPI app and TestClient with Bearer auth helpers."""
    return make_api_client()


@pytest.fixture()
def make_async_api_client(tmp_path: Path) -> AsyncApiClientFactory:
    """Return an async context manager factory for isolated FastAPI apps and ASGI clients."""

    @asynccontextmanager
    async def _factory(
        *,
        driver_mode: str = "mock",
        api_token: str | None = DEFAULT_API_TEST_TOKEN,
        output_dir: Path | str | None = None,
        base_url: str = "http://test",
        **app_kwargs: Any,
    ) -> AsyncIterator[AsyncApiClient]:
        import httpx

        from backend.api_server import create_app

        resolved_output_dir = tmp_path if output_dir is None else output_dir
        app = create_app(
            driver_mode=driver_mode,
            api_token=api_token,
            output_dir=resolved_output_dir,
            **app_kwargs,
        )
        resolved_token = str(app.state.api_token)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
            yield AsyncApiClient(
                app=app,
                client=client,
                token=resolved_token,
                auth_headers=bearer_headers(resolved_token),
            )

    return _factory


@pytest.fixture()
def browser_page() -> BrowserPageFactory:
    """Return the shared lazy-imported Playwright page context manager factory."""
    return open_browser_page


def validate_ui_markers(items: Iterable[Any]) -> list[str]:
    """Validate that Playwright UI tests carry 'ui' plus exactly one of 'ui_core' or 'ui_qa'."""
    violations: list[str] = []
    for item in items:
        has_ui = item.get_closest_marker("ui") is not None
        has_ui_core = item.get_closest_marker("ui_core") is not None
        has_ui_qa = item.get_closest_marker("ui_qa") is not None
        fixturenames = getattr(item, "fixturenames", ())
        uses_browser_page = "browser_page" in fixturenames

        if has_ui and not (has_ui_core or has_ui_qa):
            violations.append(
                f"{item.nodeid}: marked with 'ui' but missing shard marker ('ui_core' or 'ui_qa')"
            )
        if has_ui_core and has_ui_qa:
            violations.append(
                f"{item.nodeid}: marked with both 'ui_core' and 'ui_qa' "
                "(shard markers must be disjoint)"
            )
        if (has_ui_core or has_ui_qa) and not has_ui:
            violations.append(
                f"{item.nodeid}: marked with 'ui_core'/'ui_qa' without required 'ui' marker"
            )
        if uses_browser_page and not has_ui:
            violations.append(
                f"{item.nodeid}: uses 'browser_page' fixture without required 'ui' marker"
            )
    return violations


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Fail pytest collection immediately if any UI marker invariant is violated."""
    del config
    violations = validate_ui_markers(items)
    if violations:
        details = "\n  - ".join(violations)
        raise pytest.UsageError(
            "UI marker invariant violations detected. Every Playwright UI test must carry "
            "@pytest.mark.ui and exactly one of @pytest.mark.ui_core or @pytest.mark.ui_qa:\n"
            f"  - {details}"
        )
