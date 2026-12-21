"""Base protocols and data structures for DeviceLab Automation plugins."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from PIL import Image


@dataclass
class AutomationContext:
    """Execution context supplied to an automation script on each tick."""

    serial: str
    get_image: Callable[[], Awaitable[Image.Image]]
    tap_norm: Callable[[float, float], Awaitable[dict[str, Any]]]
    prev_state: dict[str, Any] = field(default_factory=dict)
    now: float = field(default_factory=time.time)


@dataclass
class AutomationResult:
    """Result returned by an automation script run."""

    metric_text: str | None = None
    last_action: str | None = None
    state: dict[str, Any] = field(default_factory=dict)
    emit_event: bool = False
    event_type: str | None = None
    event_summary: str | None = None
    event_details: dict[str, Any] | None = None


class BaseAutomation(ABC):
    """Abstract base class for pluggable DeviceLab automation scripts."""

    id: str = ""
    name: str = ""
    description: str = ""
    interval_sec: float = 60.0

    @abstractmethod
    async def run(self, ctx: AutomationContext) -> AutomationResult:
        """Execute one monitoring/automation cycle for a single device."""
