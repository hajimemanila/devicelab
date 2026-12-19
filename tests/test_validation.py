"""Unit tests for shared stdlib-only validation helpers in backend.core.validation."""

from __future__ import annotations

import ast
import math
from pathlib import Path

import pytest

from backend.core.validation import (
    PACKAGE_ID_RE,
    validate_bounded_float,
    validate_optional_str,
)


def test_validation_module_has_no_internal_backend_imports() -> None:
    validation_path = Path(__file__).resolve().parents[1] / "backend" / "core" / "validation.py"
    tree = ast.parse(validation_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("backend")
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert not (node.module or "").startswith("backend")


@pytest.mark.parametrize(
    "valid_id",
    [
        "a",
        "com.example.app",
        "com.example.app_beta-1",
        "A" + "b" * 255,
    ],
)
def test_package_id_re_accepts_valid_identifiers(valid_id: str) -> None:
    assert PACKAGE_ID_RE.fullmatch(valid_id) is not None


@pytest.mark.parametrize(
    "invalid_id",
    [
        "",
        ".com.example.app",
        "-com.example.app",
        "_com.example.app",
        "com.example.app;rm -rf /",
        "com.example app",
        "com.example.app\n",
        "a" * 257,
    ],
)
def test_package_id_re_rejects_invalid_identifiers(invalid_id: str) -> None:
    assert PACKAGE_ID_RE.fullmatch(invalid_id) is None


def test_validate_optional_str_valid_and_whitespace() -> None:
    assert validate_optional_str("query", None) is None
    assert validate_optional_str("query", "") is None
    assert validate_optional_str("query", "   \t\n  ") is None
    assert validate_optional_str("query", "  hello world  ") == "hello world"
    assert validate_optional_str("query", "ok") == "ok"


@pytest.mark.parametrize("bad_value", [123, 1.5, True, False, ["a"], {"a": 1}])
def test_validate_optional_str_rejects_non_string(bad_value: object) -> None:
    with pytest.raises(
        ValueError,
        match=r"^Invalid field_name: .* \(must be a string\)$",
    ) as exc_info:
        validate_optional_str("field_name", bad_value)
    assert str(exc_info.value) == f"Invalid field_name: {bad_value!r} (must be a string)"


def test_validate_bounded_float_accepts_valid_numbers_and_bounds() -> None:
    assert validate_bounded_float("x_pct", 0, minimum=0.0, maximum=100.0) == 0.0
    assert isinstance(validate_bounded_float("x_pct", 0, minimum=0.0, maximum=100.0), float)
    assert validate_bounded_float("x_pct", 100.0, minimum=0.0, maximum=100.0) == 100.0
    assert validate_bounded_float("timeout_s", 0.5, minimum=0.1, maximum=60.0) == 0.5


@pytest.mark.parametrize("bad_type", [True, False, "50.0", None, [50.0], {"v": 50.0}])
def test_validate_bounded_float_rejects_bool_and_non_numeric(bad_type: object) -> None:
    with pytest.raises(ValueError, match=r"must be a finite number between 0\.0 and 100\.0") as exc:
        validate_bounded_float("x_pct", bad_type, minimum=0.0, maximum=100.0)
    assert (
        str(exc.value)
        == f"Invalid x_pct: {bad_type!r} (must be a finite number between 0.0 and 100.0)"
    )


@pytest.mark.parametrize(
    "bad_float",
    [math.nan, math.inf, -math.inf, -0.01, 100.01],
)
def test_validate_bounded_float_rejects_non_finite_and_out_of_range(bad_float: float) -> None:
    with pytest.raises(ValueError, match=r"must be between 0\.0 and 100\.0") as exc:
        validate_bounded_float("x_pct", bad_float, minimum=0.0, maximum=100.0)
    assert str(exc.value) == f"Invalid x_pct: {bad_float!r} (must be between 0.0 and 100.0)"
