import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(__file__))
from PIL import Image, ImageDraw
import layers

class TestLayers(unittest.TestCase):
    def _img(self):
        fd, path = tempfile.mkstemp(suffix=".png"); os.close(fd)
        img = Image.new("RGB", (400, 300), (240, 240, 240))
        d = ImageDraw.Draw(img)
        d.rectangle([10, 10, 100, 60], fill=(0, 200, 0))
        d.rectangle([200, 200, 390, 290], fill=(0, 80, 255))
        img.save(path); return path
    def test_recognize_layers(self):
        p = self._img(); r = layers.recognize(p)
        self.assertEqual(len(r["l1_framework"]), 48)
        self.assertGreater(r["l3_color"]["state_color_ratio"]["green"], 0)
        self.assertGreater(r["l3_color"]["state_color_ratio"]["blue"], 0)
        out = p + ".ann.png"; layers.annotate(p, r, out)
        self.assertTrue(os.path.getsize(out) > 0)
    def test_temporal_new_text(self):
        prev = {"l2_text": [{"text": "a"}]}
        cur = [{"text": "a"}, {"text": "b"}]
        self.assertEqual(layers.l5_temporal(prev, cur)["new_text"], ["b"])

if __name__ == "__main__":
    unittest.main()
