"""AiVillage folder-based world state manager (5-Agent Job Application Village).

Core invariants:
- Folder-based state: every job application is a self-contained bundle directory
  under world/tasks/{backlog,filtered,tailored,ready,applied,interview,rejected,archived}/
  containing job.md (and stage outputs such as fit.md, resume.md, cover_letter.md,
  application.md).
- Stage transitions use atomic os.rename().
- All markdown files carry YAML frontmatter and are written atomically via
  a same-directory .tmp file followed by os.fsync() and os.replace().
- Hard rule: NO auto-submit, publish, or posting functions exist anywhere in engine/.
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
from urllib.parse import parse_qs, urlsplit

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent

STAGES: tuple[str, ...] = (
    "backlog",
    "filtered",
    "tailored",
    "ready",
    "applied",
    "interview",
    "rejected",
    "archived",
)

AGENTS: tuple[str, ...] = (
    "searcher",
    "filter",
    "tailor",
    "applier",
    "tracker",
)

PIPELINE_ORDER: tuple[str, ...] = (
    "searcher",
    "filter",
    "tailor",
    "applier",
    "tracker",
)

ATS_TYPES: tuple[str, ...] = (
    "greenhouse",
    "lever",
    "ashby",
    "workday",
    "custom",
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
    """Ensure all required Job Application Village directories exist."""
    project_root = resolve_root(root)
    for stage in STAGES:
        (project_root / "world" / "tasks" / stage).mkdir(parents=True, exist_ok=True)
    for agent in AGENTS:
        (project_root / "world" / "agents" / agent).mkdir(parents=True, exist_ok=True)
    (project_root / "world" / "profile").mkdir(parents=True, exist_ok=True)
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
            "no_auto_submit": True,
            "max_applications_per_day": 25,
            "daily_budget_usd": 2.00,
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
        slug = "job"
    return slug[:max_len].rstrip("-") or "job"


def detect_ats_type(url: str) -> str:
    """Auto-detect ATS platform from a job posting URL."""
    raw = (url or "").strip()
    if not raw:
        return "custom"
    parsed = urlsplit(raw)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    query = parse_qs(parsed.query)

    if "greenhouse.io" in host or "gh_jid" in query or "gh_src" in query:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "ashbyhq.com" in host:
        return "ashby"
    if "myworkdayjobs.com" in host or "workday.com" in host or "/wd" in path:
        return "workday"
    return "custom"


def _infer_company_from_url(url: str, ats_type: str) -> str:
    """Best-effort company name inference from ATS or careers URL."""
    parsed = urlsplit(url.strip())
    host = parsed.netloc.lower().removeprefix("www.")
    segments = [seg for seg in parsed.path.split("/") if seg]

    if ats_type in ("greenhouse", "lever", "ashby") and segments:
        candidate = segments[0]
        if candidate.lower() not in ("jobs", "embed", "v1", "boards"):
            return candidate.replace("-", " ").replace("_", " ").strip().title()

    if ats_type == "workday" and host:
        first_label = host.split(".")[0]
        if first_label and not first_label.startswith("wd"):
            return first_label.replace("-", " ").title()

    if host:
        parts = host.split(".")
        skip = {"jobs", "careers", "boards", "job-boards", "apply", "hire"}
        for part in parts:
            if part not in skip and part not in ("com", "io", "co", "ai", "dev", "org", "net"):
                return part.replace("-", " ").title()
    return "Unknown Company"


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
    """Read desk.md for all 5 configured job-application agents in pipeline order."""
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


def _read_optional_json(path: Path) -> dict[str, Any]:
    """Read an optional JSON artifact inside a task bundle."""
    target = Path(path)
    if not target.is_file():
        return {"exists": False, "data": None}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"exists": True, "data": None}
    return {"exists": True, "data": data}


def read_task_bundle(
    bundle_dir: Path, stage: str, root: Path | None = None
) -> dict[str, Any]:
    """Read a self-contained job bundle directory (job.md + stage artifacts)."""
    project_root = resolve_root(root)
    job_doc = read_markdown(bundle_dir / "job.md")
    fit_doc = read_markdown(bundle_dir / "fit.md")
    resume_doc = read_markdown(bundle_dir / "resume.md")
    ats_report_doc = read_markdown(bundle_dir / "ats-report.md")
    cover_doc = read_markdown(bundle_dir / "cover_letter.md")
    app_doc = read_markdown(bundle_dir / "application.md")
    answers_json = _read_optional_json(bundle_dir / "answers.json")
    form_audit_json = _read_optional_json(bundle_dir / "form_audit.json")

    pdf_candidates = sorted(bundle_dir.glob("*.pdf"))
    resume_pdf_path = (
        bundle_dir / "resume.pdf"
        if (bundle_dir / "resume.pdf").is_file()
        else (pdf_candidates[0] if pdf_candidates else None)
    )
    resume_pdf_info: dict[str, Any] = {"exists": False, "filename": None, "path": None}
    if resume_pdf_path is not None and resume_pdf_path.is_file():
        try:
            pdf_rel = str(resume_pdf_path.relative_to(project_root))
        except ValueError:
            pdf_rel = str(resume_pdf_path)
        resume_pdf_info = {
            "exists": True,
            "filename": resume_pdf_path.name,
            "path": pdf_rel,
        }

    # Graceful compatibility if any pre-pivot scout.md bundle exists in backlog/
    primary_doc = job_doc if job_doc["exists"] else read_markdown(bundle_dir / "scout.md")
    fm = primary_doc["frontmatter"]
    fit_fm = fit_doc["frontmatter"]

    task_id = bundle_dir.name
    company = str(fm.get("company") or fm.get("source") or "").strip()
    role = str(fm.get("role") or fm.get("title") or fm.get("topic") or task_id).strip()
    display_title = f"{company} — {role}" if company and company.lower() not in role.lower() else role

    created_at = str(fm.get("created_at") or "")
    updated_at = str(
        fm.get("updated_at")
        or app_doc["frontmatter"].get("updated_at")
        or ats_report_doc["frontmatter"].get("updated_at")
        or resume_doc["frontmatter"].get("updated_at")
        or fit_fm.get("updated_at")
        or created_at
    )

    try:
        rel_path = str(bundle_dir.relative_to(project_root))
    except ValueError:
        rel_path = str(bundle_dir)

    fit_score = fit_fm.get("fit_score")
    if fit_score is None:
        fit_score = fm.get("fit_score")

    return {
        "id": str(fm.get("id") or task_id),
        "task_id": task_id,
        "stage": stage,
        "status": str(fm.get("status") or stage),
        "path": rel_path,
        "company": company or "Unknown Company",
        "role": role,
        "topic": display_title,
        "url": str(fm.get("url") or ""),
        "ats_type": str(fm.get("ats_type") or detect_ats_type(str(fm.get("url") or ""))),
        "manual_override": bool(fm.get("manual_override", False)),
        "fit_score": fit_score,
        "created_at": created_at,
        "updated_at": updated_at,
        "files": {
            "job": primary_doc,
            "fit": fit_doc,
            "resume": resume_doc,
            "resume_pdf": resume_pdf_info,
            "ats_report": ats_report_doc,
            "answers": answers_json,
            "form_audit": form_audit_json,
            "cover_letter": cover_doc,
            "application": app_doc,
        },
    }


def list_tasks(root: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Read all job bundles grouped by stage."""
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
    """Locate a job bundle across all stages."""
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
    """Move a job bundle between stage directories using atomic os.rename()."""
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

    # Atomic filesystem stage transition
    os.rename(src_dir, dst_dir)

    # Keep primary markdown frontmatter synchronized via atomic write
    primary_path = dst_dir / "job.md"
    if not primary_path.exists() and (dst_dir / "scout.md").exists():
        primary_path = dst_dir / "scout.md"
    doc = read_markdown(primary_path)
    fm = dict(doc["frontmatter"])
    fm.setdefault("id", task_id)
    fm["status"] = target_stage
    fm["stage"] = target_stage
    fm["updated_at"] = utc_now_iso()
    atomic_write_markdown(primary_path, fm, doc["body"])

    return read_task_bundle(dst_dir, target_stage, root=project_root)


def create_manual_override_task(
    url: str,
    company: str | None = None,
    role: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Bypass Searcher and atomically drop a new job bundle into backlog/."""
    clean_url = (url or "").strip()
    if not clean_url:
        raise ValueError("Job URL must be a non-empty string.")
    parsed = urlsplit(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Job URL must be a valid http:// or https:// URL.")

    ats_type = detect_ats_type(clean_url)
    clean_company = (company or "").strip() or _infer_company_from_url(clean_url, ats_type)
    clean_role = (role or "").strip() or "Target Role"

    ensure_world_layout(root)
    project_root = resolve_root(root)
    backlog_dir = project_root / "world" / "tasks" / "backlog"

    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = now.strftime("%Y-%m-%d_%H%M")
    slug_basis = f"{clean_company}-{clean_role}" if clean_role != "Target Role" else clean_company
    base_id = f"{stamp}_{_slugify(slug_basis)}"
    task_id = base_id

    if any((project_root / "world" / "tasks" / stage / task_id).exists() for stage in STAGES):
        task_id = f"{base_id}_{uuid.uuid4().hex[:4]}"

    staging_dir = backlog_dir / f".tmp-{task_id}-{uuid.uuid4().hex[:8]}"
    final_dir = backlog_dir / task_id
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        job_fm = {
            "id": task_id,
            "company": clean_company,
            "role": clean_role,
            "url": clean_url,
            "ats_type": ats_type,
            "manual_override": True,
            "status": "backlog",
            "stage": "backlog",
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        job_body = (
            f"# {clean_company} — {clean_role}\n\n"
            "## Job Intake\n"
            "- **Origin:** Manual Override Bar (bypassed Searcher)\n"
            f"- **Company:** {clean_company}\n"
            f"- **Role:** {clean_role}\n"
            f"- **ATS Type:** `{ats_type}`\n"
            f"- **URL:** {clean_url}\n"
            f"- **Queued At:** {now_iso}\n\n"
            "## Next Step\n"
            "Ready for Filter (`world/profile/preferences.yaml`) to evaluate fit and promote to `filtered/`.\n"
        )
        atomic_write_markdown(staging_dir / "job.md", job_fm, job_body)
        os.rename(staging_dir, final_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return read_task_bundle(final_dir, "backlog", root=project_root)


def read_usage_summary(root: Path | None = None) -> dict[str, Any]:
    """Summarize spend recorded in world/reports/usage.jsonl against daily budget."""
    project_root = resolve_root(root)
    config = load_config(project_root)
    daily_budget = float(config.get("daily_budget_usd", 2.00))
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
    """Return the complete Mission Control snapshot of the Job Application Village."""
    project_root = resolve_root(root)
    config = load_config(project_root)
    agents = read_all_agent_desks(project_root)
    tasks = list_tasks(project_root)
    usage = read_usage_summary(project_root)

    return {
        "project": config.get("project", "AiVillage"),
        "version": config.get("version", "0.2.0"),
        "pipeline_order": list(
            config.get("pipeline", {}).get("order", PIPELINE_ORDER)
        ),
        "no_auto_submit": True,
        "max_applications_per_day": int(config.get("max_applications_per_day", 25)),
        "budget": usage,
        "models": config.get("models", {}),
        "agents": agents,
        "tasks": tasks,
        "counts": {stage: len(tasks.get(stage, [])) for stage in STAGES},
        "server_time": utc_now_iso(),
    }
