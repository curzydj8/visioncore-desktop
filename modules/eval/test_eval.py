"""Tests for eval.py (P0-1 harness)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import eval as vc_eval

HERE = Path(__file__).parent


class GroundingTests(unittest.TestCase):
    def test_seed_cases_valid_and_five_dimensions(self) -> None:
        cases = json.loads((HERE / "grounding_seed.json").read_text("utf-8"))
        self.assertEqual(len(cases), 25)
        for case in cases:
            self.assertEqual(vc_eval.validate_grounding_case(case), [], case["id"])
        dims = {case["dimension"] for case in cases}
        self.assertEqual(dims, set(vc_eval.DIMENSIONS))

    def test_perfect_predictions_score_100(self) -> None:
        cases = json.loads((HERE / "grounding_seed.json").read_text("utf-8"))
        preds = []
        for case in cases:
            if case["dimension"] == "refusal":
                preds.append({"case_id": case["id"], "refuse": True})
            else:
                x1, y1, x2, y2 = case["bbox"]
                preds.append({"case_id": case["id"],
                              "x": (x1 + x2) / 2, "y": (y1 + y2) / 2})
        result = vc_eval.score_grounding(cases, preds)
        self.assertEqual(result["dimensions"]["overall"]["accuracy"], 1.0)

    def test_miss_refusal_and_missing_prediction(self) -> None:
        cases = [
            {"id": "a", "dimension": "text", "instruction": "x",
             "bbox": [0, 0, 100, 100]},
            {"id": "b", "dimension": "refusal", "instruction": "y", "bbox": None},
            {"id": "c", "dimension": "fine", "instruction": "z",
             "bbox": [500, 500, 520, 520]},
        ]
        preds = [
            {"case_id": "a", "x": 500, "y": 500},          # miss
            {"case_id": "b", "x": 10, "y": 10},            # should refuse
            # c missing entirely
        ]
        result = vc_eval.score_grounding(cases, preds)
        self.assertEqual(result["dimensions"]["overall"]["correct"], 0)
        self.assertEqual(result["dimensions"]["refusal"]["accuracy"], 0.0)

    def test_invalid_case_raises(self) -> None:
        with self.assertRaises(ValueError):
            vc_eval.score_grounding(
                [{"id": "x", "dimension": "text", "instruction": "i",
                  "bbox": [900, 0, 100, 100]}], []
            )


class TaskRunTests(unittest.TestCase):
    def test_aggregation(self) -> None:
        runs = [
            {"task_id": "t1", "success": True, "steps": [
                {"phase_ms": {"perceive": 100, "plan": 2000,
                              "execute": 100, "verify": 50},
                 "model_calls": 1, "cost_usd": 0.01},
                {"phase_ms": {"perceive": 100, "plan": 0,
                              "execute": 100, "verify": 50},
                 "model_calls": 0, "cost_usd": 0.0},
            ]},
            {"task_id": "t2", "success": False, "steps": [
                {"phase_ms": {"perceive": 300, "plan": 3000,
                              "execute": 100, "verify": 50},
                 "model_calls": 1, "cost_usd": 0.02},
            ]},
            {"task_id": "t3", "steps": []},  # missing success = failed
        ]
        result = vc_eval.score_task_runs(runs)
        self.assertEqual(result["tasks_success"], 1)
        self.assertAlmostEqual(result["success_rate"], 1 / 3)
        self.assertEqual(result["model_calls_total"], 2)
        self.assertAlmostEqual(result["cost_usd_total"], 0.03)
        self.assertEqual(result["latency_ms"]["plan"]["p95"], 3000)

    def test_tasks_seed_has_20_definitions(self) -> None:
        tasks = json.loads((HERE / "tasks_seed.json").read_text("utf-8"))
        self.assertEqual(len(tasks), 20)
        self.assertTrue(all(t["checker"] for t in tasks))


class BenchAndReportTests(unittest.TestCase):
    def test_reload_bench_cold_vs_warm(self) -> None:
        calls = {"n": 0}

        def query() -> dict:
            calls["n"] += 1
            return {"count": 42}

        bench = vc_eval.reload_query_bench(query, repeats=20)
        self.assertEqual(calls["n"], 20)
        self.assertEqual(bench["counts"], [42] * 20)
        self.assertTrue(bench["acceptance_p95_lt_500ms"])

    def test_report_renders(self) -> None:
        grounding = vc_eval.score_grounding(
            [{"id": "a", "dimension": "text", "instruction": "x",
              "bbox": [0, 0, 100, 100]}],
            [{"case_id": "a", "x": 50, "y": 50}],
        )
        tasks = vc_eval.score_task_runs(
            [{"task_id": "t", "success": True, "steps": []}]
        )
        report = vc_eval.render_report(grounding, tasks)
        self.assertIn("Grounding", report)
        self.assertIn("success: 1/1", report)


if __name__ == "__main__":
    unittest.main()
