"""Pure synchronous image analysis helpers for Vision Assist (Pillow + stdlib only)."""

from __future__ import annotations

import base64
import io
import math
import re
from collections import Counter
from typing import Any

from PIL import Image, ImageDraw

from backend.automations.ocr_vision import OcrBox, ocr_boxes_from_image


def _image_pixels(image: Image.Image) -> list[int]:
    if hasattr(image, "get_flattened_data"):
        return list(image.get_flattened_data())
    return list(image.getdata())


def decode_png_image(png_bytes: bytes) -> Image.Image:
    """Decode raw PNG/image bytes into an RGB PIL Image."""
    with Image.open(io.BytesIO(png_bytes)) as img:
        return img.convert("RGB")


def compute_dhash(
    image: Image.Image,
    *,
    hash_size: int = 8,
    crop_vertical: tuple[float, float] = (0.15, 0.85),
) -> int:
    """Compute a difference hash (dHash) over the cropped vertical content band."""
    w, h = image.size
    top_frac = max(0.0, min(1.0, float(crop_vertical[0])))
    bot_frac = max(top_frac, min(1.0, float(crop_vertical[1])))
    y1 = max(0, min(h - 1, int(round(top_frac * h))))
    y2 = max(y1 + 1, min(h, int(round(bot_frac * h))))

    band = image.crop((0, y1, w, y2)).convert("L")
    if crop_vertical != (0.0, 1.0) and band.getextrema()[0] == band.getextrema()[1]:
        band = image.convert("L")
    resized = band.resize((hash_size + 1, hash_size), Image.Resampling.BICUBIC)
    pixels = _image_pixels(resized)

    bits = 0
    stride = hash_size + 1
    for row in range(hash_size):
        row_start = row * stride
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return bits


def hamming_distance(hash_a: int, hash_b: int) -> int:
    """Return Hamming distance between two integer perceptual hashes."""
    return (hash_a ^ hash_b).bit_count()


def frame_diff_ratio(
    img_a: Image.Image,
    img_b: Image.Image,
    *,
    size: tuple[int, int] = (64, 64),
) -> float:
    """Compute mean absolute grayscale pixel difference normalized to 0.0..1.0."""
    gray_a = img_a.convert("L").resize(size, Image.Resampling.BILINEAR)
    gray_b = img_b.convert("L").resize(size, Image.Resampling.BILINEAR)
    px_a = _image_pixels(gray_a)
    px_b = _image_pixels(gray_b)
    if not px_a or len(px_a) != len(px_b):
        return 0.0
    total_diff = sum(abs(a - b) for a, b in zip(px_a, px_b, strict=True))
    return total_diff / (len(px_a) * 255.0)


def render_som_png_b64(
    image: Image.Image,
    boxes: list[OcrBox],
    *,
    max_edge: int = 960,
) -> str:
    """Draw Set-of-Mark bounding boxes and numeric ID badges onto a resized copy."""
    canvas_img = image.convert("RGB").copy()
    if max_edge > 0 and max(canvas_img.size) > max_edge:
        canvas_img.thumbnail((max_edge, max_edge), Image.Resampling.BICUBIC)

    w, h = canvas_img.size
    draw = ImageDraw.Draw(canvas_img)
    for box in boxes:
        x1 = max(0, min(w - 1, int(round(box.bbox_norm[0] * w))))
        y1 = max(0, min(h - 1, int(round(box.bbox_norm[1] * h))))
        x2 = max(x1 + 1, min(w - 1, int(round(box.bbox_norm[2] * w))))
        y2 = max(y1 + 1, min(h - 1, int(round(box.bbox_norm[3] * h))))
        draw.rectangle([x1, y1, x2, y2], outline=(255, 77, 79), width=2)

        label = str(box.id)
        badge_w = max(16, 8 * len(label) + 6)
        badge_h = 16
        bx1 = x1
        by1 = max(0, y1 - badge_h)
        bx2 = min(w - 1, bx1 + badge_w)
        by2 = min(h - 1, by1 + badge_h)
        draw.rectangle([bx1, by1, bx2, by2], fill=(255, 77, 79))
        draw.text((bx1 + 4, by1 + 2), label, fill=(255, 255, 255))

    buf = io.BytesIO()
    canvas_img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def analyze_frame_semantics(
    png_bytes: bytes,
    *,
    min_confidence: float = 0.3,
    include_som_image: bool = False,
    som_max_edge: int = 960,
) -> dict[str, object]:
    """Analyze a screenshot frame and return OCR semantics, orientation, and dHash."""
    image = decode_png_image(png_bytes)
    width, height = image.size
    orientation = "landscape" if width > height else "portrait"
    dhash_val = compute_dhash(image)
    boxes = ocr_boxes_from_image(image, min_confidence=min_confidence)

    result: dict[str, object] = {
        "width": width,
        "height": height,
        "orientation": orientation,
        "dhash": f"{dhash_val:016x}",
        "boxes": [box.to_dict() for box in boxes],
        "element_count": len(boxes),
    }
    if include_som_image:
        result["som_image_b64"] = render_som_png_b64(image, boxes, max_edge=som_max_edge)
    return result


def _bbox_y_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    return max(a[1], b[1]) < min(a[3], b[3])


def _bbox_center(box: tuple[float, float, float, float]) -> tuple[float, float]:
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def _match_anchor_text(text: str, near_text: str) -> bool:
    needle = near_text.strip()
    if not needle:
        return False
    if needle.lower() in text.lower():
        return True
    try:
        return re.search(needle, text, re.IGNORECASE) is not None
    except re.error:
        return False


def rank_boxes_near_anchor(
    anchor_bbox: tuple[float, float, float, float],
    candidates: list[tuple[Any, tuple[float, float, float, float]]],
) -> list[Any]:
    """Sort candidates by (vertical overlap preferred, Euclidean center distance ascending)."""
    ax, ay = _bbox_center(anchor_bbox)

    def _key(item: tuple[Any, tuple[float, float, float, float]]) -> tuple[bool, float]:
        _, bbox = item
        cx, cy = _bbox_center(bbox)
        return (not _bbox_y_overlap(anchor_bbox, bbox), math.hypot(cx - ax, cy - ay))

    return [obj for obj, _ in sorted(candidates, key=_key)]


def match_ocr_pattern(
    boxes: list[OcrBox],
    pattern: re.Pattern[str],
    *,
    occurrence: int = 0,
    near_text: str | None = None,
) -> OcrBox | None:
    """Return the Nth OCR box matching pattern, optionally ranked closest to near_text."""
    matches = [box for box in boxes if pattern.search(box.text)]
    if not matches:
        return None
    if isinstance(near_text, str) and near_text.strip():
        anchor = next((b for b in boxes if _match_anchor_text(b.text, near_text)), None)
        if anchor is not None:
            pool = [b for b in matches if b.id != anchor.id] or matches
            matches = rank_boxes_near_anchor(
                anchor.bbox_norm, [(b, b.bbox_norm) for b in pool]
            )
    if -len(matches) <= occurrence < len(matches):
        return matches[occurrence]
    return None


def compute_semantic_delta(
    prev_snapshot: dict[str, Any] | None,
    curr_snapshot: dict[str, Any],
    *,
    dhash_threshold: int = 2,
) -> dict[str, Any]:
    """Compute perceptual dHash distance and OCR text multiset delta between snapshots."""
    curr_boxes = list(curr_snapshot.get("boxes") or [])
    curr_dhash = curr_snapshot.get("dhash")
    if prev_snapshot is None:
        return {
            "has_baseline": False,
            "baseline_status": "initialized",
            "screen_changed": None,
            "dhash_distance": None,
            "prev_dhash": None,
            "curr_dhash": curr_dhash,
            "added": curr_boxes,
            "removed": [],
            "added_count": len(curr_boxes),
            "removed_count": 0,
        }

    prev_dhash = prev_snapshot.get("dhash")
    prev_boxes = list(prev_snapshot.get("boxes") or [])
    dhash_distance: int | None = None
    if isinstance(prev_dhash, str) and isinstance(curr_dhash, str):
        try:
            dhash_distance = hamming_distance(int(prev_dhash, 16), int(curr_dhash, 16))
        except ValueError:
            dhash_distance = None

    prev_counts = Counter(str(box.get("text", "")).strip() for box in prev_boxes)
    curr_counts = Counter(str(box.get("text", "")).strip() for box in curr_boxes)

    rem_prev = Counter(prev_counts)
    added: list[dict[str, Any]] = []
    for box in curr_boxes:
        key = str(box.get("text", "")).strip()
        if rem_prev[key] > 0:
            rem_prev[key] -= 1
        else:
            added.append(box)

    rem_curr = Counter(curr_counts)
    removed: list[dict[str, Any]] = []
    for box in prev_boxes:
        key = str(box.get("text", "")).strip()
        if rem_curr[key] > 0:
            rem_curr[key] -= 1
        else:
            removed.append(box)

    screen_changed = (
        (dhash_distance is not None and dhash_distance > dhash_threshold)
        or bool(added)
        or bool(removed)
    )
    return {
        "has_baseline": True,
        "screen_changed": screen_changed,
        "dhash_distance": dhash_distance,
        "prev_dhash": prev_dhash,
        "curr_dhash": curr_dhash,
        "added": added,
        "removed": removed,
        "added_count": len(added),
        "removed_count": len(removed),
    }
