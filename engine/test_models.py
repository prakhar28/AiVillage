"""CLI smoke test suite for engine/models.py (Gemini primary + Ollama failover + $2.00 budget guard).

Runs 3 end-to-end checks:
1. Normal call for role="searcher" with a JSON schema prompt -> prints model used,
   parsed JSON, and confirms a new usage record was appended to world/reports/usage.jsonl.
2. Failover test -> uses an invalid Gemini API key and verifies clean failover to
   local Ollama with failed_over=True.
3. Budget guard test -> seeds today's UTC spend above daily_budget_usd ($2.00) in an isolated
   usage log and confirms Gemini is skipped automatically (and BudgetExceededError is
   raised when no local Ollama provider exists).
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engine.models import (  # noqa: E402
    BudgetExceededError,
    ModelClient,
    utc_now_iso,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

JOB_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role_summary": {"type": "string"},
        "fit_score": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["role_summary", "fit_score", "reason"],
}

JOB_PROMPT = (
    "Evaluate this engineering role for a Senior Full-Stack & React Native engineer and return JSON "
    "with keys 'role_summary' (string), 'fit_score' (number 1-10), and 'reason' (one short sentence): "
    "'Senior Full-Stack Engineer (React, TypeScript, Next.js, Node.js, Applied AI) in New York, NY'."
)

REQUIRED_USAGE_KEYS = {
    "timestamp",
    "role",
    "provider",
    "model",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "latency_ms",
    "failed_over",
}


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    return len([line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])


def test_1_normal_searcher_json_call() -> None:
    print("\n=== Test 1: Normal Searcher JSON Call + Usage Logging ===")
    client = ModelClient()
    usage_path = client.usage_path
    before_count = _count_lines(usage_path)

    result = client.call(
        role="searcher",
        prompt=JOB_PROMPT,
        system="You are AiVillage Searcher. Always return concise, valid JSON.",
        json_schema=JOB_JSON_SCHEMA,
        temperature=0.2,
    )

    print(
        f"Provider: {result['provider']} | Model: {result['model']} | "
        f"Tokens: {result['tokens_in']} in / {result['tokens_out']} out | "
        f"Cost: ${result['cost_usd']:.6f} | Failed over: {result['failed_over']}"
    )
    print("Parsed JSON:", json.dumps(result["json"], indent=2))

    assert isinstance(result["text"], str) and result["text"].strip(), "Empty text returned"
    assert isinstance(result["json"], dict), "Expected parsed JSON dict"
    for key in ("role_summary", "fit_score", "reason"):
        assert key in result["json"], f"Missing key '{key}' in parsed JSON: {result['json']}"

    after_count = _count_lines(usage_path)
    assert after_count == before_count + 1, (
        f"Expected usage.jsonl line count {before_count + 1}, got {after_count}"
    )

    last_line = [
        line for line in usage_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ][-1]
    last_record = json.loads(last_line)
    missing = REQUIRED_USAGE_KEYS - set(last_record.keys())
    assert not missing, f"Usage log missing fields: {missing}"
    assert last_record["role"] == "searcher"
    assert last_record["provider"] == result["provider"]
    assert last_record["model"] == result["model"]
    print(f"PASS Test 1: Appended valid usage line #{after_count} to {usage_path}")


def test_2_gemini_to_ollama_failover() -> None:
    print("\n=== Test 2: Invalid Gemini Key -> Automatic Local Ollama Failover ===")
    with tempfile.TemporaryDirectory(prefix="aivillage_failover_") as tmp_dir:
        tmp_usage = Path(tmp_dir) / "usage.jsonl"
        client = ModelClient(
            gemini_api_key="invalid-gemini-api-key-for-smoke-test",
            usage_path=tmp_usage,
        )

        result = client.call(
            role="searcher",
            prompt=JOB_PROMPT,
            system="You are AiVillage Searcher. Always return concise, valid JSON.",
            json_schema=JOB_JSON_SCHEMA,
            temperature=0.2,
        )

        print(
            f"Provider: {result['provider']} | Model: {result['model']} | "
            f"Cost: ${result['cost_usd']:.6f} | Failed over: {result['failed_over']}"
        )
        assert result["provider"] == "ollama", (
            f"Expected ollama failover, got {result['provider']}"
        )
        assert result["failed_over"] is True, "Expected failed_over=True"
        assert result["cost_usd"] == 0.0, "Expected Ollama cost_usd=0.0"
        assert isinstance(result["json"], dict), "Expected parsed JSON dict on failover"
        assert _count_lines(tmp_usage) == 1, "Expected 1 usage line logged for failover call"
        print("PASS Test 2: Cleanly failed over from Gemini to local Ollama with failed_over=True")


def test_3_hard_daily_budget_guard() -> None:
    print("\n=== Test 3: Hard Daily Budget Guard Skips Paid Gemini Automatically ===")
    with tempfile.TemporaryDirectory(prefix="aivillage_budget_") as tmp_dir:
        tmp_usage = Path(tmp_dir) / "usage.jsonl"
        # Pre-seed today's UTC spend above the $2.00 daily budget cap
        seeded_entry = {
            "timestamp": utc_now_iso(),
            "role": "tailor",
            "provider": "gemini",
            "model": "gemini-3.5-flash",
            "tokens_in": 400000,
            "tokens_out": 200000,
            "cost_usd": 2.15,
            "latency_ms": 1200,
            "failed_over": False,
        }
        tmp_usage.write_text(json.dumps(seeded_entry) + "\n", encoding="utf-8")

        client = ModelClient(
            gemini_api_key="should-never-be-called-when-over-budget",
            usage_path=tmp_usage,
            daily_budget_usd=2.00,
        )

        gemini_calls: list[str] = []

        def forbidden_gemini_call(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
            gemini_calls.append("CALLED")
            raise AssertionError("Paid Gemini provider was called despite exceeding daily budget!")

        client._call_gemini = forbidden_gemini_call  # type: ignore[method-assign]

        result = client.call(
            role="searcher",
            prompt=JOB_PROMPT,
            system="You are AiVillage Searcher. Always return concise, valid JSON.",
            json_schema=JOB_JSON_SCHEMA,
            temperature=0.2,
        )

        print(
            f"Today spend before call: $2.15 >= $2.00 | Gemini attempts: {len(gemini_calls)} | "
            f"Routed to: {result['provider']}:{result['model']} | Failed over: {result['failed_over']}"
        )
        assert len(gemini_calls) == 0, "Gemini should never have been attempted"
        assert result["provider"] == "ollama", (
            f"Expected direct route to ollama, got {result['provider']}"
        )
        assert result["failed_over"] is True, "Expected failed_over=True when primary Gemini skipped"
        assert result["cost_usd"] == 0.0, "Expected $0.00 cost on local Ollama"
        assert isinstance(result["json"], dict), "Expected valid parsed JSON"

        paid_only_client = ModelClient(
            gemini_api_key="paid-only-key",
            usage_path=tmp_usage,
            daily_budget_usd=2.00,
            config_override={
                "daily_budget_usd": 2.00,
                "models": {"roles": {"searcher": ["gemini:gemini-3.5-flash-lite"]}},
            },
        )
        paid_only_client._call_gemini = forbidden_gemini_call  # type: ignore[method-assign]
        try:
            paid_only_client.call(role="searcher", prompt="Hello")
            raise AssertionError("Expected BudgetExceededError when no local fallback exists")
        except BudgetExceededError as exc:
            print(f"Confirmed BudgetExceededError on paid-only role: {exc}")

        print("PASS Test 3: Budget guard skipped paid Gemini and enforced BudgetExceededError")


def main() -> int:
    test_1_normal_searcher_json_call()
    test_2_gemini_to_ollama_failover()
    test_3_hard_daily_budget_guard()
    print("\nALL 3 MODEL CLIENT SMOKE TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
