"""Unit tests for uvicorn polling access log filtering and timestamped API logging."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
import uvicorn.logging

from backend.api_server import (
    _API_HANDLER_ATTR,
    PollingAccessLogFilter,
    configure_api_logging,
    create_app,
)

TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ")


def _make_access_record(
    method: str,
    full_path: str,
    status_code: object,
    *,
    client_addr: str = "127.0.0.1:54321",
    http_version: str = "1.1",
) -> logging.LogRecord:
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(client_addr, method, full_path, http_version, status_code),
        exc_info=None,
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/automations",
        "/api/automations?limit=20",
        "/api/automations/events",
        "/api/automations/events?since_seq=10",
        "/api/devices",
        "/api/devices?refresh=1",
        "/api/jobs",
        "/api/health",
        "/api/action-history",
        "/api/action-history?since_seq=0&limit=50",
        "/api/dogfood/status",
        "/api/devices/mock-android-01/screenshot",
        "/api/devices/mock-android-01/screenshot?w=400&q=70",
        "/api/devices/mock-ios-01/inspect",
        "/api/devices/mock-ios-01/wda/status",
    ],
)
@pytest.mark.parametrize("status_code", [200, 304])
def test_polling_filter_suppresses_2xx_and_3xx_polling_gets(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    status_code: int,
) -> None:
    monkeypatch.delenv("DEVICELAB_ACCESS_LOG_POLLING", raising=False)
    log_filter = PollingAccessLogFilter()
    record = _make_access_record("GET", path, status_code)
    assert log_filter.filter(record) is False


@pytest.mark.parametrize(
    "path",
    [
        "/api/devices",
        "/api/health",
        "/api/automations/events?since_seq=5",
        "/api/devices/mock-android-01/screenshot?w=360",
        "/api/devices/mock-ios-01/wda/status",
    ],
)
@pytest.mark.parametrize("status_code", [404, 500])
def test_polling_filter_allows_4xx_and_5xx_polling_gets(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    status_code: int,
) -> None:
    monkeypatch.delenv("DEVICELAB_ACCESS_LOG_POLLING", raising=False)
    log_filter = PollingAccessLogFilter()
    record = _make_access_record("GET", path, status_code)
    assert log_filter.filter(record) is True


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("status_code", [200, 401])
@pytest.mark.parametrize(
    "path",
    [
        "/api/automations",
        "/api/devices/mock-android-01/touch",
        "/api/automations/events",
    ],
)
def test_polling_filter_allows_mutating_methods(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    status_code: int,
    path: str,
) -> None:
    monkeypatch.delenv("DEVICELAB_ACCESS_LOG_POLLING", raising=False)
    log_filter = PollingAccessLogFilter()
    record = _make_access_record(method, path, status_code)
    assert log_filter.filter(record) is True


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/manifest.webmanifest",
        "/api/audit-bundles",
        "/api/devices/mock-android-01/ui-tree",
        "/api/devices/mock-android-01/notifications",
        "/api/devices/mock-android-01/screenshot/extra",
        "/api/dogfood/bundles/b1/bundle-json",
    ],
)
def test_polling_filter_allows_non_polling_get_routes(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    monkeypatch.delenv("DEVICELAB_ACCESS_LOG_POLLING", raising=False)
    log_filter = PollingAccessLogFilter()
    record = _make_access_record("GET", path, 200)
    assert log_filter.filter(record) is True


@pytest.mark.parametrize("env_value", ["1", "true", "TRUE", "yes", "on"])
def test_polling_filter_opt_out_env_var(
    monkeypatch: pytest.MonkeyPatch,
    env_value: str,
) -> None:
    monkeypatch.setenv("DEVICELAB_ACCESS_LOG_POLLING", env_value)
    log_filter = PollingAccessLogFilter()
    assert log_filter.filter(_make_access_record("GET", "/api/devices", 200)) is True
    assert (
        log_filter.filter(_make_access_record("GET", "/api/devices/mock-01/screenshot", 304))
        is True
    )


@pytest.mark.parametrize(
    "bad_args",
    [
        None,
        ("only-one",),
        ("127.0.0.1", "GET", "/api/devices", "1.1"),
        {"method": "GET"},
        ("127.0.0.1", "GET", "/api/devices", "1.1", "not-an-int"),
        ("127.0.0.1", "GET", "/api/devices", "1.1", True),
        ("127.0.0.1", 123, "/api/devices", "1.1", 200),
        ("127.0.0.1", "GET", 123, "1.1", 200),
    ],
)
def test_polling_filter_handles_malformed_record_args_safely(
    monkeypatch: pytest.MonkeyPatch,
    bad_args: object,
) -> None:
    monkeypatch.delenv("DEVICELAB_ACCESS_LOG_POLLING", raising=False)
    log_filter = PollingAccessLogFilter()
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="unexpected access record",
        args=(),
        exc_info=None,
    )
    record.args = bad_args  # type: ignore[assignment]
    assert log_filter.filter(record) is True


def test_configure_api_logging_is_idempotent_and_adds_timestamps(tmp_path: Path) -> None:
    uvicorn_logger = logging.getLogger("uvicorn")
    access_logger = logging.getLogger("uvicorn.access")
    error_logger = logging.getLogger("uvicorn.error")
    api_logger = logging.getLogger("devicelab.api")

    # Attach fresh uvicorn-style handlers to verify formatter updates and idempotency.
    default_handler = logging.StreamHandler()
    default_handler.setFormatter(
        uvicorn.logging.DefaultFormatter(fmt="%(levelprefix)s %(message)s", use_colors=False)
    )
    access_handler = logging.StreamHandler()
    access_handler.setFormatter(
        uvicorn.logging.AccessFormatter(
            fmt='%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
            use_colors=False,
        )
    )
    error_handler = logging.StreamHandler()
    error_handler.setFormatter(
        uvicorn.logging.DefaultFormatter(fmt="%(levelprefix)s %(message)s", use_colors=False)
    )

    uvicorn_logger.addHandler(default_handler)
    access_logger.addHandler(access_handler)
    error_logger.addHandler(error_handler)
    try:
        create_app(driver_mode="mock", output_dir=tmp_path)
        create_app(driver_mode="mock", output_dir=tmp_path)
        configure_api_logging()

        polling_filters = [
            f for f in access_logger.filters if isinstance(f, PollingAccessLogFilter)
        ]
        assert len(polling_filters) == 1

        tagged_api_handlers = [
            h for h in api_logger.handlers if getattr(h, _API_HANDLER_ATTR, False)
        ]
        assert len(tagged_api_handlers) == 1
        assert api_logger.propagate is True
        assert api_logger.level <= logging.INFO

        for handler in (default_handler, access_handler, error_handler):
            assert handler.formatter is not None
            fmt = handler.formatter._fmt or ""
            assert fmt.count("%(asctime)s") == 1
            assert handler.formatter.datefmt == "%Y-%m-%d %H:%M:%S"

        access_output = access_handler.formatter.format(
            _make_access_record("POST", "/api/devices/mock-01/touch", 200)
        )
        assert TIMESTAMP_RE.match(access_output), access_output
        assert 'POST /api/devices/mock-01/touch HTTP/1.1" 200 OK' in access_output

        error_record = logging.LogRecord(
            name="uvicorn.error",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Application startup complete.",
            args=(),
            exc_info=None,
        )
        error_output = error_handler.formatter.format(error_record)
        assert TIMESTAMP_RE.match(error_output), error_output
        assert "Application startup complete." in error_output

        api_record = logging.LogRecord(
            name="devicelab.api",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="DeviceLab API ready (driver=%s, token=%s)",
            args=("mock", "ephemeral"),
            exc_info=None,
        )
        assert tagged_api_handlers[0].formatter is not None
        api_output = tagged_api_handlers[0].formatter.format(api_record)
        assert TIMESTAMP_RE.match(api_output), api_output
        assert "DeviceLab API ready (driver=mock, token=ephemeral)" in api_output
    finally:
        uvicorn_logger.removeHandler(default_handler)
        access_logger.removeHandler(access_handler)
        error_logger.removeHandler(error_handler)
