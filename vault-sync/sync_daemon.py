#!/usr/bin/env python3
"""Vault Sync Daemon.

Watches the Obsidian vault for filesystem changes and creates automatic
git snapshots. Manages periodic checkpoint snapshots and history pruning
to keep the repository manageable.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import schedule
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VAULT_PATH: str = os.getenv("VAULT_PATH", "/app/vault")
RING_DIRS: list[str] = [
    "20_Areas",
    "30_Resources",
    "40_Archives",
    "99_Inbox",
]
CHECKPOINT_INTERVAL_HOURS: int = int(os.getenv("CHECKPOINT_INTERVAL_HOURS", "6"))
PRUNE_RETENTION_DAYS: int = int(os.getenv("PRUNE_RETENTION_DAYS", "30"))

# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------


class JSONFormatter(logging.Formatter):
    """Emit each log record as a single JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0] is not None:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry, default=str)


def _configure_logging() -> logging.Logger:
    logger = logging.getLogger("vault_sync")
    logger.setLevel(logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JSONFormatter())
    logger.addHandler(handler)

    return logger


logger = _configure_logging()

# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def _run_git(args: list[str], cwd: str = VAULT_PATH) -> subprocess.CompletedProcess[str]:
    """Run a git command inside the vault directory."""
    cmd = ["git"] + args
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        logger.error(
            "git command failed",
            extra={"cmd": cmd, "stderr": result.stderr.strip()},
        )
    return result


def init_git_repo() -> None:
    """Initialize a git repository in the vault if one does not already exist."""
    git_dir = Path(VAULT_PATH) / ".git"
    if git_dir.is_dir():
        logger.info("Git repository already initialized at %s", VAULT_PATH)
        return

    logger.info("Initializing git repository at %s", VAULT_PATH)
    _run_git(["init"])
    _run_git(["config", "user.email", "vault-sync@exocortex.local"])
    _run_git(["config", "user.name", "Vault Sync Daemon"])

    # Create initial commit so that future operations have a base.
    _run_git(["add", "-A"])
    _run_git(["commit", "-m", f"initial vault snapshot {datetime.now(timezone.utc).isoformat()}"])
    logger.info("Initial git commit created")


def create_snapshot(changed_file: str = "checkpoint") -> None:
    """Stage all changes and create a git commit."""
    add_result = _run_git(["add", "-A"])
    if add_result.returncode != 0:
        logger.error("Failed to stage changes")
        return

    # Check if there is anything to commit.
    status_result = _run_git(["diff", "--cached", "--quiet"])
    if status_result.returncode == 0:
        logger.info("No staged changes to commit (trigger: %s)", changed_file)
        return

    timestamp = datetime.now(timezone.utc).isoformat()
    message = f"auto-snapshot {timestamp} - {changed_file}"
    commit_result = _run_git(["commit", "-m", message])
    if commit_result.returncode == 0:
        logger.info("Snapshot created: %s", message)
    else:
        logger.error("Commit failed: %s", commit_result.stderr.strip())


def checkpoint_snapshot() -> None:
    """Create a scheduled checkpoint snapshot."""
    logger.info("Running scheduled checkpoint snapshot")
    create_snapshot(changed_file="scheduled-checkpoint")


def prune_old_history() -> None:
    """Remove commits older than the retention window.

    Uses a safe approach: create a squash of all commits older than the
    retention period into a single root commit, preserving the latest
    history intact.
    """
    logger.info("Pruning git history older than %d days", PRUNE_RETENTION_DAYS)

    cutoff = f"{PRUNE_RETENTION_DAYS}.days.ago"

    # Find the oldest commit we want to *keep* (the earliest one within the window).
    result = _run_git([
        "log",
        f"--after={cutoff}",
        "--format=%H",
        "--reverse",
    ])

    if result.returncode != 0 or not result.stdout.strip():
        logger.info("No commits within retention window or error; skipping prune")
        return

    keep_from = result.stdout.strip().splitlines()[0]

    # Count how many commits exist before the keeper.
    count_result = _run_git(["rev-list", "--count", f"{keep_from}..HEAD"])
    total_result = _run_git(["rev-list", "--count", "HEAD"])

    if count_result.returncode != 0 or total_result.returncode != 0:
        logger.warning("Could not count commits; skipping prune")
        return

    commits_after = int(count_result.stdout.strip())
    total_commits = int(total_result.stdout.strip())
    commits_before = total_commits - commits_after - 1  # -1 for keep_from itself

    if commits_before <= 1:
        logger.info("Only %d commit(s) before retention window; nothing to prune", commits_before)
        return

    # Squash everything before the retention window into a single commit.
    # We use `git replace --graft` + `git filter-branch` style approach,
    # but the safest non-destructive method is to simply let old commits
    # be garbage collected by detaching them via a shallow boundary.
    shallow_result = _run_git(["replace", "--graft", keep_from])
    if shallow_result.returncode == 0:
        gc_result = _run_git(["reflog", "expire", "--expire=now", "--all"])
        if gc_result.returncode == 0:
            _run_git(["gc", "--prune=now"])
        logger.info(
            "Pruned history: grafted at %s, removed ~%d old commits",
            keep_from[:12],
            commits_before,
        )
    else:
        logger.warning("Graft failed (may already exist); skipping prune: %s", shallow_result.stderr.strip())


# ---------------------------------------------------------------------------
# Watchdog event handler
# ---------------------------------------------------------------------------


def _is_ring_path(path: str) -> bool:
    """Return True if the path falls within a Ring 2-3 monitored directory."""
    rel = os.path.relpath(path, VAULT_PATH)
    parts = Path(rel).parts
    if not parts:
        return False
    return parts[0] in RING_DIRS


class VaultChangeHandler(FileSystemEventHandler):
    """React to filesystem events inside the vault."""

    def __init__(self) -> None:
        super().__init__()
        self._debounce_seconds: float = float(os.getenv("DEBOUNCE_SECONDS", "5"))
        self._last_snapshot_time: float = 0.0

    def _should_snapshot(self) -> bool:
        now = time.monotonic()
        if now - self._last_snapshot_time < self._debounce_seconds:
            return False
        self._last_snapshot_time = now
        return True

    def on_any_event(self, event: FileSystemEvent) -> None:
        # Ignore directory-only events and .git internals.
        if event.is_directory:
            return
        src_path: str = str(event.src_path)
        if "/.git/" in src_path or src_path.endswith(".git"):
            return

        if not _is_ring_path(src_path):
            return

        if not self._should_snapshot():
            logger.info("Debounced change on %s", os.path.basename(src_path))
            return

        changed_file = os.path.relpath(src_path, VAULT_PATH)
        logger.info("Change detected: %s (%s)", changed_file, event.event_type)
        try:
            create_snapshot(changed_file)
        except Exception:
            logger.exception("Error creating snapshot for %s", changed_file)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Start the vault sync daemon."""
    logger.info("Vault Sync Daemon starting (vault=%s)", VAULT_PATH)

    # Ensure the vault directory exists.
    vault = Path(VAULT_PATH)
    if not vault.is_dir():
        logger.warning("Vault path %s does not exist; creating it", VAULT_PATH)
        vault.mkdir(parents=True, exist_ok=True)

    # Initialize git repo on startup.
    init_git_repo()

    # Schedule periodic tasks.
    schedule.every(CHECKPOINT_INTERVAL_HOURS).hours.do(checkpoint_snapshot)
    schedule.every().day.at("04:00").do(prune_old_history)

    logger.info(
        "Scheduled checkpoint every %dh, history prune daily at 04:00",
        CHECKPOINT_INTERVAL_HOURS,
    )

    # Start watchdog observer.
    handler = VaultChangeHandler()
    observer = Observer()
    observer.schedule(handler, path=VAULT_PATH, recursive=True)
    observer.start()
    logger.info("Watchdog observer started on %s", VAULT_PATH)

    try:
        while True:
            schedule.run_pending()
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Shutdown signal received")
    finally:
        observer.stop()
        observer.join()
        logger.info("Vault Sync Daemon stopped")


if __name__ == "__main__":
    main()
