"""Persistent JSON store and validation helpers for wireless ADB targets."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_WIFI_STORE_PATH = Path.home() / ".devicelab" / "wifi_targets.json"
_WIFI_HOST_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_WIFI_TARGET_RE = re.compile(r"\A([A-Za-z0-9][A-Za-z0-9._-]*):(\d{1,5})\Z")
_TAILSCALE_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
_IP_ADDR_LINE_RE = re.compile(r"^\s*\d+:\s+([^\s:]+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)(?:/\d+)?\b")


def resolve_wifi_store_path(path: Path | str | None = None) -> Path:
    """Resolve the persistent Wi-Fi target store JSON path."""
    if path is not None:
        return Path(path)
    env_path = os.environ.get("DEVICELAB_WIFI_STORE_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_WIFI_STORE_PATH


def validate_wifi_host(host: str) -> str:
    """Validate a Wi-Fi ADB hostname or IPv4 address (no leading hyphen)."""
    if not isinstance(host, str):
        raise ValueError(f"Invalid Wi-Fi host: {host!r}")
    candidate = host.strip()
    if not candidate or not _WIFI_HOST_RE.fullmatch(candidate):
        raise ValueError(f"Invalid Wi-Fi host: {host!r}")
    return candidate


def validate_wifi_target(target: str) -> str:
    """Validate a `host:port` wireless ADB target string."""
    if not isinstance(target, str):
        raise ValueError(f"Invalid Wi-Fi target: {target!r}")
    candidate = target.strip()
    match = _WIFI_TARGET_RE.fullmatch(candidate)
    if not match:
        raise ValueError(f"Invalid Wi-Fi target: {target!r}")
    port = int(match.group(2))
    if port < 1 or port > 65535:
        raise ValueError(f"Wi-Fi target port out of range (1..65535): {target!r}")
    return candidate


def parse_adb_wifi_targets(raw: str | None = None) -> list[str]:
    """Parse DEVICELAB_ADB_WIFI_TARGETS into validated deduplicated host:port entries."""
    source = os.environ.get("DEVICELAB_ADB_WIFI_TARGETS", "") if raw is None else raw
    if not source or not source.strip():
        return []
    targets: list[str] = []
    seen: set[str] = set()
    for part in source.split(","):
        candidate = part.strip()
        if not candidate or candidate in seen:
            continue
        try:
            validated = validate_wifi_target(candidate)
        except ValueError:
            logger.warning("Ignoring invalid DEVICELAB_ADB_WIFI_TARGETS entry: %r", candidate)
            continue
        seen.add(validated)
        targets.append(validated)
    return targets


def select_preferred_ipv4(ip_addr_output: str) -> str | None:
    """Pick the best IPv4 address from `ip -o -4 addr show` output.

    Priority:
    1. Tailscale CGNAT range (100.64.0.0/10) to avoid macOS LAN permission prompts.
    2. Private IPv4 on a wireless interface (`wlan*`).
    3. Any other private non-loopback, non-link-local IPv4.
    """
    tailscale_candidates: list[str] = []
    wlan_private: list[str] = []
    other_private: list[str] = []

    for line in (ip_addr_output or "").splitlines():
        match = _IP_ADDR_LINE_RE.match(line)
        if not match:
            continue
        iface, addr_str = match.group(1), match.group(2)
        if iface == "lo":
            continue
        try:
            addr = ipaddress.IPv4Address(addr_str)
        except ipaddress.AddressValueError:
            continue
        if addr.is_loopback or addr.is_link_local:
            continue
        if addr in _TAILSCALE_CGNAT:
            tailscale_candidates.append(addr_str)
        elif addr.is_private and iface.startswith("wlan"):
            wlan_private.append(addr_str)
        elif addr.is_private:
            other_private.append(addr_str)

    if tailscale_candidates:
        return tailscale_candidates[0]
    if wlan_private:
        return wlan_private[0]
    if other_private:
        return other_private[0]
    return None


class WifiTargetStore:
    """Atomic JSON persistence for registered wireless ADB targets."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        return resolve_wifi_store_path(self._explicit_path)

    def _read_raw_entries(self) -> list[dict[str, str]]:
        store_path = self.path
        if not store_path.is_file():
            return []
        try:
            data = json.loads(store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Failed to read Wi-Fi target store %s: %s", store_path, exc)
            return []
        raw_items = data.get("targets") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            return []
        entries: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_target = item.get("target")
            try:
                target = validate_wifi_target(str(raw_target or ""))
            except ValueError:
                logger.warning("Ignoring invalid target in %s: %r", store_path, raw_target)
                continue
            if target in seen:
                continue
            seen.add(target)
            hw_serial = str(item.get("hardware_serial") or "").strip()
            updated_at = str(item.get("updated_at") or "").strip()
            entries.append(
                {
                    "target": target,
                    "hardware_serial": hw_serial,
                    "updated_at": updated_at,
                }
            )
        return entries

    def _write_atomic(self, entries: list[dict[str, str]]) -> None:
        store_path = self.path
        store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"targets": entries}, indent=2, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(store_path.parent),
            prefix=f".{store_path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, store_path)
        except Exception:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise

    def load_entries(self) -> list[dict[str, str]]:
        return self._read_raw_entries()

    def list_targets(self) -> list[str]:
        return [entry["target"] for entry in self._read_raw_entries()]

    def merge_with_env(self, env_targets: list[str] | None = None) -> list[str]:
        """Merge DEVICELAB_ADB_WIFI_TARGETS with JSON store targets (deduplicated)."""
        from_env = parse_adb_wifi_targets() if env_targets is None else list(env_targets)
        merged: list[str] = []
        seen: set[str] = set()
        for candidate in (*from_env, *self.list_targets()):
            try:
                valid = validate_wifi_target(candidate)
            except ValueError:
                continue
            if valid in seen:
                continue
            seen.add(valid)
            merged.append(valid)
        return merged

    def upsert(self, target: str, *, hardware_serial: str = "") -> dict[str, str]:
        clean_target = validate_wifi_target(target)
        clean_hw = hardware_serial.strip()
        now = datetime.now(UTC).isoformat()
        entries = self._read_raw_entries()
        updated = False
        new_entry = {
            "target": clean_target,
            "hardware_serial": clean_hw,
            "updated_at": now,
        }
        next_entries: list[dict[str, str]] = []
        for entry in entries:
            if entry["target"] == clean_target:
                next_entries.append(new_entry)
                updated = True
            elif clean_hw and entry.get("hardware_serial") == clean_hw:
                # Replace stale Wi-Fi target previously bound to the same hardware serial.
                continue
            else:
                next_entries.append(entry)
        if not updated:
            next_entries.append(new_entry)
        self._write_atomic(next_entries)
        return new_entry

    def remove(
        self, *, target: str | None = None, hardware_serial: str | None = None
    ) -> list[str]:
        clean_target = validate_wifi_target(target) if target else None
        clean_hw = hardware_serial.strip() if hardware_serial else ""
        if not clean_target and not clean_hw:
            return []
        entries = self._read_raw_entries()
        kept: list[dict[str, str]] = []
        removed: list[str] = []
        for entry in entries:
            match_target = bool(clean_target and entry["target"] == clean_target)
            match_hw = bool(clean_hw and entry.get("hardware_serial") == clean_hw)
            if match_target or match_hw:
                removed.append(entry["target"])
            else:
                kept.append(entry)
        if removed:
            self._write_atomic(kept)
        return removed
