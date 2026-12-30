"""VisionCore eval harness (P0-1, 2026-12-30).

One command -> grounding five-dimension scores + task success rate +
per-step latency/cost breakdown, aligned with 魔搭 5.2 judging
(grounding 精度 / 动作延迟 / 任务成本 / 鲁棒性 / 真实任务泛化) and
OSWorld-G methodology (initial state + execution-based grading).

Grounding dimensions: text / element / layout / fine / refusal.
A case is {id, dimension, instruction, bbox:[x1,y1,x2,y2] in 0-1000
normalized coords, screen:{width,height}}; refusal cases have
bbox=None and the correct prediction is {"refuse": true}.
A prediction is {case_id, x, y} (0-1000) or {case_id, refuse:true}.

Task cases are definitions (initial state, instruction, checker
description); a run records per-step phase latencies
(perceive/plan/execute/verify), model calls and cost, and a boolean
checker result.  This module scores recorded runs; driving a real
desktop is the runner's job (tonight: ai machine + win-agent).

Seed data in this directory is synthetic seed only -- it exercises
the harness, it is NOT a real grounding baseline.  Real cases come
from captured desktop/browser/meeting screenshots (P0 acceptance:
>=50 per surface) and must replace the seed before any number is
reported externally.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import time
from pathlib import Path
from typing import Any, Callable

DIMENSIONS = ("text", "element", "layout", "fine", "refusal")
PHASES = ("perceive", "plan", "execute", "verify")


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil(pct / 100 * len(ordered)) - 1))
    return ordered[rank]


def validate_grounding_case(case: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(case, dict):
        return ["case must be an object"]
    if not isinstance(case.get("id"), str) or not case["id"]:
        errors.append("id must be a non-empty string")
    if case.get("dimension") not in DIMENSIONS:
        errors.append(f"dimension must be one of {DIMENSIONS}")
    if not isinstance(case.get("instruction"), str) or not case["instruction"]:
        errors.append("instruction must be a non-empty string")
    bbox = case.get("bbox")
    if case.get("dimension") == "refusal":
        if bbox is not None:
            errors.append("refusal case bbox must be null")
    else:
        if (
            not isinstance(bbox, (list, tuple))
            or len(bbox) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in bbox)
            or not (0 <= bbox[0] < bbox[2] <= 1000 and 0 <= bbox[1] < bbox[3] <= 1000)
        ):
            errors.append("bbox must be [x1,y1,x2,y2] within 0..1000, x1<x2, y1<y2")
    return errors


def score_grounding(cases: list[dict], predictions: list[dict]) -> dict[str, Any]:
    """Score predictions against cases; missing prediction = wrong."""
    by_id = {p.get("case_id"): p for p in predictions if isinstance(p, dict)}
    per_dim: dict[str, dict[str, Any]] = {
        d: {"total": 0, "correct": 0, "centre_distances": []} for d in DIMENSIONS
    }
    details = []
    for case in cases:
        errors = validate_grounding_case(case)
        if errors:
            raise ValueError(f"invalid grounding case {case.get('id')!r}: {errors}")
        dim = per_dim[case["dimension"]]
        dim["total"] += 1
        pred = by_id.get(case["id"]) or {}
        correct = False
        distance = None
        if case["dimension"] == "refusal":
            correct = pred.get("refuse") is True
        elif pred.get("refuse") is not True:
            x, y = pred.get("x"), pred.get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                x1, y1, x2, y2 = case["bbox"]
                correct = x1 <= x <= x2 and y1 <= y <= y2
                distance = math.hypot(x - (x1 + x2) / 2, y - (y1 + y2) / 2)
                dim["centre_distances"].append(distance)
        dim["correct"] += int(correct)
        details.append(
            {"case_id": case["id"], "dimension": case["dimension"],
             "correct": correct, "centre_distance_norm": distance}
        )
    summary: dict[str, Any] = {}
    total = correct_total = 0
    for name, dim in per_dim.items():
        total += dim["total"]
        correct_total += dim["correct"]
        summary[name] = {
            "total": dim["total"],
            "correct": dim["correct"],
            "accuracy": (dim["correct"] / dim["total"]) if dim["total"] else None,
            "mean_centre_distance_norm": (
                statistics.fmean(dim["centre_distances"])
                if dim["centre_distances"] else None
            ),
        }
    summary["overall"] = {
        "total": total,
        "correct": correct_total,
        "accuracy": (correct_total / total) if total else None,
    }
    return {"dimensions": summary, "details": details}


def score_task_runs(runs: list[dict]) -> dict[str, Any]:
    """Aggregate recorded task runs: success, phase latency, cost.

    Run: {task_id, success: bool, steps: [{phase_ms:{perceive,plan,
    execute,verify}, model_calls:int, cost_usd:float}], error?:str}
    A run with success missing counts as failed (never default-pass).
    """
    phase_ms: dict[str, list[float]] = {phase: [] for phase in PHASES}
    step_total_ms: list[float] = []
    model_calls = 0
    cost_usd = 0.0
    successes = 0
    for run in runs:
        successes += int(run.get("success") is True)
        for step in run.get("steps") or []:
            phases = step.get("phase_ms") or {}
            step_sum = 0.0
            for phase in PHASES:
                value = phases.get(phase)
                if isinstance(value, (int, float)) and value >= 0:
                    phase_ms[phase].append(float(value))
                    step_sum += float(value)
            step_total_ms.append(step_sum)
            model_calls += int(step.get("model_calls") or 0)
            cost_usd += float(step.get("cost_usd") or 0.0)
    return {
        "tasks_total": len(runs),
        "tasks_success": successes,
        "success_rate": (successes / len(runs)) if runs else None,
        "steps_total": len(step_total_ms),
        "model_calls_total": model_calls,
        "cost_usd_total": round(cost_usd, 6),
        "cost_usd_per_task": round(cost_usd / len(runs), 6) if runs else None,
        "latency_ms": {
            phase: {
                "p50": _percentile(values, 50),
                "p95": _percentile(values, 95),
                "mean": statistics.fmean(values) if values else None,
            }
            for phase, values in phase_ms.items()
        },
        "step_latency_ms": {
            "p50": _percentile(step_total_ms, 50),
            "p95": _percentile(step_total_ms, 95),
        },
    }


def reload_query_bench(
    query: Callable[[], Any], repeats: int = 20
) -> dict[str, Any]:
    """P0-5 falsification design: time a scoped query N times.

    First call is reported separately as cold (post-reload), the rest
    as warm.  Acceptance: warm P95 < 500ms, or report the real number
    and locate the bottleneck.  `query` is injected so the same bench
    runs against MockBackend locally and win-agent HTTP on the guest.
    """
    if repeats < 2:
        raise ValueError("repeats must be >= 2 (cold + warm)")
    timings: list[float] = []
    counts: list[Any] = []
    for _ in range(repeats):
        began = time.monotonic()
        result = query()
        timings.append((time.monotonic() - began) * 1000)
        counts.append(
            result.get("count") if isinstance(result, dict) else None
        )
    warm = timings[1:]
    return {
        "repeats": repeats,
        "cold_ms": timings[0],
        "warm_p50_ms": _percentile(warm, 50),
        "warm_p95_ms": _percentile(warm, 95),
        "warm_max_ms": max(warm),
        "counts": counts,
        "acceptance_p95_lt_500ms": (_percentile(warm, 95) or 0) < 500,
    }


def render_report(
    grounding: dict[str, Any] | None,
    tasks: dict[str, Any] | None,
    bench: dict[str, Any] | None = None,
) -> str:
    lines = ["# VisionCore eval report", ""]
    if grounding:
        lines += ["## Grounding (five dimensions)", "",
                  "| dimension | correct/total | accuracy | mean centre dist (norm) |",
                  "|---|---|---|---|"]
        for name in (*DIMENSIONS, "overall"):
            dim = grounding["dimensions"][name]
            acc = f"{dim['accuracy']:.1%}" if dim["accuracy"] is not None else "-"
            dist = dim.get("mean_centre_distance_norm")
            lines.append(
                f"| {name} | {dim['correct']}/{dim['total']} | {acc} | "
                f"{dist:.1f} |" if dist is not None else
                f"| {name} | {dim['correct']}/{dim['total']} | {acc} | - |"
            )
        lines.append("")
    if tasks:
        lines += ["## Tasks", "",
                  f"- success: {tasks['tasks_success']}/{tasks['tasks_total']}"
                  f" ({tasks['success_rate']:.1%})" if tasks["success_rate"] is not None
                  else "- success: no runs",
                  f"- steps: {tasks['steps_total']}, model calls: "
                  f"{tasks['model_calls_total']}, cost: ${tasks['cost_usd_total']}"
                  f" (${tasks['cost_usd_per_task']}/task)",
                  "- latency p50/p95 ms by phase:"]
        for phase in PHASES:
            lat = tasks["latency_ms"][phase]
            lines.append(f"  - {phase}: {lat['p50']} / {lat['p95']}")
        lines.append(
            f"  - step total: {tasks['step_latency_ms']['p50']} / "
            f"{tasks['step_latency_ms']['p95']}"
        )
        lines.append("")
    if bench:
        lines += ["## Reload scoped-query bench", "",
                  f"- cold: {bench['cold_ms']:.1f}ms, warm p50/p95/max: "
                  f"{bench['warm_p50_ms']:.1f}/{bench['warm_p95_ms']:.1f}/"
                  f"{bench['warm_max_ms']:.1f}ms over {bench['repeats']} runs",
                  f"- acceptance (warm p95 < 500ms): "
                  f"{bench['acceptance_p95_lt_500ms']}", ""]
    return "\n".join(lines)


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VisionCore eval harness")
    parser.add_argument("--grounding", help="grounding cases JSON")
    parser.add_argument("--predictions", help="predictions JSON")
    parser.add_argument("--task-runs", help="recorded task runs JSON")
    parser.add_argument("--out", help="write markdown report here")
    args = parser.parse_args(argv)

    grounding = tasks = None
    if args.grounding and args.predictions:
        grounding = score_grounding(
            _load_json(args.grounding), _load_json(args.predictions)
        )
    if args.task_runs:
        tasks = score_task_runs(_load_json(args.task_runs))
    report = render_report(grounding, tasks)
    print(report)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
