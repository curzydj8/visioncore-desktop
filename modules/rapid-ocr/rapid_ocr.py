"""RapidOCR wrapper for VisionCore (P0 module, 2026-12-21).

Contract (p0-spec-20261221.md):
    ocr_image(path, region=None) -> [{text, score, bbox, backend}]

- RapidOCR (rapidocr-onnxruntime) is preferred; tesseract CLI is the fallback.
- ``backend`` in every result item says which engine actually ran:
  ``"rapidocr"`` or ``"tesseract"``.  No silent substitution.
- ``region`` is ``(x0, y0, x1, y1)`` in original-image pixels.  Returned
  ``bbox`` values are axis-aligned ``[x0, y0, x1, y1]`` in original-image
  coordinates (region offset already added back).
- ``score`` is 0..1 (RapidOCR confidence, or tesseract conf/100).
- Failure discipline: if the requested/auto backend cannot run at all,
  raise -- never return a fake empty success.  An empty list means the
  engine ran and found no text.
"""

from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
import tempfile

__all__ = ["ocr_image", "available_backends"]

_ENGINE = None  # lazy RapidOCR singleton (model load is not free)


def available_backends() -> dict:
    """Report which backends are usable right now (import/binary probe)."""
    rapid = False
    try:
        import rapidocr_onnxruntime  # noqa: F401

        rapid = True
    except Exception:
        rapid = False
    return {"rapidocr": rapid, "tesseract": shutil.which("tesseract") is not None}


def _load_crop(path: str, region):
    """Return (image_for_rapidocr, temp_png_path_or_None, offset, size).

    With no region, RapidOCR/tesseract can read the file directly.
    With a region, crop via PIL (preferred) or cv2 into a temp PNG and
    also hand RapidOCR a numpy array when numpy is present.
    """
    if region is None:
        return path, None, (0, 0)
    x0, y0, x1, y1 = (int(v) for v in region)
    try:
        from PIL import Image

        with Image.open(path) as img:
            w, h = img.size
            box = (max(0, x0), max(0, y0), min(w, x1), min(h, y1))
            if box[2] <= box[0] or box[3] <= box[1]:
                raise ValueError(f"region {region} is empty/outside image {w}x{h}")
            crop = img.crop(box).convert("RGB")
            fd, tmp = tempfile.mkstemp(suffix=".png", prefix="rapid-ocr-")
            os.close(fd)
            crop.save(tmp)
            try:
                import numpy as np

                return np.asarray(crop), tmp, (box[0], box[1])
            except Exception:
                return tmp, tmp, (box[0], box[1])
    except ImportError:
        pass
    try:
        import cv2

        img = cv2.imread(path)
        if img is None:
            raise ValueError(f"cannot read image: {path}")
        h, w = img.shape[:2]
        box = (max(0, x0), max(0, y0), min(w, x1), min(h, y1))
        if box[2] <= box[0] or box[3] <= box[1]:
            raise ValueError(f"region {region} is empty/outside image {w}x{h}")
        crop = img[box[1] : box[3], box[0] : box[2]]
        fd, tmp = tempfile.mkstemp(suffix=".png", prefix="rapid-ocr-")
        os.close(fd)
        cv2.imwrite(tmp, crop)
        return crop, tmp, (box[0], box[1])
    except ImportError as exc:
        raise RuntimeError(
            "region OCR needs PIL or cv2 to crop; neither is importable"
        ) from exc


def _rapid_engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _ENGINE = RapidOCR()
    return _ENGINE


def _ocr_rapidocr(path: str, region) -> list:
    img, tmp, (ox, oy) = _load_crop(path, region)
    try:
        result, _elapse = _rapid_engine()(img)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    items = []
    for box, text, score in result or []:
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        items.append(
            {
                "text": str(text),
                "score": float(score),
                "bbox": [
                    int(min(xs)) + ox,
                    int(min(ys)) + oy,
                    int(max(xs)) + ox,
                    int(max(ys)) + oy,
                ],
                "backend": "rapidocr",
            }
        )
    return items


def _ocr_tesseract(path: str, region, lang: str) -> list:
    if shutil.which("tesseract") is None:
        raise RuntimeError("tesseract binary not found on PATH")
    _img, tmp, (ox, oy) = _load_crop(path, region)
    target = tmp if tmp else path
    try:
        proc = subprocess.run(
            ["tesseract", target, "stdout", "--psm", "6", "-l", lang, "tsv"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    if proc.returncode != 0:
        raise RuntimeError(
            f"tesseract exited {proc.returncode}: {proc.stderr.strip()[:300]}"
        )
    items = []
    reader = csv.DictReader(io.StringIO(proc.stdout), delimiter="\t")
    for row in reader:
        try:
            if int(row.get("level") or 0) != 5:
                continue
            conf = float(row.get("conf") or -1)
            text = (row.get("text") or "").strip()
            if conf < 0 or not text:
                continue
            left, top = int(row["left"]), int(row["top"])
            width, height = int(row["width"]), int(row["height"])
        except (TypeError, ValueError, KeyError):
            continue
        items.append(
            {
                "text": text,
                "score": conf / 100.0,
                "bbox": [left + ox, top + oy, left + width + ox, top + height + oy],
                "backend": "tesseract",
            }
        )
    return items


def ocr_image(path, region=None, backend: str = "auto", lang: str = "chi_sim+eng"):
    """OCR an image file (optionally only ``region``).

    backend: "auto" (RapidOCR, else tesseract), "rapidocr", or "tesseract".
    Returns [{text, score, bbox:[x0,y0,x1,y1], backend}].
    Raises FileNotFoundError for a missing image, ValueError for a bad
    region/backend, RuntimeError if no usable backend could run.
    """
    path = str(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    if region is not None and len(region) != 4:
        raise ValueError(f"region must be (x0, y0, x1, y1), got {region!r}")
    if backend == "rapidocr":
        return _ocr_rapidocr(path, region)
    if backend == "tesseract":
        return _ocr_tesseract(path, region, lang)
    if backend != "auto":
        raise ValueError(f"unknown backend {backend!r}")
    try:
        return _ocr_rapidocr(path, region)
    except Exception as rapid_exc:  # fall back, but keep the reason if both fail
        try:
            return _ocr_tesseract(path, region, lang)
        except Exception as tess_exc:
            raise RuntimeError(
                f"no OCR backend could run: rapidocr={rapid_exc!r}; "
                f"tesseract={tess_exc!r}"
            ) from tess_exc
