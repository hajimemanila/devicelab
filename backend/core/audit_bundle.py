"""3-artifact Audit Bundle generator: contact-sheet PNG, schema v1 JSON, and fix-plan.md."""

from __future__ import annotations

import base64
import io
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from PIL import Image, ImageDraw

from backend.core.models import DeviceInfo, WebInspectResult
from backend.core.security import validate_safe_filename

_BG = (9, 13, 22)
_SURFACE = (17, 24, 39)
_ELEVATED = (22, 31, 49)
_BORDER = (31, 43, 64)
_TEXT = (248, 250, 252)
_MUTED = (148, 163, 184)
_PASS = (16, 185, 129)
_WARN = (167, 139, 250)
_FAIL = (244, 63, 94)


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
    draw.rounded_rectangle(
        [x, y, x + tile_w, y + tile_h], radius=10, fill=_SURFACE, outline=_BORDER
    )

    # Tile header
    draw.rectangle([x + 1, y + 1, x + tile_w - 1, y + 54], fill=_ELEVATED)
    draw.text((x + 12, y + 10), device.name[:28], fill=_TEXT)
    meta = f"{device.os} · {device.browser} · {device.viewport}"
    draw.text((x + 12, y + 28), meta[:44], fill=_MUTED)

    err_count = sum(1 for c in inspect.console_logs if c.level == "error")
    status_color = _FAIL if err_count else (_WARN if inspect.qa_issues else _PASS)
    status_label = "ERR" if err_count else ("QA" if inspect.qa_issues else "PASS")
    draw.rounded_rectangle(
        [x + tile_w - 64, y + 14, x + tile_w - 12, y + 36], radius=4, fill=status_color
    )
    draw.text((x + tile_w - 54, y + 19), status_label, fill=_BG)

    # Screenshot preview area
    shot_box_x = x + 12
    shot_box_y = y + 64
    shot_box_w = tile_w - 24
    shot_box_h = tile_h - 104

    if inspect.screenshot_b64:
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

            # Overlay VLM QA bounding boxes directly onto screenshot
            for issue in inspect.qa_issues:
                bx1 = px + int(nw * (issue.bbox.left / 100.0))
                by1 = py + int(nh * (issue.bbox.top / 100.0))
                bx2 = bx1 + max(10, int(nw * (issue.bbox.width / 100.0)))
                by2 = by1 + max(10, int(nh * (issue.bbox.height / 100.0)))
                color = _FAIL if issue.severity == "error" else _WARN
                draw.rectangle([bx1, by1, bx2, by2], outline=color, width=2)
                draw.rectangle([bx1, max(py, by1 - 14), bx1 + 48, by1], fill=color)
                draw.text((bx1 + 4, max(py, by1 - 13)), issue.label, fill=_BG)

    # Footer telemetry
    footer = (
        f"LCP {inspect.lcp_sec:.1f}s · {inspect.latency_ms}ms · "
        f"issues={len(inspect.qa_issues)} · err={err_count}"
    )
    draw.text((x + 12, y + tile_h - 26), footer, fill=_MUTED)


class AuditBundleGenerator:
    """Generates PNG contact sheets, devicelab.audit_bundle.v1 JSON, and fix-plan.md."""

    def __init__(self, output_root: Path | str = "audit_output") -> None:
        self.output_root = Path(output_root)
        self.output_root.mkdir(parents=True, exist_ok=True)

    def generate(
        self,
        devices: list[DeviceInfo],
        inspections: dict[str, WebInspectResult],
        target_url: str,
        *,
        scope: Literal["issues", "all"] = "issues",
        sheet_mode: Literal["single", "per_device"] = "single",
        bundle_id: str | None = None,
    ) -> dict[str, Any]:
        clean_id = validate_safe_filename(bundle_id or f"bundle-{uuid.uuid4().hex[:8]}")
        bundle_dir = self.output_root / clean_id
        bundle_dir.mkdir(parents=True, exist_ok=True)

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
        payload: dict[str, Any] = {
            "schema": "devicelab.audit_bundle.v1",
            "generatedAt": datetime.now(UTC).isoformat(),
            "targetUrl": target_url,
            "route": route,
            "sheetMode": sheet_mode,
            "contactSheetFiles": sheet_files,
            "devices": [],
        }

        for dev, res in selected:
            payload["devices"].append(
                {
                    "device": dev.name,
                    "serial": dev.serial,
                    "os": dev.os,
                    "browser": dev.browser,
                    "viewport": dev.viewport,
                    "protocol": dev.protocol,
                    "latencyMs": res.latency_ms,
                    "lcpSec": res.lcp_sec,
                    "qaIssues": [issue.model_dump() for issue in res.qa_issues],
                    "consoleErrors": [
                        c.model_dump() for c in res.console_logs if c.level == "error"
                    ],
                    "failedRequests": [
                        n.model_dump() for n in res.network_logs if n.status >= 400
                    ],
                }
            )

        json_path = bundle_dir / "audit-bundle.json"
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        md_lines: list[str] = [
            f"# DeviceLab Audit Report (`{route}`)",
            "",
            f"- Target URL: `{target_url}`",
            f"- Scope: `{scope}` / Sheet Mode: `{sheet_mode}`",
            f"- Contact Sheets: {', '.join(f'`{f}`' for f in sheet_files) or 'none'}",
            "",
            "| Device | OS / Browser | Viewport | LCP | QA Issues | Console Err |",
            "| :--- | :--- | :--- | ---: | ---: | ---: |",
        ]
        issue_details: list[str] = []
        for entry in payload["devices"]:
            md_lines.append(
                f"| {entry['device']} | {entry['os']} / {entry['browser']} | "
                f"`{entry['viewport']}` | {entry['lcpSec']}s | "
                f"{len(entry['qaIssues'])} | {len(entry['consoleErrors'])} |"
            )
            for issue in entry["qaIssues"]:
                issue_details.append(
                    f"- **[{issue['label']}] {entry['device']}** (`{issue['selector']}`, "
                    f"conf={issue['confidence']:.2f}): {issue['title']} -> "
                    f"Fix: `{issue['suggestion']}`"
                )
            for err in entry["consoleErrors"]:
                issue_details.append(
                    f"- **[CONSOLE] {entry['device']}**: `{err['message']}`"
                )

        md_lines.extend(["", "## Detected Issues & Minimal Fix Plan", ""])
        md_lines.extend(issue_details or ["- No layout or console errors detected."])
        md_lines.extend(
            [
                "",
                "## Prompt for Coding Agent",
                "",
                "```text",
                (
                    f"Fix the mobile Web QA issues detected on {target_url} "
                    "while keeping desktop intact:"
                ),
                *(issue_details or ["Verify all viewports remain PASS."]),
                "```",
            ]
        )

        fix_plan_md = "\n".join(md_lines) + "\n"
        md_path = bundle_dir / "fix-plan.md"
        md_path.write_text(fix_plan_md, encoding="utf-8")

        return {
            "bundle_id": clean_id,
            "bundle_dir": str(bundle_dir),
            "contact_sheet_files": sheet_files,
            "json_path": str(json_path),
            "markdown_path": str(md_path),
            "fix_plan_md": fix_plan_md,
            "audit_json": payload,
        }
