"""FastAPI server for AiVillage Mission Control."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine import world
from engine.agents.scout import run_scout

_scout_lock = threading.Lock()

UI_DIR = Path(__file__).resolve().parent
ASSETS_DIR = UI_DIR / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)
INDEX_HTML = UI_DIR / "index.html"

app = FastAPI(
    title="AiVillage Mission Control",
    version="0.2.0",
    description="Local-first 16-bit RPG Mission Control UI and state API for AiVillage.",
)

app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


class OverrideRequest(BaseModel):
    topic: str = Field(..., min_length=1, max_length=240)
    url: str = Field(default="", max_length=2048)


class MoveTaskRequest(BaseModel):
    target_stage: Optional[str] = Field(default=None)
    stage: Optional[str] = Field(default=None)

    def resolved_stage(self) -> str:
        chosen = self.target_stage or self.stage
        if not chosen:
            raise ValueError("Request body must include 'target_stage' (or 'stage').")
        return chosen


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    """Serve the Mission Control single-page UI."""
    if not INDEX_HTML.exists():
        raise HTTPException(status_code=404, detail="ui/index.html not found.")
    return FileResponse(INDEX_HTML, media_type="text/html; charset=utf-8")


@app.get("/api/health")
def api_health() -> dict[str, str]:
    """Health check endpoint."""
    return {"status": "ok"}


def _read_daily_brief() -> Optional[dict[str, Any]]:
    """Read the latest markdown daily brief from world/reports/ if present."""
    reports_dir = world.BASE_DIR / "world" / "reports"
    if not reports_dir.is_dir():
        return None
    preferred = reports_dir / "daily_brief.md"
    target: Optional[Path] = preferred if preferred.is_file() else None
    if target is None:
        md_files = sorted(
            (p for p in reports_dir.glob("*.md") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        target = md_files[0] if md_files else None
    if target is None:
        return None
    parsed = world.read_markdown(target)
    return {
        "filename": target.name,
        "path": str(target.relative_to(world.BASE_DIR)),
        "frontmatter": parsed["frontmatter"],
        "body": parsed["body"],
    }


@app.get("/api/state")
def api_state() -> dict[str, Any]:
    """Return full AiVillage state (config, budget, agent desks, task queues, daily brief)."""
    state = world.get_world_state()
    state["daily_brief"] = _read_daily_brief()
    return state


@app.post("/api/override", status_code=201)
def api_override(payload: OverrideRequest) -> dict[str, Any]:
    """Bypass Scout and drop a manual override bundle straight into backlog/."""
    try:
        task = world.create_manual_override_task(
            topic=payload.topic,
            url=payload.url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "task": task}


def _run_scout_background(limit: int) -> None:
    try:
        run_scout(limit=limit)
    finally:
        _scout_lock.release()


@app.post("/api/agents/scout/run")
def api_run_scout(
    background_tasks: BackgroundTasks, limit: int = 5
) -> dict[str, Any]:
    """Trigger Scout asynchronously in a background worker."""
    if not _scout_lock.acquire(blocking=False):
        return {"status": "already_running"}
    safe_limit = max(1, min(int(limit), 15))
    background_tasks.add_task(_run_scout_background, safe_limit)
    return {"status": "started", "limit": safe_limit}


@app.post("/api/tasks/{task_id}/move")
def api_move_task(task_id: str, payload: MoveTaskRequest) -> dict[str, Any]:
    """Atomically move a story bundle to another stage folder."""
    try:
        target_stage = payload.resolved_stage()
        task = world.move_task(task_id=task_id, target_stage=target_stage)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "task": task}
