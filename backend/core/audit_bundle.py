"""3-artifact Audit Bundle generator: contact-sheet PNG, schema v1 JSON, and fix-plan.md."""

from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import shutil
import threading
import uuid
import zipfile
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFont

from backend.core.models import DeviceInfo, WebInspectResult
from backend.core.security import validate_safe_filename, validate_serial

_BG = (9, 13, 22)
_SURFACE = (17, 24, 39)
_ELEVATED = (22, 31, 49)
_BORDER = (31, 43, 64)
_TEXT = (248, 250, 252)
_MUTED = (148, 163, 184)
_PASS = (16, 185, 129)
_WARN = (167, 139, 250)
_FAIL = (244, 63, 94)

_DETERMINISTIC_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_MD_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_MD_BACKTICK_RUN_RE = re.compile(r"`+")
_MD_TABLE_PIPE_RE = re.compile(r"(\\*)\|")

DEFAULT_MAX_AUDIT_BUNDLES = 50
DEFAULT_MAX_AUDIT_BYTES = 256 * 1024 * 1024  # 256 MiB

_FONT_CANDIDATES_REGULAR = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)
_FONT_CANDIDATES_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)


@lru_cache(maxsize=16)
def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REGULAR
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _format_tile_meta_lines(
    draw: ImageDraw.ImageDraw,
    device: DeviceInfo,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    """Return 1 or 2 untruncated metadata lines that fit within max_width."""
    os_label = _sanitize_md_text(device.os, fallback="Unknown OS")
    browser_label = _sanitize_md_text(device.browser, fallback="Unknown Browser")
    viewport_label = _sanitize_md_text(device.viewport, fallback=f"{device.width}x{device.height}")
    full_meta = f"{os_label} · {browser_label} · {viewport_label}"
    if draw.textlength(full_meta, font=font) <= max_width:
        return [full_meta]
    return [f"{os_label} · {browser_label}", viewport_label]


def _classify_device_status(
    *,
    qa_issue_count: int,
    console_error_count: int,
    net_error_count: int,
    black_screen: bool = False,
) -> str:
    if black_screen or console_error_count > 0 or net_error_count > 0:
        return "ERR"
    if qa_issue_count > 0:
        return "QA"
    return "PASS"


def _format_lcp(value: float | int | None) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.1f}s"
    return "N/A"


def _format_latency(value: int | float | None) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{int(round(value))}ms"
    return "N/A"


def _sanitize_md_text(value: Any, *, fallback: str = "") -> str:
    """Normalize untrusted text into a single line with no control characters."""
    raw = "" if value is None else str(value)
    cleaned = _MD_CONTROL_RE.sub(" ", raw).strip()
    if not cleaned:
        return fallback
    return cleaned


def _escape_md_table_pipes(text: str) -> str:
    """Escape pipe delimiters for GitHub Flavored Markdown table cells."""
    return _MD_TABLE_PIPE_RE.sub(lambda m: f"{m.group(1) * 2}\\|", text)


def _md_table_cell(value: Any, *, fallback: str = "—") -> str:
    """Sanitize a value for safe interpolation into a Markdown table cell."""
    return _escape_md_table_pipes(_sanitize_md_text(value, fallback=fallback))


def _md_inline_code(
    value: Any,
    *,
    fallback: str = "(empty)",
    escape_pipes: bool = False,
) -> str:
    """Wrap sanitized single-line text in a CommonMark-safe inline code span."""
    text = _sanitize_md_text(value, fallback=fallback)
    if escape_pipes:
        text = _escape_md_table_pipes(text)
    max_run = max((len(m.group(0)) for m in _MD_BACKTICK_RUN_RE.finditer(text)), default=0)
    fence = "`" * (max_run + 1)
    if text.startswith("`") or text.endswith("`"):
        return f"{fence} {text} {fence}"
    return f"{fence}{text}{fence}"


def _md_code_fence(lines: list[str], *, min_length: int = 3) -> str:
    """Return a backtick fence delimiter longer than any backtick run in lines."""
    max_run = 0
    for line in lines:
        for match in _MD_BACKTICK_RUN_RE.finditer(line):
            run_len = len(match.group(0))
            if run_len > max_run:
                max_run = run_len
    return "`" * max(min_length, max_run + 1)


def _draw_device_tile(
    canvas: Image.Image,
    x: int,
    y: int,
    tile_w: int,
    tile_h: int,
    device: DeviceInfo,
    inspect: WebInspectResult,
) -> None:
    draw = ImageDraw.Draw(canvas)
    title_font = _load_font(12, bold=True)
    meta_font = _load_font(10, bold=False)
    badge_font = _load_font(10, bold=True)
    footer_font = _load_font(10, bold=False)

    draw.rounded_rectangle(
        [x, y, x + tile_w, y + tile_h], radius=10, fill=_SURFACE, outline=_BORDER
    )

    meta_lines = _format_tile_meta_lines(draw, device, meta_font, tile_w - 24)
    header_h = 54 if len(meta_lines) == 1 else 68

    # Tile header
    draw.rectangle([x + 1, y + 1, x + tile_w - 1, y + header_h], fill=_ELEVATED)
    draw.text((x + 12, y + 10), device.name or device.serial, fill=_TEXT, font=title_font)
    for idx, line in enumerate(meta_lines):
        draw.text((x + 12, y + 29 + idx * 14), line, fill=_MUTED, font=meta_font)

    console_logs = inspect.console_logs or []
    network_logs = inspect.network_logs or []
    qa_issues = inspect.qa_issues or []
    err_count = sum(1 for c in console_logs if c.level == "error")
    net_err_count = sum(1 for n in network_logs if n.status >= 400)
    status_label = _classify_device_status(
        qa_issue_count=len(qa_issues),
        console_error_count=err_count,
        net_error_count=net_err_count,
        black_screen=bool(inspect.black_screen_detected),
    )
    status_color = _FAIL if status_label == "ERR" else (_WARN if status_label == "QA" else _PASS)
    badge_x1 = x + tile_w - 60
    badge_y1 = y + 10
    badge_x2 = x + tile_w - 12
    badge_y2 = y + 28
    draw.rounded_rectangle([badge_x1, badge_y1, badge_x2, badge_y2], radius=4, fill=status_color)
    label_w = draw.textlength(status_label, font=badge_font)
    draw.text(
        (badge_x1 + (badge_x2 - badge_x1 - label_w) / 2, badge_y1 + 3),
        status_label,
        fill=_BG,
        font=badge_font,
    )

    # Screenshot preview area
    shot_box_x = x + 12
    shot_box_y = y + header_h + 10
    shot_box_w = tile_w - 24
    shot_box_h = tile_h - header_h - 46

    shot_drawn = False
    if inspect.screenshot_b64:
        try:
            raw = base64.b64decode(inspect.screenshot_b64)
            with Image.open(io.BytesIO(raw)) as shot:
                shot_rgb = shot.convert("RGB")
                ratio = min(shot_box_w / shot_rgb.width, shot_box_h / shot_rgb.height)
                nw = max(1, int(shot_rgb.width * ratio))
                nh = max(1, int(shot_rgb.height * ratio))
                resized = shot_rgb.resize((nw, nh))
                px = shot_box_x + (shot_box_w - nw) // 2
                py = shot_box_y + (shot_box_h - nh) // 2
                canvas.paste(resized, (px, py))
                shot_drawn = True

                # Overlay VLM QA bounding boxes directly onto screenshot
                for issue in qa_issues:
                    bx1 = px + int(nw * (issue.bbox.left / 100.0))
                    by1 = py + int(nh * (issue.bbox.top / 100.0))
                    bx2 = bx1 + max(10, int(nw * (issue.bbox.width / 100.0)))
                    by2 = by1 + max(10, int(nh * (issue.bbox.height / 100.0)))
                    color = _FAIL if issue.severity == "error" else _WARN
                    draw.rectangle([bx1, by1, bx2, by2], outline=color, width=2)
                    draw.rectangle([bx1, max(py, by1 - 15), bx1 + 48, by1], fill=color)
                    draw.text(
                        (bx1 + 4, max(py, by1 - 14)), issue.label, fill=_BG, font=badge_font
                    )
        except (ValueError, OSError):
            shot_drawn = False

    if not shot_drawn:
        draw.rounded_rectangle(
            [shot_box_x, shot_box_y, shot_box_x + shot_box_w, shot_box_y + shot_box_h],
            radius=6,
            fill=_BG,
            outline=_BORDER,
        )
        placeholder = "No screenshot available"
        tw = draw.textlength(placeholder, font=meta_font)
        draw.text(
            (shot_box_x + (shot_box_w - tw) / 2, shot_box_y + shot_box_h / 2 - 6),
            placeholder,
            fill=_MUTED,
            font=meta_font,
        )

    # Footer telemetry
    footer = (
        f"LCP {_format_lcp(inspect.lcp_sec)} · {_format_latency(inspect.latency_ms)} · "
        f"issues={len(qa_issues)} · err={err_count}"
    )
    if net_err_count > 0:
        footer += f" · net={net_err_count}"
    footer_x = x + 12
    footer_y = y + tile_h - 24
    draw.text((footer_x, footer_y), footer, fill=_MUTED, font=footer_font)
    if inspect.black_screen_detected:
        sep = " · "
        hitl_label = "HITL (FLAG_SECURE)"
        base_w = draw.textlength(footer, font=footer_font)
        draw.text((footer_x + base_w, footer_y), sep, fill=_MUTED, font=footer_font)
        sep_w = draw.textlength(sep, font=footer_font)
        draw.text((footer_x + base_w + sep_w, footer_y), hitl_label, fill=_FAIL, font=footer_font)


def _validate_positive_int(name: str, value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _validate_positive_number(name: str, value: int | float | None) -> float | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be a positive number")
    return float(value)


def _directory_size_bytes(directory: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(directory, followlinks=False):
        base = Path(dirpath)
        for fname in filenames:
            fpath = base / fname
            try:
                if fpath.is_symlink():
                    continue
                total += fpath.lstat().st_size
            except OSError:
                continue
    return total


def _parse_bundle_timestamp(json_path: Path) -> tuple[float, float] | None:
    try:
        mtime = json_path.stat().st_mtime
    except OSError:
        return None
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return (mtime, mtime)
    generated_at = data.get("generatedAt") if isinstance(data, dict) else None
    if isinstance(generated_at, str) and generated_at.strip():
        try:
            dt = datetime.fromisoformat(generated_at.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return (dt.timestamp(), mtime)
        except ValueError:
            pass
    return (mtime, mtime)


class AuditBundleGenerator:
    """Generates PNG contact sheets, devicelab.audit_bundle.v1 JSON, and fix-plan.md."""

    def __init__(
        self,
        output_root: Path | str = "audit_output",
        *,
        max_bundles: int | None = DEFAULT_MAX_AUDIT_BUNDLES,
        max_total_bytes: int | None = DEFAULT_MAX_AUDIT_BYTES,
        max_age_sec: int | float | None = None,
    ) -> None:
        self.output_root = Path(output_root)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.max_bundles = _validate_positive_int("max_bundles", max_bundles)
        self.max_total_bytes = _validate_positive_int("max_total_bytes", max_total_bytes)
        self.max_age_sec = _validate_positive_number("max_age_sec", max_age_sec)
        self._prune_lock = threading.Lock()

    def generate(
        self,
        devices: list[DeviceInfo],
        inspections: dict[str, WebInspectResult],
        target_url: str,
        *,
        scope: Literal["issues", "all"] = "issues",
        sheet_mode: Literal["single", "per_device"] = "single",
        serials: list[str] | None = None,
        bundle_id: str | None = None,
    ) -> dict[str, Any]:
        clean_id = validate_safe_filename(bundle_id or f"bundle-{uuid.uuid4().hex[:8]}")
        bundle_dir = self.output_root / clean_id
        bundle_dir.mkdir(parents=True, exist_ok=True)

        normalized_serials: list[str] | None = None
        if serials is not None:
            cleaned_serials: list[str] = []
            for raw_serial in serials:
                if not isinstance(raw_serial, str):
                    continue
                stripped = raw_serial.strip()
                if not stripped:
                    continue
                valid_serial = validate_serial(stripped)
                if valid_serial not in cleaned_serials:
                    cleaned_serials.append(valid_serial)
            normalized_serials = cleaned_serials or None

        paired = [(d, inspections[d.serial]) for d in devices if d.serial in inspections]
        if scope == "issues":
            flagged = [
                (d, res)
                for d, res in paired
                if res.qa_issues
                or any(c.level == "error" for c in res.console_logs)
                or any(n.status >= 400 for n in res.network_logs)
                or res.black_screen_detected
            ]
            selected = flagged if flagged else paired
        else:
            selected = paired

        sheet_files: list[str] = []
        if selected:
            if sheet_mode == "per_device":
                tile_w, tile_h, pad = 400, 460, 20
                for dev, res in selected:
                    fname = f"sheet-{validate_safe_filename(dev.serial)}.png"
                    img = Image.new("RGB", (tile_w + pad * 2, tile_h + pad * 2), color=_BG)
                    _draw_device_tile(img, pad, pad, tile_w, tile_h, dev, res)
                    img.save(bundle_dir / fname, format="PNG")
                    sheet_files.append(fname)
            else:
                cols = min(2, max(1, len(selected)))
                rows = (len(selected) + cols - 1) // cols
                tile_w, tile_h, pad, header_h = 380, 430, 18, 48
                w = pad + cols * (tile_w + pad)
                h = header_h + pad + rows * (tile_h + pad)
                img = Image.new("RGB", (w, h), color=_BG)
                draw = ImageDraw.Draw(img)
                draw.rectangle([0, 0, w, header_h], fill=_ELEVATED)
                draw.text(
                    (pad, 16),
                    f"DeviceLab Audit Contact Sheet · {target_url} · {len(selected)} device(s)",
                    fill=_TEXT,
                    font=_load_font(12, bold=False),
                )
                for idx, (dev, res) in enumerate(selected):
                    r, c = divmod(idx, cols)
                    tx = pad + c * (tile_w + pad)
                    ty = header_h + pad + r * (tile_h + pad)
                    _draw_device_tile(img, tx, ty, tile_w, tile_h, dev, res)
                fname = "contact-sheet-all.png"
                img.save(bundle_dir / fname, format="PNG")
                sheet_files.append(fname)

        route = urlparse(target_url).path or "/"
        summary_counts = {"pass": 0, "qa": 0, "err": 0}
        device_entries: list[dict[str, Any]] = []

        for dev, res in selected:
            qa_issues = [issue.model_dump() for issue in (res.qa_issues or [])]
            console_errors = [
                c.model_dump() for c in (res.console_logs or []) if c.level == "error"
            ]
            failed_requests = [n.model_dump() for n in (res.network_logs or []) if n.status >= 400]
            dev_status = _classify_device_status(
                qa_issue_count=len(qa_issues),
                console_error_count=len(console_errors),
                net_error_count=len(failed_requests),
                black_screen=bool(res.black_screen_detected),
            )
            if dev_status == "ERR":
                summary_counts["err"] += 1
            elif dev_status == "QA":
                summary_counts["qa"] += 1
            else:
                summary_counts["pass"] += 1

            device_entries.append(
                {
                    "device": dev.name or dev.serial,
                    "serial": dev.serial,
                    "os": dev.os or "",
                    "browser": dev.browser or "",
                    "viewport": dev.viewport or f"{dev.width}x{dev.height}",
                    "formFactor": str(dev.form_factor),
                    "protocol": dev.protocol or "",
                    "capabilities": list(dev.capabilities or []),
                    "status": dev_status,
                    "blackScreenDetected": bool(res.black_screen_detected),
                    "scrollPercent": max(0, min(100, int(res.scroll_percent or 0))),
                    "softKeyboardVisible": bool(res.soft_keyboard_visible),
                    "latencyMs": res.latency_ms,
                    "lcpSec": res.lcp_sec,
                    "qaIssues": qa_issues,
                    "consoleErrors": console_errors,
                    "failedRequests": failed_requests,
                }
            )

        payload: dict[str, Any] = {
            "schema": "devicelab.audit_bundle.v1",
            "generatedAt": datetime.now(UTC).isoformat(),
            "targetUrl": target_url,
            "route": route,
            "scope": scope,
            "sheetMode": sheet_mode,
            "serials": normalized_serials,
            "contactSheetFiles": sheet_files,
            "summary": {
                "deviceCount": len(device_entries),
                **summary_counts,
            },
            "devices": device_entries,
        }

        json_path = bundle_dir / "audit-bundle.json"
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        safe_route_code = _md_inline_code(route, fallback="/")
        safe_target_url_code = _md_inline_code(target_url, fallback="(empty)")
        safe_target_url_text = _sanitize_md_text(target_url, fallback="(empty)")
        viewport_notes: list[str] = []
        for entry in payload["devices"]:
            vp_parts: list[str] = []
            scroll_pct = entry.get("scrollPercent")
            if isinstance(scroll_pct, int) and not isinstance(scroll_pct, bool) and scroll_pct > 0:
                vp_parts.append(f"scroll={scroll_pct}%")
            if entry.get("softKeyboardVisible"):
                vp_parts.append("keyboard=open")
            if vp_parts:
                vp_device = _sanitize_md_text(entry.get("device"), fallback="(unknown)")
                viewport_notes.append(f"{vp_device} ({_md_inline_code(', '.join(vp_parts))})")

        md_lines: list[str] = [
            f"# DeviceLab Audit Report ({safe_route_code})",
            "",
            f"- Target URL: {safe_target_url_code}",
            f"- Scope: `{scope}` / Sheet Mode: `{sheet_mode}`",
            (
                f"- Summary: `{len(device_entries)}` device(s) · "
                f"`PASS {summary_counts['pass']}` / `QA {summary_counts['qa']}` / "
                f"`ERR {summary_counts['err']}`"
            ),
            f"- Contact Sheets: {', '.join(_md_inline_code(f) for f in sheet_files) or 'none'}",
        ]
        if viewport_notes:
            md_lines.append(f"- Viewport State: {'; '.join(viewport_notes)}")
        md_lines.extend(
            [
                "",
                "| Device | OS / Browser | Viewport | LCP | QA Issues | Console Err | Net Err |",
                "| :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
            ]
        )
        issue_details: list[str] = []
        for entry in payload["devices"]:
            lcp_display = _format_lcp(entry.get("lcpSec"))
            os_part = _sanitize_md_text(entry.get("os"))
            browser_part = _sanitize_md_text(entry.get("browser"))
            os_browser = " / ".join(p for p in (os_part, browser_part) if p) or "—"
            device_table_cell = _md_table_cell(entry.get("device"), fallback="—")
            os_browser_cell = _md_table_cell(os_browser, fallback="—")
            viewport_cell = _md_inline_code(entry.get("viewport"), fallback="—", escape_pipes=True)
            md_lines.append(
                f"| {device_table_cell} | {os_browser_cell} | "
                f"{viewport_cell} | {lcp_display} | "
                f"{len(entry['qaIssues'])} | {len(entry['consoleErrors'])} | "
                f"{len(entry['failedRequests'])} |"
            )
            device_label = _sanitize_md_text(entry.get("device"), fallback="(unknown)")
            if entry.get("blackScreenDetected"):
                hitl_vp_parts: list[str] = []
                scroll_pct = entry.get("scrollPercent")
                if (
                    isinstance(scroll_pct, int)
                    and not isinstance(scroll_pct, bool)
                    and scroll_pct > 0
                ):
                    hitl_vp_parts.append(f"scroll={scroll_pct}%")
                if entry.get("softKeyboardVisible"):
                    hitl_vp_parts.append("keyboard=open")
                hitl_ctx = (
                    f" ({_md_inline_code(', '.join(hitl_vp_parts))})"
                    if hitl_vp_parts
                    else ""
                )
                issue_details.append(
                    f"- **[HITL / FLAG_SECURE] {device_label}**{hitl_ctx}: "
                    "Black screen detected (FLAG_SECURE); manual HITL verification required."
                )
            for issue in entry["qaIssues"]:
                conf = issue.get("confidence")
                conf_str = f"{float(conf):.2f}" if isinstance(conf, (int, float)) else "N/A"
                issue_label = _sanitize_md_text(issue.get("label"), fallback="QA")
                issue_selector = _md_inline_code(issue.get("selector"))
                issue_title = _sanitize_md_text(issue.get("title"), fallback="(empty)")
                issue_suggestion = _md_inline_code(issue.get("suggestion"))
                issue_details.append(
                    f"- **[{issue_label}] {device_label}** ({issue_selector}, "
                    f"conf={conf_str}): {issue_title} -> "
                    f"Fix: {issue_suggestion}"
                )
            for err in entry["consoleErrors"]:
                err_message = _md_inline_code(err.get("message"))
                issue_details.append(
                    f"- **[CONSOLE] {device_label}**: {err_message}"
                )
            for req in entry["failedRequests"]:
                req_method = _sanitize_md_text(req.get("method"), fallback="UNKNOWN")
                req_url = _sanitize_md_text(req.get("url"), fallback="(empty)")
                req_code = _md_inline_code(f"{req_method} {req_url}")
                issue_details.append(
                    f"- **[HTTP {req['status']}] {device_label}**: "
                    f"{req_code}"
                )

        md_lines.extend(["", "## Detected Issues & Minimal Fix Plan", ""])
        md_lines.extend(issue_details or ["- No layout, console, or network errors detected."])
        prompt_body_lines = [
            (
                f"Fix the mobile Web QA issues detected on {safe_target_url_text} "
                "while keeping desktop intact:"
            ),
            *(issue_details or ["Verify all viewports remain PASS."]),
        ]
        prompt_fence = _md_code_fence(prompt_body_lines)
        md_lines.extend(
            [
                "",
                "## Prompt for Coding Agent",
                "",
                f"{prompt_fence}text",
                *prompt_body_lines,
                prompt_fence,
            ]
        )

        fix_plan_md = "\n".join(md_lines) + "\n"
        md_path = bundle_dir / "fix-plan.md"
        md_path.write_text(fix_plan_md, encoding="utf-8")

        archive_name = f"audit-bundle-{clean_id}.zip"
        archive_path = bundle_dir / archive_name
        archive_members = sorted([*sheet_files, "audit-bundle.json", "fix-plan.md"])
        with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for member in archive_members:
                info = zipfile.ZipInfo(filename=member, date_time=_DETERMINISTIC_ZIP_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, (bundle_dir / member).read_bytes())

        self._prune_old_bundles(keep_id=clean_id)

        return {
            "bundle_id": clean_id,
            "bundle_dir": str(bundle_dir),
            "contact_sheet_files": sheet_files,
            "json_path": str(json_path),
            "markdown_path": str(md_path),
            "archive_filename": archive_name,
            "archive_path": str(archive_path),
            "fix_plan_md": fix_plan_md,
            "audit_json": payload,
        }

    def _prune_old_bundles(self, *, keep_id: str | None = None) -> list[str]:
        """Evict expired or excess audit bundle directories oldest-first."""
        if (
            self.max_bundles is None
            and self.max_total_bytes is None
            and self.max_age_sec is None
        ):
            return []

        deleted: list[str] = []
        with self._prune_lock:
            root = self.output_root.resolve()
            if not root.is_dir():
                return []

            # (sort_ts, mtime, bundle_id, resolved_dir, size_bytes)
            bundles: list[tuple[float, float, str, Path, int]] = []
            try:
                entries = list(root.iterdir())
            except OSError:
                return []

            for entry in entries:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                try:
                    safe_id = validate_safe_filename(entry.name)
                except ValueError:
                    continue
                try:
                    resolved_entry = entry.resolve()
                except OSError:
                    continue
                if resolved_entry.parent != root:
                    continue
                json_candidate = entry / "audit-bundle.json"
                if json_candidate.is_symlink() or not json_candidate.is_file():
                    continue
                try:
                    resolved_json = json_candidate.resolve()
                except OSError:
                    continue
                if resolved_json.parent != resolved_entry:
                    continue
                timestamps = _parse_bundle_timestamp(resolved_json)
                if timestamps is None:
                    continue
                sort_ts, mtime = timestamps
                size_bytes = _directory_size_bytes(resolved_entry)
                bundles.append((sort_ts, mtime, safe_id, resolved_entry, size_bytes))

            if not bundles:
                return []

            bundles.sort(key=lambda item: (item[0], item[1], item[2]))
            now_ts = datetime.now(UTC).timestamp()

            to_delete: list[tuple[str, Path]] = []
            remaining: list[tuple[float, float, str, Path, int]] = []
            for item in bundles:
                sort_ts, _mtime, safe_id, resolved_entry, _size_bytes = item
                if (
                    self.max_age_sec is not None
                    and safe_id != keep_id
                    and (now_ts - sort_ts) > self.max_age_sec
                ):
                    to_delete.append((safe_id, resolved_entry))
                else:
                    remaining.append(item)

            kept_count = len(remaining)
            kept_bytes = sum(item[4] for item in remaining)
            for _sort_ts, _mtime, safe_id, resolved_entry, size_bytes in remaining:
                over_count = self.max_bundles is not None and kept_count > self.max_bundles
                over_bytes = self.max_total_bytes is not None and kept_bytes > self.max_total_bytes
                if not over_count and not over_bytes:
                    break
                if safe_id == keep_id:
                    continue
                to_delete.append((safe_id, resolved_entry))
                kept_count -= 1
                kept_bytes -= size_bytes

            for safe_id, resolved_entry in to_delete:
                if resolved_entry.parent != root or resolved_entry.is_symlink():
                    continue
                try:
                    shutil.rmtree(resolved_entry)
                    deleted.append(safe_id)
                except FileNotFoundError:
                    continue

        return deleted

    def list_bundles(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """List recent audit bundle summaries under output_root sorted newest first."""
        root = self.output_root.resolve()
        if not root.is_dir():
            return []

        records: list[tuple[str, float, dict[str, Any]]] = []
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                safe_id = validate_safe_filename(entry.name)
            except ValueError:
                continue
            json_path = (entry / "audit-bundle.json").resolve()
            if root not in json_path.parents or not json_path.is_file():
                continue
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue

            generated_at = str(data.get("generatedAt") or "")
            raw_scope = data.get("scope")
            scope = raw_scope if raw_scope in {"issues", "all"} else "issues"
            raw_serials = data.get("serials")
            serials: list[str] | None = None
            if isinstance(raw_serials, list):
                cleaned_serials: list[str] = []
                for s in raw_serials:
                    if isinstance(s, str) and s.strip():
                        s_clean = s.strip()
                        if s_clean not in cleaned_serials:
                            cleaned_serials.append(s_clean)
                serials = cleaned_serials or None
            sheet_files = [
                f for f in (data.get("contactSheetFiles") or []) if isinstance(f, str)
            ]
            devices = data.get("devices") or []
            raw_summary = data.get("summary")
            if isinstance(raw_summary, dict):
                summary_counts = {
                    "pass": int(raw_summary.get("pass", 0) or 0),
                    "qa": int(raw_summary.get("qa", 0) or 0),
                    "err": int(raw_summary.get("err", 0) or 0),
                }
            else:
                summary_counts = {"pass": 0, "qa": 0, "err": 0}
                for dev_entry in devices:
                    if not isinstance(dev_entry, dict):
                        continue
                    st = _classify_device_status(
                        qa_issue_count=len(dev_entry.get("qaIssues") or []),
                        console_error_count=len(dev_entry.get("consoleErrors") or []),
                        net_error_count=len(dev_entry.get("failedRequests") or []),
                    )
                    summary_counts[st.lower()] += 1
            archive_name = f"audit-bundle-{safe_id}.zip"
            archive_path = entry / archive_name
            try:
                file_count = sum(1 for p in entry.iterdir() if p.is_file())
                has_archive = archive_path.is_file()
                mtime = json_path.stat().st_mtime
            except OSError:
                continue
            summary = {
                "bundle_id": safe_id,
                "bundle_dir": str(json_path.parent),
                "generatedAt": generated_at,
                "targetUrl": str(data.get("targetUrl") or ""),
                "route": str(data.get("route") or "/"),
                "scope": scope,
                "sheetMode": str(data.get("sheetMode") or "single"),
                "serials": serials,
                "deviceCount": len(devices),
                "summary": summary_counts,
                "contactSheetCount": len(sheet_files),
                "fileCount": file_count,
                "hasArchive": has_archive,
                "archiveFilename": archive_name if has_archive else None,
                "contactSheetFiles": sheet_files,
            }
            records.append((generated_at, mtime, summary))

        records.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in records[: max(0, limit)]]

    def load_bundle(self, bundle_id: str) -> dict[str, Any]:
        """Safely load a stored audit-bundle.json by ID under output_root (read-only)."""
        safe_id = validate_safe_filename(bundle_id)
        root = self.output_root.resolve()
        bundle_dir = self.output_root / safe_id
        if bundle_dir.is_symlink() or not bundle_dir.is_dir():
            raise FileNotFoundError(f"Audit bundle not found: {safe_id}")
        try:
            resolved_dir = bundle_dir.resolve()
        except OSError as exc:
            raise FileNotFoundError(f"Audit bundle not found: {safe_id}") from exc
        if resolved_dir.parent != root:
            raise FileNotFoundError(f"Audit bundle not found: {safe_id}")

        json_path = bundle_dir / "audit-bundle.json"
        if json_path.is_symlink() or not json_path.is_file():
            raise FileNotFoundError(f"Audit bundle not found: {safe_id}")
        try:
            resolved_json = json_path.resolve()
        except OSError as exc:
            raise FileNotFoundError(f"Audit bundle not found: {safe_id}") from exc
        if resolved_json.parent != resolved_dir:
            raise FileNotFoundError(f"Audit bundle not found: {safe_id}")

        try:
            data = json.loads(resolved_json.read_text(encoding="utf-8"))
        except OSError as exc:
            raise FileNotFoundError(f"Audit bundle not found: {safe_id}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid audit bundle JSON: {safe_id}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Invalid audit bundle JSON: {safe_id}")
        return data

    def find_latest_bundle_id(
        self,
        *,
        route: str | None = None,
        exclude_id: str | None = None,
    ) -> str | None:
        """Return the newest stored bundle_id, optionally filtered by route and excluding one ID."""
        bundles = self.list_bundles(limit=1000)
        for item in bundles:
            bid = item.get("bundle_id")
            if not isinstance(bid, str) or not bid:
                continue
            if exclude_id is not None and bid == exclude_id:
                continue
            if route is not None and item.get("route") != route:
                continue
            return bid
        return None

    def diff_bundles(self, baseline_id: str, target_id: str) -> dict[str, Any]:
        """Compute a stateless structured regression diff between two stored audit bundles."""
        clean_baseline = validate_safe_filename(baseline_id)
        clean_target = validate_safe_filename(target_id)
        base_data = self.load_bundle(clean_baseline)
        target_data = self.load_bundle(clean_target)
        return compute_bundle_diff(
            baseline_id=clean_baseline,
            baseline_data=base_data,
            target_id=clean_target,
            target_data=target_data,
        )


_STATUS_SEVERITY_RANK: dict[str, int] = {"PASS": 0, "QA": 1, "ERR": 2}


def _extract_device_status(entry: dict[str, Any]) -> str:
    raw = entry.get("status")
    if isinstance(raw, str):
        upper = raw.strip().upper()
        if upper in _STATUS_SEVERITY_RANK:
            return upper
    return _classify_device_status(
        qa_issue_count=len(entry.get("qaIssues") or []),
        console_error_count=len(entry.get("consoleErrors") or []),
        net_error_count=len(entry.get("failedRequests") or []),
    )


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fval = float(value)
        if math.isfinite(fval):
            return fval
    return None


def _normalize_device_issues(entry: dict[str, Any]) -> dict[tuple[str, ...], dict[str, Any]]:
    """Build an ordered map of canonical issue key -> normalized issue dict for one device."""
    items: dict[tuple[str, ...], dict[str, Any]] = {}

    for raw in entry.get("qaIssues") or []:
        if not isinstance(raw, dict):
            continue
        issue_id = str(raw.get("id") or "").strip()
        label = str(raw.get("label") or "QA").strip() or "QA"
        severity = str(raw.get("severity") or "warn").strip() or "warn"
        selector = str(raw.get("selector") or "").strip()
        title = str(raw.get("title") or "").strip()
        suggestion = str(raw.get("suggestion") or "").strip()
        key = ("qa", issue_id, selector, title)
        if key in items:
            continue
        summary = f"[{label}] {title}" if title else f"[{label}] {selector or issue_id or 'QA'}"
        items[key] = {
            "category": "qa",
            "id": issue_id,
            "label": label,
            "severity": severity,
            "selector": selector,
            "title": title,
            "suggestion": suggestion,
            "summary": summary,
        }

    for raw in entry.get("consoleErrors") or []:
        if not isinstance(raw, dict):
            continue
        message = str(raw.get("message") or "").strip()
        source = str(raw.get("source") or "").strip()
        level = str(raw.get("level") or "error").strip() or "error"
        key = ("console", message)
        if key in items:
            continue
        items[key] = {
            "category": "console",
            "level": level,
            "message": message,
            "source": source,
            "summary": f"Console Error: {message}" if message else "Console Error",
        }

    for raw in entry.get("failedRequests") or []:
        if not isinstance(raw, dict):
            continue
        method = str(raw.get("method") or "GET").strip().upper() or "GET"
        url = str(raw.get("url") or "").strip()
        raw_status = raw.get("status")
        status = int(raw_status) if isinstance(raw_status, (int, float)) else 0
        key = ("network", method, url, str(status))
        if key in items:
            continue
        items[key] = {
            "category": "network",
            "method": method,
            "url": url,
            "status": status,
            "summary": f"HTTP {status} {method} {url}".strip(),
        }

    return items


def _summarize_unmatched_device(entry: dict[str, Any]) -> dict[str, Any]:
    qa_count = len(entry.get("qaIssues") or [])
    console_count = len(entry.get("consoleErrors") or [])
    net_count = len(entry.get("failedRequests") or [])
    return {
        "serial": str(entry.get("serial") or ""),
        "device": str(entry.get("device") or entry.get("serial") or ""),
        "os": str(entry.get("os") or ""),
        "browser": str(entry.get("browser") or ""),
        "viewport": str(entry.get("viewport") or ""),
        "status": _extract_device_status(entry),
        "lcpSec": _as_finite_float(entry.get("lcpSec")),
        "latencyMs": _as_finite_float(entry.get("latencyMs")),
        "issueCount": qa_count + console_count + net_count,
    }


def _summarize_bundle_statuses(devices: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"pass": 0, "qa": 0, "err": 0}
    for entry in devices:
        st = _extract_device_status(entry)
        counts[st.lower()] += 1
    return counts


def _format_lcp_delta(delta: float | None) -> str:
    if delta is None:
        return "N/A"
    if abs(delta) < 0.005:
        return "0.0s"
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.1f}s"


def _format_latency_delta(delta: float | None) -> str:
    if delta is None:
        return "N/A"
    rounded = int(round(delta))
    if rounded == 0:
        return "0ms"
    sign = "+" if rounded > 0 else ""
    return f"{sign}{rounded}ms"


def _render_diff_markdown(diff: dict[str, Any]) -> str:
    base_meta = diff["baseline"]
    target_meta = diff["target"]
    summary = diff["summary"]
    base_id_code = _md_inline_code(base_meta["bundle_id"])
    target_id_code = _md_inline_code(target_meta["bundle_id"])
    target_route_code = _md_inline_code(target_meta.get("route") or "/", fallback="/")

    lines: list[str] = [
        f"# DeviceLab Audit Diff ({base_id_code} -> {target_id_code})",
        "",
        f"- Route: {target_route_code}",
        (
            f"- Delta: `resolved {summary['resolvedCount']}` · "
            f"`regressed {summary['regressedCount']}` · "
            f"`persisting {summary['persistingCount']}` "
            f"(net `{summary['netIssueDelta']:+d}`)"
        ),
        (
            f"- Devices: `{summary['sharedDeviceCount']}` matched · "
            f"`+{summary['addedDeviceCount']}` added · "
            f"`-{summary['removedDeviceCount']}` removed"
        ),
        "",
        "| Device | Status | LCP Delta | Latency Delta | Resolved | Regressed | Persisting |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
    ]

    detail_lines: list[str] = []
    for dev in diff["devices"]:
        dev_cell = _md_table_cell(dev.get("device"), fallback="—")
        status_cell = _md_inline_code(dev.get("statusTransition"), escape_pipes=True)
        lcp_cell = _format_lcp_delta(dev.get("lcpDeltaSec"))
        lat_cell = _format_latency_delta(dev.get("latencyDeltaMs"))
        counts = dev["counts"]
        lines.append(
            f"| {dev_cell} | {status_cell} | {lcp_cell} | {lat_cell} | "
            f"{counts['resolved']} | {counts['regressed']} | {counts['persisting']} |"
        )
        dev_label = _sanitize_md_text(dev.get("device"), fallback="(unknown)")
        for item in dev["regressed"]:
            detail_lines.append(
                f"- **[REGRESSED] {dev_label}**: {_sanitize_md_text(item.get('summary'))}"
            )
        for item in dev["resolved"]:
            detail_lines.append(
                f"- **[RESOLVED] {dev_label}**: {_sanitize_md_text(item.get('summary'))}"
            )
        for item in dev["persisting"]:
            detail_lines.append(
                f"- **[PERSISTING] {dev_label}**: {_sanitize_md_text(item.get('summary'))}"
            )

    if diff["addedDevices"]:
        for dev in diff["addedDevices"]:
            dev_label = _sanitize_md_text(dev.get("device"), fallback="(unknown)")
            detail_lines.append(f"- **[ADDED DEVICE] {dev_label}** ({dev['status']})")
    if diff["removedDevices"]:
        for dev in diff["removedDevices"]:
            dev_label = _sanitize_md_text(dev.get("device"), fallback="(unknown)")
            detail_lines.append(f"- **[REMOVED DEVICE] {dev_label}** ({dev['status']})")

    lines.extend(["", "## Issue Changes", ""])
    lines.extend(detail_lines or ["- No issue changes detected between baseline and target."])
    return "\n".join(lines) + "\n"


def compute_bundle_diff(
    *,
    baseline_id: str,
    baseline_data: dict[str, Any],
    target_id: str,
    target_data: dict[str, Any],
) -> dict[str, Any]:
    """Pure function computing structured regression diff between two audit-bundle.json payloads."""
    raw_base_devices = [
        d for d in (baseline_data.get("devices") or []) if isinstance(d, dict) and d.get("serial")
    ]
    raw_target_devices = [
        d for d in (target_data.get("devices") or []) if isinstance(d, dict) and d.get("serial")
    ]

    base_by_serial = {str(d["serial"]): d for d in raw_base_devices}
    target_by_serial = {str(d["serial"]): d for d in raw_target_devices}

    device_diffs: list[dict[str, Any]] = []
    added_devices: list[dict[str, Any]] = []
    removed_devices: list[dict[str, Any]] = []

    total_resolved = 0
    total_regressed = 0
    total_persisting = 0
    improved_devices = 0
    regressed_devices = 0
    unchanged_devices = 0

    for target_dev in raw_target_devices:
        serial = str(target_dev["serial"])
        base_dev = base_by_serial.get(serial)
        if base_dev is None:
            added_devices.append(_summarize_unmatched_device(target_dev))
            continue

        base_status = _extract_device_status(base_dev)
        target_status = _extract_device_status(target_dev)
        base_rank = _STATUS_SEVERITY_RANK[base_status]
        target_rank = _STATUS_SEVERITY_RANK[target_status]
        if target_rank < base_rank:
            improved_devices += 1
        elif target_rank > base_rank:
            regressed_devices += 1
        else:
            unchanged_devices += 1

        base_lcp = _as_finite_float(base_dev.get("lcpSec"))
        target_lcp = _as_finite_float(target_dev.get("lcpSec"))
        lcp_delta = (
            round(target_lcp - base_lcp, 2)
            if base_lcp is not None and target_lcp is not None
            else None
        )

        base_lat = _as_finite_float(base_dev.get("latencyMs"))
        target_lat = _as_finite_float(target_dev.get("latencyMs"))
        lat_delta = (
            round(target_lat - base_lat, 1)
            if base_lat is not None and target_lat is not None
            else None
        )

        base_issues = _normalize_device_issues(base_dev)
        target_issues = _normalize_device_issues(target_dev)

        resolved = [item for key, item in base_issues.items() if key not in target_issues]
        regressed = [item for key, item in target_issues.items() if key not in base_issues]
        persisting = [item for key, item in target_issues.items() if key in base_issues]

        total_resolved += len(resolved)
        total_regressed += len(regressed)
        total_persisting += len(persisting)

        device_diffs.append(
            {
                "serial": serial,
                "device": str(target_dev.get("device") or base_dev.get("device") or serial),
                "os": str(target_dev.get("os") or base_dev.get("os") or ""),
                "browser": str(target_dev.get("browser") or base_dev.get("browser") or ""),
                "viewport": str(target_dev.get("viewport") or base_dev.get("viewport") or ""),
                "baselineStatus": base_status,
                "targetStatus": target_status,
                "statusTransition": f"{base_status} -> {target_status}",
                "lcpBaselineSec": base_lcp,
                "lcpTargetSec": target_lcp,
                "lcpDeltaSec": lcp_delta,
                "latencyBaselineMs": base_lat,
                "latencyTargetMs": target_lat,
                "latencyDeltaMs": lat_delta,
                "resolved": resolved,
                "regressed": regressed,
                "persisting": persisting,
                "counts": {
                    "resolved": len(resolved),
                    "regressed": len(regressed),
                    "persisting": len(persisting),
                },
            }
        )

    for base_dev in raw_base_devices:
        serial = str(base_dev["serial"])
        if serial not in target_by_serial:
            removed_devices.append(_summarize_unmatched_device(base_dev))

    diff: dict[str, Any] = {
        "schema": "devicelab.audit_diff.v1",
        "baseline": {
            "bundle_id": baseline_id,
            "generatedAt": str(baseline_data.get("generatedAt") or ""),
            "targetUrl": str(baseline_data.get("targetUrl") or ""),
            "route": str(baseline_data.get("route") or "/"),
            "deviceCount": len(raw_base_devices),
        },
        "target": {
            "bundle_id": target_id,
            "generatedAt": str(target_data.get("generatedAt") or ""),
            "targetUrl": str(target_data.get("targetUrl") or ""),
            "route": str(target_data.get("route") or "/"),
            "deviceCount": len(raw_target_devices),
        },
        "summary": {
            "sharedDeviceCount": len(device_diffs),
            "addedDeviceCount": len(added_devices),
            "removedDeviceCount": len(removed_devices),
            "resolvedCount": total_resolved,
            "regressedCount": total_regressed,
            "persistingCount": total_persisting,
            "netIssueDelta": total_regressed - total_resolved,
            "statusTransitions": {
                "improved": improved_devices,
                "regressed": regressed_devices,
                "unchanged": unchanged_devices,
            },
            "baselineSummary": _summarize_bundle_statuses(raw_base_devices),
            "targetSummary": _summarize_bundle_statuses(raw_target_devices),
        },
        "devices": device_diffs,
        "addedDevices": added_devices,
        "removedDevices": removed_devices,
    }
    diff["diff_md"] = _render_diff_markdown(diff)
    return diff

