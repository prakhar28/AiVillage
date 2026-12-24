"""AiVillage folder-based world state manager.

Core invariants:
- Folder-based state: every story is a self-contained bundle directory under
  world/tasks/{backlog,in-progress,review,approved,archived}/ containing
  scout.md, draft.md, critique.md, and rendered slides under slides/.
- Stage transitions use atomic os.rename().
- All markdown files carry YAML frontmatter and are written atomically via
  a same-directory .tmp file followed by os.replace().
- Hard rule: NO publish or posting functions exist anywhere in engine/.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent

STAGES: tuple[str, ...] = (
    "backlog",
    "in-progress",
    "review",
    "approved",
    "archived",
)

AGENTS: tuple[str, ...] = (
    "scout",
    "writer",
    "editor",
    "designer",
)

PIPELINE_ORDER: tuple[str, ...] = (
    "scout",
    "writer",
    "linter",
    "editor",
    "designer",
    "review",
)

SLIDE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".svg", ".pdf", ".html"}
)

_TASK_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}$")
_SLUG_CLEAN_PATTERN = re.compile(r"[^a-z0-9]+")
_FRONTMATTER_PATTERN = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_root(root: Path | None = None) -> Path:
    """Resolve the AiVillage project root directory."""
    return Path(root).resolve() if root is not None else BASE_DIR


def ensure_world_layout(root: Path | None = None) -> None:
    """Ensure all required world directories exist."""
    project_root = resolve_root(root)
    for stage in STAGES:
        (project_root / "world" / "tasks" / stage).mkdir(parents=True, exist_ok=True)
    for agent in AGENTS:
        (project_root / "world" / "agents" / agent).mkdir(parents=True, exist_ok=True)
    (project_root / "world" / "agents" / "designer" / "templates").mkdir(
        parents=True, exist_ok=True
    )
    (project_root / "world" / "voice").mkdir(parents=True, exist_ok=True)
    (project_root / "world" / "reports").mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, content: str) -> Path:
    """Write text atomically using a same-directory .tmp file and os.replace()."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return target


def format_markdown(frontmatter: dict[str, Any], body: str = "") -> str:
    """Serialize YAML frontmatter and markdown body into a document string."""
    yaml_block = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()
    clean_body = body.lstrip("\n")
    if clean_body:
        if not clean_body.endswith("\n"):
            clean_body += "\n"
        return f"---\n{yaml_block}\n---\n\n{clean_body}"
    return f"---\n{yaml_block}\n---\n"


def atomic_write_markdown(
    path: Path, frontmatter: dict[str, Any], body: str = ""
) -> Path:
    """Atomically write a YAML-frontmatter markdown file."""
    return atomic_write_text(path, format_markdown(frontmatter, body))


def parse_markdown(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter and markdown body from raw text."""
    match = _FRONTMATTER_PATTERN.match(content)
    if not match:
        return {}, content.strip()
    raw_yaml = match.group(1)
    loaded = yaml.safe_load(raw_yaml)
    frontmatter = loaded if isinstance(loaded, dict) else {}
    body = content[match.end() :].strip()
    return frontmatter, body


def read_markdown(path: Path) -> dict[str, Any]:
    """Read a YAML-frontmatter markdown file into a structured dictionary."""
    target = Path(path)
    if not target.exists():
        return {"exists": False, "frontmatter": {}, "body": ""}
    raw = target.read_text(encoding="utf-8")
    frontmatter, body = parse_markdown(raw)
    return {
        "exists": True,
        "frontmatter": frontmatter,
        "body": body,
    }


def load_config(root: Path | None = None) -> dict[str, Any]:
    """Load config.yaml from the project root."""
    project_root = resolve_root(root)
    config_path = project_root / "config.yaml"
    if not config_path.exists():
        return {
            "project": "AiVillage",
            "daily_budget_usd": 1.00,
            "max_revisions": 2,
        }
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _validate_agent_name(agent_name: str) -> str:
    if agent_name not in AGENTS:
        raise ValueError(f"Unknown agent '{agent_name}'. Expected one of {AGENTS}.")
    return agent_name


def _validate_stage(stage: str) -> str:
    if stage not in STAGES:
        raise ValueError(f"Invalid stage '{stage}'. Expected one of {STAGES}.")
    return stage


def _validate_task_id(task_id: str) -> str:
    if not task_id or not _TASK_ID_PATTERN.match(task_id) or ".." in task_id:
        raise ValueError(f"Invalid task_id '{task_id}'.")
    return task_id


def _slugify(text: str, max_len: int = 44) -> str:
    slug = _SLUG_CLEAN_PATTERN.sub("-", text.lower()).strip("-")
    if not slug:
        slug = "story"
    return slug[:max_len].rstrip("-") or "story"


def read_agent_desk(agent_name: str, root: Path | None = None) -> dict[str, Any]:
    """Read an agent's desk.md frontmatter and notes."""
    _validate_agent_name(agent_name)
    project_root = resolve_root(root)
    desk_path = project_root / "world" / "agents" / agent_name / "desk.md"
    doc = read_markdown(desk_path)
    fm = doc["frontmatter"]
    return {
        "agent": fm.get("agent", agent_name),
        "status": fm.get("status", "idle"),
        "current_task": fm.get("current_task"),
        "last_run": fm.get("last_run"),
        "frontmatter": fm,
        "notes": doc["body"],
        "path": str(desk_path.relative_to(project_root)),
    }


def read_all_agent_desks(root: Path | None = None) -> list[dict[str, Any]]:
    """Read desk.md for all configured agents in pipeline order."""
    return [read_agent_desk(agent, root=root) for agent in AGENTS]


def write_agent_desk(
    agent_name: str,
    frontmatter: dict[str, Any],
    body: str,
    root: Path | None = None,
) -> dict[str, Any]:
    """Atomically write an agent's desk.md file."""
    _validate_agent_name(agent_name)
    project_root = resolve_root(root)
    desk_path = project_root / "world" / "agents" / agent_name / "desk.md"
    normalized_fm = {
        "agent": agent_name,
        "status": frontmatter.get("status", "idle"),
        "current_task": frontmatter.get("current_task"),
        "last_run": frontmatter.get("last_run"),
    }
    for key, value in frontmatter.items():
        if key not in normalized_fm:
            normalized_fm[key] = value
    atomic_write_markdown(desk_path, normalized_fm, body)
    return read_agent_desk(agent_name, root=root)


def _list_rendered_slides(bundle_dir: Path) -> list[str]:
    """Return sorted relative paths of rendered slide assets inside a bundle."""
    slides: list[str] = []
    slides_dir = bundle_dir / "slides"
    if slides_dir.is_dir():
        for item in sorted(slides_dir.iterdir()):
            if item.is_file() and not item.name.startswith("."):
                if item.suffix.lower() in SLIDE_EXTENSIONS:
                    slides.append(f"slides/{item.name}")
    for item in sorted(bundle_dir.iterdir()):
        if item.is_file() and not item.name.startswith("."):
            if item.suffix.lower() in SLIDE_EXTENSIONS:
                slides.append(item.name)
    return slides


def read_task_bundle(
    bundle_dir: Path, stage: str, root: Path | None = None
) -> dict[str, Any]:
    """Read a self-contained story bundle directory."""
    project_root = resolve_root(root)
    scout_doc = read_markdown(bundle_dir / "scout.md")
    draft_doc = read_markdown(bundle_dir / "draft.md")
    critique_doc = read_markdown(bundle_dir / "critique.md")
    slides = _list_rendered_slides(bundle_dir)

    scout_fm = scout_doc["frontmatter"]
    draft_fm = draft_doc["frontmatter"]
    critique_fm = critique_doc["frontmatter"]

    task_id = bundle_dir.name
    created_at = str(scout_fm.get("created_at") or "")
    updated_at = str(
        scout_fm.get("updated_at")
        or draft_fm.get("updated_at")
        or critique_fm.get("updated_at")
        or created_at
    )

    try:
        rel_path = str(bundle_dir.relative_to(project_root))
    except ValueError:
        rel_path = str(bundle_dir)

    return {
        "task_id": task_id,
        "stage": stage,
        "path": rel_path,
        "topic": scout_fm.get("topic") or task_id,
        "url": scout_fm.get("url") or "",
        "source": scout_fm.get("source") or "scout",
        "bypassed_scout": bool(scout_fm.get("bypassed_scout", False)),
        "priority": scout_fm.get("priority") or "normal",
        "revision_count": int(
            critique_fm.get("revision")
            or draft_fm.get("revision")
            or scout_fm.get("revision_count")
            or 0
        ),
        "created_at": created_at,
        "updated_at": updated_at,
        "slides": slides,
        "files": {
            "scout": scout_doc,
            "draft": draft_doc,
            "critique": critique_doc,
        },
    }


def list_tasks(root: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Read all task bundles grouped by stage."""
    ensure_world_layout(root)
    project_root = resolve_root(root)
    tasks_root = project_root / "world" / "tasks"
    grouped: dict[str, list[dict[str, Any]]] = {}

    for stage in STAGES:
        stage_dir = tasks_root / stage
        bundles: list[dict[str, Any]] = []
        if stage_dir.is_dir():
            for entry in stage_dir.iterdir():
                if entry.is_dir() and not entry.name.startswith("."):
                    bundles.append(read_task_bundle(entry, stage, root=project_root))
        bundles.sort(
            key=lambda item: (item.get("updated_at") or "", item.get("task_id") or ""),
            reverse=True,
        )
        grouped[stage] = bundles

    return grouped


def find_task(task_id: str, root: Path | None = None) -> tuple[str, Path]:
    """Locate a task bundle across all stages."""
    _validate_task_id(task_id)
    project_root = resolve_root(root)
    tasks_root = project_root / "world" / "tasks"
    for stage in STAGES:
        candidate = tasks_root / stage / task_id
        if candidate.is_dir():
            return stage, candidate
    raise FileNotFoundError(f"Task '{task_id}' not found in any stage.")


def move_task(
    task_id: str, target_stage: str, root: Path | None = None
) -> dict[str, Any]:
    """Move a story bundle between stage directories using atomic os.rename()."""
    _validate_task_id(task_id)
    _validate_stage(target_stage)
    ensure_world_layout(root)
    project_root = resolve_root(root)

    current_stage, src_dir = find_task(task_id, root=project_root)
    if current_stage == target_stage:
        return read_task_bundle(src_dir, current_stage, root=project_root)

    dst_dir = project_root / "world" / "tasks" / target_stage / task_id
    if dst_dir.exists():
        raise FileExistsError(
            f"Destination bundle already exists at '{dst_dir.relative_to(project_root)}'."
        )

    # Atomic stage transition on the local filesystem
    os.rename(src_dir, dst_dir)

    # Keep scout.md frontmatter stage & updated_at synchronized via atomic write
    scout_path = dst_dir / "scout.md"
    scout_doc = read_markdown(scout_path)
    scout_fm = dict(scout_doc["frontmatter"])
    scout_fm["task_id"] = task_id
    scout_fm["stage"] = target_stage
    scout_fm["updated_at"] = utc_now_iso()
    atomic_write_markdown(scout_path, scout_fm, scout_doc["body"])

    return read_task_bundle(dst_dir, target_stage, root=project_root)


def create_manual_override_task(
    topic: str, url: str = "", root: Path | None = None
) -> dict[str, Any]:
    """Bypass Scout and atomically drop a new story bundle directly into backlog/."""
    clean_topic = topic.strip()
    if not clean_topic:
        raise ValueError("Topic must be a non-empty string.")
    clean_url = (url or "").strip()

    ensure_world_layout(root)
    project_root = resolve_root(root)
    backlog_dir = project_root / "world" / "tasks" / "backlog"

    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    timestamp = now.strftime("%Y%m%d-%H%M%S")
    base_id = f"{timestamp}-{_slugify(clean_topic)}"
    task_id = base_id

    if any((project_root / "world" / "tasks" / stage / task_id).exists() for stage in STAGES):
        task_id = f"{base_id}-{uuid.uuid4().hex[:6]}"

    # Build the complete bundle in a hidden staging dir, then commit via atomic os.rename()
    staging_dir = backlog_dir / f".tmp-{task_id}-{uuid.uuid4().hex[:8]}"
    final_dir = backlog_dir / task_id
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        (staging_dir / "slides").mkdir(exist_ok=True)

        scout_fm = {
            "task_id": task_id,
            "topic": clean_topic,
            "url": clean_url,
            "source": "manual_override",
            "bypassed_scout": True,
            "stage": "backlog",
            "status": "queued",
            "priority": "high",
            "revision_count": 0,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        source_line = f"- **Source URL:** {clean_url}" if clean_url else "- **Source URL:** (none provided)"
        scout_body = (
            f"# {clean_topic}\n\n"
            "## Intake Summary\n"
            "- **Origin:** Manual Override Task Bar (bypassed Scout)\n"
            f"{source_line}\n"
            f"- **Queued At:** {now_iso}\n\n"
            "## Next Step\n"
            "Ready for Writer to claim into `in-progress/` and draft `draft.md`.\n"
        )
        atomic_write_markdown(staging_dir / "scout.md", scout_fm, scout_body)

        draft_fm = {
            "task_id": task_id,
            "agent": "writer",
            "status": "pending",
            "revision": 0,
            "updated_at": now_iso,
        }
        draft_body = (
            f"# Draft: {clean_topic}\n\n"
            "_Pending Writer agent pickup._\n"
        )
        atomic_write_markdown(staging_dir / "draft.md", draft_fm, draft_body)

        critique_fm = {
            "task_id": task_id,
            "agent": "editor",
            "status": "pending",
            "revision": 0,
            "verdict": "pending",
            "updated_at": now_iso,
        }
        critique_body = (
            f"# Editorial Critique: {clean_topic}\n\n"
            "_Pending Linter and Editor review._\n"
        )
        atomic_write_markdown(staging_dir / "critique.md", critique_fm, critique_body)

        os.rename(staging_dir, final_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return read_task_bundle(final_dir, "backlog", root=project_root)


def read_usage_summary(root: Path | None = None) -> dict[str, Any]:
    """Summarize spend recorded in world/reports/usage.jsonl against daily budget."""
    project_root = resolve_root(root)
    config = load_config(project_root)
    daily_budget = float(config.get("daily_budget_usd", 1.00))
    usage_path = project_root / "world" / "reports" / "usage.jsonl"

    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_usd = 0.0
    total_usd = 0.0
    events_today = 0

    if usage_path.exists():
        for line in usage_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            cost = float(record.get("cost_usd", 0.0) or 0.0)
            total_usd += cost
            ts = str(record.get("timestamp", ""))
            if ts.startswith(today_prefix):
                today_usd += cost
                events_today += 1

    return {
        "daily_budget_usd": round(daily_budget, 4),
        "today_usd": round(today_usd, 4),
        "remaining_usd": round(max(0.0, daily_budget - today_usd), 4),
        "total_usd": round(total_usd, 4),
        "events_today": events_today,
    }


def get_world_state(root: Path | None = None) -> dict[str, Any]:
    """Return the complete Mission Control snapshot of AiVillage."""
    project_root = resolve_root(root)
    config = load_config(project_root)
    agents = read_all_agent_desks(project_root)
    tasks = list_tasks(project_root)
    usage = read_usage_summary(project_root)

    return {
        "project": config.get("project", "AiVillage"),
        "version": config.get("version", "0.1.0"),
        "pipeline_order": list(
            config.get("pipeline", {}).get("order", PIPELINE_ORDER)
        ),
        "max_revisions": int(config.get("max_revisions", 2)),
        "auto_publish": False,
        "budget": usage,
        "models": config.get("models", {}),
        "agents": agents,
        "tasks": tasks,
        "counts": {stage: len(tasks.get(stage, [])) for stage in STAGES},
        "server_time": utc_now_iso(),
    }
