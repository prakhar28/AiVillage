"""Applied-jobs ledger wrapper around /Users/prakhar/Documents/JobSearch/tools/applied_check.py.

Hard guardrails:
- NEVER creates any folder inside ~/Documents/JobSearch/applications/<slug>.
- Company-level 180-day dedup across applied_gmail.csv, applied_manual.csv, and existing folders.
"""

from __future__ import annotations

import csv
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

from engine import world

logger = logging.getLogger("aivillage.ledger")

DEFAULT_JOBSEARCH_ROOT = Path("/Users/prakhar/Documents/JobSearch")


def resolve_jobsearch_root(
    jobsearch_root: Path | None = None,
    *,
    root: Path | None = None,
) -> Path:
    """Resolve the JobSearch root directory from argument, profile.json, config.yaml, or default."""
    if jobsearch_root is not None:
        return Path(jobsearch_root).expanduser().resolve()

    project_root = world.resolve_root(root)
    profile_path = project_root / "world" / "profile" / "profile.json"
    if profile_path.is_file():
        try:
            profile = json.loads(profile_path.read_text(encoding="utf-8"))
            if isinstance(profile, dict) and profile.get("jobsearch_root"):
                return Path(str(profile["jobsearch_root"])).expanduser().resolve()
        except (json.JSONDecodeError, OSError):
            pass

    cfg = world.load_config(project_root)
    cfg_root = (cfg.get("searcher") or {}).get("jobsearch_root")
    if cfg_root:
        return Path(str(cfg_root)).expanduser().resolve()

    return DEFAULT_JOBSEARCH_ROOT


def check_batch_with_reasons(
    candidates: list[tuple[str, str]],
    *,
    days: int = 180,
    jobsearch_root: Path | None = None,
    root: Path | None = None,
) -> dict[tuple[str, str], str]:
    """Run `python3 tools/applied_check.py . --batch` and return {(company, title): evidence} for SKIPs."""
    if not candidates:
        return {}

    js_root = resolve_jobsearch_root(jobsearch_root, root=root)
    script_path = js_root / "tools" / "applied_check.py"
    if not script_path.is_file():
        logger.warning(
            "Applied-jobs ledger script not found at %s; skipping ledger check.",
            script_path,
        )
        return {}

    stdin_lines = "\n".join(
        f"{(company or '').replace('|', ' ').strip()}|{(title or '').replace('|', ' ').strip()}"
        for company, title in candidates
    ) + "\n"

    cmd = [sys.executable, "tools/applied_check.py", ".", "--batch", "--days", str(days)]
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_lines,
            text=True,
            capture_output=True,
            cwd=str(js_root),
            timeout=20,
            check=False,
        )
    except Exception as exc:
        logger.warning("applied_check.py --batch failed (%s: %s).", type(exc).__name__, exc)
        return {}

    if proc.returncode != 0:
        logger.warning(
            "applied_check.py --batch exited %d: %s",
            proc.returncode,
            (proc.stderr or proc.stdout).strip(),
        )
        return {}

    skipped: dict[tuple[str, str], str] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].strip().upper() == "SKIP":
            comp = parts[1].strip()
            title = parts[2].strip()
            evidence = parts[3].strip() if len(parts) >= 4 else "matched ledger"
            skipped[(comp, title)] = evidence

    return skipped


def check_batch(
    candidates: list[tuple[str, str]],
    *,
    days: int = 180,
    jobsearch_root: Path | None = None,
    root: Path | None = None,
) -> set[tuple[str, str]]:
    """Return set of (company, title) pairs marked SKIP by applied_check.py."""
    return set(
        check_batch_with_reasons(
            candidates,
            days=days,
            jobsearch_root=jobsearch_root,
            root=root,
        ).keys()
    )


def record_linkedin_applied(
    company: str,
    title: str,
    *,
    jobsearch_root: Path | None = None,
    root: Path | None = None,
) -> bool:
    """Record a LinkedIn already-applied role into applied_manual.csv via applied_check.py --add."""
    clean_company = (company or "").strip()
    clean_title = (title or "").strip()
    if not clean_company:
        return False

    js_root = resolve_jobsearch_root(jobsearch_root, root=root)
    script_path = js_root / "tools" / "applied_check.py"
    if not script_path.is_file():
        logger.warning("applied_check.py not found at %s; cannot record LinkedIn applied.", script_path)
        return False

    cmd = [
        sys.executable,
        "tools/applied_check.py",
        ".",
        "--add",
        clean_company,
        clean_title,
        "linkedin",
        "applied on LinkedIn",
    ]
    try:
        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            cwd=str(js_root),
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            logger.info("Recorded LinkedIn applied role in ledger: %s | %s", clean_company, clean_title)
            return True
        logger.warning(
            "applied_check.py --add failed (rc=%d): %s",
            proc.returncode,
            (proc.stderr or proc.stdout).strip(),
        )
    except Exception as exc:
        logger.warning("applied_check.py --add error (%s: %s).", type(exc).__name__, exc)
    return False


def refresh_from_gmail(
    *,
    lookback_days: int = 4,
    jobsearch_root: Path | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Hook for Agent 5 (Day 6) to sync newer_than:4d Gmail confirmation/ATS threads into applied_gmail.csv."""
    js_root = resolve_jobsearch_root(jobsearch_root, root=root)
    csv_path = js_root / "applications" / "_applied" / "applied_gmail.csv"
    row_count = 0
    if csv_path.is_file():
        try:
            with open(csv_path, newline="", encoding="utf-8") as handle:
                row_count = sum(1 for _ in csv.DictReader(handle))
        except OSError:
            row_count = 0

    return {
        "status": "hook_ready",
        "query": f"newer_than:{lookback_days}d (application OR applied OR greenhouse OR lever OR ashby OR workday)",
        "csv_path": str(csv_path),
        "exists": csv_path.is_file(),
        "existing_rows": row_count,
        "note": "Agent 5 (Day 6) wires live Gmail API sync into applications/_applied/applied_gmail.csv.",
    }
