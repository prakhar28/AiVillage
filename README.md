# 🏛️ AiVillage — 5-Agent Job Application Village

> A local-first, 16-bit Roman RPG multi-agent job application system — folder-based state, atomic filesystem transitions, applied-jobs ledger deduplication, full JD + application form sponsorship checks, hard cost/submission guardrails, and an interactive Mission Control village UI.

<p align="center">
  <img src="ui/assets/village_map.jpg" alt="AiVillage 16-bit Roman RPG Overworld Map" width="100%" />
</p>

## Core Architecture

- **Folder-Based State:** Every job lives as a self-contained bundle folder under `world/tasks/{backlog,filtered,tailored,ready,applied,interview,rejected,archived}/` containing `job.md` plus stage artifacts (`fit.md`, `form_answers.md`, `resume.md`, `cover_letter.md`, `application.md`). Stage transitions use atomic `os.rename()`.
- **Crash-Safe Markdown:** All markdown files use YAML frontmatter and atomic writes (`.tmp` → `fsync` → `os.replace()`).
- **5-Agent Pipeline:** `Searcher → Filter → Tailor → Applier → Tracker`
- **Hard Guardrails (`config.yaml` & code):**
  - `no_auto_submit: true` — **zero auto-submit functions exist anywhere in `engine/`**.
  - `max_applications_per_day: 25`
  - `daily_budget_usd: 2.00` — Gemini primary (`google-genai`) with automatic failover to local Ollama on Apple Silicon and atomic spend tracking in `world/reports/usage.jsonl`.
  - **Shortlist First:** Never tailors resumes or creates application folders before explicit human selection (`Pick for Tailor`).

## Project Structure

```text
AiVillage/
├── config.yaml                  # Budget cap ($2.00/day), 5 agent tiers, East/West regions, guardrails
├── .env.example                 # Template for GEMINI_API_KEY & local model base URLs
├── engine/
│   ├── world.py                 # Folder-based state, ATS detection, atomic writes, move_task(), manual override
│   ├── models.py                # Provider-agnostic ModelClient (Gemini -> Ollama failover + budget guard)
│   ├── ledger.py                # Wrapper around JobSearch/tools/applied_check.py (180-day dedup)
│   ├── test_models.py           # 3-part CLI smoke test (JSON call, failover, budget guard)
│   ├── agents/
│   │   ├── searcher.py          # Agent 1: LinkedIn Voyager + signed.careers + ATS boards (East/West/All)
│   │   └── filter.py            # Agent 2: $0 hard gates + JD/form sponsorship check + fit ranking + form answers
│   └── evals/
│       ├── eval_filter.py       # 20-case golden eval suite (Precision >= 90%, Recall >= 90%)
│       └── fixtures/filter_golden_20.json
├── ui/
│   ├── server.py                # FastAPI server (/api/state, /api/override, /api/tasks/{id}/move|pick, agent triggers)
│   ├── index.html               # Interactive pan/zoom Roman village overworld & walkable 16:9 interiors
│   └── assets/                  # Overworld map & 5 custom 16-bit Roman interior rooms
└── world/
    ├── art_style_guide.md       # 16-bit SNES pixel art style specification
    ├── profile/                 # profile.json, bullet_library.yaml, preferences.yaml
    ├── skills/job_search.md     # East/West Coast job search rules & guardrails
    ├── agents/{searcher,filter,tailor,applier,tracker}/desk.md
    ├── tasks/{backlog,filtered,tailored,ready,applied,interview,rejected,archived}/
    └── reports/usage.jsonl      # Atomic per-call token & USD spend ledger
```

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install fastapi uvicorn pyyaml google-genai python-dotenv httpx playwright

cp .env.example .env
# Add your GEMINI_API_KEY to .env

# Start Mission Control UI
uvicorn ui.server:app --reload --port 8000
```

### CLI Commands

```bash
# Run the 20-case golden Filter evaluation suite
python -m engine.evals.eval_filter

# Run ModelClient smoke tests (Gemini primary, Ollama failover, $2.00 budget guard)
python -m engine.test_models

# Dry-run Searcher & Filter
python -m engine.agents.searcher --region east --dry-run
python -m engine.agents.filter --dry-run
```
