"""Automated 20-case golden evaluation suite for Agent 2 (Filter & Form Inspector).

Runs purely in-memory against engine/evals/fixtures/filter_golden_20.json without
touching world/tasks/ or making external network requests.

Usage:
  python -m engine.evals.eval_filter
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from engine.agents.filter import evaluate_candidate_deterministic, load_preferences

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "filter_golden_20.json"


def run_eval(fixture_path: Path = FIXTURE_PATH) -> dict[str, Any]:
    cases = json.loads(fixture_path.read_text(encoding="utf-8"))
    preferences = load_preferences()

    tp = fp = tn = fn = 0
    sponsorship_checked = 0
    sponsorship_exact = 0
    failures: list[dict[str, Any]] = []

    for case in cases:
        result = evaluate_candidate_deterministic(case, preferences)
        expected_pass = bool(case["expected_pass"])
        actual_pass = bool(result["passed"])

        if expected_pass and actual_pass:
            tp += 1
        elif not expected_pass and actual_pass:
            fp += 1
        elif not expected_pass and not actual_pass:
            tn += 1
        else:
            fn += 1

        # Sponsorship-tag accuracy evaluated on all valid matches (and explicit sponsorship drops)
        exp_sp = case.get("expected_sponsorship_status")
        act_sp = result["sponsorship_status"]
        sp_ok = True
        if expected_pass and exp_sp:
            sponsorship_checked += 1
            if act_sp == exp_sp:
                sponsorship_exact += 1
            else:
                sp_ok = False

        if actual_pass != expected_pass or not sp_ok:
            failures.append(
                {
                    "id": case["id"],
                    "company": case["company"],
                    "role": case["role"],
                    "expected_pass": expected_pass,
                    "actual_pass": actual_pass,
                    "expected_sponsorship": exp_sp,
                    "actual_sponsorship": act_sp,
                    "drop_reasons": result["drop_reasons"],
                }
            )

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    sp_accuracy = sponsorship_exact / sponsorship_checked if sponsorship_checked > 0 else 1.0

    return {
        "total": len(cases),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "sponsorship_accuracy": sp_accuracy,
        "sponsorship_exact": sponsorship_exact,
        "sponsorship_checked": sponsorship_checked,
        "failures": failures,
    }


def main() -> int:
    metrics = run_eval()
    print("=== AiVillage Filter Golden Eval (20 cases) ===")
    print(
        f"Confusion Matrix: TP={metrics['tp']} FP={metrics['fp']} "
        f"TN={metrics['tn']} FN={metrics['fn']} (Total={metrics['total']})"
    )
    print(f"Precision:                {metrics['precision'] * 100:.1f}%")
    print(f"Recall:                   {metrics['recall'] * 100:.1f}%")
    print(
        f"Sponsorship-Tag Accuracy: {metrics['sponsorship_accuracy'] * 100:.1f}% "
        f"({metrics['sponsorship_exact']}/{metrics['sponsorship_checked']})"
    )

    if metrics["failures"]:
        print("\nPer-Case Failures:")
        for f in metrics["failures"]:
            print(
                f"  - {f['id']} ({f['company']} — {f['role']}): "
                f"expected_pass={f['expected_pass']} actual_pass={f['actual_pass']} | "
                f"expected_sp={f['expected_sponsorship']} actual_sp={f['actual_sponsorship']} | "
                f"reasons={f['drop_reasons']}"
            )
    else:
        print("\nPer-Case Failures: None (20/20 passed!)")

    assert metrics["precision"] >= 0.90, f"Precision {metrics['precision']:.3f} < 0.90"
    assert metrics["recall"] >= 0.90, f"Recall {metrics['recall']:.3f} < 0.90"
    print("\nPASS: Filter eval gate cleared (Precision >= 90%, Recall >= 90%).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
