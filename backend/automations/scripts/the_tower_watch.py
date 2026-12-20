"""The Tower monitoring automation: Gem button auto-tap + Wave ROI OCR."""

from __future__ import annotations

import re
from typing import Any

from PIL import Image

from backend.automations.base import AutomationContext, AutomationResult, BaseAutomation
from backend.automations.ocr_vision import ocr_text_from_roi

GEM_ROI_NORM: tuple[float, float, float, float] = (0.09, 0.66, 0.31, 0.76)
GEM_CANDIDATE_ROIS: tuple[tuple[float, float, float, float], ...] = (
    (0.09, 0.65, 0.31, 0.75),
    (0.09, 0.69, 0.31, 0.79),
    (0.09, 0.73, 0.31, 0.83),
)
GEM_TAP_NORM: tuple[float, float] = (0.20, 0.71)
GEM_COOLDOWN_SEC = 30.0
GEM_CYAN_RATIO_THRESHOLD = 0.08
GEM_WHITE_RATIO_THRESHOLD = 0.03

WAVE_ROI_NORM: tuple[float, float, float, float] = (0.50, 0.86, 0.74, 0.92)
_WAVE_LABEL_RE = re.compile(r"\bwave\s*[:#]?\s*([0-9]{1,6})\b", re.IGNORECASE)


def parse_wave_label(text: str | None) -> str | None:
    """Extract Wave number strictly when accompanied by a 'Wave' label."""
    if not text:
        return None
    match = _WAVE_LABEL_RE.search(text)
    if not match:
        return None
    return match.group(1)


def _score_gem_roi(
    rgb: Image.Image,
    roi_norm: tuple[float, float, float, float],
) -> tuple[bool, float, float]:
    """Evaluate cyan glow and bright white ratios inside a single normalized ROI."""
    w, h = rgb.size
    x1 = max(0, min(w - 1, int(round(roi_norm[0] * w))))
    y1 = max(0, min(h - 1, int(round(roi_norm[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(roi_norm[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(roi_norm[3] * h))))

    roi = rgb.crop((x1, y1, x2, y2))
    total = roi.width * roi.height
    if total <= 0:
        return False, 0.0, 0.0

    # Downsample very large ROIs slightly to keep per-tick CPU minimal.
    if total > 16000:
        roi.thumbnail((160, 100), Image.Resampling.NEAREST)
        total = roi.width * roi.height

    cyan_count = 0
    white_count = 0
    pixels = roi.get_flattened_data() if hasattr(roi, "get_flattened_data") else roi.getdata()
    for r, g, b in pixels:
        if b > 160 and g > 140 and b >= r + 20:
            cyan_count += 1
        elif r > 210 and g > 210 and b > 210:
            white_count += 1

    cyan_ratio = cyan_count / total
    white_ratio = white_count / total
    detected = (
        cyan_ratio >= GEM_CYAN_RATIO_THRESHOLD and white_ratio >= GEM_WHITE_RATIO_THRESHOLD
    )
    return detected, cyan_ratio, white_ratio


def find_best_gem_slot(
    image: Image.Image,
) -> tuple[tuple[float, float] | None, float, float]:
    """Scan vertical candidate slots (y: 0.65..0.83) and return best tap center.

    Returns (tap_center_norm_or_None, best_cyan_ratio, best_white_ratio).
    """
    rgb = image.convert("RGB")
    best_score = -1.0
    best_tap: tuple[float, float] | None = None
    best_cyan = 0.0
    best_white = 0.0

    for roi_norm in GEM_CANDIDATE_ROIS:
        detected, cyan_ratio, white_ratio = _score_gem_roi(rgb, roi_norm)
        if not detected:
            continue
        score = cyan_ratio + white_ratio
        if score > best_score:
            best_score = score
            best_tap = (
                round((roi_norm[0] + roi_norm[2]) / 2.0, 4),
                round((roi_norm[1] + roi_norm[3]) / 2.0, 4),
            )
            best_cyan = cyan_ratio
            best_white = white_ratio

    return best_tap, best_cyan, best_white


def detect_gem_button(image: Image.Image) -> tuple[bool, float, float]:
    """Detect The Tower glowing Gem ad button using vertical slot search.

    Returns (detected, cyan_ratio, white_ratio).
    """
    tap_center, cyan_ratio, white_ratio = find_best_gem_slot(image)
    return tap_center is not None, cyan_ratio, white_ratio


class TheTowerWatchAutomation(BaseAutomation):
    """Auto-collect Gem button and extract Wave counter via Vision OCR every 60s."""

    id = "the_tower_watch"
    name = "The Tower (Gem + Wave)"
    description = "Gem ボタンの色特徴検知で自動タップし、Wave 数を ROI 限定 OCR で取得します。"
    interval_sec = 60.0

    async def run(self, ctx: AutomationContext) -> AutomationResult:
        state: dict[str, Any] = dict(ctx.prev_state or {})
        last_gem_tap_ts = float(state.get("last_gem_tap_ts") or 0.0)
        prev_metric: str | None = (
            str(state["metric_text"]) if state.get("metric_text") else None
        )

        image = await ctx.get_image()
        last_action: str | None = None

        gem_tap_center, _cyan_ratio, _white_ratio = find_best_gem_slot(image)
        if gem_tap_center is not None and (ctx.now - last_gem_tap_ts) >= GEM_COOLDOWN_SEC:
            await ctx.tap_norm(gem_tap_center[0], gem_tap_center[1])
            state["last_gem_tap_ts"] = ctx.now
            last_action = "Gemタップ"

        metric_text = prev_metric
        raw_text = ocr_text_from_roi(image, WAVE_ROI_NORM)
        digits = parse_wave_label(raw_text)
        if digits:
            metric_text = f"Wave {digits}"
            state["metric_text"] = metric_text

        return AutomationResult(
            metric_text=metric_text,
            last_action=last_action,
            state=state,
        )
