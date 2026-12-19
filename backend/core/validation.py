"""Shared input validation helpers with standard-library-only dependencies."""

from __future__ import annotations

import math
import re
from typing import Any

PACKAGE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")

__all__ = [
    "PACKAGE_ID_RE",
    "validate_bounded_float",
    "validate_optional_str",
]


def validate_optional_str(name: str, value: Any) -> str | None:
    """Validate an optional string input, stripping whitespace and normalizing blanks to None."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid {name}: {value!r} (must be a string)")
    cleaned = value.strip()
    return cleaned or None


def validate_bounded_float(
    name: str, value: Any, *, minimum: float, maximum: float
) -> float:
    """Validate a finite numeric input (rejecting booleans) within [minimum, maximum]."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(
            f"Invalid {name}: {value!r} (must be a finite number between {minimum} and {maximum})"
        )
    val = float(value)
    if not math.isfinite(val) or val < minimum or val > maximum:
        raise ValueError(
            f"Invalid {name}: {value!r} (must be between {minimum} and {maximum})"
        )
    return val
