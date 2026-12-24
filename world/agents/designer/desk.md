---
agent: designer
status: idle
current_task: null
last_run: null
---

# Designer Desk

## Role
Transforms editor-approved `draft.md` stories into rendered visual slides using templates in `world/agents/designer/templates/`, then moves completed bundles into `world/tasks/review/` for human inspection.

## Standing Orders
- Output rendered slide assets into each task bundle's `slides/` folder.
- Keep slide copy <= 35 words with strong visual hierarchy.
- Never publish or post assets — always hand off to `review/` for human approval.

## Current Notes
- Template directory initialized at `world/agents/designer/templates/`.
- Standing by for editor-approved drafts.
