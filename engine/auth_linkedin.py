"""LinkedIn persistent Chrome session manager & pre-flight check for AiVillage.

Uses a persistent Google Chrome profile at ~/.aivillage_chrome_profile/ with an
advisory lockfile (~/.aivillage_chrome_profile/.lock) so concurrent runs never
collide on the same Chrome user-data directory.

CLI Usage:
  python -m engine.auth_linkedin
  (Opens visible Chrome at https://www.linkedin.com/login and waits up to 3 minutes
   for manual login + 2FA until landing on /feed with li_at & JSESSIONID cookies.)
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from engine import world

logger = logging.getLogger("aivillage.auth_linkedin")

DEFAULT_CHROME_PROFILE_DIR = Path("~/.aivillage_chrome_profile").expanduser()
CHROME_LAUNCH_ARGS: list[str] = ["--disable-blink-features=AutomationControlled"]
LOGIN_WAIT_TIMEOUT_SECONDS = 180


class ChromeProfileBusyError(RuntimeError):
    """Raised when another process already holds ~/.aivillage_chrome_profile/.lock."""


def resolve_chrome_profile_dir(
    profile_dir: Path | str | None = None,
    *,
    root: Path | None = None,
) -> Path:
    """Resolve the persistent Chrome user-data directory."""
    if profile_dir is not None:
        return Path(profile_dir).expanduser().resolve()
    cfg = world.load_config(root)
    cfg_dir = (cfg.get("searcher") or {}).get("chrome_profile_dir")
    if cfg_dir:
        return Path(str(cfg_dir)).expanduser().resolve()
    return DEFAULT_CHROME_PROFILE_DIR.resolve()


@contextlib.contextmanager
def chrome_profile_lock(profile_dir: Path) -> Iterator[Path]:
    """Acquire non-blocking exclusive flock on <profile_dir>/.lock."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    lock_path = profile_dir / ".lock"
    handle = open(lock_path, "a+", encoding="utf-8")
    acquired = False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError as exc:
            raise ChromeProfileBusyError(
                f"Chrome profile '{profile_dir}' is locked by another running process ({lock_path})."
            ) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={subprocess.os.getpid()} started={world.utc_now_iso()}\n")
        handle.flush()
        yield lock_path
    finally:
        if acquired:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def notify_macos(title: str, message: str) -> bool:
    """Fire a macOS desktop notification via osascript."""
    if sys.platform != "darwin":
        return False
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except Exception as exc:
        logger.debug("osascript notification failed: %s", exc)
        return False


def launch_linkedin_context(
    playwright_instance: Any,
    *,
    profile_dir: Path,
    headless: bool = False,
) -> Any:
    """Launch persistent Chromium/Chrome context with AutomationControlled disabled."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        return playwright_instance.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="chrome",
            headless=headless,
            args=list(CHROME_LAUNCH_ARGS),
        )
    except Exception as exc:
        logger.warning(
            "System Chrome channel launch failed (%s); falling back to bundled Chromium.",
            type(exc).__name__,
        )
        return playwright_instance.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=headless,
            args=list(CHROME_LAUNCH_ARGS),
        )


def _has_required_linkedin_cookies(context: Any) -> bool:
    """Return True when both `li_at` and `JSESSIONID` cookies exist for linkedin.com."""
    cookies = context.cookies("https://www.linkedin.com")
    names = {c.get("name") for c in cookies if c.get("value")}
    return "li_at" in names and "JSESSIONID" in names


def check_linkedin_session(context: Any, *, timeout_ms: int = 15000) -> tuple[bool, str]:
    """Navigate to https://www.linkedin.com/feed/ and verify an authenticated session.

    Returns:
      (True, "ok") if logged in with valid session cookies
      (False, "checkpoint") if redirected to /checkpoint/ or challenge
      (False, "login_wall") if redirected to /login or missing session cookies
    """
    page = context.pages[0] if context.pages else context.new_page()
    try:
        page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_timeout(1000)
    except Exception as exc:
        logger.warning("LinkedIn /feed/ check navigation warning (%s: %s)", type(exc).__name__, exc)

    current_url = (page.url or "").lower()
    if "/checkpoint" in current_url or "/challenge" in current_url:
        return False, "checkpoint"
    if "/login" in current_url or "/authwall" in current_url or "/uas/login" in current_url or "/signup" in current_url:
        return False, "login_wall"

    if not _has_required_linkedin_cookies(context):
        return False, "login_wall"

    if "/feed" in current_url or "linkedin.com" in current_url:
        return True, "ok"
    return False, "login_wall"


def run_interactive_login(
    *,
    profile_dir: Path | None = None,
    timeout_seconds: int = LOGIN_WAIT_TIMEOUT_SECONDS,
    status_file: Path | None = None,
) -> bool:
    """Open visible Chrome at linkedin.com/login and wait until user completes login + 2FA."""
    from playwright.sync_api import sync_playwright

    target_dir = resolve_chrome_profile_dir(profile_dir)
    with chrome_profile_lock(target_dir):
        print(f"Opening Chrome with persistent profile: {target_dir}")
        print(f"Complete LinkedIn login + 2FA in the browser window (timeout: {timeout_seconds}s)...")

        with sync_playwright() as p:
            context = launch_linkedin_context(p, profile_dir=target_dir, headless=False)
            try:
                if status_file is not None:
                    status_file.write_text("started\n", encoding="utf-8")
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded", timeout=20000)

                deadline = time.monotonic() + timeout_seconds
                while time.monotonic() < deadline:
                    current_url = (page.url or "").lower()
                    if "/feed" in current_url and _has_required_linkedin_cookies(context):
                        print("LinkedIn session saved")
                        notify_macos("AiVillage", "LinkedIn session saved successfully.")
                        return True
                    try:
                        page.wait_for_timeout(1000)
                    except Exception:
                        # User may have closed the browser window manually
                        break

                print("Timed out waiting for LinkedIn login to reach /feed.", file=sys.stderr)
                return False
            finally:
                try:
                    context.close()
                except Exception:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Interactive LinkedIn login for AiVillage Chrome profile.")
    parser.add_argument(
        "--timeout",
        type=int,
        default=LOGIN_WAIT_TIMEOUT_SECONDS,
        help="Seconds to wait for manual login + 2FA (default: 180).",
    )
    parser.add_argument(
        "--profile-dir",
        type=str,
        default=None,
        help="Override persistent Chrome profile directory (default: ~/.aivillage_chrome_profile).",
    )
    parser.add_argument(
        "--status-file",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        ok = run_interactive_login(
            profile_dir=Path(args.profile_dir) if args.profile_dir else None,
            timeout_seconds=max(10, args.timeout),
            status_file=Path(args.status_file).resolve() if args.status_file else None,
        )
        return 0 if ok else 1
    except ChromeProfileBusyError as exc:
        if args.status_file:
            Path(args.status_file).write_text(f"busy: {exc}\n", encoding="utf-8")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        if args.status_file:
            Path(args.status_file).write_text(f"error: {type(exc).__name__}: {exc}\n", encoding="utf-8")
        logger.exception("LinkedIn login launch failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
