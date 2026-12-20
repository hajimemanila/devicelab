"""Dynamic discovery and loading of Automation plugins from scripts/."""

from __future__ import annotations

import importlib.util
import inspect
import logging
from pathlib import Path

from backend.automations.base import BaseAutomation

logger = logging.getLogger(__name__)

DEFAULT_SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"


def load_automations(scripts_dir: Path | None = None) -> list[BaseAutomation]:
    """Discover and instantiate all BaseAutomation subclasses in scripts/*.py."""
    target_dir = scripts_dir or DEFAULT_SCRIPTS_DIR
    if not target_dir.is_dir():
        return []

    loaded: list[BaseAutomation] = []
    seen_ids: set[str] = set()

    for py_path in sorted(target_dir.glob("*.py")):
        if py_path.name.startswith("_"):
            continue
        module_name = f"backend.automations.scripts._dyn_{py_path.stem}"
        try:
            spec = importlib.util.spec_from_file_location(module_name, py_path)
            if spec is None or spec.loader is None:
                logger.warning("Skipping automation script with invalid spec: %s", py_path)
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            logger.exception("Failed to load automation script %s: %s", py_path.name, exc)
            continue

        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                not issubclass(obj, BaseAutomation)
                or obj is BaseAutomation
                or inspect.isabstract(obj)
            ):
                continue
            try:
                instance = obj()
            except Exception as exc:
                logger.exception("Failed to instantiate automation %s: %s", obj.__name__, exc)
                continue
            script_id = str(getattr(instance, "id", "") or "").strip()
            if not script_id:
                logger.warning("Skipping automation %s without id", obj.__name__)
                continue
            if script_id in seen_ids:
                logger.warning("Duplicate automation id '%s' in %s; skipping", script_id, py_path)
                continue
            seen_ids.add(script_id)
            loaded.append(instance)

    return loaded
