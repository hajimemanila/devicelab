"""Input validation, environment permission gates, and Bearer token authentication."""

from __future__ import annotations

import hmac
import os
import re
import secrets
from urllib.parse import urlparse

_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_SAFE_TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_KEYCODE_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_XPATH_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")

MAX_SERIALS_PER_REQUEST = 64
MAX_BATCH_STEPS = 50
MAX_BATCH_WAIT_SEC = 30.0
MAX_XPATH_LENGTH = 256
MAX_XPATH_STEPS = 16
MAX_XPATH_DESCENDANTS = 2


def validate_xpath(xpath: str | None) -> str | None:
    """Validate and bound a relative ElementTree XPath expression."""
    if xpath is None:
        return None
    if not isinstance(xpath, str):
        raise ValueError(f"Invalid XPath expression: {xpath!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in xpath):
        raise ValueError("Invalid XPath expression: control characters are not allowed")
    if len(xpath) > MAX_XPATH_LENGTH:
        raise ValueError(
            f"Invalid XPath expression: length exceeds maximum of {MAX_XPATH_LENGTH}"
        )
    cleaned = xpath.strip()
    if not cleaned:
        return None
    if cleaned.startswith("/"):
        raise ValueError("Invalid XPath expression: leading '/' is not allowed")

    structural = _XPATH_QUOTED_RE.sub("", cleaned)
    if ".." in structural:
        raise ValueError("Invalid XPath expression: parent traversal ('..') is not allowed")
    if structural.count("//") > MAX_XPATH_DESCENDANTS:
        raise ValueError(
            "Invalid XPath expression: too many descendant ('//') operators "
            f"(maximum {MAX_XPATH_DESCENDANTS})"
        )
    steps = [step for step in structural.split("/") if step]
    if len(steps) > MAX_XPATH_STEPS:
        raise ValueError(
            f"Invalid XPath expression: path exceeds maximum of {MAX_XPATH_STEPS} steps"
        )
    return cleaned


def validate_keycode(keycode: str | int) -> str:
    """Validate an Android keycode name or numeric code."""
    s = str(keycode).strip()
    if not _KEYCODE_RE.fullmatch(s):
        raise ValueError(f"Invalid keycode: {keycode!r}")
    return s


def validate_serial(serial: str) -> str:
    """Validate a device serial to prevent shell injection and path traversal."""
    if not isinstance(serial, str) or not _SERIAL_RE.fullmatch(serial) or ".." in serial:
        raise ValueError(f"Invalid device serial: {serial!r}")
    return serial


def validate_serials(
    serials: list[str], *, max_length: int = MAX_SERIALS_PER_REQUEST
) -> list[str]:
    """Bound raw serial list length, validate each serial, and deduplicate preserving order."""
    if len(serials) > max_length:
        raise ValueError(
            f"Too many serials: {len(serials)} exceeds maximum of {max_length}"
        )
    return list(dict.fromkeys(validate_serial(s) for s in serials))


def validate_safe_filename(name: str) -> str:
    """Validate a single filename or bundle ID with no path traversal."""
    if not isinstance(name, str) or not _SAFE_TOKEN_ID_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"Invalid identifier or filename: {name!r}")
    return name


_DEEP_LINK_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]{0,31}$")
_FORBIDDEN_DEEP_LINK_SCHEMES: frozenset[str] = frozenset(
    {"javascript", "vbscript", "data", "file", "blob", "about", "content", "intent"}
)
_DEEP_LINK_FORBIDDEN_CHARS: frozenset[str] = frozenset(";&|`$()<>\\\"'")
MAX_DEEP_LINK_LENGTH = 2048


def validate_url(url: str) -> str:
    """Validate an HTTP/HTTPS URL with non-empty host and no control characters."""
    if not isinstance(url, str) or not url or any(ord(ch) < 32 for ch in url):
        raise ValueError(f"Invalid URL: {url!r}")
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Only http/https URLs with a host are allowed: {url!r}")
    return url.strip()


def validate_deep_link(uri: str) -> str:
    """Validate an http(s) or custom-scheme deep link URI without shell metacharacters."""
    if not isinstance(uri, str):
        raise ValueError(f"Invalid deep link URI: {uri!r}")
    cleaned = uri.strip()
    if not cleaned:
        raise ValueError("Invalid deep link URI: must not be empty")
    if len(cleaned) > MAX_DEEP_LINK_LENGTH:
        raise ValueError(
            f"Invalid deep link URI: length exceeds maximum of {MAX_DEEP_LINK_LENGTH}"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("Invalid deep link URI: control or whitespace characters are not allowed")
    if any(ch in _DEEP_LINK_FORBIDDEN_CHARS for ch in cleaned):
        raise ValueError("Invalid deep link URI: forbidden shell metacharacter detected")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme
    if not scheme or not _DEEP_LINK_SCHEME_RE.fullmatch(scheme):
        raise ValueError(f"Invalid deep link URI scheme: {scheme!r}")
    scheme_lower = scheme.lower()
    if scheme_lower in _FORBIDDEN_DEEP_LINK_SCHEMES:
        raise ValueError(f"Forbidden deep link URI scheme: {scheme!r}")
    if scheme_lower in {"http", "https"}:
        if not parsed.netloc:
            raise ValueError(f"Deep link {scheme} URI requires a host: {cleaned!r}")
    elif not parsed.netloc and not parsed.path:
        raise ValueError(f"Custom-scheme deep link URI requires netloc or path: {cleaned!r}")
    return cleaned


def allow_write() -> bool:
    """Return True when destructive/physical hardware write operations are enabled."""
    return os.environ.get("DEVICELAB_ALLOW_WRITE", "0") == "1"


def allow_shell() -> bool:
    """Return True when shell execution tools are explicitly enabled."""
    return os.environ.get("DEVICELAB_ALLOW_SHELL", "0") == "1"


def generate_api_token() -> str:
    """Return configured DEVICELAB_API_TOKEN or generate a startup random Bearer token."""
    configured = os.environ.get("DEVICELAB_API_TOKEN", "").strip()
    if configured:
        return configured
    return secrets.token_urlsafe(32)


def verify_bearer_token(header: str | None, expected: str) -> bool:
    """Verify an HTTP Authorization Bearer header using constant-time comparison."""
    if not header or not expected:
        return False
    prefix = "Bearer "
    if not header.startswith(prefix):
        return False
    provided = header[len(prefix) :].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)
