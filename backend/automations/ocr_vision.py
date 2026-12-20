"""Lightweight macOS Vision Framework OCR helper using /usr/bin/swiftc."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from PIL import Image, ImageEnhance, ImageOps

logger = logging.getLogger(__name__)

_VISION_OCR_BIN_PATH = Path.home() / ".devicelab" / "bin" / "devicelab-vision-ocr"
_COMPILE_LOCK = threading.Lock()
_COMPILE_FAILED = False

_SWIFT_OCR_SOURCE = """import Foundation
import Vision

guard CommandLine.arguments.count > 1 else {
    exit(1)
}

let url = URL(fileURLWithPath: CommandLine.arguments[1])
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = false

let handler = VNImageRequestHandler(url: url, options: [:])
do {
    try handler.perform([request])
} catch {
    fputs("Vision OCR error: \\(error)\\n", stderr)
    exit(3)
}

let observations = request.results ?? []
let lines = observations.compactMap { $0.topCandidates(1).first?.string }
print(lines.joined(separator: "\\n"))
"""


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
