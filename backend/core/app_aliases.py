"""Static, platform-scoped curated app alias catalog for DeviceLab."""

from __future__ import annotations

from types import MappingProxyType

_UNSAFE_ALIAS_CHARS = frozenset("\r\n\t;|$`&<>\\\"'")

_IOS_APP_ALIASES: MappingProxyType[str, str] = MappingProxyType(
    {
        "settings": "com.apple.Preferences",
        "preferences": "com.apple.Preferences",
        "app store": "com.apple.AppStore",
        "appstore": "com.apple.AppStore",
        "safari": "com.apple.mobilesafari",
        "chrome": "com.google.chrome.ios",
        "google chrome": "com.google.chrome.ios",
        "camera": "com.apple.camera",
        "messages": "com.apple.MobileSMS",
        "photos": "com.apple.mobileslideshow",
        "calendar": "com.apple.mobilecal",
        "clock": "com.apple.mobiletimer",
        "mail": "com.apple.mobilemail",
        "maps": "com.apple.Maps",
        "notes": "com.apple.mobilenotes",
        "phone": "com.apple.mobilephone",
        "contacts": "com.apple.MobileAddressBook",
        "files": "com.apple.DocumentsApp",
        "weather": "com.apple.weather",
        "calculator": "com.apple.calculator",
        "reminders": "com.apple.reminders",
        "music": "com.apple.Music",
        "health": "com.apple.Health",
        "wallet": "com.apple.Passbook",
        "facetime": "com.apple.facetime",
    }
)

_ANDROID_APP_ALIASES: MappingProxyType[str, str] = MappingProxyType(
    {
        "settings": "com.android.settings",
        "chrome": "com.android.chrome",
        "google chrome": "com.android.chrome",
        "play store": "com.android.vending",
        "playstore": "com.android.vending",
        "google play": "com.android.vending",
        "google play store": "com.android.vending",
        "camera": "com.android.camera2",
        "messages": "com.google.android.apps.messaging",
        "photos": "com.google.android.apps.photos",
        "calendar": "com.google.android.calendar",
        "clock": "com.google.android.deskclock",
        "gmail": "com.google.android.gm",
        "mail": "com.google.android.gm",
        "maps": "com.google.android.apps.maps",
        "google maps": "com.google.android.apps.maps",
        "phone": "com.google.android.dialer",
        "contacts": "com.google.android.contacts",
        "files": "com.google.android.documentsui",
        "calculator": "com.google.android.calculator",
        "youtube": "com.google.android.youtube",
    }
)

_PLATFORM_ALIAS_MAPS: MappingProxyType[str, MappingProxyType[str, str]] = MappingProxyType(
    {
        "ios": _IOS_APP_ALIASES,
        "android": _ANDROID_APP_ALIASES,
    }
)

_ALL_ALIAS_KEYS: frozenset[str] = frozenset(_IOS_APP_ALIASES) | frozenset(_ANDROID_APP_ALIASES)

IOS_KNOWN_SYSTEM_APPS: MappingProxyType[str, str] = MappingProxyType(
    {
        "Settings": "com.apple.Preferences",
        "App Store": "com.apple.AppStore",
        "Safari": "com.apple.mobilesafari",
        "Camera": "com.apple.camera",
        "Messages": "com.apple.MobileSMS",
        "Photos": "com.apple.mobileslideshow",
        "Calendar": "com.apple.mobilecal",
        "Clock": "com.apple.mobiletimer",
        "Mail": "com.apple.mobilemail",
        "Maps": "com.apple.Maps",
        "Notes": "com.apple.mobilenotes",
        "Phone": "com.apple.mobilephone",
        "Files": "com.apple.DocumentsApp",
    }
)

IOS_LIST_APPS_HINT = (
    "iOS does not support listing installed apps. Pass a bundle ID from known_system_apps "
    "or a curated friendly alias (for example 'Settings', 'App Store', or 'Safari') "
    "directly to open_app."
)


def normalize_alias_key(value: object) -> str | None:
    """Normalize a candidate friendly app alias for exact static lookup."""
    if not isinstance(value, str):
        return None
    if any(ch in _UNSAFE_ALIAS_CHARS for ch in value):
        return None
    normalized = " ".join(value.strip().lower().split())
    return normalized or None


def is_known_alias(value: object) -> bool:
    """Return True if `value` exactly matches any curated friendly app alias."""
    key = normalize_alias_key(value)
    return key is not None and key in _ALL_ALIAS_KEYS


def resolve_app_alias(value: object, platform: str) -> str | None:
    """Resolve an exact curated friendly app name for the given target platform."""
    key = normalize_alias_key(value)
    if key is None:
        return None
    platform_map = _PLATFORM_ALIAS_MAPS.get(str(platform or "").strip().lower())
    if platform_map is None:
        return None
    return platform_map.get(key)
