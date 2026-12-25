"""Agent 2 — Filter & Form Inspector (AiVillage v3 Job Application Village).

Processes bundles in world/tasks/backlog/ through 4 strict stages:
  Step A (Deterministic Hard Gates, $0):
    Drops staffing aggregators, ITAR / U.S. Person, security clearance, 10+ years
    required, top-ranked university requirements, native-only iOS/Android, and
    pure backend/data/ML roles.
  Step B (Full JD + Application Form Sponsorship Check):
    Scans full JD to the very end AND inspects the application form via Playwright
    (Greenhouse/Ashby/Lever Apply tab, Workday if readable without login).
    Hard-drops any role where JD or form denies sponsorship. Plain Yes/No question
    is NOT a drop ("form asks").
  Step C (Gemini Fit Ranking + Written Form Answers via ModelClient(role="filter")):
    Scores fit 1-10, writes why_it_fits, honest_gaps, red_flags, and drafts
    copy-paste-ready answers in form_answers.md grounded ONLY in verified bullets
    from /Users/prakhar/Documents/JobSearch/library/bullets.yaml and RULES.md.
  Step D (Shortlist Cap + Daily Report):
    Atomically moves up to top 15 passing roles to world/tasks/filtered/ and
    rejected roles to world/tasks/archived/, writing
    world/reports/YYYY-MM-DD-<region>-shortlist.md.

Hard guardrails:
  - NO_AUTO_SUBMIT = True
  - Never creates ~/Documents/JobSearch/applications/<slug> folders.
  - Never tailors resumes before human pick.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from engine import ledger, world
from engine.models import ModelClient

logger = logging.getLogger("aivillage.filter")

NO_AUTO_SUBMIT: bool = True

VALID_SPONSORSHIP_STATUSES: tuple[str, ...] = (
    "JD + form silent",
    "form asks",
    "JD/form says sponsors",
    "form not checked",
)

# Regexes for hard deterministic gates
_YEARS_REQ_RE = re.compile(
    r"(?:minimum(?:\s+of)?|at\s+least|requires?|with|must\s+have)?\s*"
    r"(\d{2})\s*\+?\s*(?:to\s+\d{2}\s+)?(?:years?|yrs?)\s+"
    r"(?:of\s+)?(?:[a-z0-9/+-]+\s+){0,4}experience",
    re.IGNORECASE,
)
_YEARS_PLUS_BULLET_RE = re.compile(
    r"(?:^|\n|\•|\-|\*)\s*(\d{2})\+\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)

_NO_SPONSORSHIP_REGEXES = (
    re.compile(r"authorized\s+to\s+work\s+in\s+the\s+u\.?s\.?a?\.?\s+(?:now\s+and\s+in\s+the\s+future\s+)?without(?:\s+the\s+need\s+for|\s+requiring)?\s+(?:current\s+or\s+future\s+)?(?:visa\s+)?sponsorship", re.IGNORECASE),
    re.compile(r"(?:cannot|unable\s+to|will\s+not|do(?:es)?\s+not|not\s+able\s+to)\s+(?:offer|provide|support)?\s*(?:visa\s+|work\s+|h-?1b\s+)?sponsorship", re.IGNORECASE),
    re.compile(r"sponsorship\s+is\s+not\s+(?:available|offered|provided|supported)", re.IGNORECASE),
    re.compile(r"no\s+(?:visa\s+|h-?1b\s+)?sponsorship(?:\s+available|\s+provided|\s+offered)?", re.IGNORECASE),
    re.compile(r"not\s+eligible\s+for\s+(?:visa\s+)?sponsorship", re.IGNORECASE),
    re.compile(r"must\s+be\s+(?:a\s+)?u\.?s\.?\s+citizen(?:\s+or\s+(?:permanent\s+resident|green\s+card))?", re.IGNORECASE),
    re.compile(r"u\.?s\.?\s+citizens?\s*(?:/|or|and)\s*(?:green\s+card|permanent\s+resident)s?\s+only", re.IGNORECASE),
    re.compile(r"(?:only|exclusively)\s+(?:accept|consider)\s+(?:u\.?s\.?\s+citizens|candidates\s+who\s+do\s+not\s+require\s+sponsorship)", re.IGNORECASE),
    re.compile(r"if\s+you\s+(?:select|answer)\s+['\"]?yes['\"]?.*(?:not\s+eligible|unable\s+to\s+proceed|cannot\s+move\s+forward)", re.IGNORECASE),
)

_AI_TELL_WORDS = (
    "leverage", "leveraging", "utilize", "utilizing", "orchestrate", "orchestrating",
    "spearhead", "spearheading", "foster", "fostering", "streamline", "streamlining",
    "delve", "bolster", "seamless", "seamlessly", "robust", "comprehensive",
    "cutting-edge", "holistic", "meticulous", "pivotal", "proactive",
)

_STANDARD_FORM_FIELD_MARKERS = (
    "first name", "last name", "full name", "email", "phone", "resume", "cv",
    "linkedin", "github", "website", "portfolio", "location", "city", "address",
    "pronoun", "gender", "race", "ethnicity", "veteran", "disability",
    "sponsor", "visa", "authorized to work", "work authorization", "citizenship",
    "how did you hear", "referral", "salary", "compensation", "desired pay",
    "start date", "notice period", "relocat",
)

FIT_RANKING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "minimum": 1, "maximum": 10},
        "why_it_fits": {"type": "string"},
        "honest_gaps": {"type": "array", "items": {"type": "string"}},
        "red_flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["score", "why_it_fits", "honest_gaps", "red_flags"],
}

FORM_ANSWERS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "limit": {"type": "string"},
                    "answer": {"type": "string"},
                    "bullet_ids_used": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question", "limit", "answer", "bullet_ids_used"],
            },
        }
    },
    "required": ["answers"],
}


def load_preferences(root: Path | None = None) -> dict[str, Any]:
    path = world.resolve_root(root) / "world" / "profile" / "preferences.yaml"
    if not path.is_file():
        return {}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _load_verified_bullets_context(root: Path) -> str:
    """Load verified bullets from /Users/prakhar/Documents/JobSearch/library/bullets.yaml (or local fallback)."""
    js_root = ledger.resolve_jobsearch_root(root=root)
    primary = js_root / "library" / "bullets.yaml"
    fallback = root / "world" / "profile" / "bullet_library.yaml"

    lines: list[str] = []
    if primary.is_file():
        try:
            data = yaml.safe_load(primary.read_text(encoding="utf-8")) or {}
            for role in data.get("roles") or []:
                if not isinstance(role, dict):
                    continue
                comp = role.get("company") or role.get("id") or ""
                title = role.get("title") or ""
                dates = role.get("dates") or ""
                verified = [
                    b for b in (role.get("bullets") or [])
                    if isinstance(b, dict) and str(b.get("truth", "")).lower() == "verified"
                ]
                if not verified:
                    continue
                lines.append(f"## {comp} | {title} ({dates})")
                for b in verified[:10]:
                    lines.append(f"- [{b.get('id')}] {b.get('text')}")
        except Exception as exc:
            logger.warning("Failed reading %s (%s); using fallback library.", primary, exc)

    if not lines and fallback.is_file():
        lines.append(fallback.read_text(encoding="utf-8")[:6000])

    return "\n".join(lines)[:10000]


def _sanitize_answer_text(text: str) -> str:
    """Enforce RULES.md anti-AI-tell hygiene (no spaced dashes)."""
    cleaned = (text or "").strip()
    cleaned = cleaned.replace(" — ", ": ").replace(" – ", ": ").replace(" -- ", ": ").replace(" - ", ": ")
    return cleaned


# =============================================================================
# STEP A: HARD DETERMINISTIC GATES ($0 COST)
# =============================================================================
def check_hard_gates(
    candidate: dict[str, Any],
    preferences: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Run all deterministic $0 drop gates. Returns (passed, drop_reasons)."""
    reasons: list[str] = []
    exclusions = preferences.get("hard_exclusions") or {}

    company = str(candidate.get("company") or "").strip()
    role = str(candidate.get("role") or candidate.get("title") or "").strip()
    jd = str(candidate.get("jd_text") or "").strip()

    company_l = company.lower()
    role_l = role.lower()
    jd_l = jd.lower()
    combined_l = f"{company_l}\n{role_l}\n{jd_l}"

    # 1. Staffing aggregators hiding employer
    aggregators = [str(a).lower() for a in (exclusions.get("staffing_aggregators") or [])]
    for agg in aggregators:
        if agg and (agg in company_l or f"posted by {agg}" in jd_l or f"via {agg}" in jd_l):
            reasons.append(f"Staffing aggregator excluded: {agg}")
            break

    # 2. Security clearance
    for phrase in exclusions.get("clearance_phrases") or []:
        if str(phrase).lower() in combined_l:
            reasons.append(f"Security clearance required: '{phrase}'")
            break

    # 3. ITAR / U.S. Person required
    for phrase in exclusions.get("itar_us_person_phrases") or []:
        p_l = str(phrase).lower()
        if p_l == "itar":
            if re.search(r"\bitar\b", combined_l):
                reasons.append("ITAR restriction detected")
                break
        elif p_l in combined_l:
            reasons.append(f"ITAR / U.S. Person restriction: '{phrase}'")
            break

    # 4. Top-ranked university requirement
    for phrase in exclusions.get("top_university_phrases") or []:
        if str(phrase).lower() in combined_l:
            reasons.append(f"Top-ranked university requirement: '{phrase}'")
            break

    # 5. 10+ years experience required
    max_yrs = int(exclusions.get("max_required_years_exclusive", 10))
    for rx in (_YEARS_REQ_RE, _YEARS_PLUS_BULLET_RE):
        for match in rx.finditer(jd):
            yrs = int(match.group(1))
            if max_yrs <= yrs <= 25:
                reasons.append(f"Requires {yrs}+ years experience (limit <{max_yrs})")
                break
        if any("years experience" in r for r in reasons):
            break

    # 6. Native-only iOS / Android (without React Native)
    native_markers = [str(m).lower() for m in (exclusions.get("native_only_mobile_title_markers") or [])]
    has_react_native = "react native" in role_l or "react native" in jd_l or "expo" in jd_l
    if any(m in role_l for m in native_markers) and not has_react_native:
        reasons.append("Native-only iOS/Android role (no React Native)")

    # 7. Pure backend / data / ML / infra (unless full-stack / frontend / React / Applied AI product)
    pure_markers = [str(m).lower() for m in (exclusions.get("pure_backend_data_ml_title_markers") or [])]
    is_target_crossover = any(
        k in role_l
        for k in ("full stack", "full-stack", "fullstack", "frontend", "front-end", "react", "product engineer", "applied ai")
    )
    if any(m in role_l for m in pure_markers) and not is_target_crossover:
        reasons.append(f"Out-of-scope pure backend/data/ML/infra role: '{role}'")

    return len(reasons) == 0, reasons


# =============================================================================
# STEP B: FULL JD + APPLICATION FORM SPONSORSHIP CHECK
# =============================================================================
def analyze_sponsorship(
    jd_text: str,
    form_text: str | None = None,
    *,
    form_checked: bool = True,
    form_not_checked_reason: str = "",
    preferences: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan FULL JD to the end + application form text for visa sponsorship rules."""
    prefs = preferences or {}
    sp_cfg = prefs.get("sponsorship_rules") or {}
    no_phrases = [str(p).lower() for p in (sp_cfg.get("no_sponsorship_phrases") or [])]
    yes_phrases = [str(p).lower() for p in (sp_cfg.get("positive_sponsorship_phrases") or [])]
    ask_phrases = [str(p).lower() for p in (sp_cfg.get("plain_question_patterns") or [])]

    jd_full = str(jd_text or "")
    form_full = str(form_text or "")
    jd_l = jd_full.lower()
    form_l = form_full.lower()

    # 1. Hard drop if EITHER JD or Form denies sponsorship
    for label, text_orig, text_l in (("JD", jd_full, jd_l), ("application form", form_full, form_l)):
        if not text_l:
            continue
        for phrase in no_phrases:
            if phrase and phrase in text_l:
                return {
                    "drop": True,
                    "drop_reason": f"No sponsorship stated in {label}: '{phrase}'",
                    "sponsorship_status": "no sponsorship",
                    "form_not_checked_reason": "",
                }
        for rx in _NO_SPONSORSHIP_REGEXES:
            m = rx.search(text_orig)
            if m:
                return {
                    "drop": True,
                    "drop_reason": f"No sponsorship stated in {label}: '{m.group(0)[:90]}'",
                    "sponsorship_status": "no sponsorship",
                    "form_not_checked_reason": "",
                }

    # 2. Check explicit positive sponsorship confirmation
    combined_l = f"{jd_l}\n{form_l}"
    if any(p in combined_l for p in yes_phrases):
        return {
            "drop": False,
            "drop_reason": "",
            "sponsorship_status": "JD/form says sponsors",
            "form_not_checked_reason": "",
        }

    # 3. If form could not be inspected (e.g., login wall / CAPTCHA / network block)
    if not form_checked:
        return {
            "drop": False,
            "drop_reason": "",
            "sponsorship_status": "form not checked",
            "form_not_checked_reason": form_not_checked_reason or "application form unavailable without login",
        }

    # 4. Plain Yes/No sponsorship question on the form -> NOT a drop, tag "form asks"
    if form_l and (
        any(p in form_l for p in ask_phrases)
        or re.search(r"will\s+you\b.*\bsponsorship", form_l)
        or re.search(r"require\s+(?:visa\s+)?sponsorship", form_l)
    ):
        return {
            "drop": False,
            "drop_reason": "",
            "sponsorship_status": "form asks",
            "form_not_checked_reason": "",
        }

    # 5. Both JD and form inspected and silent on sponsorship
    return {
        "drop": False,
        "drop_reason": "",
        "sponsorship_status": "JD + form silent",
        "form_not_checked_reason": "",
    }


def evaluate_candidate_deterministic(
    candidate: dict[str, Any],
    preferences: dict[str, Any],
) -> dict[str, Any]:
    """Run Steps A + B deterministically without disk writes or network calls (used by evals & runtime)."""
    passed_gates, gate_reasons = check_hard_gates(candidate, preferences)
    sp = analyze_sponsorship(
        jd_text=str(candidate.get("jd_text") or ""),
        form_text=candidate.get("form_text"),
        form_checked=bool(candidate.get("form_checked", True)),
        form_not_checked_reason=str(candidate.get("form_not_checked_reason") or ""),
        preferences=preferences,
    )

    drop_reasons = list(gate_reasons)
    if sp["drop"]:
        drop_reasons.append(sp["drop_reason"])

    return {
        "passed": passed_gates and not sp["drop"],
        "drop_reasons": drop_reasons,
        "sponsorship_status": sp["sponsorship_status"],
        "form_not_checked_reason": sp["form_not_checked_reason"],
    }


def inspect_application_form(
    apply_url: str,
    ats_type: str,
    *,
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Inspect the live ATS application form page via Playwright to extract form text & written questions."""
    url = (apply_url or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return {
            "form_checked": False,
            "form_not_checked_reason": "missing apply URL",
            "form_text": "",
            "written_questions": [],
        }

    # Lever application form lives at <url>/apply; Ashby at <url>/application
    target_url = url
    if ats_type == "lever" and not url.rstrip("/").endswith("/apply"):
        target_url = url.rstrip("/") + "/apply"
    elif ats_type == "ashby" and not url.rstrip("/").endswith("/application"):
        target_url = url.rstrip("/") + "/application"

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {
            "form_checked": False,
            "form_not_checked_reason": "playwright not installed",
            "form_text": "",
            "written_questions": [],
        }

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(1200)

                # For Greenhouse / Ashby, click the Apply tab/button if form isn't immediately visible
                if ats_type in ("greenhouse", "ashby") and page.locator("form").count() == 0:
                    apply_tab = page.locator("button:has-text('Apply'), a:has-text('Apply')").first
                    if apply_tab.count() > 0:
                        try:
                            apply_tab.click(timeout=3000)
                            page.wait_for_timeout(1000)
                        except Exception:
                            pass

                body_text = page.inner_text("body") or ""
                body_l = body_text.lower()
                if any(
                    gate in body_l
                    for gate in ("verify you are human", "captcha", "sign in to apply", "create an account to apply")
                ):
                    return {
                        "form_checked": False,
                        "form_not_checked_reason": "form gated by login or CAPTCHA",
                        "form_text": "",
                        "written_questions": [],
                    }

                extracted = page.evaluate(
                    """() => {
                        const form = document.querySelector('form') || document.body;
                        const formText = (form.innerText || '').trim();
                        const optionsText = Array.from(form.querySelectorAll('option, [role="option"], label'))
                            .map(el => (el.textContent || '').trim())
                            .filter(Boolean)
                            .join('\\n');

                        const written = [];
                        const textareas = form.querySelectorAll('textarea');
                        for (const ta of textareas) {
                            const id = ta.id;
                            let labelText = '';
                            if (id) {
                                const lbl = form.querySelector(`label[for="${CSS.escape(id)}"]`);
                                if (lbl) labelText = (lbl.innerText || '').trim();
                            }
                            if (!labelText) {
                                const container = ta.closest('div, fieldset, li');
                                const lbl = container ? container.querySelector('label, legend, p') : null;
                                if (lbl) labelText = (lbl.innerText || '').trim();
                            }
                            if (!labelText) labelText = ta.getAttribute('aria-label') || ta.getAttribute('placeholder') || '';
                            if (!labelText) continue;
                            const maxLen = ta.getAttribute('maxlength');
                            written.push({
                                question: labelText.replace(/\\s+/g, ' ').trim(),
                                limit: maxLen ? `${maxLen} chars` : 'none specified'
                            });
                        }
                        return {
                            formText: (formText + '\\n' + optionsText).slice(0, 20000),
                            written
                        };
                    }"""
                )

                raw_written = extracted.get("written") or []
                written_questions = [
                    q
                    for q in raw_written
                    if not any(m in q["question"].lower() for m in _STANDARD_FORM_FIELD_MARKERS)
                ]
                return {
                    "form_checked": True,
                    "form_not_checked_reason": "",
                    "form_text": str(extracted.get("formText") or ""),
                    "written_questions": written_questions,
                }
            finally:
                browser.close()
    except Exception as exc:
        return {
            "form_checked": False,
            "form_not_checked_reason": f"form fetch error ({type(exc).__name__})",
            "form_text": "",
            "written_questions": [],
        }


# =============================================================================
# STEP C: LLM FIT RANKING & WRITTEN FORM ANSWER DRAFTING
# =============================================================================
def _rank_fit_with_llm(
    client: ModelClient,
    candidate: dict[str, Any],
    profile_summary: str,
) -> dict[str, Any]:
    prompt = (
        "Score this job's fit (1-10) for Prakhar Jain.\n"
        f"Candidate profile:\n{profile_summary}\n\n"
        f"Company: {candidate['company']}\n"
        f"Role: {candidate['role']}\n"
        f"Location: {candidate.get('location') or 'Unspecified'} ({candidate.get('work_model') or 'unspecified'})\n"
        f"Pay: {candidate.get('pay') or 'Not listed'}\n"
        f"Sponsorship Status: {candidate.get('sponsorship_status')}\n\n"
        f"Job Description:\n{str(candidate.get('jd_text') or '')[:6000]}\n\n"
        "Return JSON with: score (1-10), why_it_fits (one crisp sentence), "
        "honest_gaps (array of concise gaps), red_flags (array of concerns)."
    )
    res = client.call(
        role="filter",
        prompt=prompt,
        system=(
            "You are Agent 2 (Filter) in AiVillage. Be candid and builder-focused. "
            "Score 8-10 for strong React / React Native / TypeScript / Next.js / Full-Stack / Applied AI matches. "
            "Never use spaced dashes (' - ') or AI-tell buzzwords."
        ),
        json_schema=FIT_RANKING_SCHEMA,
        temperature=0.2,
    )
    parsed = res.get("json") or {}
    return {
        "score": max(1, min(10, int(round(float(parsed.get("score", 6)))))),
        "why_it_fits": _sanitize_answer_text(str(parsed.get("why_it_fits") or "")),
        "honest_gaps": [str(g) for g in (parsed.get("honest_gaps") or [])],
        "red_flags": [str(r) for r in (parsed.get("red_flags") or [])],
        "model_used": f"{res['provider']}:{res['model']}",
    }


def _draft_form_answers(
    client: ModelClient,
    candidate: dict[str, Any],
    written_questions: list[dict[str, str]],
    verified_bullets: str,
) -> list[dict[str, Any]]:
    if not written_questions:
        return []
    prompt = (
        f"Draft concise, copy-paste-ready application form answers for {candidate['company']} — {candidate['role']}.\n"
        "HARD TRUTH RULES:\n"
        "- Use ONLY facts and numbers explicitly present in the verified bullets below.\n"
        "- Never invent metrics, employers, dates, or unconfirmed tools.\n"
        "- NEVER use spaced dashes (' - ', ' -- ') or AI-tell words "
        f"({', '.join(_AI_TELL_WORDS[:12])}). Use plain verbs (built, shipped, owned, led, cut).\n"
        "- Skip any work-authorization or sponsorship questions (leave to Prakhar).\n\n"
        f"Verified Career Facts:\n{verified_bullets}\n\n"
        f"Questions to Answer:\n{json.dumps(written_questions, indent=2)}\n"
    )
    res = client.call(
        role="filter",
        prompt=prompt,
        system="Draft truthful, natural first-person engineering answers strictly grounded in the provided verified bullets.",
        json_schema=FORM_ANSWERS_SCHEMA,
        temperature=0.3,
    )
    raw = (res.get("json") or {}).get("answers") or []
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        cleaned.append(
            {
                "question": str(item.get("question") or "").strip(),
                "limit": str(item.get("limit") or "none specified").strip(),
                "answer": _sanitize_answer_text(str(item.get("answer") or "")),
                "bullet_ids_used": [str(b) for b in (item.get("bullet_ids_used") or [])],
            }
        )
    return cleaned


def _write_shortlist_report(
    *,
    region: str,
    shortlist: list[dict[str, Any]],
    runners_up: list[dict[str, Any]],
    dropped: list[dict[str, Any]],
    source_counts: dict[str, int],
    root: Path,
) -> Path:
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    report_path = root / "world" / "reports" / f"{date_str}-{region}-shortlist.md"

    lines = [
        f"# Daily Job Shortlist ({date_str} · {region.upper()})",
        "",
        "Pick role numbers in Town Hall (**Pick for Tailor**) — Tailor will NEVER run until you select.",
        "",
        "## Shortlist (Top 15)",
        "",
        "| # | Company | Role | Location | Pay | Sponsorship | Fit | Why It Fits | Apply |",
        "|---:|---|---|---|---|---|---:|---|---|",
    ]
    for idx, item in enumerate(shortlist, 1):
        sp = item["sponsorship_status"]
        if sp == "form not checked" and item.get("form_not_checked_reason"):
            sp = f"form not checked ({item['form_not_checked_reason']})"
        pay = item.get("pay") or "Not listed"
        loc = item.get("location") or "US"
        why = (item.get("why_it_fits") or "").replace("|", "/")
        apply_link = f"[Apply]({item['url']})" if item.get("url") else "-"
        lines.append(
            f"| {idx} | {item['company']} | {item['role']} | {loc} | {pay} | {sp} | {item['fit_score']}/10 | {why} | {apply_link} |"
        )

    lines.extend(["", "## Runners-Up"])
    if runners_up:
        for item in runners_up:
            lines.append(
                f"- **{item['company']}** — {item['role']} ({item['fit_score']}/10, {item['sponsorship_status']}) — {item['url']}"
            )
    else:
        lines.append("- None")

    lines.extend(["", "## Skipped / Dropped"])
    if dropped:
        for item in dropped:
            lines.append(
                f"- **{item['company']}** — {item['role']}: {'; '.join(item.get('drop_reasons') or ['dropped'])}"
            )
    else:
        lines.append("- None")

    lines.extend(["", "## Source Stats"])
    for src, cnt in sorted(source_counts.items()):
        lines.append(f"- `{src}`: {cnt}")
    lines.append(f"- Total Evaluated: {len(shortlist) + len(runners_up) + len(dropped)}")
    lines.append(f"- Shortlisted: {len(shortlist)} | Runners-Up: {len(runners_up)} | Dropped: {len(dropped)}")

    fm = {
        "document": "daily_shortlist",
        "date": date_str,
        "region": region,
        "shortlisted": len(shortlist),
        "runners_up": len(runners_up),
        "dropped": len(dropped),
        "no_auto_submit": True,
        "generated_at": world.utc_now_iso(),
    }
    world.atomic_write_markdown(report_path, fm, "\n".join(lines) + "\n")
    return report_path


def run_filter(
    dry_run: bool = False,
    *,
    skip_form_browser: bool = False,
    skip_llm: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Run Agent 2 (Filter & Form Inspector) over all job bundles in world/tasks/backlog/."""
    project_root = world.resolve_root(root)
    world.ensure_world_layout(project_root)
    config = world.load_config(project_root)
    preferences = load_preferences(project_root)

    filter_cfg = config.get("filter") or {}
    shortlist_cap = int(filter_cfg.get("shortlist_cap", 15))
    min_fit_score = int(filter_cfg.get("min_fit_score", 6))
    form_timeout_ms = int(filter_cfg.get("form_check_timeout_ms", 15000))

    profile_path = project_root / "world" / "profile" / "profile.json"
    profile_summary = profile_path.read_text(encoding="utf-8") if profile_path.is_file() else ""
    verified_bullets = _load_verified_bullets_context(project_root)

    started_at = world.utc_now_iso()
    world.write_agent_desk(
        "filter",
        {
            "agent": "filter",
            "status": "working",
            "current_task": "Inspecting backlog JDs, forms & sponsorship rules",
            "last_run": started_at,
        },
        f"# Filter Desk\n\n- **Started:** {started_at}\n- **Mode:** {'dry-run' if dry_run else 'live'}\n",
        root=project_root,
    )

    shortlist: list[dict[str, Any]] = []
    runners_up: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    source_counts: dict[str, int] = {}
    report_path: Path | None = None
    region_label = "east"
    error_message: str | None = None

    try:
        backlog_dir = project_root / "world" / "tasks" / "backlog"
        bundle_dirs = sorted(
            [p for p in backlog_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
            if backlog_dir.is_dir()
            else []
        )

        # Only process job.md bundles (ignore any legacy pre-pivot scout.md bundles)
        job_bundles: list[tuple[Path, dict[str, Any]]] = []
        for bdir in bundle_dirs:
            job_md = bdir / "job.md"
            if not job_md.is_file():
                continue
            doc = world.read_markdown(job_md)
            fm = doc["frontmatter"]
            job_bundles.append(
                (
                    bdir,
                    {
                        "task_id": bdir.name,
                        "company": str(fm.get("company") or "Unknown Company"),
                        "role": str(fm.get("role") or bdir.name),
                        "url": str(fm.get("url") or ""),
                        "location": str(fm.get("location") or ""),
                        "pay": str(fm.get("pay") or ""),
                        "work_model": str(fm.get("work_model") or "unspecified"),
                        "ats_type": str(fm.get("ats_type") or world.detect_ats_type(str(fm.get("url") or ""))),
                        "source": str(fm.get("source") or "manual_override"),
                        "region": str(fm.get("region") or "east"),
                        "jd_text": doc["body"],
                    },
                )
            )

        if job_bundles:
            region_label = job_bundles[0][1].get("region") or "east"

        # Ledger batch check first
        ledger_skips = ledger.check_batch_with_reasons(
            [(c["company"], c["role"]) for _, c in job_bundles],
            root=project_root,
        )

        model_client = None if skip_llm else ModelClient(root=project_root)
        passing_scored: list[tuple[Path, dict[str, Any]]] = []

        for bdir, cand in job_bundles:
            src = cand["source"]
            source_counts[src] = source_counts.get(src, 0) + 1

            # Ledger check
            if (cand["company"], cand["role"]) in ledger_skips:
                reason = f"Already in applied ledger: {ledger_skips[(cand['company'], cand['role'])]}"
                cand["drop_reasons"] = [reason]
                cand["sponsorship_status"] = "form not checked"
                dropped.append(cand)
                if not dry_run:
                    _write_fit_and_archive(bdir, cand, project_root)
                continue

            # Step A: Deterministic $0 hard gates
            passed_gates, gate_reasons = check_hard_gates(cand, preferences)
            if not passed_gates:
                cand["drop_reasons"] = gate_reasons
                cand["sponsorship_status"] = "form not checked"
                dropped.append(cand)
                if not dry_run:
                    _write_fit_and_archive(bdir, cand, project_root)
                continue

            # Step B: Full JD + Application Form sponsorship check
            if skip_form_browser:
                form_info = {
                    "form_checked": False,
                    "form_not_checked_reason": "dry-run browser form check skipped",
                    "form_text": "",
                    "written_questions": [],
                }
            else:
                form_info = inspect_application_form(
                    cand["url"],
                    cand["ats_type"],
                    timeout_ms=form_timeout_ms,
                )

            sp = analyze_sponsorship(
                jd_text=cand["jd_text"],
                form_text=form_info["form_text"],
                form_checked=form_info["form_checked"],
                form_not_checked_reason=form_info["form_not_checked_reason"],
                preferences=preferences,
            )
            cand["sponsorship_status"] = sp["sponsorship_status"]
            cand["form_not_checked_reason"] = sp["form_not_checked_reason"]

            if sp["drop"]:
                cand["drop_reasons"] = [sp["drop_reason"]]
                dropped.append(cand)
                if not dry_run:
                    _write_fit_and_archive(bdir, cand, project_root)
                continue

            # Step C: LLM Fit Ranking + Written Form Answers
            if model_client is not None:
                fit = _rank_fit_with_llm(model_client, cand, profile_summary)
                answers = _draft_form_answers(
                    model_client,
                    cand,
                    form_info["written_questions"],
                    verified_bullets,
                )
            else:
                fit = {
                    "score": 7,
                    "why_it_fits": "Passed hard gates and sponsorship inspection (LLM skipped).",
                    "honest_gaps": [],
                    "red_flags": [],
                    "model_used": "deterministic-only",
                }
                answers = []

            cand["fit_score"] = fit["score"]
            cand["why_it_fits"] = fit["why_it_fits"]
            cand["honest_gaps"] = fit["honest_gaps"]
            cand["red_flags"] = fit["red_flags"]
            cand["model_used"] = fit["model_used"]
            cand["form_answers"] = answers

            if fit["score"] < min_fit_score:
                cand["drop_reasons"] = [f"Fit score {fit['score']}/10 below min_fit_score ({min_fit_score})"]
                dropped.append(cand)
                if not dry_run:
                    _write_fit_and_archive(bdir, cand, project_root)
                continue

            passing_scored.append((bdir, cand))

        # Step D: Sort by fit score descending & enforce top 15 shortlist cap
        passing_scored.sort(key=lambda pair: pair[1]["fit_score"], reverse=True)
        for idx, (bdir, cand) in enumerate(passing_scored):
            if idx < shortlist_cap:
                shortlist.append(cand)
                if not dry_run:
                    _write_fit_and_promote(bdir, cand, project_root)
            else:
                cand["drop_reasons"] = [f"Runner-up beyond top {shortlist_cap} shortlist cap (fit {cand['fit_score']}/10)"]
                runners_up.append(cand)
                if not dry_run:
                    _write_fit_and_archive(bdir, cand, project_root)

        if not dry_run and (shortlist or runners_up or dropped):
            report_path = _write_shortlist_report(
                region=region_label,
                shortlist=shortlist,
                runners_up=runners_up,
                dropped=dropped,
                source_counts=source_counts,
                root=project_root,
            )

        return {
            "shortlist": shortlist,
            "runners_up": runners_up,
            "dropped": dropped,
            "report_path": str(report_path.relative_to(project_root)) if report_path else None,
        }
    except Exception as exc:
        error_message = f"{type(exc).__name__}: {exc}"
        logger.exception("Filter run failed: %s", error_message)
        raise
    finally:
        finished_at = world.utc_now_iso()
        lines = [
            "# Filter Desk",
            "",
            "## Last Filter Summary",
            f"- **Completed At:** {finished_at}",
            f"- **Mode:** {'dry-run' if dry_run else 'live'}",
            f"- **Shortlisted (filtered/):** {len(shortlist)} (cap {shortlist_cap})",
            f"- **Runners-Up:** {len(runners_up)}",
            f"- **Dropped (archived/):** {len(dropped)}",
        ]
        if report_path:
            lines.append(f"- **Report:** `{report_path.relative_to(project_root)}`")
        if error_message:
            lines.extend(["", "## Error", f"- {error_message}"])
        elif shortlist:
            lines.extend(["", "## Top Shortlist"])
            for item in shortlist[:10]:
                lines.append(
                    f"- **[{item['fit_score']}/10]** {item['company']} — {item['role']} (*{item['sponsorship_status']}*)"
                )
        world.write_agent_desk(
            "filter",
            {
                "agent": "filter",
                "status": "idle",
                "current_task": None,
                "last_run": finished_at,
            },
            "\n".join(lines) + "\n",
            root=project_root,
        )


def _write_fit_and_promote(bundle_dir: Path, cand: dict[str, Any], root: Path) -> None:
    now_iso = world.utc_now_iso()
    fit_fm = {
        "id": cand["task_id"],
        "company": cand["company"],
        "role": cand["role"],
        "fit_score": cand["fit_score"],
        "sponsorship_status": cand["sponsorship_status"],
        "form_not_checked_reason": cand.get("form_not_checked_reason") or "",
        "pay": cand.get("pay") or "",
        "picked_for_tailor": False,
        "model_used": cand.get("model_used") or "",
        "updated_at": now_iso,
    }
    gaps_md = "\n".join(f"- {g}" for g in (cand.get("honest_gaps") or [])) or "- None noted"
    flags_md = "\n".join(f"- {r}" for r in (cand.get("red_flags") or [])) or "- None noted"
    fit_body = (
        f"# Fit Analysis: {cand['company']} — {cand['role']}\n\n"
        f"- **Fit Score:** {cand['fit_score']}/10\n"
        f"- **Sponsorship Status:** `{cand['sponsorship_status']}`"
        + (f" ({cand['form_not_checked_reason']})" if cand.get("form_not_checked_reason") else "")
        + f"\n- **Why It Fits:** {cand.get('why_it_fits') or ''}\n\n"
        f"## Honest Gaps\n{gaps_md}\n\n"
        f"## Red Flags\n{flags_md}\n"
    )
    world.atomic_write_markdown(bundle_dir / "fit.md", fit_fm, fit_body)

    answers = cand.get("form_answers") or []
    ans_fm = {
        "id": cand["task_id"],
        "company": cand["company"],
        "role": cand["role"],
        "question_count": len(answers),
        "updated_at": now_iso,
    }
    if answers:
        ans_blocks = ["# Draft Application Form Answers", "", "_Work-authorization and sponsorship questions are left for Prakhar._", ""]
        for i, a in enumerate(answers, 1):
            ans_blocks.extend(
                [
                    f"## Q{i}: {a['question']}",
                    f"- **Limit:** {a['limit']}",
                    f"- **Verified Bullets Cited:** {', '.join(a.get('bullet_ids_used') or []) or 'general verified profile'}",
                    "",
                    a["answer"],
                    "",
                ]
            )
        ans_body = "\n".join(ans_blocks)
    else:
        ans_body = "# Draft Application Form Answers\n\nNo written essay or short-answer questions detected on the application form.\n"
    world.atomic_write_markdown(bundle_dir / "form_answers.md", ans_fm, ans_body)

    # Mirror sponsorship_status and fit_score onto job.md before atomic move
    job_doc = world.read_markdown(bundle_dir / "job.md")
    job_fm = dict(job_doc["frontmatter"])
    job_fm["fit_score"] = cand["fit_score"]
    job_fm["sponsorship_status"] = cand["sponsorship_status"]
    job_fm["form_not_checked_reason"] = cand.get("form_not_checked_reason") or ""
    job_fm["why_it_fits"] = cand.get("why_it_fits") or ""
    job_fm["picked_for_tailor"] = False
    world.atomic_write_markdown(bundle_dir / "job.md", job_fm, job_doc["body"])

    world.move_task(cand["task_id"], "filtered", root=root)


def _write_fit_and_archive(bundle_dir: Path, cand: dict[str, Any], root: Path) -> None:
    now_iso = world.utc_now_iso()
    reasons = cand.get("drop_reasons") or ["Filtered out"]
    fit_fm = {
        "id": cand["task_id"],
        "company": cand["company"],
        "role": cand["role"],
        "decision": "dropped",
        "sponsorship_status": cand.get("sponsorship_status") or "form not checked",
        "drop_reasons": reasons,
        "updated_at": now_iso,
    }
    fit_body = (
        f"# Dropped: {cand['company']} — {cand['role']}\n\n"
        "## Drop Reasons\n"
        + "\n".join(f"- {r}" for r in reasons)
        + "\n"
    )
    world.atomic_write_markdown(bundle_dir / "fit.md", fit_fm, fit_body)
    world.move_task(cand["task_id"], "archived", root=root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run AiVillage Agent 2 (Filter & Form Inspector).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate backlog bundles without moving folders or writing shortlist reports.",
    )
    parser.add_argument(
        "--skip-form-browser",
        action="store_true",
        help="Skip Playwright form page visits during dry-run.",
    )
    parser.add_argument(
        "--skip-llm",
        action="store_true",
        help="Skip LLM scoring (run deterministic gates and sponsorship checks only).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    result = run_filter(
        dry_run=args.dry_run,
        skip_form_browser=args.skip_form_browser,
        skip_llm=args.skip_llm,
    )
    print(
        f"\nFilter finished ({'dry-run' if args.dry_run else 'live'}): "
        f"shortlist={len(result['shortlist'])}, runners_up={len(result['runners_up'])}, "
        f"dropped={len(result['dropped'])}"
    )
    for idx, item in enumerate(result["shortlist"], 1):
        print(
            f"  {idx}. [{item['fit_score']}/10] {item['company']} — {item['role']} "
            f"[{item['sponsorship_status']}] ({item.get('pay') or 'pay unlisted'})"
        )
    if result["dropped"]:
        print("Dropped:")
        for item in result["dropped"]:
            print(f"  - {item['company']} — {item['role']}: {'; '.join(item['drop_reasons'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
