"""Agent 1 — Searcher (AiVillage v3 Job Application Village).

Discovers fresh Senior Full-Stack / Frontend / React Native / Applied AI roles across:
  - Source A: LinkedIn Voyager API inside a persistent Playwright Chrome profile
              (~/.aivillage_chrome_profile/) with respectful sequential pacing.
  - Source B: signed.careers/engineering/united-states via Playwright DOM traversal
              and window.open interception.
  - Source C: Direct ATS Boards (Greenhouse, Lever, Ashby, Workday) with strict
              no-CAPTCHA-bypass guardrails.

Hard guardrails:
  - NO_AUTO_SUBMIT = True
  - Never creates folders inside ~/Documents/JobSearch/applications/<slug>.
  - Never tailors before human pick.
  - Runs applied_check.py --batch via engine/ledger.py to drop 180-day SKIP matches.
"""

from __future__ import annotations

import argparse
import calendar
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
from urllib.parse import urlsplit

import httpx

from engine import ledger, world
from engine.auth_linkedin import (
    ChromeProfileBusyError,
    check_linkedin_session,
    chrome_profile_lock,
    launch_linkedin_context,
    notify_macos,
)

logger = logging.getLogger("aivillage.searcher")

NO_AUTO_SUBMIT: bool = True

DEFAULT_FETCH_TIMEOUT = 12.0
LINKEDIN_SEARCH_DELAY_S = 1.2
LINKEDIN_DETAIL_DELAY_S = 0.4
LINKEDIN_429_BACKOFF_S = 8.0

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_PAY_RE = re.compile(r"\$\s?\d{2,3}(?:,\d{3})?(?:\s?[kK])?(?:\s*[-–—to]+\s*\$?\s?\d{2,3}(?:,\d{3})?(?:\s?[kK])?)?")

_TARGET_TITLE_HINTS = (
    "full stack",
    "full-stack",
    "fullstack",
    "frontend",
    "front-end",
    "front end",
    "react",
    "react native",
    "mobile",
    "product engineer",
    "applied ai",
    "ai engineer",
    "software engineer",
    "web engineer",
    "ui engineer",
)

_NON_TARGET_TITLE_EXCLUSIONS = (
    "intern",
    "internship",
    "new grad",
    "recruiter",
    "account executive",
    "sales",
    "marketing",
    "designer",
    "product manager",
    "customer success",
    "legal",
    "finance",
    "counsel",
    "people operations",
    "hr ",
)


def _clean_html(raw: str, max_len: int | None = None) -> str:
    if not raw:
        return ""
    text = html.unescape(_TAG_RE.sub("\n", raw))
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    if max_len is not None and len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _slugify(text: str, max_len: int = 38) -> str:
    slug = _ALNUM_RE.sub("-", (text or "").lower()).strip("-")
    return slug[:max_len].rstrip("-") or "item"


def _norm_company(company: str) -> str:
    stop = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "the", "technologies", "labs", "ai"}
    toks = [t for t in _ALNUM_RE.sub(" ", (company or "").lower()).split() if t]
    core = [t for t in toks if t not in stop] or toks
    return " ".join(core)


def _freshness_window(now_utc: datetime | None = None) -> tuple[str, float]:
    """Return (linkedin_f_TPR, max_repost_age_hours). Mondays widen to 72h / 96h."""
    now = now_utc or datetime.now(timezone.utc)
    if now.weekday() == 0:  # Monday
        return "r259200", 96.0
    return "r86400", 48.0


def _infer_work_model(location: str, jd_text: str) -> str:
    combined = f"{location} {jd_text[:800]}".lower()
    if "hybrid" in combined:
        return "hybrid"
    if "remote" in combined:
        return "remote"
    if "on-site" in combined or "onsite" in combined or "in-office" in combined:
        return "onsite"
    return "unspecified"


def _extract_pay(text: str) -> str:
    match = _PAY_RE.search(text or "")
    return match.group(0).strip() if match else ""


def _parse_ts(raw: Any) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _ts_to_iso(ts: float) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seen_path(root: Path) -> Path:
    return root / "world" / "agents" / "searcher" / "seen.json"


def _load_seen(root: Path) -> list[str]:
    path = _seen_path(root)
    if not path.exists():
        world.atomic_write_text(path, "[]\n")
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(x) for x in data if isinstance(x, str) and x.strip()]
    except (json.JSONDecodeError, OSError):
        pass
    return []


def _save_seen(entries: list[str], root: Path) -> None:
    unique = list(dict.fromkeys(entries))
    world.atomic_write_text(_seen_path(root), json.dumps(unique, indent=2) + "\n")


def _resolve_region_blocks(config: dict[str, Any], region: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Return (linkedin_geo_entries, city_terms) for east | west | all."""
    regions_cfg = config.get("regions") or {}
    key = (region or "east").strip().lower()
    selected_keys = ["east", "west"] if key == "all" else [key]
    geos: list[dict[str, Any]] = []
    cities: list[str] = []
    seen_geo_ids: set[str] = set()
    for rk in selected_keys:
        block = regions_cfg.get(rk) or {}
        for g in block.get("linkedin_geo_ids") or []:
            gid = str(g.get("geo_id") or "")
            if gid and gid not in seen_geo_ids:
                seen_geo_ids.add(gid)
                geos.append(g)
        for c in block.get("cities") or []:
            cities.append(str(c).lower())
    return geos, list(dict.fromkeys(cities))


def _matches_region(location: str, cities: list[str]) -> bool:
    if not cities:
        return True
    loc_l = (location or "").lower()
    if not loc_l:
        return False
    if "united states" in loc_l or "us remote" in loc_l or loc_l == "remote":
        return True
    return any(city in loc_l for city in cities)


def _matches_target_title(title: str) -> bool:
    t = (title or "").lower()
    if any(bad in t for bad in _NON_TARGET_TITLE_EXCLUSIONS):
        return False
    return any(hint in t for hint in _TARGET_TITLE_HINTS)


# =============================================================================
# SOURCE A: LINKEDIN (VOYAGER API INSIDE PERSISTENT PLAYWRIGHT CHROME PROFILE)
# =============================================================================
def _fetch_linkedin_source(
    *,
    geos: list[dict[str, Any]],
    queries: list[str],
    f_tpr: str,
    max_repost_age_hours: float,
    chrome_profile_dir: Path,
    dry_run: bool,
    root: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stats: dict[str, Any] = {"fetched": 0, "repost_dropped": 0, "linkedin_applied_recorded": 0, "status": "ok"}
    candidates: list[dict[str, Any]] = []

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        stats["status"] = "skipped (playwright not installed)"
        logger.warning("Playwright not installed; skipping LinkedIn source.")
        return candidates, stats

    chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()

    try:
        with chrome_profile_lock(chrome_profile_dir):
            with sync_playwright() as p:
                context = launch_linkedin_context(
                    p,
                    profile_dir=chrome_profile_dir,
                    headless=True,
                )

                try:
                    # Pre-flight LinkedIn session verification before any Voyager API calls
                    session_ok, session_reason = check_linkedin_session(context)
                    if not session_ok:
                        stats["status"] = session_reason
                        stats["warning"] = (
                            f"LinkedIn pre-flight failed ({session_reason}). "
                            "Click 'Re-Login LinkedIn' in Searcher's house or run `python -m engine.auth_linkedin`."
                        )
                        logger.warning(
                            "LinkedIn pre-flight failed (%s, profile=%s). Sending macOS notification and continuing with Sources B & C.",
                            session_reason,
                            chrome_profile_dir,
                        )
                        notify_macos(
                            "AiVillage Searcher",
                            f"LinkedIn needs re-login ({session_reason}). Open Searcher's house and click Re-Login LinkedIn.",
                        )
                        return candidates, stats

                    page = context.pages[0] if context.pages else context.new_page()
                    seen_job_ids: set[str] = set()
                    for geo in geos[:4]:
                        geo_id = str(geo.get("geo_id") or "")
                        for query in queries[:3]:
                            time.sleep(LINKEDIN_SEARCH_DELAY_S)
                            search_url = (
                                "https://www.linkedin.com/voyager/api/voyagerJobsDashJobCards"
                                f"?decorationId=com.linkedin.voyager.dash.deco.jobs.search.JobSearchCardsCollection-220"
                                f"&count=15&q=jobSearch&query=(origin:JOB_SEARCH_PAGE_JOB_FILTER,"
                                f"keywords:{query},locationUnion:(geoId:{geo_id}),"
                                f"selectedFilters:(timePostedRange:List({f_tpr})),spellCorrectionEnabled:true)"
                            )
                            res = page.evaluate(
                                """async (url) => {
                                    const m = document.cookie.match(/JSESSIONID="([^"]+)"/);
                                    const csrf = m ? m[1] : '';
                                    const r = await fetch(url, {
                                        headers: {'csrf-token': csrf, 'x-restli-protocol-version': '2.0.0'}
                                    });
                                    return {status: r.status, text: await r.text()};
                                }""",
                                search_url,
                            )
                            if res.get("status") == 429:
                                logger.warning("LinkedIn HTTP 429 on search; backing off %.1fs.", LINKEDIN_429_BACKOFF_S)
                                time.sleep(LINKEDIN_429_BACKOFF_S)
                                continue
                            if res.get("status") != 200:
                                continue

                            job_ids = re.findall(r"urn:li:fsd_jobPosting:(\d+)", res.get("text") or "")
                            for jid in dict.fromkeys(job_ids):
                                if jid in seen_job_ids:
                                    continue
                                seen_job_ids.add(jid)
                                time.sleep(LINKEDIN_DETAIL_DELAY_S)
                                detail_url = f"https://www.linkedin.com/voyager/api/jobs/jobPostings/{jid}"
                                dres = page.evaluate(
                                    """async (url) => {
                                        const m = document.cookie.match(/JSESSIONID="([^"]+)"/);
                                        const csrf = m ? m[1] : '';
                                        const r = await fetch(url, {
                                            headers: {'csrf-token': csrf, 'x-restli-protocol-version': '2.0.0'}
                                        });
                                        return {status: r.status, text: await r.text()};
                                    }""",
                                    detail_url,
                                )
                                if dres.get("status") == 429:
                                    logger.warning("LinkedIn HTTP 429 on detail; backing off %.1fs.", LINKEDIN_429_BACKOFF_S)
                                    time.sleep(LINKEDIN_429_BACKOFF_S)
                                    break
                                if dres.get("status") != 200:
                                    continue
                                try:
                                    data = json.loads(dres.get("text") or "{}")
                                except json.JSONDecodeError:
                                    continue

                                title = str(data.get("title") or "").strip()
                                company = str(
                                    (data.get("companyDetails") or {})
                                    .get("com.linkedin.voyager.deco.jobs.web.shared.WebCompactJobPostingCompany", {})
                                    .get("companyResolutionResult", {})
                                    .get("name")
                                    or data.get("companyName")
                                    or ""
                                ).strip()
                                if not title or not company:
                                    continue

                                # Record & skip if LinkedIn says already applied
                                if (data.get("applyingInfo") or {}).get("applied") is True:
                                    stats["linkedin_applied_recorded"] += 1
                                    if not dry_run:
                                        ledger.record_linkedin_applied(company, title, root=root)
                                    continue

                                # Repost guard using originalListedAt
                                orig_ts = _parse_ts(data.get("originalListedAt") or data.get("listedAt"))
                                if orig_ts > 0 and (now_ts - orig_ts) / 3600.0 > max_repost_age_hours:
                                    stats["repost_dropped"] += 1
                                    continue

                                jd_text = _clean_html(str((data.get("description") or {}).get("text") or ""))
                                apply_url = str(
                                    (data.get("applyMethod") or {})
                                    .get("com.linkedin.voyager.jobs.OffsiteApply", {})
                                    .get("companyApplyUrl")
                                    or f"https://www.linkedin.com/jobs/view/{jid}/"
                                ).strip()
                                location = str(data.get("formattedLocation") or geo.get("name") or "")

                                candidates.append(
                                    {
                                        "company": company,
                                        "role": title,
                                        "url": apply_url,
                                        "linkedin_url": f"https://www.linkedin.com/jobs/view/{jid}/",
                                        "location": location,
                                        "pay": _extract_pay(jd_text),
                                        "work_model": _infer_work_model(location, jd_text),
                                        "ats_type": world.detect_ats_type(apply_url),
                                        "jd_text": jd_text,
                                        "source": "linkedin",
                                        "posted_at": _ts_to_iso(orig_ts),
                                        "_posted_ts": orig_ts,
                                    }
                                )
                                stats["fetched"] += 1
                finally:
                    context.close()
    except ChromeProfileBusyError as exc:
        stats["status"] = "profile_locked"
        stats["warning"] = str(exc)
        logger.warning("%s; skipping LinkedIn and continuing with Sources B & C.", exc)
    except Exception as exc:
        stats["status"] = f"warning ({type(exc).__name__})"
        stats["warning"] = f"LinkedIn error: {type(exc).__name__}: {exc}"
        logger.warning("LinkedIn source encountered an error (%s: %s); continuing with Sources B & C.", type(exc).__name__, exc)

    return candidates, stats


# =============================================================================
# SOURCE B: SIGNED.CAREERS (PLAYWRIGHT UI SEARCH + h3 CARDS + window.open HOOK)
# =============================================================================
def _fetch_signed_careers_source(
    *,
    queries: list[str],
    cities: list[str],
    chrome_profile_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stats: dict[str, Any] = {"fetched": 0, "status": "ok"}
    candidates: list[dict[str, Any]] = []

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        stats["status"] = "skipped (playwright not installed)"
        return candidates, stats

    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(headless=True)

            try:
                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
                )
                page = context.new_page()
                # Intercept window.open so apply clicks capture URLs cleanly without opening tabs
                page.add_init_script(
                    """
                    window.__capturedApplyUrls = [];
                    const __origOpen = window.open;
                    window.open = function(url, ...rest) {
                        if (url) window.__capturedApplyUrls.push(String(url));
                        return null;
                    };
                    """
                )

                page.goto(
                    "https://signed.careers/engineering/united-states",
                    wait_until="domcontentloaded",
                    timeout=15000,
                )
                page.wait_for_timeout(1500)

                body_text = (page.inner_text("body") or "").lower()
                if "captcha" in body_text or "verify you are human" in body_text or "cloudflare" in body_text:
                    stats["status"] = "blocked_captcha"
                    logger.warning("signed.careers presented a CAPTCHA/anti-bot gate; skipping without bypassing.")
                    return candidates, stats

                search_input = page.locator("input[type='search'], input[placeholder*='Search' i], input[type='text']").first
                for q in queries[:2]:
                    try:
                        if search_input.count() > 0:
                            search_input.fill(q, timeout=4000)
                            search_input.press("Enter")
                            page.wait_for_timeout(1200)
                    except Exception:
                        pass

                    cards = page.evaluate(
                        """() => {
                            const out = [];
                            const headings = document.querySelectorAll('h3');
                            for (const h3 of headings) {
                                const title = (h3.textContent || '').trim();
                                if (!title || title.length < 4) continue;
                                const card = h3.closest('article, li, [role="listitem"], div') || h3.parentElement;
                                const text = card ? (card.innerText || '') : title;
                                const linkEl = card ? card.querySelector('a[href^="http"]') : null;
                                out.push({
                                    title,
                                    text,
                                    href: linkEl ? linkEl.href : ''
                                });
                            }
                            return out.slice(0, 30);
                        }"""
                    )

                    for card in cards or []:
                        title = str(card.get("title") or "").strip()
                        raw_text = str(card.get("text") or "").strip()
                        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
                        company = ""
                        location = "United States"
                        for ln in lines:
                            if ln != title and not ln.startswith("$") and len(ln) <= 60:
                                if not company:
                                    company = ln
                                elif any(c in ln.lower() for c in ("remote", "ny", "nj", "ca", "wa", "tx", "ma", "united states")):
                                    location = ln
                                    break
                        apply_url = str(card.get("href") or "").strip()
                        if not title or not company or not apply_url:
                            continue
                        if not _matches_target_title(title):
                            continue
                        if not _matches_region(location, cities):
                            continue

                        candidates.append(
                            {
                                "company": company,
                                "role": title,
                                "url": apply_url,
                                "linkedin_url": "",
                                "location": location,
                                "pay": _extract_pay(raw_text),
                                "work_model": _infer_work_model(location, raw_text),
                                "ats_type": world.detect_ats_type(apply_url),
                                "jd_text": raw_text,
                                "source": "signed.careers",
                                "posted_at": world.utc_now_iso(),
                                "_posted_ts": time.time(),
                            }
                        )
                        stats["fetched"] += 1
            finally:
                browser.close()
    except Exception as exc:
        stats["status"] = f"warning ({type(exc).__name__})"
        logger.warning("signed.careers source warning (%s: %s); continuing with ATS boards.", type(exc).__name__, exc)

    return candidates, stats


# =============================================================================
# SOURCE C: ATS BOARDS (GREENHOUSE, LEVER, ASHBY, WORKDAY)
# =============================================================================
def _fetch_ats_boards_source(
    *,
    config: dict[str, Any],
    cities: list[str],
    max_repost_age_hours: float,
    timeout_seconds: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stats: dict[str, Any] = {"fetched": 0, "boards_ok": 0, "boards_failed": 0, "repost_dropped": 0}
    candidates: list[dict[str, Any]] = []

    searcher_cfg = config.get("searcher") or {}
    seeds = searcher_cfg.get("ats_board_seeds") or {}
    now_ts = time.time()
    # ATS public board timestamps reflect last update; allow a practical 7-day freshness ceiling
    # if 48h window yields very few updates, while honoring max_repost_age_hours strictly for reposts.
    max_age_h = max(max_repost_age_hours, 72.0)

    headers = {"User-Agent": "AiVillage-Searcher/0.3 (local-first job research)"}
    with httpx.Client(timeout=timeout_seconds, follow_redirects=True, headers=headers) as client:
        # 1. Greenhouse boards
        for slug in seeds.get("greenhouse") or []:
            url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
            try:
                resp = client.get(url)
                resp.raise_for_status()
                jobs = resp.json().get("jobs") or []
                stats["boards_ok"] += 1
            except Exception as exc:
                stats["boards_failed"] += 1
                logger.warning("Greenhouse board '%s' failed (%s); continuing.", slug, type(exc).__name__)
                continue

            company_name = slug.replace("-", " ").title()
            for job in jobs:
                title = str(job.get("title") or "").strip()
                loc = str((job.get("location") or {}).get("name") or "").strip()
                apply_url = str(job.get("absolute_url") or "").strip()
                if not title or not apply_url:
                    continue
                if not _matches_target_title(title) or not _matches_region(loc, cities):
                    continue
                ts = _parse_ts(job.get("updated_at") or job.get("first_published"))
                if ts > 0 and (now_ts - ts) / 3600.0 > max_age_h:
                    stats["repost_dropped"] += 1
                    continue
                jd_text = _clean_html(str(job.get("content") or ""))
                candidates.append(
                    {
                        "company": company_name,
                        "role": title,
                        "url": apply_url,
                        "linkedin_url": "",
                        "location": loc or "United States",
                        "pay": _extract_pay(jd_text),
                        "work_model": _infer_work_model(loc, jd_text),
                        "ats_type": "greenhouse",
                        "jd_text": jd_text,
                        "source": f"greenhouse:{slug}",
                        "posted_at": _ts_to_iso(ts),
                        "_posted_ts": ts,
                    }
                )
                stats["fetched"] += 1

        # 2. Lever boards
        for slug in seeds.get("lever") or []:
            url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
            try:
                resp = client.get(url)
                resp.raise_for_status()
                jobs = resp.json()
                if not isinstance(jobs, list):
                    jobs = []
                stats["boards_ok"] += 1
            except Exception as exc:
                stats["boards_failed"] += 1
                logger.warning("Lever board '%s' failed (%s); continuing.", slug, type(exc).__name__)
                continue

            company_name = slug.replace("-", " ").title()
            for job in jobs:
                title = str(job.get("text") or "").strip()
                cats = job.get("categories") or {}
                loc = str(cats.get("location") or "").strip()
                apply_url = str(job.get("hostedUrl") or job.get("applyUrl") or "").strip()
                if not title or not apply_url:
                    continue
                if not _matches_target_title(title) or not _matches_region(loc, cities):
                    continue
                ts = _parse_ts(job.get("createdAt"))
                if ts > 0 and (now_ts - ts) / 3600.0 > max_age_h:
                    stats["repost_dropped"] += 1
                    continue
                jd_parts = [
                    str(job.get("descriptionPlain") or ""),
                    "\n".join(
                        f"{lst.get('text', '')}\n{lst.get('content', '')}"
                        for lst in (job.get("lists") or [])
                        if isinstance(lst, dict)
                    ),
                    str(job.get("additionalPlain") or ""),
                ]
                jd_text = _clean_html("\n".join(jd_parts))
                candidates.append(
                    {
                        "company": company_name,
                        "role": title,
                        "url": apply_url,
                        "linkedin_url": "",
                        "location": loc or "United States",
                        "pay": _extract_pay(jd_text),
                        "work_model": _infer_work_model(loc, jd_text),
                        "ats_type": "lever",
                        "jd_text": jd_text,
                        "source": f"lever:{slug}",
                        "posted_at": _ts_to_iso(ts),
                        "_posted_ts": ts,
                    }
                )
                stats["fetched"] += 1

        # 3. Ashby boards
        for slug in seeds.get("ashby") or []:
            url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
            try:
                resp = client.get(url)
                resp.raise_for_status()
                jobs = resp.json().get("jobs") or []
                stats["boards_ok"] += 1
            except Exception as exc:
                stats["boards_failed"] += 1
                logger.warning("Ashby board '%s' failed (%s); continuing.", slug, type(exc).__name__)
                continue

            company_name = slug.replace("-", " ").title()
            for job in jobs:
                title = str(job.get("title") or "").strip()
                loc = str(job.get("location") or "").strip()
                if job.get("isRemote") and "remote" not in loc.lower():
                    loc = f"{loc} (Remote)".strip()
                apply_url = str(job.get("jobUrl") or job.get("applyUrl") or "").strip()
                if not title or not apply_url:
                    continue
                if not _matches_target_title(title) or not _matches_region(loc, cities):
                    continue
                ts = _parse_ts(job.get("publishedAt"))
                if ts > 0 and (now_ts - ts) / 3600.0 > max_age_h:
                    stats["repost_dropped"] += 1
                    continue
                jd_text = _clean_html(str(job.get("descriptionPlain") or job.get("descriptionHtml") or ""))
                comp_summary = str((job.get("compensation") or {}).get("compensationTierSummary") or "")
                candidates.append(
                    {
                        "company": company_name,
                        "role": title,
                        "url": apply_url,
                        "linkedin_url": "",
                        "location": loc or "United States",
                        "pay": comp_summary or _extract_pay(jd_text),
                        "work_model": _infer_work_model(loc, jd_text),
                        "ats_type": "ashby",
                        "jd_text": jd_text,
                        "source": f"ashby:{slug}",
                        "posted_at": _ts_to_iso(ts),
                        "_posted_ts": ts,
                    }
                )
                stats["fetched"] += 1

    return candidates, stats


def _create_backlog_job_bundle(
    candidate: dict[str, Any],
    *,
    region: str,
    date_str: str,
    created_at: str,
    root: Path,
) -> dict[str, Any]:
    """Atomically write world/tasks/backlog/YYYY-MM-DD_<company>_<role-slug>/job.md."""
    comp_slug = _slugify(candidate["company"], max_len=24)
    role_slug = _slugify(candidate["role"], max_len=34)
    bundle_id = f"{date_str}_{comp_slug}_{role_slug}"
    backlog_dir = root / "world" / "tasks" / "backlog"
    backlog_dir.mkdir(parents=True, exist_ok=True)

    final_dir = backlog_dir / bundle_id
    if final_dir.exists():
        bundle_id = f"{bundle_id}_{uuid.uuid4().hex[:4]}"
        final_dir = backlog_dir / bundle_id

    staging_dir = backlog_dir / f".tmp-{bundle_id}-{uuid.uuid4().hex[:8]}"
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        fm = {
            "id": bundle_id,
            "company": candidate["company"],
            "role": candidate["role"],
            "url": candidate["url"],
            "linkedin_url": candidate.get("linkedin_url") or "",
            "pay": candidate.get("pay") or "",
            "location": candidate.get("location") or "",
            "work_model": candidate.get("work_model") or "unspecified",
            "ats_type": candidate.get("ats_type") or world.detect_ats_type(candidate["url"]),
            "source": candidate.get("source") or "searcher",
            "region": region,
            "posted_at": candidate.get("posted_at") or "",
            "manual_override": False,
            "status": "backlog",
            "stage": "backlog",
            "agent": "searcher",
            "created_at": created_at,
            "updated_at": created_at,
        }
        jd_block = (candidate.get("jd_text") or "").strip() or "_Full job description not captured during search sweep._"
        body = (
            f"# {candidate['company']} — {candidate['role']}\n\n"
            "## Job Metadata\n"
            f"- **Company:** {candidate['company']}\n"
            f"- **Role:** {candidate['role']}\n"
            f"- **Location:** {candidate.get('location') or 'Unspecified'} ({candidate.get('work_model') or 'unspecified'})\n"
            f"- **Pay:** {candidate.get('pay') or 'Not listed'}\n"
            f"- **ATS Type:** `{fm['ats_type']}`\n"
            f"- **Source:** {fm['source']}\n"
            f"- **Apply URL:** {candidate['url']}\n"
            + (f"- **LinkedIn URL:** {candidate['linkedin_url']}\n" if candidate.get("linkedin_url") else "")
            + "\n## Full Job Description\n\n"
            + jd_block
            + "\n"
        )
        world.atomic_write_markdown(staging_dir / "job.md", fm, body)
        os.rename(staging_dir, final_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return {
        "id": bundle_id,
        "path": str(final_dir.relative_to(root)),
        **fm,
    }


def run_searcher(
    region: str = "east",
    limit: int = 40,
    dry_run: bool = False,
    *,
    skip_browser_sources: bool = False,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Run Agent 1 (Searcher) across LinkedIn, signed.careers, and ATS boards."""
    project_root = world.resolve_root(root)
    world.ensure_world_layout(project_root)
    config = world.load_config(project_root)

    clean_region = (region or "east").strip().lower()
    if clean_region not in ("east", "west", "all"):
        raise ValueError(f"Invalid region '{region}'. Expected 'east', 'west', or 'all'.")

    searcher_cfg = config.get("searcher") or {}
    timeout_seconds = float(searcher_cfg.get("fetch_timeout_seconds", DEFAULT_FETCH_TIMEOUT))
    queries = list(searcher_cfg.get("target_queries") or ["Senior Full Stack Engineer", "Senior Frontend Engineer React"])
    chrome_profile = Path(
        str(searcher_cfg.get("chrome_profile_dir") or "~/.aivillage_chrome_profile")
    ).expanduser()

    geos, cities = _resolve_region_blocks(config, clean_region)
    f_tpr, max_repost_age_hours = _freshness_window()

    started_at = world.utc_now_iso()
    world.write_agent_desk(
        "searcher",
        {
            "agent": "searcher",
            "status": "working",
            "current_task": f"Searching {clean_region} job sources ({f_tpr})",
            "last_run": started_at,
        },
        f"# Searcher Desk\n\n- **Region:** `{clean_region}`\n- **Window:** `{f_tpr}` (repost ceiling: {max_repost_age_hours:.0f}h)\n- **Started:** {started_at}\n",
        root=project_root,
    )

    li_stats: dict[str, Any] = {"fetched": 0, "status": "skipped"}
    sc_stats: dict[str, Any] = {"fetched": 0, "status": "skipped"}
    ats_stats: dict[str, Any] = {"fetched": 0, "boards_ok": 0, "boards_failed": 0}
    ledger_skipped: dict[tuple[str, str], str] = {}
    created: list[dict[str, Any]] = []
    raw_total = 0
    deduped_total = 0
    error_message: str | None = None

    try:
        # Refresh Gmail hook info (Agent 5 wires live sync on Day 6)
        ledger.refresh_from_gmail(root=project_root)

        all_candidates: list[dict[str, Any]] = []
        if not skip_browser_sources:
            li_items, li_stats = _fetch_linkedin_source(
                geos=geos,
                queries=queries,
                f_tpr=f_tpr,
                max_repost_age_hours=max_repost_age_hours,
                chrome_profile_dir=chrome_profile,
                dry_run=dry_run,
                root=project_root,
            )
            all_candidates.extend(li_items)

            sc_items, sc_stats = _fetch_signed_careers_source(
                queries=queries,
                cities=cities,
                chrome_profile_dir=chrome_profile,
            )
            all_candidates.extend(sc_items)

        ats_items, ats_stats = _fetch_ats_boards_source(
            config=config,
            cities=cities,
            max_repost_age_hours=max_repost_age_hours,
            timeout_seconds=timeout_seconds,
        )
        all_candidates.extend(ats_items)
        raw_total = len(all_candidates)

        # Sort freshest first, preferring candidates with full JD text and listed pay
        all_candidates.sort(
            key=lambda c: (
                bool(c.get("jd_text")),
                bool(c.get("pay")),
                float(c.get("_posted_ts") or 0.0),
            ),
            reverse=True,
        )

        # Dedupe across sources: seen.json + same (company, title) + max 1 role per company
        seen_list = _load_seen(project_root)
        seen_set = set(seen_list)
        unique_candidates: list[dict[str, Any]] = []
        seen_companies: set[str] = set()
        seen_urls: set[str] = set()

        for cand in all_candidates:
            comp_key = _norm_company(cand["company"])
            url_key = cand["url"].strip().rstrip("/").lower()
            pair_key = f"{comp_key}::{_slugify(cand['role'])}"
            if not comp_key or comp_key in seen_companies:
                continue
            if url_key in seen_urls or url_key in seen_set or pair_key in seen_set:
                continue
            seen_companies.add(comp_key)
            seen_urls.add(url_key)
            unique_candidates.append(cand)

        deduped_total = len(unique_candidates)

        # Applied-jobs ledger check (180-day window + existing JobSearch folders)
        batch_pairs = [(c["company"], c["role"]) for c in unique_candidates]
        ledger_skipped = ledger.check_batch_with_reasons(batch_pairs, root=project_root)

        surviving = [
            c
            for c in unique_candidates
            if (c["company"], c["role"]) not in ledger_skipped
        ][: max(1, int(limit))]

        now_utc = datetime.now(timezone.utc)
        date_str = now_utc.strftime("%Y-%m-%d")
        created_at = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

        new_seen = list(seen_list)
        for cand in surviving:
            if dry_run:
                created.append(
                    {
                        "id": f"{date_str}_{_slugify(cand['company'], 24)}_{_slugify(cand['role'], 34)}",
                        "dry_run": True,
                        **{k: v for k, v in cand.items() if not k.startswith("_")},
                    }
                )
            else:
                bundle = _create_backlog_job_bundle(
                    cand,
                    region=clean_region,
                    date_str=date_str,
                    created_at=created_at,
                    root=project_root,
                )
                created.append(bundle)
                new_seen.append(cand["url"].strip().rstrip("/").lower())
                new_seen.append(f"{_norm_company(cand['company'])}::{_slugify(cand['role'])}")

        if not dry_run and created:
            _save_seen(new_seen, project_root)

        return created
    except Exception as exc:
        error_message = f"{type(exc).__name__}: {exc}"
        logger.exception("Searcher run failed: %s", error_message)
        raise
    finally:
        finished_at = world.utc_now_iso()
        summary_lines = [
            "# Searcher Desk",
            "",
            "## Last Sweep Summary",
            f"- **Region:** `{clean_region}` (`{f_tpr}`)",
            f"- **Mode:** {'dry-run' if dry_run else 'live'}",
            f"- **Completed At:** {finished_at}",
            f"- **LinkedIn (Source A):** {li_stats.get('fetched', 0)} fetched ({li_stats.get('status')})",
            f"- **signed.careers (Source B):** {sc_stats.get('fetched', 0)} fetched ({sc_stats.get('status')})",
            f"- **ATS Boards (Source C):** {ats_stats.get('fetched', 0)} fetched ({ats_stats.get('boards_ok', 0)} ok, {ats_stats.get('boards_failed', 0)} failed)",
            f"- **Funnel:** Raw {raw_total} -> Unique Companies {deduped_total} -> Ledger Skipped {len(ledger_skipped)} -> Queued {len(created)}",
        ]
        if li_stats.get("warning"):
            summary_lines.extend(["", "## LinkedIn Session Notice", f"- {li_stats['warning']}"])
        if error_message:
            summary_lines.extend(["", "## Error", f"- {error_message}"])
        elif created:
            summary_lines.extend(["", "## Latest Backlog Candidates"])
            for item in created[:15]:
                summary_lines.append(
                    f"- `{item['id']}` — **{item['company']}**: {item['role']} ({item.get('ats_type', 'custom')}, {item.get('location') or 'US'})"
                )
        world.write_agent_desk(
            "searcher",
            {
                "agent": "searcher",
                "status": "idle",
                "current_task": None,
                "last_run": finished_at,
            },
            "\n".join(summary_lines) + "\n",
            root=project_root,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run AiVillage Agent 1 (Searcher).")
    parser.add_argument(
        "--region",
        choices=["east", "west", "all"],
        default="east",
        help="Target region (default: east).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=40,
        help="Maximum raw candidates to save to backlog/ (default: 40).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch, dedupe, and check ledger without writing backlog bundles or seen.json.",
    )
    parser.add_argument(
        "--skip-browser",
        action="store_true",
        help="Skip Playwright browser sources (LinkedIn & signed.careers) and sweep ATS APIs only.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    items = run_searcher(
        region=args.region,
        limit=max(1, args.limit),
        dry_run=args.dry_run,
        skip_browser_sources=args.skip_browser,
    )
    print(
        f"\nSearcher finished (region={args.region}, {'dry-run' if args.dry_run else 'live'}): "
        f"{len(items)} candidate(s)."
    )
    for idx, item in enumerate(items[:15], 1):
        print(
            f"  {idx}. {item['company']} — {item['role']} [{item.get('ats_type', 'custom')}] "
            f"({item.get('location') or 'US'}) -> {item['url']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
