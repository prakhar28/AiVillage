---
id: 2026-12-23_03_claude-5-6-kills-guaranteed-json-outputs-a
title: Claude 5.6 kills guaranteed JSON outputs and bills you when it fails
topic: Claude 5.6 kills guaranteed JSON outputs and bills you when it fails
source: Hacker News (Algolia)
url: https://www.notebookcheck.net/Anthropic-announces-Claude-5-6-kills-guaranteed-JSON-outputs-and-bills-you-when-it-fails.1485918.0.html
manual_override: false
status: backlog
stage: approved
agent: scout
model_used: gemini:gemini-3.5-flash-lite
created_at: '2026-12-23T22:26:09Z'
updated_at: '2026-12-24T03:52:35Z'
task_id: 2026-12-23_03_claude-5-6-kills-guaranteed-json-outputs-a
---

# Claude 5.6 kills guaranteed JSON outputs and bills you when it fails

## Story
Anthropic's Claude 5.6 rollout dropped strict schema-guaranteed JSON outputs, shifting toward error handling where developers are billed even when generation fails structural validation. The change triggered immediate developer pushback across production API pipelines.

## Angle
Breaks standard agentic architectures relying on reliable structured outputs, forcing a rewrite of parser and fallback logic.

## Source
- **Feed:** Hacker News (Algolia)
- **URL:** https://www.notebookcheck.net/Anthropic-announces-Claude-5-6-kills-guaranteed-JSON-outputs-and-bills-you-when-it-fails.1485918.0.html

## Why It'll Land
Getting billed for failed schema validations is every API engineer's worst nightmare come to life.
