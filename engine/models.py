"""Provider-agnostic model client for AiVillage (Day 3).

Features:
- Gemini primary via the official `google-genai` SDK.
- Local LM Studio failover via OpenAI-compatible `httpx.post(f"{LMSTUDIO_BASE_URL}/chat/completions", ...)`.
- Optional Ollama local support retained for flexibility.
- Structured JSON responses (`response_mime_type="application/json"` / `response_format`).
- Hard UTC daily budget guard reading `world/reports/usage.jsonl` before any paid call.
- Crash-safe atomic usage logging (`.tmp` -> `os.replace()`) after every successful call.

Architectural invariant:
No publish or posting functions exist anywhere in engine/.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from dotenv import load_dotenv
from google import genai
from google.genai import types as genai_types

logger = logging.getLogger("aivillage.models")

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_LMSTUDIO_BASE_URL = "http://localhost:1234/v1"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_DAILY_BUDGET_USD = 1.00

LOCAL_PROVIDERS: frozenset[str] = frozenset({"lmstudio", "ollama"})
SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"gemini", "lmstudio", "ollama"})

# Estimated USD pricing per 1,000,000 tokens: (input_per_1m, output_per_1m)
# Local LM Studio / Ollama models are always 0.0.
GEMINI_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.8-flash": (0.30, 2.50),
    "gemini-3.7-flash": (0.30, 2.50),
    "gemini-3.6-flash": (0.30, 2.50),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.30, 2.50),
    "gemini-3.1-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash-lite": (0.075, 0.30),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-1.5-flash": (0.075, 0.30),
    "gemini-1.5-pro": (1.25, 5.00),
}
DEFAULT_GEMINI_PRICING_PER_1M: tuple[float, float] = (0.30, 2.50)

_THINK_PATTERN = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_PATTERN = re.compile(
    r"\A```(?:json)?\s*\r?\n(.*?)\r?\n```\s*\Z", re.DOTALL | re.IGNORECASE
)


class ModelClientError(RuntimeError):
    """Base exception for AiVillage model client failures."""


class BudgetExceededError(ModelClientError):
    """Raised when daily spend meets/exceeds daily_budget_usd and no local provider exists."""


class AllProvidersFailedError(ModelClientError):
    """Raised when every configured provider for a role fails."""

    def __init__(self, role: str, attempts: list[dict[str, Any]]) -> None:
        self.role = role
        self.attempts = attempts
        details = "; ".join(
            f"{a['spec']} ({a['error_type']}: {a['error']})" for a in attempts
        )
        super().__init__(f"All providers failed for role '{role}': {details}")


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today_str() -> str:
    """Return today's UTC date string (YYYY-MM-DD)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _normalize_lmstudio_url(url: str) -> str:
    """Normalize LM Studio base URL to end with '/v1' without duplicating it."""
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith("/chat/completions"):
        cleaned = cleaned[: -len("/chat/completions")]
    if not cleaned.endswith("/v1"):
        cleaned = f"{cleaned}/v1"
    return cleaned


def estimate_cost_usd(provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
    """Estimate call cost in USD from token counts. Local providers are always 0.0."""
    if provider != "gemini":
        return 0.0

    normalized = model.strip().lower()
    in_rate, out_rate = DEFAULT_GEMINI_PRICING_PER_1M
    for key in sorted(GEMINI_PRICING_PER_1M, key=len, reverse=True):
        if normalized == key or normalized.startswith(key):
            in_rate, out_rate = GEMINI_PRICING_PER_1M[key]
            break

    cost = (max(0, tokens_in) / 1_000_000.0) * in_rate + (
        max(0, tokens_out) / 1_000_000.0
    ) * out_rate
    return round(cost, 6)


def parse_provider_spec(spec: str) -> tuple[str, str]:
    """Parse '<provider>:<model_name>' into (provider, model_name)."""
    if ":" not in spec:
        raise ValueError(
            f"Invalid provider spec '{spec}'. Expected 'gemini:<model>' or 'lmstudio:<model>'."
        )
    provider, model_name = spec.split(":", 1)
    provider = provider.strip().lower()
    model_name = model_name.strip()
    if provider not in SUPPORTED_PROVIDERS or not model_name:
        raise ValueError(
            f"Unsupported provider spec '{spec}'. Expected one of {sorted(SUPPORTED_PROVIDERS)}."
        )
    return provider, model_name


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from model text output, stripping think tags and code fences."""
    cleaned = _THINK_PATTERN.sub("", raw_text).strip()
    fence_match = _FENCE_PATTERN.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            parsed = json.loads(cleaned[start : end + 1])
        else:
            raise

    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object (dict), got {type(parsed).__name__}.")
    return parsed


def _atomic_append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """Atomically append one JSON line using file locking + .tmp -> os.replace()."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.lock")
    line = json.dumps(record, ensure_ascii=False) + "\n"

    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing = target.read_text(encoding="utf-8") if target.exists() else ""
            if existing and not existing.endswith("\n"):
                existing += "\n"
            tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
            try:
                with open(tmp_path, "w", encoding="utf-8") as handle:
                    handle.write(existing)
                    handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, target)
            except Exception:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                raise
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


class ModelClient:
    """Provider-agnostic LLM client with Gemini primary, LM Studio failover, and daily budget cap."""

    def __init__(
        self,
        *,
        root: Path | None = None,
        config_path: Path | None = None,
        usage_path: Path | None = None,
        gemini_api_key: str | None = None,
        lmstudio_base_url: str | None = None,
        ollama_base_url: str | None = None,
        daily_budget_usd: float | None = None,
        config_override: dict[str, Any] | None = None,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else BASE_DIR
        load_dotenv(self.root / ".env", override=False)

        self.config_path = (
            Path(config_path).resolve()
            if config_path is not None
            else self.root / "config.yaml"
        )
        self.config = (
            config_override
            if config_override is not None
            else self._load_config(self.config_path)
        )

        self.usage_path = (
            Path(usage_path).resolve()
            if usage_path is not None
            else self.root / "world" / "reports" / "usage.jsonl"
        )

        models_cfg = self.config.get("models", {})
        providers_cfg = models_cfg.get("providers", {})
        gemini_cfg = providers_cfg.get("gemini", {})
        lmstudio_cfg = providers_cfg.get("lmstudio", {})
        ollama_cfg = providers_cfg.get("ollama", {})

        api_key_env = str(gemini_cfg.get("api_key_env") or "GEMINI_API_KEY")
        self.gemini_api_key = (
            gemini_api_key
            if gemini_api_key is not None
            else os.environ.get(api_key_env, "").strip()
        )
        self.gemini_timeout_seconds = float(gemini_cfg.get("timeout_seconds", 60))

        raw_lmstudio_url = (
            lmstudio_base_url
            if lmstudio_base_url is not None
            else os.environ.get("LMSTUDIO_BASE_URL")
            or str(lmstudio_cfg.get("base_url") or DEFAULT_LMSTUDIO_BASE_URL)
        )
        self.lmstudio_base_url = _normalize_lmstudio_url(raw_lmstudio_url)
        self.lmstudio_timeout_seconds = float(lmstudio_cfg.get("timeout_seconds", 120))
        self.lmstudio_reasoning_effort = lmstudio_cfg.get("reasoning_effort", "none")

        self.ollama_base_url = (
            ollama_base_url
            if ollama_base_url is not None
            else os.environ.get("OLLAMA_BASE_URL")
            or str(ollama_cfg.get("base_url") or DEFAULT_OLLAMA_BASE_URL)
        ).rstrip("/")
        self.ollama_timeout_seconds = float(ollama_cfg.get("timeout_seconds", 120))

        self.daily_budget_usd = float(
            daily_budget_usd
            if daily_budget_usd is not None
            else self.config.get("daily_budget_usd", DEFAULT_DAILY_BUDGET_USD)
        )

    @staticmethod
    def _load_config(config_path: Path) -> dict[str, Any]:
        if not config_path.exists():
            return {}
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}

    def get_providers_for_role(self, role: str) -> list[str]:
        """Return ordered provider specs ('gemini:<model>' / 'lmstudio:<model>') for a role."""
        clean_role = role.strip().lower()
        models_cfg = self.config.get("models", {})

        roles_map = models_cfg.get("roles", {})
        if isinstance(roles_map, dict) and clean_role in roles_map:
            entries = roles_map[clean_role]
            if isinstance(entries, list) and entries:
                return [str(item).strip() for item in entries if str(item).strip()]

        agent_tiers = models_cfg.get("agent_tiers", {})
        tiers = models_cfg.get("tiers", {})
        tier_name = agent_tiers.get(clean_role)
        if tier_name and tier_name in tiers:
            tier_cfg = tiers[tier_name]
            specs: list[str] = []
            for key in ("primary", "failover"):
                slot = tier_cfg.get(key)
                if isinstance(slot, dict) and slot.get("provider") and slot.get("model"):
                    specs.append(f"{slot['provider']}:{slot['model']}")
            if specs:
                return specs

        raise ValueError(
            f"No model providers configured for role '{role}' in {self.config_path}."
        )

    def get_today_spend_usd(self) -> float:
        """Sum today's (UTC date) cost_usd recorded in world/reports/usage.jsonl."""
        if not self.usage_path.exists():
            return 0.0

        today_prefix = utc_today_str()
        total = 0.0
        for line in self.usage_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            ts = str(record.get("timestamp", ""))
            if ts.startswith(today_prefix):
                try:
                    total += float(record.get("cost_usd", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
        return round(total, 6)

    def _call_gemini(
        self,
        model: str,
        prompt: str,
        system: str | None,
        json_schema: dict[str, Any] | None,
        temperature: float,
    ) -> tuple[str, int, int]:
        """Invoke Google Gemini via the official google-genai SDK."""
        if not self.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is missing or empty.")

        http_options = genai_types.HttpOptions(
            timeout=max(1000, int(self.gemini_timeout_seconds * 1000))
        )
        client = genai.Client(api_key=self.gemini_api_key, http_options=http_options)

        config_kwargs: dict[str, Any] = {"temperature": temperature}
        if system:
            config_kwargs["system_instruction"] = system
        if json_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            if json_schema:
                config_kwargs["response_json_schema"] = json_schema

        gen_config = genai_types.GenerateContentConfig(**config_kwargs)
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=gen_config,
        )

        text = getattr(response, "text", None) or ""
        if not text.strip():
            raise RuntimeError(f"Gemini model '{model}' returned an empty response.")

        usage = getattr(response, "usage_metadata", None)
        tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0)
        tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0)
        return text, tokens_in, tokens_out

    def _call_lmstudio(
        self,
        model: str,
        prompt: str,
        system: str | None,
        json_schema: dict[str, Any] | None,
        temperature: float,
    ) -> tuple[str, int, int]:
        """Invoke local LM Studio via OpenAI-compatible POST /v1/chat/completions."""
        messages: list[dict[str, str]] = []
        system_parts: list[str] = []
        if system:
            system_parts.append(system)
        if json_schema is not None:
            schema_hint = (
                "Respond ONLY with a single valid JSON object matching this schema:\n"
                + json.dumps(json_schema, ensure_ascii=False)
                if json_schema
                else "Respond ONLY with a single valid JSON object."
            )
            system_parts.append(schema_hint)

        if system_parts:
            messages.append({"role": "system", "content": "\n\n".join(system_parts)})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        if self.lmstudio_reasoning_effort:
            payload["reasoning_effort"] = str(self.lmstudio_reasoning_effort)
        if json_schema is not None:
            if json_schema:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "aivillage_response",
                        "schema": json_schema,
                    },
                }
            else:
                payload["response_format"] = {"type": "json_object"}

        response = httpx.post(
            f"{self.lmstudio_base_url}/chat/completions",
            json=payload,
            timeout=self.lmstudio_timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"LM Studio model '{model}' returned no choices.")
        message = choices[0].get("message") or {}
        text = str(message.get("content") or "")
        if not text.strip():
            raise RuntimeError(f"LM Studio model '{model}' returned an empty response.")

        usage = data.get("usage") or {}
        tokens_in = int(usage.get("prompt_tokens", 0) or 0)
        tokens_out = int(usage.get("completion_tokens", 0) or 0)
        return text, tokens_in, tokens_out

    def _call_ollama(
        self,
        model: str,
        prompt: str,
        system: str | None,
        json_schema: dict[str, Any] | None,
        temperature: float,
    ) -> tuple[str, int, int]:
        """Optional local Ollama support via httpx POST /api/chat."""
        messages: list[dict[str, str]] = []
        system_parts: list[str] = []
        if system:
            system_parts.append(system)
        if json_schema is not None:
            schema_hint = (
                "Respond ONLY with a single valid JSON object matching this schema:\n"
                + json.dumps(json_schema, ensure_ascii=False)
                if json_schema
                else "Respond ONLY with a single valid JSON object."
            )
            system_parts.append(schema_hint)

        if system_parts:
            messages.append({"role": "system", "content": "\n\n".join(system_parts)})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if json_schema is not None:
            payload["format"] = "json"

        response = httpx.post(
            f"{self.ollama_base_url}/api/chat",
            json=payload,
            timeout=self.ollama_timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()

        message = data.get("message") or {}
        text = str(message.get("content") or "")
        if not text.strip():
            raise RuntimeError(f"Ollama model '{model}' returned an empty response.")

        tokens_in = int(data.get("prompt_eval_count", 0) or 0)
        tokens_out = int(data.get("eval_count", 0) or 0)
        return text, tokens_in, tokens_out

    def _record_usage(
        self,
        *,
        role: str,
        provider: str,
        model: str,
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        latency_ms: int,
        failed_over: bool,
    ) -> None:
        record = {
            "timestamp": utc_now_iso(),
            "role": role,
            "provider": provider,
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": cost_usd,
            "latency_ms": latency_ms,
            "failed_over": failed_over,
        }
        _atomic_append_jsonl(self.usage_path, record)

    def call(
        self,
        role: str,
        prompt: str,
        system: str | None = None,
        json_schema: dict[str, Any] | None = None,
        temperature: float = 0.7,
    ) -> dict[str, Any]:
        """Call the configured provider chain for `role` with budget guard & automatic failover."""
        configured_specs = self.get_providers_for_role(role)
        parsed_chain = [(spec, *parse_provider_spec(spec)) for spec in configured_specs]

        # Hard Daily Budget Guard: checked before ANY paid Gemini provider
        has_paid = any(provider == "gemini" for _, provider, _ in parsed_chain)
        budget_skipped_paid = False

        if has_paid:
            today_spend = self.get_today_spend_usd()
            if today_spend >= self.daily_budget_usd:
                logger.warning(
                    "Daily budget cap reached ($%.4f / $%.2f UTC). "
                    "Skipping all paid Gemini providers for role '%s' and routing to local LM Studio.",
                    today_spend,
                    self.daily_budget_usd,
                    role,
                )
                local_chain = [
                    item for item in parsed_chain if item[1] in LOCAL_PROVIDERS
                ]
                if not local_chain:
                    raise BudgetExceededError(
                        f"Daily budget exceeded (${today_spend:.4f} >= ${self.daily_budget_usd:.2f}) "
                        f"and no local provider (LM Studio) is configured for role '{role}'."
                    )
                parsed_chain = local_chain
                budget_skipped_paid = True

        attempts: list[dict[str, Any]] = []

        for idx, (spec, provider, model) in enumerate(parsed_chain):
            failed_over = budget_skipped_paid or (idx > 0)
            started = time.perf_counter()
            try:
                if provider == "gemini":
                    text, tokens_in, tokens_out = self._call_gemini(
                        model=model,
                        prompt=prompt,
                        system=system,
                        json_schema=json_schema,
                        temperature=temperature,
                    )
                elif provider == "lmstudio":
                    text, tokens_in, tokens_out = self._call_lmstudio(
                        model=model,
                        prompt=prompt,
                        system=system,
                        json_schema=json_schema,
                        temperature=temperature,
                    )
                elif provider == "ollama":
                    text, tokens_in, tokens_out = self._call_ollama(
                        model=model,
                        prompt=prompt,
                        system=system,
                        json_schema=json_schema,
                        temperature=temperature,
                    )
                else:
                    raise ValueError(f"Unsupported provider '{provider}'.")

                parsed_json: dict[str, Any] | None = None
                if json_schema is not None:
                    parsed_json = _extract_json_object(text)

                latency_ms = int(round((time.perf_counter() - started) * 1000))
                cost_usd = estimate_cost_usd(provider, model, tokens_in, tokens_out)

                self._record_usage(
                    role=role,
                    provider=provider,
                    model=model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost_usd,
                    latency_ms=latency_ms,
                    failed_over=failed_over,
                )

                return {
                    "text": text,
                    "json": parsed_json,
                    "provider": provider,
                    "model": model,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cost_usd": cost_usd,
                    "failed_over": failed_over,
                }
            except Exception as exc:
                latency_ms = int(round((time.perf_counter() - started) * 1000))
                logger.warning(
                    "Provider '%s' failed for role '%s' after %dms (%s: %s). Failing over...",
                    spec,
                    role,
                    latency_ms,
                    type(exc).__name__,
                    exc,
                )
                attempts.append(
                    {
                        "spec": spec,
                        "provider": provider,
                        "model": model,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )

        raise AllProvidersFailedError(role=role, attempts=attempts)
