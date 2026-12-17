"""Explicitly loaded DeviceLab functional modules (Phase 4+ extensions)."""

from backend.modules.notifications import (
    MAX_NOTIFICATIONS_LIMIT,
    MAX_REGEX_LENGTH,
    compile_notification_regex,
    extract_otp_codes,
    triage_notifications,
)

__all__ = [
    "MAX_NOTIFICATIONS_LIMIT",
    "MAX_REGEX_LENGTH",
    "compile_notification_regex",
    "extract_otp_codes",
    "triage_notifications",
]
