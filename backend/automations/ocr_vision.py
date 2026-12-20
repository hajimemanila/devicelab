"""Lightweight macOS Vision Framework OCR helper using /usr/bin/swiftc."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageEnhance, ImageOps

logger = logging.getLogger(__name__)

_VISION_OCR_BIN_PATH = Path.home() / ".devicelab" / "bin" / "devicelab-vision-ocr-v2"
_COMPILE_LOCK = threading.Lock()
_COMPILE_FAILED = False

_SWIFT_OCR_SOURCE = """import Foundation
import Vision

let args = Array(CommandLine.arguments.dropFirst())
var jsonMode = false
var imagePath: String?

for arg in args {
    if arg == "--json" {
        jsonMode = true
    } else if imagePath == nil {
        imagePath = arg
    }
}

guard let path = imagePath else {
    exit(1)
}

let url = URL(fileURLWithPath: path)
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = false
if jsonMode {
    request.recognitionLanguages = ["ja-JP", "en-US"]
}

let handler = VNImageRequestHandler(url: url, options: [:])
do {
    try handler.perform([request])
} catch {
    fputs("Vision OCR error: \\(error)\\n", stderr)
    exit(3)
}

let observations = request.results ?? []
if jsonMode {
    var items: [[String: Any]] = []
    for obs in observations {
        guard let top = obs.topCandidates(1).first else { continue }
        let box = obs.boundingBox
        let x1 = max(0.0, min(1.0, Double(box.origin.x)))
        let x2 = max(x1, min(1.0, Double(box.origin.x + box.size.width)))
        let y1 = max(0.0, min(1.0, Double(1.0 - (box.origin.y + box.size.height))))
        let y2 = max(y1, min(1.0, Double(1.0 - box.origin.y)))
        items.append([
            "text": top.string,
            "confidence": Double(top.confidence),
            "bbox_norm": [x1, y1, x2, y2],
        ])
    }
    let data = try JSONSerialization.data(withJSONObject: items, options: [])
    if let jsonStr = String(data: data, encoding: .utf8) {
        print(jsonStr)
    } else {
        print("[]")
    }
} else {
    let lines = observations.compactMap { $0.topCandidates(1).first?.string }
    print(lines.joined(separator: "\\n"))
}
"""


@dataclass(frozen=True)
class OcrBox:
    """Normalized OCR text observation with top-left origin coordinates."""

    id: int
    text: str
    confidence: float
    bbox_norm: tuple[float, float, float, float]

    @property
    def center_pct(self) -> tuple[float, float]:
        x1, y1, x2, y2 = self.bbox_norm
        cx = round(((x1 + x2) / 2.0) * 100.0, 2)
        cy = round(((y1 + y2) / 2.0) * 100.0, 2)
        return (cx, cy)

    @property
    def bbox_pct(self) -> tuple[float, float, float, float]:
        x1, y1, x2, y2 = self.bbox_norm
        return (
            round(x1 * 100.0, 2),
            round(y1 * 100.0, 2),
            round(x2 * 100.0, 2),
            round(y2 * 100.0, 2),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "text": self.text,
            "confidence": round(float(self.confidence), 4),
            "bbox_norm": [round(float(v), 5) for v in self.bbox_norm],
            "bbox_pct": list(self.bbox_pct),
            "center_pct": list(self.center_pct),
        }


def _is_ocr_enabled_environment() -> bool:
    if sys.platform != "darwin":
        return False
    return os.environ.get("DEVICELAB_DRIVER", "").strip().lower() != "mock"


def ensure_vision_ocr_binary(bin_path: Path | None = None) -> Path | None:
    """Compile and cache the Swift Vision OCR CLI binary if unavailable."""
    global _COMPILE_FAILED
    if not _is_ocr_enabled_environment():
        return None
    target = bin_path or _VISION_OCR_BIN_PATH
    if target.is_file() and os.access(target, os.X_OK):
        return target
    if _COMPILE_FAILED:
        return None

    swiftc = shutil.which("swiftc")
    if not swiftc:
        logger.warning("swiftc not found; macOS Vision OCR disabled")
        _COMPILE_FAILED = True
        return None

    with _COMPILE_LOCK:
        if target.is_file() and os.access(target, os.X_OK):
            return target
        if _COMPILE_FAILED:
            return None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="devicelab-ocr-") as tmp_dir:
                src_path = Path(tmp_dir) / "ocr.swift"
                out_path = target.parent / f".{target.name}.tmp.{os.getpid()}"
                src_path.write_text(_SWIFT_OCR_SOURCE, encoding="utf-8")
                res = subprocess.run(
                    [swiftc, "-O", str(src_path), "-o", str(out_path)],
                    capture_output=True,
                    text=True,
                    timeout=90.0,
                    shell=False,
                )
                if res.returncode != 0:
                    logger.warning(
                        "Failed to compile devicelab-vision-ocr (exit %s): %s",
                        res.returncode,
                        (res.stderr or res.stdout).strip()[:400],
                    )
                    if out_path.exists():
                        out_path.unlink(missing_ok=True)
                    _COMPILE_FAILED = True
                    return None
                os.chmod(out_path, 0o755)
                os.replace(out_path, target)
            return target
        except Exception as exc:
            logger.warning("Exception compiling devicelab-vision-ocr: %s", exc)
            _COMPILE_FAILED = True
            return None


def crop_and_enhance_roi(
    image: Image.Image,
    roi_norm: tuple[float, float, float, float],
    *,
    scale: int = 2,
    contrast: float = 2.0,
) -> Image.Image:
    """Crop normalized ROI, upscale 2x, convert to grayscale, and boost contrast."""
    w, h = image.size
    x1 = max(0, min(w - 1, int(round(roi_norm[0] * w))))
    y1 = max(0, min(h - 1, int(round(roi_norm[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(roi_norm[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(roi_norm[3] * h))))

    cropped = image.crop((x1, y1, x2, y2)).convert("L")
    if scale > 1:
        cropped = cropped.resize(
            (max(1, cropped.width * scale), max(1, cropped.height * scale)),
            Image.Resampling.BICUBIC,
        )
    cropped = ImageOps.autocontrast(cropped)
    if contrast != 1.0:
        cropped = ImageEnhance.Contrast(cropped).enhance(contrast)
    return cropped


def ocr_text_from_image(image: Image.Image, *, timeout: float = 25.0) -> str | None:
    """Run cached Vision OCR binary against a PIL image; return None on error/mock."""
    binary = ensure_vision_ocr_binary()
    if binary is None:
        return None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            image.save(tmp_path, format="PNG")
            res = subprocess.run(
                [str(binary), str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
            )
            if res.returncode != 0:
                logger.debug("Vision OCR exited %s: %s", res.returncode, res.stderr.strip())
                return None
            return res.stdout.strip()
        finally:
            tmp_path.unlink(missing_ok=True)
    except Exception as exc:
        logger.debug("Vision OCR invocation failed: %s", exc)
        return None


def ocr_text_from_roi(
    image: Image.Image,
    roi_norm: tuple[float, float, float, float],
    *,
    timeout: float = 25.0,
) -> str | None:
    """Crop normalized ROI, enhance for OCR, invoke Vision, and return raw text."""
    if not _is_ocr_enabled_environment():
        return None
    prepared = crop_and_enhance_roi(image, roi_norm, scale=2, contrast=2.0)
    return ocr_text_from_image(prepared, timeout=timeout)


def ocr_digits_from_roi(
    image: Image.Image,
    roi_norm: tuple[float, float, float, float],
) -> str | None:
    """Crop normalized ROI, enhance for OCR, invoke Vision, and extract ASCII digits."""
    raw = ocr_text_from_roi(image, roi_norm)
    if not raw:
        return None
    digits = "".join(re.findall(r"[0-9]+", raw))
    return digits or None


def _mock_ocr_boxes() -> list[OcrBox]:
    return [
        OcrBox(id=1, text="Mock Header", confidence=0.99, bbox_norm=(0.1, 0.08, 0.9, 0.15)),
        OcrBox(id=2, text="Continue", confidence=0.98, bbox_norm=(0.2, 0.80, 0.8, 0.88)),
    ]


def _clamp_bbox_norm(raw_bbox: object) -> tuple[float, float, float, float] | None:
    if not isinstance(raw_bbox, list) or len(raw_bbox) != 4:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in raw_bbox)
    except (TypeError, ValueError):
        return None
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    x2 = max(x1, min(1.0, x2))
    y2 = max(y1, min(1.0, y2))
    return (x1, y1, x2, y2)


def ocr_boxes_from_image(
    image: Image.Image,
    *,
    min_confidence: float = 0.3,
    timeout: float = 25.0,
) -> list[OcrBox]:
    """Run Vision OCR in --json mode and return reading-order OcrBox items."""
    if os.environ.get("DEVICELAB_DRIVER", "").strip().lower() == "mock":
        return [
            box
            for box in _mock_ocr_boxes()
            if box.confidence >= min_confidence and box.text.strip()
        ]
    binary = ensure_vision_ocr_binary()
    if binary is None:
        return []
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            image.save(tmp_path, format="PNG")
            res = subprocess.run(
                [str(binary), "--json", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
            )
            if res.returncode != 0:
                logger.debug("Vision OCR --json exited %s: %s", res.returncode, res.stderr.strip())
                return []
            payload = json.loads(res.stdout.strip() or "[]")
        finally:
            tmp_path.unlink(missing_ok=True)
    except Exception as exc:
        logger.debug("Vision OCR --json invocation failed: %s", exc)
        return []

    if not isinstance(payload, list):
        return []

    parsed: list[tuple[str, float, tuple[float, float, float, float]]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        try:
            conf = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            continue
        if conf < min_confidence:
            continue
        bbox = _clamp_bbox_norm(item.get("bbox_norm"))
        if bbox is None:
            continue
        parsed.append((text, conf, bbox))

    # Reading order: top-to-bottom, then left-to-right.
    parsed.sort(key=lambda entry: (entry[2][1], entry[2][0]))
    return [
        OcrBox(id=idx, text=text, confidence=conf, bbox_norm=bbox)
        for idx, (text, conf, bbox) in enumerate(parsed, start=1)
    ]


__all__ = [
    "OcrBox",
    "crop_and_enhance_roi",
    "ensure_vision_ocr_binary",
    "ocr_boxes_from_image",
    "ocr_digits_from_roi",
    "ocr_text_from_image",
    "ocr_text_from_roi",
]
