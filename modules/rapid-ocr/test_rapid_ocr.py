"""Tests for rapid_ocr. Run: python3 -m unittest test_rapid_ocr -v

Generates a text image with PIL when available; otherwise falls back to an
existing VisionCore screenshot for the tesseract path.  RapidOCR is not
required: on a machine without it, "auto" must land on tesseract and say so.
"""

import os
import tempfile
import unittest

from rapid_ocr import available_backends, ocr_image

TEXT = "VisionCore OCR 12345"
SCREENSHOT = os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "desktop-2115.png"
)


def make_image(path):
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (900, 300), "white")
    draw = ImageDraw.Draw(img)
    font = None
    for cand in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if os.path.exists(cand):
            font = ImageFont.truetype(cand, 56)
            break
    if font is None:
        try:
            font = ImageFont.load_default(size=56)
        except TypeError:
            font = ImageFont.load_default()
    draw.text((40, 60), TEXT, fill="black", font=font)
    draw.text((40, 170), "Hello RapidOCR", fill="black", font=font)
    img.save(path)
    return path


class RapidOcrTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backends = available_backends()
        cls.tmp = tempfile.mkdtemp(prefix="rapid-ocr-test-")
        cls.img = os.path.join(cls.tmp, "text.png")
        try:
            make_image(cls.img)
            cls.generated = True
        except ImportError:
            cls.generated = False
            cls.img = os.path.normpath(SCREENSHOT)

    def assert_schema(self, items):
        self.assertIsInstance(items, list)
        for it in items:
            self.assertEqual(set(it), {"text", "score", "bbox", "backend"})
            self.assertIsInstance(it["text"], str)
            self.assertGreaterEqual(it["score"], 0.0)
            self.assertLessEqual(it["score"], 1.0)
            self.assertEqual(len(it["bbox"]), 4)
            self.assertLess(it["bbox"][0], it["bbox"][2])
            self.assertLess(it["bbox"][1], it["bbox"][3])
            self.assertIn(it["backend"], ("rapidocr", "tesseract"))

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            ocr_image(os.path.join(self.tmp, "nope.png"))

    def test_bad_backend_raises(self):
        with self.assertRaises(ValueError):
            ocr_image(self.img, backend="magic")

    def test_auto_backend_and_text(self):
        if not any(self.backends.values()):
            self.skipTest("no OCR backend available")
        items = ocr_image(self.img)
        self.assert_schema(items)
        self.assertTrue(items, "engine ran but found no text in a text image")
        expected = "rapidocr" if self.backends["rapidocr"] else "tesseract"
        self.assertTrue(all(it["backend"] == expected for it in items))
        if self.generated:
            joined = " ".join(it["text"] for it in items)
            self.assertIn("12345", joined)

    def test_tesseract_explicit(self):
        if not self.backends["tesseract"]:
            self.skipTest("tesseract not installed")
        items = ocr_image(self.img, backend="tesseract")
        self.assert_schema(items)
        self.assertTrue(all(it["backend"] == "tesseract" for it in items))
        if self.generated:
            self.assertIn("12345", " ".join(it["text"] for it in items))

    def test_rapidocr_explicit(self):
        if self.backends["rapidocr"]:
            items = ocr_image(self.img, backend="rapidocr")
            self.assert_schema(items)
            self.assertTrue(all(it["backend"] == "rapidocr" for it in items))
            if self.generated:
                self.assertIn("12345", " ".join(it["text"] for it in items))
        else:
            with self.assertRaises(Exception):
                ocr_image(self.img, backend="rapidocr")

    def test_region_offset(self):
        if not self.generated or not any(self.backends.values()):
            self.skipTest("needs generated image + a backend")
        # Text starts at x=40; crop from x=20 -> bboxes must be >= 20 and
        # still in original coordinates (not crop-relative, which would
        # put the first word near x=20..60 either way, so also check the
        # word is found at all inside the region).
        items = ocr_image(self.img, region=(20, 40, 880, 150))
        self.assert_schema(items)
        self.assertTrue(items)
        self.assertTrue(all(it["bbox"][0] >= 20 for it in items))
        self.assertTrue(all(it["bbox"][1] >= 40 for it in items))

    def test_empty_region_raises(self):
        if not self.generated:
            self.skipTest("needs generated image")
        with self.assertRaises((ValueError, RuntimeError)):
            ocr_image(self.img, region=(5000, 5000, 5100, 5100))


if __name__ == "__main__":
    unittest.main()
