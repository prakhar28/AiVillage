"""AiVillage Scout Agent — 3-Stage Filtering Funnel (Days 4-5 upgraded).

Pipeline:
- Stage 1 (Deterministic Pre-Filter, $0 cost):
  - Drops stale items older than `max_age_hours` (missing timestamps allowed only
    for Hugging Face Daily Papers or Hacker News).
  - Drops titles matching `exclude_patterns` and low-signal GitHub patch releases.
  - Enforces `include_keywords` on general feeds (pure AI feeds bypass keyword gate).
  - Deduplicates against `world/agents/scout/seen.json` AND near-identical titles
    within the same run.
  - Applies `max_per_source`, sorts by recency + signal, and trims to
    `max_candidates_for_llm` (default 30).
- Stage 2 (LLM Scoring & Selection via ModelClient):
  - Scores candidates 1-10 on developer/AI relevance, technical substance, and
    Instagram visual/hook potential.
  - Strictly enforces `score >= min_score`, `max_selected_per_source`, verified
    candidate URLs, and slices strictly to `[:limit]` (default 5).
- Stage 3 (Clean Funnel Logging):
  - Atomically updates `world/agents/scout/desk.md` with exact funnel stats and
    selected story titles + scores.

Architectural invariant:
No publish or posting functions exist anywhere in engine/.
"""

from __future__ import annotations

import argparse
import calendar
import difflib
import hashlib
import html
import json
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import httpx

from engine import world
from engine.models import ModelClient

logger = logging.getLogger("aivillage.scout")

DEFAULT_FETCH_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_AGE_HOURS = 72.0
DEFAULT_MAX_PER_SOURCE = 6
DEFAULT_MAX_CANDIDATES_FOR_LLM = 30
DEFAULT_MAX_SELECTED_PER_SOURCE = 2
DEFAULT_MIN_SCORE = 7

DEFAULT_INCLUDE_KEYWORDS: list[str] = [
    "ai", "llm", "agent", "model", "gemini", "claude", "openai", "anthropic",
    "gpu", "cuda", "inference", "open-source", "open source", "rag", "mcp",
    "coding", "benchmark", "neural", "transformer", "diffusion", "weights",
    "fine-tun", "mlx", "ollama", "vllm", "python", "rust", "typescript",
    "api", "sdk",
]

DEFAULT_EXCLUDE_PATTERNS: list[str] = [
    "rc1", "rc2", "beta.", "alpha.", "nightly", "bump ", "chore:", "who is hiring",
]

_PURE_AI_KEYWORDS = (
    "anthropic", "openai", "deepmind", "hugging face", "latent space",
    "ollama", "vllm", "genai",
)

_MEANINGFUL_RELEASE_HINTS = (
    "support", "feature", "new ", "model", "performance", "speed", "faster",
    "breaking", "api", "tool", "architecture", "quantiz", "multimodal",
    "vision", "reasoning", "agent", "streaming", "structured",
)

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "hn",
        "how", "in", "is", "it", "of", "on", "or", "show", "that", "the",
        "this", "to", "using", "via", "with", "your",
    }
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SEMVER_RE = re.compile(r"\bv?(\d+)\.(\d+)\.(\d+)(?:[-+][a-z0-9._-]+)?\b", re.IGNORECASE)
_TRACKING_PARAMS = frozenset(
    {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "utm_id", "ref", "fbclid", "gclid", "mc_cid", "mc_eid", "si",
    }
)

SCOUT_SELECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "stories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "score": {"type": "integer", "minimum": 1, "maximum": 10},
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "source": {"type": "string"},
                    "story": {"type": "string"},
                    "angle": {"type": "string"},
                    "why_it_will_land": {"type": "string"},
                },
                "required": [
                    "score",
                    "title",
                    "url",
                    "source",
                    "story",
                    "angle",
                    "why_it_will_land",
                ],
            },
        }
    },
    "required": ["stories"],
}

SCOUT_SYSTEM_PROMPT = """You are Scout, the lead technical news curator for AiVillage — a sharp, builder-first AI engineering publication for developers on Instagram.

Score each candidate story from 1 to 10 based on three strict criteria:
(a) Concrete developer/AI engineering relevance (real releases, benchmarks, architectures, tooling, systems engineering).
(b) Technical substance over PR fluff, marketing announcements, or vague commentary.
(c) Strong visual/hook potential for a tech Instagram carousel (clear contrast, number, or takeaway).

Scoring calibration:
- 9-10: Major model/engine/SDK release or groundbreaking engineering result builders will immediately share.
- 7-8: Strong, concrete technical shift, tool, or paper with a crisp developer angle.
- 1-6: Minor update, off-topic news, thin hype, or weak hook (will be filtered out).

Hard rules:
- NEVER invent, alter, or guess URLs. Copy each story's `url` and `source` verbatim from the candidate list.
- Avoid picking multiple stories from the same source when strong stories from other sources are available.
- Sort your returned `stories` array from highest `score` to lowest `score`.
"""


def _clean_text(raw: str, max_len: int = 320) -> str:
    if not raw:
        return ""
    text = html.unescape(_TAG_RE.sub(" ", raw))
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parts.path.rstrip("/") or "/"
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    filtered_query.sort()
    query = urlencode(filtered_query)
    return urlunsplit((scheme, netloc, path, query, ""))


def _normalize_title_text(title: str) -> str:
    return _ALNUM_RE.sub(" ", (title or "").lower()).strip()


def title_hash(title: str) -> str:
    norm = _normalize_title_text(title)
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    return f"title:{digest}"


def _title_tokens(title: str) -> set[str]:
    return {
        tok
        for tok in _normalize_title_text(title).split()
        if len(tok) > 1 and tok not in _STOPWORDS
    }


def _titles_near_duplicate(title_a: str, title_b: str) -> bool:
    """Detect exact or near-identical titles across different feeds in the same run."""
    norm_a = _normalize_title_text(title_a)
    norm_b = _normalize_title_text(title_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    if difflib.SequenceMatcher(None, norm_a, norm_b).ratio() >= 0.78:
        return True
    toks_a = _title_tokens(title_a)
    toks_b = _title_tokens(title_b)
    if len(toks_a) >= 3 and len(toks_b) >= 3:
        overlap = len(toks_a & toks_b) / len(toks_a | toks_b)
        if overlap >= 0.60:
            return True
    return False


def _parse_iso_to_ts(raw: str) -> float:
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _ts_to_iso(ts: float) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seen_path(root: Path | None = None) -> Path:
    return world.resolve_root(root) / "world" / "agents" / "scout" / "seen.json"


def load_seen(root: Path | None = None) -> list[str]:
    path = _seen_path(root)
    if not path.exists():
        world.atomic_write_text(path, "[]\n")
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(item) for item in data if isinstance(item, str) and item.strip()]
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not parse %s (%s); starting with empty seen list.", path, exc)
    return []


def save_seen(entries: list[str], root: Path | None = None) -> None:
    path = _seen_path(root)
    unique = list(dict.fromkeys(entries))
    world.atomic_write_text(path, json.dumps(unique, indent=2, ensure_ascii=False) + "\n")


def _parse_scout_config(config: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract feeds list and filter settings from config['scout_sources']."""
    raw_sources = config.get("scout_sources")
    if isinstance(raw_sources, dict):
        feeds = raw_sources.get("feeds") or []
        settings = {
            "max_age_hours": float(raw_sources.get("max_age_hours", DEFAULT_MAX_AGE_HOURS)),
            "max_per_source": int(raw_sources.get("max_per_source", DEFAULT_MAX_PER_SOURCE)),
            "max_candidates_for_llm": int(
                raw_sources.get("max_candidates_for_llm", DEFAULT_MAX_CANDIDATES_FOR_LLM)
            ),
            "max_selected_per_source": int(
                raw_sources.get("max_selected_per_source", DEFAULT_MAX_SELECTED_PER_SOURCE)
            ),
            "min_score": int(raw_sources.get("min_score", DEFAULT_MIN_SCORE)),
            "include_keywords": list(
                raw_sources.get("include_keywords") or DEFAULT_INCLUDE_KEYWORDS
            ),
            "exclude_patterns": list(
                raw_sources.get("exclude_patterns") or DEFAULT_EXCLUDE_PATTERNS
            ),
        }
    elif isinstance(raw_sources, list):
        feeds = raw_sources
        settings = {
            "max_age_hours": DEFAULT_MAX_AGE_HOURS,
            "max_per_source": DEFAULT_MAX_PER_SOURCE,
            "max_candidates_for_llm": DEFAULT_MAX_CANDIDATES_FOR_LLM,
            "max_selected_per_source": DEFAULT_MAX_SELECTED_PER_SOURCE,
            "min_score": DEFAULT_MIN_SCORE,
            "include_keywords": list(DEFAULT_INCLUDE_KEYWORDS),
            "exclude_patterns": list(DEFAULT_EXCLUDE_PATTERNS),
        }
    else:
        feeds = []
        settings = {
            "max_age_hours": DEFAULT_MAX_AGE_HOURS,
            "max_per_source": DEFAULT_MAX_PER_SOURCE,
            "max_candidates_for_llm": DEFAULT_MAX_CANDIDATES_FOR_LLM,
            "max_selected_per_source": DEFAULT_MAX_SELECTED_PER_SOURCE,
            "min_score": DEFAULT_MIN_SCORE,
            "include_keywords": list(DEFAULT_INCLUDE_KEYWORDS),
            "exclude_patterns": list(DEFAULT_EXCLUDE_PATTERNS),
        }
    return [f for f in feeds if isinstance(f, dict)], settings


def _is_pure_ai_source(source: dict[str, Any]) -> bool:
    if "pure_ai" in source:
        return bool(source["pure_ai"])
    name_l = str(source.get("name") or "").lower()
    src_type = str(source.get("type") or "").lower()
    if src_type == "hf_daily_papers":
        return True
    return any(tok in name_l for tok in _PURE_AI_KEYWORDS)


def _fetch_hn_algolia(client: httpx.Client, source: dict[str, Any]) -> list[dict[str, Any]]:
    name = str(source.get("name") or "Hacker News (Algolia)")
    url = str(source.get("url") or "https://hn.algolia.com/api/v1/search_by_date")
    min_points = int(source.get("min_points", 120))
    lookback_hours = int(source.get("lookback_hours", 48))
    hits_per_page = int(source.get("hits_per_page", 50))
    pure_ai = _is_pure_ai_source(source)

    cutoff = int(time.time() - lookback_hours * 3600)
    resp = client.get(
        url,
        params={
            "tags": "story",
            "numericFilters": f"created_at_i>{cutoff},points>={min_points}",
            "hitsPerPage": hits_per_page,
        },
    )
    resp.raise_for_status()
    hits = resp.json().get("hits") or []

    if not hits:
        resp = client.get(
            url,
            params={
                "tags": "story",
                "numericFilters": f"points>={min_points}",
                "hitsPerPage": hits_per_page,
            },
        )
        resp.raise_for_status()
        hits = resp.json().get("hits") or []

    items: list[dict[str, Any]] = []
    for hit in hits:
        title = _clean_text(str(hit.get("title") or ""), max_len=200)
        story_url = str(hit.get("url") or "").strip()
        if not story_url and hit.get("objectID"):
            story_url = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        if not title or not story_url:
            continue
        points = int(hit.get("points") or 0)
        comments = int(hit.get("num_comments") or 0)
        story_text = _clean_text(str(hit.get("story_text") or ""), max_len=220)
        snippet = f"HN {points} pts, {comments} comments."
        if story_text:
            snippet = f"{snippet} {story_text}"
        ts = float(hit.get("created_at_i") or 0) or _parse_iso_to_ts(
            str(hit.get("created_at") or "")
        )
        items.append(
            {
                "title": title,
                "url": story_url,
                "source_name": name,
                "published": str(hit.get("created_at") or _ts_to_iso(ts)),
                "snippet": snippet,
                "_published_ts": ts,
                "_source_type": "hn_algolia",
                "_pure_ai": pure_ai,
                "_signal": min(points / 100.0, 10.0),
                "_is_github_release": False,
            }
        )
    return items


def _fetch_hf_daily_papers(client: httpx.Client, source: dict[str, Any]) -> list[dict[str, Any]]:
    name = str(source.get("name") or "Hugging Face Daily Papers")
    url = str(source.get("url") or "https://huggingface.co/api/daily_papers")
    limit = int(source.get("limit", 25))
    pure_ai = _is_pure_ai_source(source)

    resp = client.get(url)
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        return []

    items: list[dict[str, Any]] = []
    for row in rows[:limit]:
        paper = row.get("paper") if isinstance(row, dict) else None
        if not isinstance(paper, dict):
            continue
        paper_id = str(paper.get("id") or "").strip()
        title = _clean_text(str(row.get("title") or paper.get("title") or ""), max_len=200)
        if not title or not paper_id:
            continue
        paper_url = f"https://huggingface.co/papers/{paper_id}"
        published = str(row.get("publishedAt") or paper.get("publishedAt") or "")
        upvotes = int(paper.get("upvotes") or 0)
        summary = _clean_text(
            str(row.get("summary") or paper.get("summary") or ""), max_len=260
        )
        snippet = f"HF Daily Paper ({upvotes} upvotes). {summary}".strip()
        items.append(
            {
                "title": title,
                "url": paper_url,
                "source_name": name,
                "published": published,
                "snippet": snippet,
                "_published_ts": _parse_iso_to_ts(published),
                "_source_type": "hf_daily_papers",
                "_pure_ai": pure_ai,
                "_signal": min(upvotes / 15.0, 10.0),
                "_is_github_release": False,
            }
        )
    return items


def _fetch_feed(client: httpx.Client, source: dict[str, Any]) -> list[dict[str, Any]]:
    name = str(source.get("name") or source.get("url") or "Feed")
    url = str(source.get("url") or "").strip()
    src_type = str(source.get("type") or "rss").strip().lower()
    pure_ai = _is_pure_ai_source(source)
    is_gh_release = "github.com" in url.lower() and "releases" in url.lower()
    if not url:
        return []

    resp = client.get(url)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.text)

    items: list[dict[str, Any]] = []
    for entry in (parsed.entries or [])[:20]:
        raw_title = _clean_text(str(entry.get("title") or ""), max_len=200)
        link = str(entry.get("link") or "").strip()
        if not raw_title or not link:
            continue

        ts = 0.0
        for field in ("published_parsed", "updated_parsed"):
            struct_t = entry.get(field)
            if struct_t:
                try:
                    ts = float(calendar.timegm(struct_t))
                    break
                except (TypeError, ValueError):
                    pass

        published_str = _ts_to_iso(ts) or str(
            entry.get("published") or entry.get("updated") or ""
        )

        raw_summary = str(entry.get("summary") or entry.get("description") or "")
        if not raw_summary and entry.get("content"):
            first_content = entry["content"][0]
            if isinstance(first_content, dict):
                raw_summary = str(first_content.get("value") or "")
        snippet = _clean_text(raw_summary, max_len=280)

        title = raw_title
        if is_gh_release and name.lower().split()[0] not in title.lower():
            title = f"{name}: {title}"

        items.append(
            {
                "title": title,
                "url": link,
                "source_name": name,
                "published": published_str,
                "snippet": snippet,
                "_published_ts": ts,
                "_source_type": src_type,
                "_pure_ai": pure_ai,
                "_signal": 3.0 if is_gh_release else 2.5,
                "_is_github_release": is_gh_release,
            }
        )
    return items


def fetch_all_sources(
    feeds: list[dict[str, Any]],
    timeout_seconds: float = DEFAULT_FETCH_TIMEOUT_SECONDS,
) -> tuple[list[dict[str, Any]], int, int]:
    """Fetch all configured feeds with fault tolerance."""
    all_items: list[dict[str, Any]] = []
    sources_ok = 0
    sources_failed = 0

    headers = {
        "User-Agent": "AiVillage-Scout/0.2 (local-first AI research aggregator)",
        "Accept": "application/json, application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }

    with httpx.Client(
        timeout=timeout_seconds,
        follow_redirects=True,
        headers=headers,
    ) as client:
        for src in feeds:
            src_name = str(src.get("name") or src.get("url") or "unknown")
            src_type = str(src.get("type") or "rss").strip().lower()
            try:
                if src_type == "hn_algolia":
                    fetched = _fetch_hn_algolia(client, src)
                elif src_type == "hf_daily_papers":
                    fetched = _fetch_hf_daily_papers(client, src)
                else:
                    fetched = _fetch_feed(client, src)
                all_items.extend(fetched)
                sources_ok += 1
                logger.info("Fetched %d items from %s", len(fetched), src_name)
            except Exception as exc:
                sources_failed += 1
                logger.warning(
                    "Source '%s' failed (%s: %s); continuing with remaining feeds.",
                    src_name,
                    type(exc).__name__,
                    exc,
                )

    return all_items, sources_ok, sources_failed


def _matches_include_keywords(text: str, keywords: list[str]) -> bool:
    """Case-insensitive keyword match using word boundaries for short tokens."""
    haystack = (text or "").lower()
    for kw in keywords:
        token = str(kw).strip().lower()
        if not token:
            continue
        if token.endswith("-") or len(token) >= 6 or " " in token or "-" in token:
            # Allow prefix match (e.g. 'fine-tun') or multi-word/long exact substring
            if token.endswith("-") or token == "fine-tun":
                if token in haystack:
                    return True
            elif re.search(rf"(?<![a-z0-9]){re.escape(token)}", haystack):
                return True
        else:
            # Strict word boundaries prevent 'ai' matching 'said'/'email'
            if re.search(rf"\b{re.escape(token)}\b", haystack):
                return True
    return False


def _is_low_signal_github_patch(item: dict[str, Any]) -> bool:
    """Drop GitHub patch releases (vX.Y.Z where Z > 0) unless release notes are substantive."""
    if not item.get("_is_github_release"):
        return False
    title = str(item.get("title") or "")
    match = _SEMVER_RE.search(title)
    if not match:
        return False
    patch_num = int(match.group(3))
    if patch_num == 0:
        return False  # Major (X.0.0) or minor (X.Y.0) release — keep!

    snippet = str(item.get("snippet") or "")
    snippet_l = snippet.lower()
    has_meaningful_notes = len(snippet) >= 140 and any(
        hint in snippet_l for hint in _MEANINGFUL_RELEASE_HINTS
    )
    return not has_meaningful_notes


def stage1_prefilter(
    raw_items: list[dict[str, Any]],
    *,
    seen_keys: set[str],
    settings: dict[str, Any],
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Stage 1: Deterministic $0 pre-filter -> dedup -> per-source cap -> LLM shortlist."""
    now = now_ts if now_ts is not None else time.time()
    max_age_hours = float(settings["max_age_hours"])
    max_per_source = int(settings["max_per_source"])
    max_candidates = int(settings["max_candidates_for_llm"])
    include_keywords = [str(k) for k in settings["include_keywords"]]
    exclude_patterns = [str(p).lower() for p in settings["exclude_patterns"]]

    fresh_topic_items: list[dict[str, Any]] = []
    dropped_stale = 0
    dropped_excluded = 0
    dropped_patch = 0
    dropped_offtopic = 0

    for item in raw_items:
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title or not url:
            continue

        # 1. Freshness check (max_age_hours)
        ts = float(item.get("_published_ts") or 0.0)
        src_type = str(item.get("_source_type") or "")
        if ts <= 0:
            if src_type not in ("hf_daily_papers", "hn_algolia"):
                dropped_stale += 1
                continue
        else:
            age_hours = (now - ts) / 3600.0
            if age_hours > max_age_hours:
                dropped_stale += 1
                continue

        # 2. Exclude patterns (case-insensitive on title)
        title_l = title.lower()
        if any(pat in title_l for pat in exclude_patterns):
            dropped_excluded += 1
            continue

        # 3. GitHub patch releases filter
        if _is_low_signal_github_patch(item):
            dropped_patch += 1
            continue

        # 4. Keyword gate for general feeds (pure AI feeds bypass)
        if not item.get("_pure_ai"):
            combined = f"{title} {item.get('snippet', '')}"
            if not _matches_include_keywords(combined, include_keywords):
                dropped_offtopic += 1
                continue

        fresh_topic_items.append(item)

    filtered_count = len(fresh_topic_items)

    # Sort by combined recency + source signal before deduplicating & capping
    def _rank_key(it: dict[str, Any]) -> tuple[float, float]:
        ts_val = float(it.get("_published_ts") or 0.0)
        age_h = max(0.0, (now - ts_val) / 3600.0) if ts_val > 0 else 24.0
        recency_score = max(0.0, 72.0 - age_h) / 12.0  # 0..6
        signal_score = float(it.get("_signal") or 0.0)
        return (recency_score + signal_score, ts_val)

    fresh_topic_items.sort(key=_rank_key, reverse=True)

    # 5. Deduplicate against seen.json AND near-identical titles within this run
    unseen_unique: list[dict[str, Any]] = []
    batch_urls: set[str] = set()
    kept_titles: list[str] = []
    dropped_seen_or_dup = 0

    for item in fresh_topic_items:
        n_url = normalize_url(item["url"])
        t_hash = title_hash(item["title"])
        if n_url in seen_keys or t_hash in seen_keys or n_url in batch_urls:
            dropped_seen_or_dup += 1
            continue
        if any(_titles_near_duplicate(item["title"], prev) for prev in kept_titles):
            dropped_seen_or_dup += 1
            continue
        batch_urls.add(n_url)
        kept_titles.append(item["title"])
        unseen_unique.append(item)

    # 6. Apply max_per_source per feed, then trim to max_candidates_for_llm
    per_source_counts: dict[str, int] = {}
    capped_by_source: list[dict[str, Any]] = []
    for item in unseen_unique:
        src = str(item.get("source_name") or "unknown")
        if per_source_counts.get(src, 0) >= max_per_source:
            continue
        per_source_counts[src] = per_source_counts.get(src, 0) + 1
        capped_by_source.append(item)

    shortlist = capped_by_source[:max_candidates]

    stats = {
        "raw_count": len(raw_items),
        "filtered_count": filtered_count,
        "shortlist_count": len(shortlist),
        "dropped_stale": dropped_stale,
        "dropped_excluded": dropped_excluded,
        "dropped_patch": dropped_patch,
        "dropped_offtopic": dropped_offtopic,
        "dropped_seen_or_dup": dropped_seen_or_dup,
    }
    return shortlist, stats


def _build_scoring_prompt(candidates: list[dict[str, Any]], limit: int, min_score: int) -> str:
    payload = [
        {
            "title": c["title"],
            "url": c["url"],
            "source_name": c["source_name"],
            "published": c["published"],
            "snippet": c["snippet"],
        }
        for c in candidates
    ]
    # Request a slightly wider scored set so Python can enforce max_selected_per_source + min_score cleanly
    max_return = min(len(candidates), max(limit * 2, 10))
    return (
        f"Evaluate the {len(candidates)} pre-filtered unseen candidates below and return the top "
        f"{max_return} highest-scoring stories sorted by `score` descending (1-10).\n"
        f"Only stories scoring >= {min_score} will make the final cut of at most {limit} stories.\n"
        "Every `url` MUST match one of the candidate `url` values verbatim — never invent URLs.\n\n"
        "Candidates:\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )


def _next_sequence_number(date_str: str, root: Path) -> int:
    prefix = f"{date_str}_"
    max_seq = 0
    for stage in world.STAGES:
        stage_dir = root / "world" / "tasks" / stage
        if not stage_dir.is_dir():
            continue
        for entry in stage_dir.iterdir():
            if entry.is_dir() and entry.name.startswith(prefix):
                rest = entry.name[len(prefix) :]
                parts = rest.split("_", 1)
                if parts and parts[0].isdigit():
                    max_seq = max(max_seq, int(parts[0]))
    return max_seq + 1


def _slugify_story(title: str, max_len: int = 42) -> str:
    slug = _ALNUM_RE.sub("-", title.lower()).strip("-")
    slug = slug[:max_len].rstrip("-")
    return slug or "story"


def _create_scout_bundle(
    story: dict[str, Any],
    *,
    date_str: str,
    seq_num: int,
    model_used: str,
    created_at: str,
    root: Path,
) -> dict[str, Any]:
    slug = _slugify_story(story["title"])
    bundle_id = f"{date_str}_{seq_num:02d}_{slug}"
    backlog_dir = root / "world" / "tasks" / "backlog"
    backlog_dir.mkdir(parents=True, exist_ok=True)

    final_dir = backlog_dir / bundle_id
    if final_dir.exists():
        bundle_id = f"{bundle_id}-{uuid.uuid4().hex[:4]}"
        final_dir = backlog_dir / bundle_id

    staging_dir = backlog_dir / f".tmp-{bundle_id}-{uuid.uuid4().hex[:8]}"
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        (staging_dir / "slides").mkdir(exist_ok=True)

        frontmatter = {
            "id": bundle_id,
            "title": story["title"],
            "topic": story["title"],
            "source": story["source"],
            "url": story["url"],
            "score": int(story["score"]),
            "manual_override": False,
            "status": "backlog",
            "stage": "backlog",
            "agent": "scout",
            "model_used": model_used,
            "created_at": created_at,
            "updated_at": created_at,
        }

        body = (
            f"# {story['title']}\n\n"
            f"## Story\n{story['story']}\n\n"
            f"## Angle\n{story['angle']}\n\n"
            f"## Source\n- **Feed:** {story['source']}\n"
            f"- **URL:** {story['url']}\n"
            f"- **Relevance Score:** {story['score']}/10\n\n"
            f"## Why It'll Land\n{story['why_it_will_land']}\n"
        )

        world.atomic_write_markdown(staging_dir / "scout.md", frontmatter, body)
        os.rename(staging_dir, final_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return {
        "id": bundle_id,
        "path": str(final_dir.relative_to(root)),
        **story,
        "model_used": model_used,
        "created_at": created_at,
    }


def _update_scout_desk_working(started_at: str, root: Path) -> None:
    body = (
        "# Scout Desk\n\n"
        "## Live Status\n"
        "- **Action:** Sweeping curated AI/dev feeds\n"
        f"- **Started At:** {started_at}\n"
    )
    world.write_agent_desk(
        "scout",
        {
            "agent": "scout",
            "status": "working",
            "current_task": "Sweeping curated AI/dev feeds",
            "last_run": started_at,
        },
        body,
        root=root,
    )


def _format_funnel_line(
    raw_count: int,
    filtered_count: int,
    shortlist_count: int,
    selected_count: int,
) -> str:
    return (
        f"Funnel: Fetched {raw_count} -> "
        f"Fresh/Topic Filtered {filtered_count} -> "
        f"Unseen Shortlist {shortlist_count} -> "
        f"Selected {selected_count}"
    )


def _update_scout_desk_idle(
    finished_at: str,
    *,
    sources_ok: int,
    sources_failed: int,
    funnel_stats: dict[str, int],
    selected: list[dict[str, Any]],
    model_used: str,
    dry_run: bool,
    error_message: str | None,
    root: Path,
) -> None:
    funnel_line = _format_funnel_line(
        funnel_stats.get("raw_count", 0),
        funnel_stats.get("filtered_count", 0),
        funnel_stats.get("shortlist_count", 0),
        len(selected),
    )

    lines = [
        "# Scout Desk",
        "",
        "## Last Sweep Summary",
        f"- **{funnel_line}**",
        f"- **Completed At:** {finished_at}",
        f"- **Mode:** {'dry-run' if dry_run else 'live'}",
        f"- **Sources Fetched:** {sources_ok} ok, {sources_failed} failed",
        (
            "- **Pre-Filter Drops:** "
            f"{funnel_stats.get('dropped_stale', 0)} stale, "
            f"{funnel_stats.get('dropped_excluded', 0)} excluded, "
            f"{funnel_stats.get('dropped_patch', 0)} patch releases, "
            f"{funnel_stats.get('dropped_offtopic', 0)} off-topic, "
            f"{funnel_stats.get('dropped_seen_or_dup', 0)} seen/dups"
        ),
        f"- **Model Used:** {model_used or 'none (0 shortlist candidates)'}",
    ]
    if error_message:
        lines.extend(["", "## Error", f"- {error_message}"])
    elif selected:
        lines.extend(["", "## Selected Stories"])
        for item in selected:
            score = item.get("score", "?")
            lines.append(
                f"- **[{score}/10]** {item['title']} — *{item['source']}* (`{item.get('id', 'dry-run')}`)"
            )
    else:
        lines.extend(["", "## Selected Stories", "- No stories met the quality threshold on this sweep."])

    world.write_agent_desk(
        "scout",
        {
            "agent": "scout",
            "status": "idle",
            "current_task": None,
            "last_run": finished_at,
        },
        "\n".join(lines) + "\n",
        root=root,
    )


def run_scout(
    limit: int = 5,
    dry_run: bool = False,
    *,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Run the 3-stage Scout filtering funnel and return selected story dicts."""
    project_root = world.resolve_root(root)
    world.ensure_world_layout(project_root)
    config = world.load_config(project_root)

    feeds, settings = _parse_scout_config(config)
    scout_cfg = config.get("scout", {})
    timeout_seconds = float(
        scout_cfg.get("fetch_timeout_seconds", DEFAULT_FETCH_TIMEOUT_SECONDS)
    )
    min_score = int(settings["min_score"])
    max_selected_per_source = int(settings["max_selected_per_source"])
    strict_limit = max(1, min(int(limit), 5)) if limit <= 5 else max(1, int(limit))

    started_at = world.utc_now_iso()
    _update_scout_desk_working(started_at, project_root)

    sources_ok = 0
    sources_failed = 0
    funnel_stats: dict[str, int] = {
        "raw_count": 0,
        "filtered_count": 0,
        "shortlist_count": 0,
        "dropped_stale": 0,
        "dropped_excluded": 0,
        "dropped_patch": 0,
        "dropped_offtopic": 0,
        "dropped_seen_or_dup": 0,
    }
    model_used = ""
    created_bundles: list[dict[str, Any]] = []
    error_message: str | None = None

    try:
        # Stage 1: Fetch & Deterministic Pre-Filter ($0 cost)
        raw_items, sources_ok, sources_failed = fetch_all_sources(
            feeds, timeout_seconds=timeout_seconds
        )
        seen_list = load_seen(project_root)
        seen_set = set(seen_list)

        shortlist, funnel_stats = stage1_prefilter(
            raw_items,
            seen_keys=seen_set,
            settings=settings,
        )

        if not shortlist:
            logger.info(
                _format_funnel_line(
                    funnel_stats["raw_count"],
                    funnel_stats["filtered_count"],
                    0,
                    0,
                )
            )
            return []

        # Stage 2: LLM Scoring & Strict Python Post-Filter
        url_index: dict[str, dict[str, Any]] = {}
        for cand in shortlist:
            url_index[cand["url"]] = cand
            url_index[normalize_url(cand["url"])] = cand

        client = ModelClient(root=project_root)
        response = client.call(
            role="scout",
            prompt=_build_scoring_prompt(shortlist, limit=strict_limit, min_score=min_score),
            system=SCOUT_SYSTEM_PROMPT,
            json_schema=SCOUT_SELECTION_SCHEMA,
            temperature=0.2,
        )
        model_used = f"{response['provider']}:{response['model']}"

        parsed = response.get("json") or {}
        raw_stories = parsed.get("stories") if isinstance(parsed, dict) else []
        if not isinstance(raw_stories, list):
            raw_stories = []

        # Validate URLs + scores first, then sort descending by score
        scored_candidates: list[dict[str, Any]] = []
        for entry in raw_stories:
            if not isinstance(entry, dict):
                continue
            cand_url = str(entry.get("url") or "").strip()
            norm_u = normalize_url(cand_url)
            matched = url_index.get(cand_url) or url_index.get(norm_u)
            if not matched:
                logger.warning("Skipping LLM story with unverified URL: %s", cand_url)
                continue
            try:
                score_val = int(round(float(entry.get("score", 0))))
            except (TypeError, ValueError):
                score_val = 0
            score_val = max(1, min(10, score_val))
            if score_val < min_score:
                continue

            clean_title = _clean_text(
                str(entry.get("title") or matched["title"]), max_len=160
            )
            scored_candidates.append(
                {
                    "score": score_val,
                    "title": clean_title,
                    "url": matched["url"],
                    "source": matched["source_name"],
                    "story": str(entry.get("story") or matched["snippet"]).strip(),
                    "angle": str(entry.get("angle") or "").strip(),
                    "why_it_will_land": str(entry.get("why_it_will_land") or "").strip(),
                    "_orig_title": matched["title"],
                    "_published_ts": float(matched.get("_published_ts") or 0.0),
                }
            )

        scored_candidates.sort(
            key=lambda s: (s["score"], s["_published_ts"]),
            reverse=True,
        )

        # Enforce max_selected_per_source, deduplication, and strict [:limit] slice
        verified_stories: list[dict[str, Any]] = []
        picked_urls: set[str] = set()
        picked_titles: list[str] = []
        source_counts: dict[str, int] = {}

        for story in scored_candidates:
            norm_u = normalize_url(story["url"])
            src = story["source"]
            if norm_u in picked_urls:
                continue
            if any(_titles_near_duplicate(story["title"], t) for t in picked_titles):
                continue
            if source_counts.get(src, 0) >= max_selected_per_source:
                continue
            picked_urls.add(norm_u)
            picked_titles.append(story["title"])
            source_counts[src] = source_counts.get(src, 0) + 1
            verified_stories.append(story)
            if len(verified_stories) >= strict_limit:
                break

        now_utc = datetime.now(timezone.utc)
        date_str = now_utc.strftime("%Y-%m-%d")
        created_at = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        next_seq = _next_sequence_number(date_str, project_root)

        for idx, story in enumerate(verified_stories):
            clean_story = {k: v for k, v in story.items() if not k.startswith("_")}
            if dry_run:
                created_bundles.append(
                    {
                        "id": f"{date_str}_{next_seq + idx:02d}_{_slugify_story(clean_story['title'])}",
                        "dry_run": True,
                        **clean_story,
                        "model_used": model_used,
                        "created_at": created_at,
                    }
                )
            else:
                bundle = _create_scout_bundle(
                    clean_story,
                    date_str=date_str,
                    seq_num=next_seq + idx,
                    model_used=model_used,
                    created_at=created_at,
                    root=project_root,
                )
                created_bundles.append(bundle)

        if not dry_run:
            new_seen = list(seen_list)
            for story in verified_stories:
                new_seen.append(normalize_url(story["url"]))
                new_seen.append(title_hash(story["title"]))
                new_seen.append(title_hash(story["_orig_title"]))
            save_seen(new_seen, project_root)

        funnel_summary = _format_funnel_line(
            funnel_stats["raw_count"],
            funnel_stats["filtered_count"],
            funnel_stats["shortlist_count"],
            len(created_bundles),
        )
        logger.info("%s (model=%s)", funnel_summary, model_used)
        return created_bundles
    except Exception as exc:
        error_message = f"{type(exc).__name__}: {exc}"
        logger.exception("Scout run failed: %s", error_message)
        raise
    finally:
        # Stage 3: Clean Funnel Logging to desk.md
        _update_scout_desk_idle(
            world.utc_now_iso(),
            sources_ok=sources_ok,
            sources_failed=sources_failed,
            funnel_stats=funnel_stats,
            selected=created_bundles,
            model_used=model_used,
            dry_run=dry_run,
            error_message=error_message,
            root=project_root,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the AiVillage Scout 3-stage funnel.")
    parser.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Maximum number of story bundles to select (default: 5).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the full 3-stage funnel without creating bundles or modifying seen.json.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    bundles = run_scout(limit=max(1, args.limit), dry_run=args.dry_run)
    desk = world.read_agent_desk("scout")
    funnel_line = next(
        (line.replace("- **", "").replace("**", "") for line in desk["notes"].splitlines() if "Funnel:" in line),
        f"Funnel: Selected {len(bundles)}",
    )
    print(f"\n{funnel_line}")
    print(f"Mode: {'dry-run' if args.dry_run else 'live'} | Selected: {len(bundles)} story bundle(s)")
    for idx, b in enumerate(bundles, start=1):
        print(
            f"  {idx}. [{b['score']}/10] {b['title']}\n"
            f"     Source: {b['source']} | URL: {b['url']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
