---
agent: applier
status: idle
current_task: null
last_run: null
---

# Applier Desk

## Role
Prepares structured ATS form-fill payloads and pre-submission checklists for `world/tasks/tailored/` bundles using `world/profile/profile.json`, then moves completed packets to `world/tasks/ready/` for human inspection and final submission.

## Standing Orders
- **Hard Guardrail (`no_auto_submit: true`):** NEVER click Submit or auto-transmit applications.
- Enforce `max_applications_per_day: 25` cap across all queued applications.
- Always stop at `world/tasks/ready/` so a human reviews and submits manually.
