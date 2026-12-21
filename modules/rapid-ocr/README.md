# VisionCore RapidOCR (P0 module C, 2026-12-21)

Wrapper per `p0-spec-20261221.md`: RapidOCR preferred, tesseract fallback,
backend labelled in every result. Independent module; nothing else touched.

## API

```python
from rapid_ocr import ocr_image, available_backends

ocr_image(path, region=None, backend="auto", lang="chi_sim+eng")
# -> [{"text": str, "score": 0..1, "bbox": [x0, y0, x1, y1],
#      "backend": "rapidocr" | "tesseract"}]
```

- `region=(x0, y0, x1, y1)` in original-image pixels; returned `bbox` is
  axis-aligned and already offset back to original coordinates.
- `backend="auto"`: RapidOCR first; on any RapidOCR failure, tesseract.
  If both fail, raises `RuntimeError` with both reasons (no fake empty
  success). Empty list = engine ran, found no text.
- Missing file -> `FileNotFoundError`; bad region/backend -> `ValueError`.
- RapidOCR engine is a lazy singleton (model load once per process).

## Install (ai machine, verified 2026-12-21)

ai: Python 3.14.4, system PIL 12.1.1 / numpy 2.3.5 / cv2 4.10.0,
tesseract 5.5.0 (chi_sim+eng), onnxruntime 1.32.0 already in `~/.local`
(cp314 wheel exists — the feared "no wheel for 3.14" did not materialise).

```bash
pip3 install --user --break-system-packages --no-deps \
    rapidocr-onnxruntime pyclipper Shapely
# installed: rapidocr-onnxruntime 1.2.3, pyclipper 1.4.0, Shapely 2.2.0
```

Why those flags: Ubuntu PEP 668 blocks plain `--user`; `--no-deps` avoids
pulling opencv-python 5.x (79 MB) over the working system cv2 4.10 — every
other dependency (onnxruntime/numpy/Pillow/PyYAML/six) was already present.
On a bare machine, plain `pip install rapidocr-onnxruntime` in a venv is
the normal route.

## Tests

```bash
python3 -m unittest test_rapid_ocr -v   # 7 tests
```

PIL-generated text image (falls back to an existing VisionCore screenshot
if PIL is absent). Verified both ways: this VM (no RapidOCR -> auto lands
on tesseract, explicit rapidocr raises) 7/7; ai machine (RapidOCR present,
auto asserted `backend="rapidocr"`) 7/7.

## Real-machine evidence (ai, 2026-12-21 22:03 CST)

`DISPLAY=:0 scrot` of the real XFCE desktop (1024x768, panel + icons;
screenshot kept on ai at `/tmp/rapid-ocr-p0/desktop.png`):

| run | time | items | text (first 200 chars) |
|---|---|---|---|
| rapidocr full (cold, incl. model load) | 0.51s | 9 | `X Applications = \| @ virt-manager \| 2026-12-21 \| 22:03 \| dawei \| Home \| File System \| Trash \| WemeetApp` |
| rapidocr full (warm) | 0.21s | 9 | same |
| rapidocr region (0,0,1024,384) | 0.42s | 8 | `X Applications = \| 2026-12-21 \| virt-manager \| 22:03 \| dawei \| Home \| File System \| Trash` |
| tesseract full | 0.50s | 16 | `% \| Applications \| = \| % \| virt-manager \| \| \| 20503 \| dawei \| \| \| Home \| 面 \| Trash \| 图 \| WemeetApp \| m=: \| BOR` |
| tesseract region (0,0,1024,384) | 0.43s | 13 | `% \| Applications \| = \| % \| virt-manager \| \| \| 20503 \| dawei \| \| \| Home \| L \| Trash \| \|` |
| auto full | 0.25s | 9 | same as rapidocr, `backend="rapidocr"` |

Verdict on this frame: RapidOCR read the panel date/time and the
"File System" icon correctly at score 0.75-0.89; tesseract garbled the
date to `20503`, missed "File System", and emitted junk symbol items.
Warm RapidOCR (0.21s) is also ~2.4x faster than tesseract (0.50s) here.

Chinese check (PIL-rendered `VisionCore 中间层会议助手 / 举手发言 请打开麦克风`,
Noto Sans CJK, ai): RapidOCR 1.25s cold, exact phrases
(`中间层会议助手` 0.858, `举手发言请打开麦克风` 0.864); tesseract 0.40s,
per-character fragments and `举手发言` partly garbled to `SERS`.

Caveats: one mostly-empty desktop frame + one rendered Chinese image —
not a meeting-window benchmark. Small panel text scores ~0.75-0.89, so
downstream should keep the score and not treat OCR text as ground truth.
