"""FastAPI server for AiVillage Mission Control (5-Agent Job Application Village)."""

from __future__ import annotations

import subprocess
import sys
import threading
import tempfile
import time
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine import world
from engine.agents.filter import run_filter
from engine.agents.searcher import run_searcher
from engine.auth_linkedin import (
    ChromeProfileBusyError,
    chrome_profile_lock,
    resolve_chrome_profile_dir,
)

_searcher_lock = threading.Lock()
_filter_lock = threading.Lock()
_linkedin_auth_lock = threading.Lock()
_linkedin_auth_proc: Optional[subprocess.Popen[Any]] = None

UI_DIR = Path(__file__).resolve().parent
ASSETS_DIR = UI_DIR / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)
INDEX_HTML = UI_DIR / "index.html"

app = FastAPI(
    title="AiVillage Job Application Village",
    version="0.2.0",
    description="Local-first 16-bit Roman RPG Mission Control UI and state API for the 5-agent Job Application Village.",
)

app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


class OverrideRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    company: Optional[str] = Field(default=None, max_length=160)
    role: Optional[str] = Field(default=None, max_length=200)


class SearcherRunRequest(BaseModel):
    region: Literal["east", "west", "all"] = Field(default="east")
    limit: int = Field(default=40, ge=1, le=100)
    dry_run: bool = Field(default=False)


class FilterRunRequest(BaseModel):
    dry_run: bool = Field(default=False)


class PickForTailorRequest(BaseModel):
    picked: Optional[bool] = Field(default=None)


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
    """Serve the Roman Village Mission Control single-page UI."""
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
    """Return full Job Application Village state (config, budget, 5 agent desks, 8 job stages, daily brief)."""
    state = world.get_world_state()
    state["daily_brief"] = _read_daily_brief()
    return state


@app.post("/api/override", status_code=201)
def api_override(payload: OverrideRequest) -> dict[str, Any]:
    """Bypass Searcher and drop a manual job bundle straight into world/tasks/backlog/."""
    try:
        task = world.create_manual_override_task(
            url=payload.url,
            company=payload.company,
            role=payload.role,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "task": task}


def _run_searcher_background(region: str, limit: int, dry_run: bool) -> None:
    try:
        run_searcher(region=region, limit=limit, dry_run=dry_run)
    finally:
        _searcher_lock.release()


def _run_filter_background(dry_run: bool) -> None:
    try:
        run_filter(dry_run=dry_run)
    finally:
        _filter_lock.release()


@app.post("/api/agents/searcher/run")
def api_run_searcher(
    background_tasks: BackgroundTasks,
    payload: Optional[SearcherRunRequest] = None,
) -> dict[str, Any]:
    """Trigger Agent 1 (Searcher) asynchronously in a background worker."""
    req = payload or SearcherRunRequest()
    if not _searcher_lock.acquire(blocking=False):
        return {"status": "already_running", "region": req.region}
    background_tasks.add_task(_run_searcher_background, req.region, req.limit, req.dry_run)
    return {"status": "started", "region": req.region, "limit": req.limit, "dry_run": req.dry_run}


@app.post("/api/agents/searcher/relogin")
def api_relogin_linkedin() -> dict[str, Any]:
    """Launch `python -m engine.auth_linkedin` so the user can sign in to LinkedIn in Chrome."""
    global _linkedin_auth_proc
    with _linkedin_auth_lock:
        if _linkedin_auth_proc is not None and _linkedin_auth_proc.poll() is None:
            return {"status": "already_running", "pid": _linkedin_auth_proc.pid}

        profile_dir = resolve_chrome_profile_dir(root=world.BASE_DIR)
        try:
            with chrome_profile_lock(profile_dir):
                pass
        except ChromeProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        status_handle = tempfile.NamedTemporaryFile(
            prefix="aivillage_linkedin_",
            suffix=".status",
            delete=False,
        )
        status_path = Path(status_handle.name)
        status_handle.close()

        try:
            _linkedin_auth_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "engine.auth_linkedin",
                    "--status-file",
                    str(status_path),
                ],
                cwd=str(world.BASE_DIR),
            )
        except OSError as exc:
            status_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=500,
                detail=f"Failed to launch LinkedIn login: {exc}",
            ) from exc

        deadline = time.monotonic() + 10.0
        status: str = ""
        while time.monotonic() < deadline:
            status = Path(status_path).read_text(encoding="utf-8").strip() if Path(status_path).exists() else ""
            if status:
                break
            if _linkedin_auth_proc.poll() is not None:
                status = f"error: login process exited with code {_linkedin_auth_proc.returncode}"
                break
            time.sleep(0.05)

        if status.startswith("busy:"):
            Path(status_path).unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail=status.removeprefix("busy: ").strip())
        if status.startswith("error:"):
            Path(status_path).unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=status.removeprefix("error: ").strip())
        if status != "started":
            Path(status_path).unlink(missing_ok=True)
            if _linkedin_auth_proc.poll() is None:
                _linkedin_auth_proc.terminate()
                try:
                    _linkedin_auth_proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    _linkedin_auth_proc.kill()
                    _linkedin_auth_proc.wait()
            raise HTTPException(
                status_code=504,
                detail="LinkedIn login did not confirm Chrome startup within 10 seconds.",
            )
        Path(status_path).unlink(missing_ok=True)
        return {"status": "started", "pid": _linkedin_auth_proc.pid}


@app.post("/api/agents/filter/run")
def api_run_filter(
    background_tasks: BackgroundTasks,
    payload: Optional[FilterRunRequest] = None,
) -> dict[str, Any]:
    """Trigger Agent 2 (Filter & Form Inspector) asynchronously in a background worker."""
    req = payload or FilterRunRequest()
    if not _filter_lock.acquire(blocking=False):
        return {"status": "already_running"}
    background_tasks.add_task(_run_filter_background, req.dry_run)
    return {"status": "started", "dry_run": req.dry_run}


@app.post("/api/tasks/{task_id}/pick")
def api_pick_for_tailor(
    task_id: str,
    payload: Optional[PickForTailorRequest] = None,
) -> dict[str, Any]:
    """Toggle/set human 'Pick for Tailor' approval flag on a shortlisted bundle (never auto-tailors)."""
    try:
        stage, bundle_dir = world.find_task(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    job_path = bundle_dir / "job.md"
    if not job_path.is_file():
        raise HTTPException(status_code=400, detail="Bundle has no job.md")

    job_doc = world.read_markdown(job_path)
    job_fm = dict(job_doc["frontmatter"])
    current = bool(job_fm.get("picked_for_tailor", False))
    new_val = (not current) if (payload is None or payload.picked is None) else bool(payload.picked)
    now_iso = world.utc_now_iso()

    job_fm["picked_for_tailor"] = new_val
    job_fm["updated_at"] = now_iso
    world.atomic_write_markdown(job_path, job_fm, job_doc["body"])

    fit_path = bundle_dir / "fit.md"
    if fit_path.is_file():
        fit_doc = world.read_markdown(fit_path)
        fit_fm = dict(fit_doc["frontmatter"])
        fit_fm["picked_for_tailor"] = new_val
        fit_fm["updated_at"] = now_iso
        world.atomic_write_markdown(fit_path, fit_fm, fit_doc["body"])

    return {
        "ok": True,
        "task_id": task_id,
        "stage": stage,
        "picked_for_tailor": new_val,
        "task": world.read_task_bundle(bundle_dir, stage),
    }


@app.post("/api/tasks/{task_id}/move")
def api_move_task(task_id: str, payload: MoveTaskRequest) -> dict[str, Any]:
    """Atomically move a job bundle to another stage folder via os.rename()."""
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
