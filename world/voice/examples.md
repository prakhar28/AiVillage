---
document: examples
version: "1.0"
owner: editor
updated_at: "2026-12-21T00:00:00Z"
---

# AiVillage Gold-Standard Examples

## Example 1: Local-First Agent State
- **Hook:** "Why your multi-agent system doesn't need a database — just folders and `os.rename()`."
- **Body Angle:** Moving a task bundle between `backlog/`, `in-progress/`, and `review/` via atomic rename makes pipeline state inspectable in Finder, diffable in Git, and resilient to crashes.
- **Slide Breakdown:**
  1. Title: *Files Beat Databases for Single-Player Agent Pipelines*
  2. Architecture: `backlog/ -> in-progress/ -> review/ -> approved/`
  3. Safety: `.tmp` + `os.replace()` prevents half-written markdown files.
  4. Takeaway: If you can debug your agent state with `ls`, you'll ship twice as fast.

## Example 2: Model Tiering & Failover
- **Hook:** "Spend \$1.50/day on frontier reasoning, and let local weights handle the rest."
- **Body Angle:** Route triage and linting to fast models, reserve frontier models for editorial critique, and fall back to local Ollama on Apple Silicon when rate-limited or over budget.
- **Slide Breakdown:**
  1. Title: *The \$1.50/Day Multi-Agent Stack*
  2. Tier Map: Fast (Scout/Linter) · Standard (Writer/Designer) · Reasoning (Editor)
  3. Failover: Automatic fallback to local M4 Pro Ollama models when cloud quota trips.
  4. Takeaway: Budget caps are a feature, not a constraint.
