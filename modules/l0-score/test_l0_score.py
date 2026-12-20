"""SYNTHETIC ONLY tests for l0_score.py.

Real validation on ai is pending. These tests do not claim real-frame
performance.
"""

import unittest

import numpy as np

from l0_score import (
    EdgeHistory,
    evaluate,
    extract_lines,
    make_frame,
    rescore_v3,
    run_scenario,
)


def line_frame(box, jitter=0):
    x0, y0, x1, y1 = box
    return (
        [{"y": y0 + jitter, "x0": x0, "x1": x1, "length": x1 - x0},
         {"y": y1 + jitter, "x0": x0, "x1": x1, "length": x1 - x0}],
        [{"x": x0 + jitter, "y0": y0, "y1": y1, "length": y1 - y0},
         {"x": x1 + jitter, "y0": y0, "y1": y1, "length": y1 - y0}],
    )


class SyntheticL0Tests(unittest.TestCase):
    def test_history_persistence_and_jitter(self):
        box = [100, 100, 520, 400]
        persistent = EdgeHistory()
        one_frame = EdgeHistory()
        for i in range(6):
            h, v = line_frame(box, (-1, 0, 1, 0, -2, 2)[i])
            persistent.add_frame(h, v)
            # one-frame case: border present in only 1 of 6 history frames
            if i == 5:
                one_frame.add_frame(h, v)
            else:
                one_frame.add_frame([], [])
        a = persistent.historical_support(box)
        b = one_frame.historical_support(box)
        self.assertGreater(np.mean(a["hist_coverage"]), np.mean(b["hist_coverage"]))
        self.assertGreater(np.mean(a["persistence"]), np.mean(b["persistence"]))
        self.assertGreater(np.mean(a["hist_coverage"]), 0.7)

    def test_occlusion_survival(self):
        box = [100, 100, 520, 400]
        history = EdgeHistory()
        for _ in range(5):
            h, v = line_frame(box)
            history.add_frame(h, v)
        weak_h = [{"y": 100, "x0": 100, "x1": 520, "length": 420}]
        weak_v = [{"x": 100, "y0": 100, "y1": 400, "length": 300}]
        candidate = [{"box": box, "source": "line_pair",
                      "score": 0.5, "rectangularity": 0.9}]
        kept = rescore_v3(candidate, weak_h, weak_v, (800, 600), history)
        cold = rescore_v3(candidate, weak_h, weak_v, (800, 600), None)
        self.assertTrue(kept)
        self.assertGreater(kept[0]["score_v3"], 0.45)
        self.assertTrue(not cold or cold[0]["score_v3"] < kept[0]["score_v3"])

    def test_spurious_and_cold_start(self):
        real = [100, 100, 520, 400]
        spurious = [600, 120, 980, 450]
        history = EdgeHistory()
        h, v = line_frame(real)
        for _ in range(3):
            history.add_frame(h, v)
        sh, sv = line_frame(spurious)
        candidate = [{"box": spurious, "source": "line_pair",
                      "score": 0.5, "rectangularity": 0.9}]
        mature = rescore_v3(candidate, sh, sv, (1100, 700), history)
        cold = rescore_v3(candidate, sh, sv, (1100, 700), None)
        self.assertFalse(mature)
        self.assertTrue(cold)

    def test_end_to_end_and_determinism(self):
        size = (1024, 768)
        truth = [[60, 100, 500, 430], [550, 180, 990, 650]]
        specs = []
        for i in range(6):
            jitter = (-2, -1, 0, 1, 2, 0)[i]
            windows = [[x0 + jitter, y0 + jitter, x1 + jitter, y1 + jitter]
                       for x0, y0, x1, y1 in truth]
            specs.append({
                "size": size,
                "windows": windows,
                "occluders": [[380, 330, 530, 500]] if i == 5 else [],
                "clutter": [(truth[0], 8), (truth[1], 8)],
                "seed": 20 + i,
            })
        a = run_scenario(specs)[-1]
        b = run_scenario(specs)[-1]
        ma, mb = evaluate(a, truth), evaluate(b, truth)
        self.assertEqual(ma, mb)
        self.assertEqual(ma["recall@0.5"], 1.0)
        self.assertGreaterEqual(ma["precision@0.5"], 0.5)
        print("\nSynthetic metrics table")
        print("threshold   precision   recall   candidates")
        print(f"0.5         {ma['precision@0.5']:.3f}       "
              f"{ma['recall@0.5']:.3f}    {len(a)}")
        print(f"0.8         {ma['precision@0.8']:.3f}       "
              f"{ma['recall@0.8']:.3f}    {len(a)}")

    def test_blank_safe(self):
        blank = np.full((768, 1024), 40, dtype=np.uint8)
        hs, vs = extract_lines(blank)
        out = rescore_v3([], hs, vs, (1024, 768), EdgeHistory())
        self.assertEqual(out, [])


if __name__ == "__main__":
    unittest.main()
