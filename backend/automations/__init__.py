"""Automation plugin framework for DeviceLab."""

from backend.automations.base import AutomationContext, AutomationResult, BaseAutomation
from backend.automations.registry import load_automations
from backend.automations.runner import AutomationRunner

__all__ = [
    "AutomationContext",
    "AutomationResult",
    "AutomationRunner",
    "BaseAutomation",
    "load_automations",
]
