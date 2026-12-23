"""Unit tests for resolve_pymobiledevice3_bin() venv/PATH/Homebrew resolution."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from backend.core.drivers import ios_webkit


def _make_exec(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_resolve_pymobiledevice3_prefers_unwrapped_venv_sibling(
    tmp_path: Path, monkeypatch
) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_py = venv_bin / "python"
    real_bin = tmp_path / "cellar" / "bin"
    real_py = real_bin / "python3.12"
    _make_exec(real_py)
    venv_bin.mkdir(parents=True, exist_ok=True)
    os.symlink(real_py, venv_py)
    venv_pmd = venv_bin / "pymobiledevice3"
    _make_exec(venv_pmd)

    monkeypatch.setattr(sys, "executable", str(venv_py))
    monkeypatch.setattr(ios_webkit.shutil, "which", lambda _name: None)

    assert ios_webkit.resolve_pymobiledevice3_bin() == str(venv_pmd)


def test_resolve_pymobiledevice3_falls_back_to_path_then_default(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing" / "python"))
    monkeypatch.setattr(ios_webkit.shutil, "which", lambda _name: "/custom/bin/pymobiledevice3")
    assert ios_webkit.resolve_pymobiledevice3_bin() == "/custom/bin/pymobiledevice3"

    monkeypatch.setattr(ios_webkit.shutil, "which", lambda _name: None)
    monkeypatch.setattr(ios_webkit.os.path, "isfile", lambda _p: False)
    assert ios_webkit.resolve_pymobiledevice3_bin() == "pymobiledevice3"
