"""Unit and collection-invariant tests for Playwright UI pytest markers."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from tests.conftest import validate_ui_markers

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class _FakeItem:
    nodeid: str
    markers: set[str] = field(default_factory=set)
    fixturenames: tuple[str, ...] = ()

    def get_closest_marker(self, name: str) -> object | None:
        return object() if name in self.markers else None


def test_validate_ui_markers_accepts_valid_combinations() -> None:
    items = [
        _FakeItem("tests/test_unit.py::test_plain"),
        _FakeItem(
            "tests/test_core.py::test_core_ui",
            markers={"ui", "ui_core"},
            fixturenames=("live_server_url", "browser_page"),
        ),
        _FakeItem(
            "tests/test_qa.py::test_qa_ui",
            markers={"ui", "ui_qa"},
            fixturenames=("live_server_url", "browser_page"),
        ),
        _FakeItem(
            "tests/test_manual_pw.py::test_manual_playwright",
            markers={"ui", "ui_core"},
            fixturenames=("live_server_url",),
        ),
    ]
    assert validate_ui_markers(items) == []


def test_validate_ui_markers_rejects_ui_without_shard() -> None:
    items = [
        _FakeItem(
            "tests/test_bad.py::test_ui_only",
            markers={"ui"},
            fixturenames=("browser_page",),
        )
    ]
    violations = validate_ui_markers(items)
    assert len(violations) == 1
    assert "test_ui_only" in violations[0]
    assert "ui_core" in violations[0] and "ui_qa" in violations[0]


def test_validate_ui_markers_rejects_both_ui_core_and_ui_qa() -> None:
    items = [
        _FakeItem(
            "tests/test_bad.py::test_overlap",
            markers={"ui", "ui_core", "ui_qa"},
            fixturenames=("browser_page",),
        )
    ]
    violations = validate_ui_markers(items)
    assert len(violations) == 1
    assert "test_overlap" in violations[0]
    assert "disjoint" in violations[0]


def test_validate_ui_markers_rejects_shard_without_ui() -> None:
    items = [
        _FakeItem("tests/test_bad.py::test_core_only", markers={"ui_core"}),
        _FakeItem("tests/test_bad.py::test_qa_only", markers={"ui_qa"}),
    ]
    violations = validate_ui_markers(items)
    assert len(violations) == 2
    assert any("test_core_only" in v and "'ui'" in v for v in violations)
    assert any("test_qa_only" in v and "'ui'" in v for v in violations)


def test_validate_ui_markers_rejects_browser_page_without_ui() -> None:
    items = [
        _FakeItem(
            "tests/test_bad.py::test_unmarked_browser",
            markers=set(),
            fixturenames=("live_server_url", "browser_page"),
        )
    ]
    violations = validate_ui_markers(items)
    assert len(violations) == 1
    assert "test_unmarked_browser" in violations[0]
    assert "browser_page" in violations[0]


def _collect_nodeids(*extra_args: str) -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *extra_args, "tests"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"pytest --collect-only failed ({extra_args}):\nSTDOUT:\n{proc.stdout}\n"
        f"STDERR:\n{proc.stderr}"
    )
    return [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().startswith("tests/") and "::" in line
    ]


def test_full_test_suite_satisfies_ui_marker_invariant() -> None:
    """Collecting all tests/ passes validate_ui_markers with disjoint, complete UI shards."""
    all_ui = set(_collect_nodeids("-m", "ui"))
    ui_core = set(_collect_nodeids("-m", "ui_core"))
    ui_qa = set(_collect_nodeids("-m", "ui_qa"))

    assert ui_core, "Expected at least one ui_core test"
    assert ui_qa, "Expected at least one ui_qa test"
    assert ui_core.isdisjoint(ui_qa), (
        f"ui_core and ui_qa must be disjoint, overlap: {sorted(ui_core & ui_qa)}"
    )
    assert ui_core | ui_qa == all_ui, (
        f"ui_core | ui_qa must equal ui; missing={sorted(all_ui - (ui_core | ui_qa))}, "
        f"extra={sorted((ui_core | ui_qa) - all_ui)}"
    )
