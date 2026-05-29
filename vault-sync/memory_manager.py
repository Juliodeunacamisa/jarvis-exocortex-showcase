#!/usr/bin/env python3
"""Agent Memory Lifecycle Manager.

Manages working-memory files produced by agents, automatically archiving
expired entries and providing statistics on memory utilisation.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VAULT_PATH: str = os.getenv("VAULT_PATH", "/app/vault")
INBOX_DIR: str = os.path.join(VAULT_PATH, "99_Inbox")
ARCHIVE_DIR: str = os.path.join(VAULT_PATH, "40_Archives", "_agent_archive")
WORKING_MEMORY_PATTERN: str = "_agent_*.md"
EXPIRY_DAYS: int = int(os.getenv("MEMORY_EXPIRY_DAYS", "7"))

# ---------------------------------------------------------------------------
# Structured JSON logging (reuses the same format as sync_daemon)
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
    logger = logging.getLogger("memory_manager")
    logger.setLevel(logging.INFO)

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JSONFormatter())
        logger.addHandler(handler)

    return logger


logger = _configure_logging()

# ---------------------------------------------------------------------------
# MemoryManager
# ---------------------------------------------------------------------------


class MemoryManager:
    """Manages the lifecycle of agent working-memory files.

    Working-memory files live in ``99_Inbox/`` and match the glob pattern
    ``_agent_*.md``.  Files older than *expiry_days* are moved to the
    archive directory under ``40_Archives/_agent_archive/``.
    """

    def __init__(
        self,
        inbox_dir: str = INBOX_DIR,
        archive_dir: str = ARCHIVE_DIR,
        expiry_days: int = EXPIRY_DAYS,
    ) -> None:
        self.inbox_dir = Path(inbox_dir)
        self.archive_dir = Path(archive_dir)
        self.expiry_days = expiry_days

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _list_working_memory_files(self) -> list[Path]:
        """Return all working-memory files in the inbox directory."""
        if not self.inbox_dir.is_dir():
            logger.warning("Inbox directory does not exist: %s", self.inbox_dir)
            return []
        return sorted(self.inbox_dir.glob(WORKING_MEMORY_PATTERN))

    def _list_archived_memory_files(self) -> list[Path]:
        """Return all archived memory files."""
        if not self.archive_dir.is_dir():
            return []
        return sorted(self.archive_dir.glob(WORKING_MEMORY_PATTERN))

    @staticmethod
    def _file_mtime(path: Path) -> datetime:
        """Return the modification time of *path* as a timezone-aware datetime."""
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def cleanup_expired_working_memory(self) -> int:
        """Archive working-memory files older than the expiry threshold.

        Returns:
            The number of files archived.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.expiry_days)
        files = self._list_working_memory_files()
        archived_count = 0

        for file_path in files:
            try:
                mtime = self._file_mtime(file_path)
                if mtime >= cutoff:
                    continue

                # Ensure the archive directory exists.
                self.archive_dir.mkdir(parents=True, exist_ok=True)

                dest = self.archive_dir / file_path.name

                # Handle name collisions by appending a timestamp suffix.
                if dest.exists():
                    stem = file_path.stem
                    suffix = file_path.suffix
                    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                    dest = self.archive_dir / f"{stem}_{ts}{suffix}"

                shutil.move(str(file_path), str(dest))
                archived_count += 1
                logger.info(
                    "Archived expired memory file: %s -> %s (mtime=%s)",
                    file_path.name,
                    dest.name,
                    mtime.isoformat(),
                )
            except Exception:
                logger.exception("Failed to archive %s", file_path)

        logger.info(
            "Memory cleanup complete: %d file(s) archived, %d remaining",
            archived_count,
            len(self._list_working_memory_files()),
        )
        return archived_count

    def get_memory_stats(self) -> dict[str, Any]:
        """Return statistics about agent working memory.

        Returns:
            A dictionary containing:
            - ``working_memory_count``: number of active working-memory files
            - ``working_memory_total_bytes``: combined size in bytes
            - ``archived_memory_count``: number of archived memory files
            - ``oldest_working_memory``: ISO timestamp of the oldest file (or None)
            - ``newest_working_memory``: ISO timestamp of the newest file (or None)
        """
        working_files = self._list_working_memory_files()
        archived_files = self._list_archived_memory_files()

        total_bytes: int = 0
        oldest: datetime | None = None
        newest: datetime | None = None

        for f in working_files:
            try:
                stat = f.stat()
                total_bytes += stat.st_size
                mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                if oldest is None or mtime < oldest:
                    oldest = mtime
                if newest is None or mtime > newest:
                    newest = mtime
            except OSError:
                logger.warning("Could not stat file: %s", f)

        stats: dict[str, Any] = {
            "working_memory_count": len(working_files),
            "working_memory_total_bytes": total_bytes,
            "archived_memory_count": len(archived_files),
            "oldest_working_memory": oldest.isoformat() if oldest else None,
            "newest_working_memory": newest.isoformat() if newest else None,
        }

        logger.info("Memory stats: %s", json.dumps(stats, default=str))
        return stats


# ---------------------------------------------------------------------------
# Scheduled entry point (called from sync_daemon or standalone)
# ---------------------------------------------------------------------------


def run_scheduled_cleanup() -> None:
    """Execute the daily memory cleanup task."""
    logger.info("Running scheduled memory cleanup")
    manager = MemoryManager()
    manager.cleanup_expired_working_memory()
    manager.get_memory_stats()


if __name__ == "__main__":
    run_scheduled_cleanup()
