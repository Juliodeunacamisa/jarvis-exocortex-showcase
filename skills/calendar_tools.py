"""Calendar Tools Skill — Creates reminders as Markdown files in the vault.

Reminders are stored as _agent_reminder_*.md files in 99_Inbox/ (Ring 3).
No network access required — works entirely with the local vault filesystem.
"""

import glob
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MODULE_HASH = "PLACEHOLDER_HASH_REPLACE_AFTER_CREATION"

VAULT_PATH = os.environ.get("VAULT_PATH", "/opt/vault")
INBOX_PATH = os.path.join(VAULT_PATH, "99_Inbox")
ARCHIVE_PATH = os.path.join(VAULT_PATH, "40_Archives", "_agent_archive")


def create_reminder(title: str, datetime_str: str, description: str = "") -> str:
    """Create a reminder as a Markdown file in 99_Inbox/.

    Args:
        title: Reminder title.
        datetime_str: When the reminder is due (ISO format or human-readable).
        description: Optional detailed description.

    Returns:
        Confirmation message with the created file path.
    """
    # Sanitize title for filename
    safe_title = "".join(c if c.isalnum() or c in "-_ " else "" for c in title)
    safe_title = safe_title.strip().replace(" ", "_")[:50]

    date_part = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"_agent_reminder_{date_part}_{safe_title}.md"
    filepath = os.path.join(INBOX_PATH, filename)

    content = f"""---
type: reminder
title: "{title}"
due: "{datetime_str}"
created: "{datetime.now(timezone.utc).isoformat()}"
created_by: openclaw-agent
status: pending
---

# {title}

**Echeance:** {datetime_str}

{description}
"""

    os.makedirs(INBOX_PATH, exist_ok=True)

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)

    logger.info("Reminder created: %s", filepath)
    return f"Rappel cree: {filename}"


def list_reminders() -> list[dict]:
    """List all pending agent reminders in 99_Inbox/.

    Returns:
        List of reminder dicts with title, due date, file path, sorted by due date.
    """
    pattern = os.path.join(INBOX_PATH, "_agent_reminder_*.md")
    reminders = []

    for filepath in sorted(glob.glob(pattern)):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()

            # Simple frontmatter parsing (no yaml import needed for basic extraction)
            title = ""
            due = ""
            status = "pending"

            for line in content.split("\n"):
                line = line.strip()
                if line.startswith("title:"):
                    title = line.split(":", 1)[1].strip().strip('"')
                elif line.startswith("due:"):
                    due = line.split(":", 1)[1].strip().strip('"')
                elif line.startswith("status:"):
                    status = line.split(":", 1)[1].strip().strip('"')

            if status == "pending":
                reminders.append({
                    "title": title,
                    "due": due,
                    "path": os.path.basename(filepath),
                    "full_path": filepath,
                })
        except (OSError, ValueError) as exc:
            logger.warning("Failed to parse reminder %s: %s", filepath, exc)

    # Sort by due date string (ISO format sorts correctly)
    reminders.sort(key=lambda r: r.get("due", ""))
    logger.info("Listed %d pending reminders", len(reminders))
    return reminders


def complete_reminder(path: str) -> str:
    """Move a completed reminder to archives.

    Args:
        path: Filename (e.g., '_agent_reminder_2026-03-11_meeting.md')
              or full path to the reminder file.

    Returns:
        Confirmation message.
    """
    # Resolve path
    if os.path.isabs(path):
        source = path
    else:
        source = os.path.join(INBOX_PATH, path)

    if not os.path.exists(source):
        return f"Rappel introuvable: {path}"

    # Validate it's actually a reminder file (security: prevent moving arbitrary files)
    basename = os.path.basename(source)
    if not basename.startswith("_agent_reminder_"):
        return "Seuls les fichiers de rappel agent peuvent etre archives."

    # Move to archive
    os.makedirs(ARCHIVE_PATH, exist_ok=True)
    dest = os.path.join(ARCHIVE_PATH, basename)
    shutil.move(source, dest)

    logger.info("Reminder archived: %s -> %s", source, dest)
    return f"Rappel archive: {basename}"
