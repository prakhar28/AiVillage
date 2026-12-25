---
document: job_search_skill
version: "3.0"
owner: prakhar
jobsearch_root: /Users/prakhar/Documents/JobSearch
no_auto_submit: true
updated_at: "2026-12-25T00:00:00Z"
---

# AiVillage Job Search Skill (East / West Coast Pipeline)

## Hard Guardrails (Non-Negotiable)
1. **NO AUTO-SUBMIT (`NO_AUTO_SUBMIT = True`):** Never click Submit or transmit any application automatically.
2. **Shortlist First, Tailor Only After Human Pick:** Never create `/Users/prakhar/Documents/JobSearch/applications/<slug>` folders during Searcher or Filter phases, and never tailor a resume until Prakhar explicitly picks a role from the shortlist.
3. **Atomic State & Budget Cap:** All state transitions use atomic `os.rename()`, all markdown writes use `.tmp -> os.replace()`, and every LLM call is budget-guarded via `world/reports/usage.jsonl`.
4. **No CAPTCHA Bypass:** Never attempt to solve, click through, or bypass any CAPTCHA / anti-bot challenge. If blocked, log clearly and move on to remaining sources.

## Candidate Profile Snapshot
- **Target Identity:** Senior Full-Stack / Mobile / Frontend Engineer (~7 years experience: React, React Native, TypeScript, Next.js, Node.js, Java Spring Boot, Python; Applied AI: LLMs, MCP, RAG).
- **Location:** Harrison, NJ (open to relocating anywhere in the US; resume header city: **New York, NY**).
- **Visa Sponsorship:** `requires_sponsorship: true`.
- **Target Roles:** Senior Full-Stack, Senior Frontend/React, Senior React Native/Mobile, Applied AI / Product Engineer.
- **Preferred Pay:** \$150K+ when listed.

## Hard Exclusions (Deterministic $0 Drop Gates)
Drop immediately without spending LLM tokens:
- **Experience bar:** 10+ years required.
- **Clearance / Citizenship:** Security clearance (Secret, Top Secret, TS/SCI), ITAR, EAR export-controlled, or `"U.S. Person required"` / `"U.S. citizen only"`.
- **Pedigree gate:** Top-ranked university / Ivy League requirement.
- **Stack mismatch:** Native-only iOS (Swift/Objective-C without React Native) or native-only Android (Kotlin/Java mobile without React Native); pure backend-only, data engineering, or research ML/PhD roles.
- **Staffing Aggregators hiding employer:** Joblet, Fonzi, TalentHop, RemoteHunter, Alignerr, Jobgether, Torentify, Crossing Hurdles.

## Stage 0: Applied-Jobs Ledger Check First
- Before evaluating or shortlisting any role, run `/Users/prakhar/Documents/JobSearch/tools/applied_check.py . --batch` (piping `"Company|Title"` lines).
- Drop every `SKIP` match (company-level 180-day window across `applied_gmail.csv`, `applied_manual.csv`, and existing `applications/<slug>/` folders).
- Whenever LinkedIn returns `applyingInfo.applied == true`, record it via `applied_check.py . --add "<Company>" "<Title>" linkedin "applied on LinkedIn"` and skip the role.
- Gmail ledger refresh hook (`refresh_from_gmail()`) updates `applications/_applied/applied_gmail.csv` for `newer_than:4d` ATS/confirmation threads (wired in Agent 5).

## Stage 1: Multi-Source Freshness Search (`Searcher`)
- **Freshness Window:** Last 24h (`r86400`), or automatically 72h (`r259200`) on Mondays. Drop reposts whose `originalListedAt` is older than ~48h (~96h on Mondays).
- **Persistent Chrome Profile:** `~/.aivillage_chrome_profile/` preserves LinkedIn session safely across runs.
- **Source A — LinkedIn (Voyager API inside authenticated browser context):** Sequential calls with ~1.2s delay between search queries, ~400ms between job detail fetches, and 8s backoff on HTTP 429. If login wall is hit, log a clear warning and continue with Sources B & C.
- **Source B — `signed.careers`:** Open `https://signed.careers/engineering/united-states`, run target queries, read cards via `h3` DOM traversal, and intercept `window.open` to capture direct apply URLs.
- **Source C — ATS Boards:** Query Greenhouse, Lever, Ashby, and Workday job boards for target titles + region cities (with zero CAPTCHA bypassing).
- **Deduplication:** Dedupe across all sources by `(company, title)` and enforce **max 1 role per company**.
- **Output:** Atomic bundles in `world/tasks/backlog/YYYY-MM-DD_<company>_<role-slug>/job.md` (never `~/Documents/JobSearch/applications/<slug>`).

## Stage 2: Full JD + Application Form Sponsorship Check & Ranking (`Filter`)
1. **Deterministic $0 Gates:** Run all hard exclusions before any browser/LLM work.
2. **Full JD + Application Form Inspection:**
   - Scan the **entire JD to the very end** AND inspect the application form page (Greenhouse / Ashby / Lever Apply tab, or Workday if readable without login) via Playwright to read every question, help text, and dropdown/radio option.
   - **Hard DROP to `world/tasks/archived/`** if either the JD or the form states no sponsorship (`"no visa sponsorship"`, `"unable to sponsor"`, `"cannot provide sponsorship"`, `"must be authorized to work without sponsorship now or in the future"`, `"not eligible for sponsorship"`, `"U.S. citizen / green card only"`, etc.).
   - A plain Yes/No `"Will you now or in the future require sponsorship?"` question is **NOT** a drop — tag it `"form asks"`.
   - `sponsorship_status` MUST be one of: `"JD + form silent"`, `"form asks"`, `"JD/form says sponsors"`, or `"form not checked"` (accompanied by `form_not_checked_reason`).
3. **LLM Fit Ranking + Written Form Answers (`ModelClient(role="filter")`):**
   - Score fit `1-10`, output 1-line `why_it_fits`, `honest_gaps`, and `red_flags`.
   - For written essay/short-answer questions on the application form, extract exact question text + character/word limit and draft copy-paste-ready answers in `form_answers.md` grounded strictly in `/Users/prakhar/Documents/JobSearch/library/bullets.yaml` and `/Users/prakhar/Documents/JobSearch/RULES.md`.
   - Never use AI-tell verbs/adjectives or spaced dashes (`" - "`, `" -- "`). Always leave work-auth/sponsorship questions to Prakhar.
4. **Shortlist Cap & Report:**
   - Atomically move up to the **top 15** passing roles to `world/tasks/filtered/` (with `fit.md` and `form_answers.md`).
   - Move rejected roles to `world/tasks/archived/` with explicit drop reasons.
   - Write `world/reports/YYYY-MM-DD-<region>-shortlist.md` with ranked table, runners-up, skipped/dropped logs, and source stats.
