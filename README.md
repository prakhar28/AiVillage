# 🏛️ AiVillage

> A local-first, 16-bit Roman RPG multi-agent content pipeline — folder-based state, atomic filesystem transitions, hard daily cost guardrails, and an interactive Mission Control village UI.

<p align="center">
  <img src="ui/assets/village_map.jpg" alt="AiVillage 16-bit Roman RPG Overworld Map" width="100%" />
</p>

## Overview

**AiVillage** turns an AI editorial workflow into a living, inspectable Roman town where every agent has a house, every story is a self-contained folder on disk, and **a human always stays in the loop**.

### Core Architecture

- **Folder-Based State (No Database Required):** Every story lives as a self-contained bundle folder under `world/tasks/{backlog,in-progress,review,approved,archived}/` containing `scout.md`, `draft.md`, `critique.md`, and rendered slides (`slides/`). Stage transitions use atomic `os.rename()`.
- **Crash-Safe Markdown:** All markdown files use YAML frontmatter and atomic writes (`.tmp` → `fsync` → `os.replace()`).
- **Pipeline Order:** `Scout → Writer → Linter → Editor (max 2 revision loops) → Designer → Review Queue`
- **Hard Human-in-the-Loop Rule:** **Zero automated publishing or posting functions exist anywhere in the codebase.** AiVillage stops strictly at the Town Hall Review Queue for human approval.
- **Model Tiering + Hard Daily Budget Cap:** Gemini primary (`google-genai`) with automatic failover to local **LM Studio** on Apple Silicon (`http://localhost:1234/v1`). Daily UTC spend is tracked atomically in `world/reports/usage.jsonl` and hard-capped at **$1.00/day** — once reached, paid Gemini calls are automatically skipped and routed straight to local LM Studio.

## 16-Bit Roman RPG Mission Control

Every building on the overworld map is enterable via percentage-scaled doorway hotspots with smooth pan-and-zoom, floating pixel-style roof status badges (`idle` / `working` / `needs review`), a collapsible **Manual Override Task Bar**, and a **Calibrate Hotspots** debug grid.

| Grand Town Hall | Scout Observatory | Writer Scriptorium |
| :---: | :---: | :---: |
| ![Town Hall Interior](ui/assets/interior_town_hall.jpg) | ![Scout Interior](ui/assets/interior_scout.jpg) | ![Writer Interior](ui/assets/interior_writer.jpg) |
| Daily Brief & Review Queue (`Approve` / `Archive`) | 3-Stage Feed Funnel & Live `▶ Run Scout` Trigger | Story Drafting & Style Codex |

| Editor Study | Designer Atelier |
| :---: | :---: |
| ![Editor Interior](ui/assets/interior_editor.jpg) | ![Designer Interior](ui/assets/interior_designer.jpg) |
| Critique Scales & Max-2 Revision Gate | Visual Slide Layouts & Templates |

## Project Structure

```text
AiVillage/
├── config.yaml                  # Budget cap ($1.00/day), model roles, 11 Scout feeds & funnel rules
├── .env.example                 # Template for GEMINI_API_KEY & LMSTUDIO_BASE_URL
├── engine/
│   ├── world.py                 # Folder-based state, atomic writes, move_task(), manual override
│   ├── models.py                # Provider-agnostic ModelClient (Gemini -> LM Studio failover + budget guard)
│   ├── test_models.py           # 3-part CLI smoke test (JSON call, failover, budget cap)
│   └── agents/
│       └── scout.py             # 3-stage filtering funnel (11 curated feeds -> dedup -> scored top 5)
├── ui/
│   ├── server.py                # FastAPI server (/api/state, /api/override, /api/tasks/{id}/move, /api/agents/scout/run)
│   ├── index.html               # Interactive pan/zoom Roman village overworld & walkable 16:9 interiors
│   └── assets/                  # Overworld map & 5 custom 16-bit Roman interior rooms
└── world/
    ├── art_style_guide.md       # 16-bit SNES pixel art prompt specification
    ├── voice/                   # style_guide.md & examples.md
    ├── agents/{scout,writer,editor,designer}/desk.md
    ├── tasks/{backlog,in-progress,review,approved,archived}/
    └── reports/usage.jsonl      # Atomic per-call token & USD spend ledger
```

## Quick Start

1. **Create a virtual environment and install dependencies:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install fastapi uvicorn pyyaml google-genai python-dotenv httpx feedparser
```

2. **Configure environment variables:**

```bash
cp .env.example .env
# Add your GEMINI_API_KEY and optional LMSTUDIO_BASE_URL (default: http://localhost:1234/v1)
```

3. **Run the Mission Control UI:**

```bash
uvicorn ui.server:app --reload --port 8080
```

Open http://127.0.0.1:8080 to explore the Roman village, inspect agent desks, drop Manual Override stories into `backlog/`, and review stories in the Grand Town Hall.

4. **Run the Scout 3-stage funnel or ModelClient smoke tests from CLI:**

```bash
# Dry-run Scout funnel (fetch -> pre-filter -> dedup -> LLM score -> top 5)
python -m engine.agents.scout --limit 5 --dry-run

# Live Scout sweep (creates story bundles in world/tasks/backlog/)
python -m engine.agents.scout --limit 5

# Verify Gemini primary, LM Studio failover, and $1.00 daily budget guard
python engine/test_models.py
```
