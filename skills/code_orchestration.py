"""Code orchestration skill for the JARVIS v2 / OpenClaw integration.

the Operator is a manager-developer who orchestrates AI coding agents rather
than writing code himself.  This skill allows the JARVIS agent to:

1. Formulate structured coding requests from the Operator's natural language and
   queue them as Markdown documents in the Obsidian vault so they can be
   copy-pasted into Claude Code CLI or Gemini CLI.
2. Generate code-review checklists that the Operator (or a sub-agent) can work
   through after a coding session.

No actual subprocess or HTTP call is ever made — the skill is a template and
queue system only.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VAULT_PATH: Path = Path(os.getenv("VAULT_PATH", "/vault"))
_INBOX_SUBDIR: str = "99_Inbox"

_DEFAULT_REVIEW_CHECKLIST: list[str] = [
    "Correctness",
    "Performance",
    "Security",
    "Tests",
    "Documentation",
    "SOLID principles",
    "Error handling",
]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _task_id() -> str:
    """Return an 8-character hex task identifier."""
    return uuid.uuid4().hex[:8]


def _now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string (no microseconds)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_stamp() -> str:
    """Return a filesystem-safe timestamp string (YYYYMMDDTHHmmss)."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


def _inbox_path() -> Path:
    """Return (and create if necessary) the vault inbox directory."""
    inbox = VAULT_PATH / _INBOX_SUBDIR
    inbox.mkdir(parents=True, exist_ok=True)
    return inbox


def _write_document(path: Path, content: str) -> None:
    """Write *content* to *path*, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def code_request_claude(
    task: str,
    context: str = "",
    files: list[str] | None = None,
) -> dict:
    """Formulate and queue a structured coding request for Claude Code CLI.

    The agent cannot invoke Claude Code directly.  Instead, this function
    creates a Markdown document (with YAML front-matter) in the Obsidian
    vault inbox.  the Operator — or an automation — can paste its contents into
    Claude Code CLI.

    Args:
        task:    Plain-language description of what needs to be built or
                 changed.
        context: Additional background information (architecture notes,
                 constraints, etc.).
        files:   List of relevant file paths that Claude Code should focus
                 on.  Optional.

    Returns:
        A dict with keys:
            status       -- "queued"
            request_path -- absolute path to the generated document
            task_id      -- short unique identifier for this request
            summary      -- one-line human-readable summary
        Or on failure:
            error        -- description of what went wrong
    """
    if not task or not task.strip():
        return {"error": "task must be a non-empty string"}

    try:
        tid = _task_id()
        stamp = _now_stamp()
        iso = _now_iso()
        files = files or []

        file_list_md = (
            "\n".join(f"- `{f}`" for f in files)
            if files
            else "_No specific files provided — let Claude Code infer from context._"
        )

        document = (
            "---\n"
            f"task_id: {tid}\n"
            f"created_at: {iso}\n"
            "agent: claude-code-cli\n"
            "status: queued\n"
            "---\n\n"
            f"# Claude Code Request — {tid}\n\n"
            "## Task\n\n"
            f"{task.strip()}\n\n"
            "## Context\n\n"
            f"{context.strip() if context.strip() else '_No additional context provided._'}\n\n"
            "## Relevant Files\n\n"
            f"{file_list_md}\n\n"
            "## Suggested Approach\n\n"
            "_Review the relevant files above, understand the current architecture,\n"
            "then implement the changes described in the Task section.\n"
            "Prefer minimal, focused changes that do not break existing behaviour.\n"
            "Add or update tests where applicable._\n\n"
            "## Expected Outcome\n\n"
            "_The task described above is fully implemented, all existing tests pass,\n"
            "and any new behaviour is covered by tests or documented._\n\n"
            "## How to Use This Document\n\n"
            "1. Open Claude Code CLI in the project root.\n"
            "2. Paste the contents of the **Task** and **Context** sections as your\n"
            "   initial prompt.\n"
            "3. Reference the **Relevant Files** list to scope the session.\n"
            "4. Update the `status` field in the front-matter to `done` when complete.\n"
        )

        filename = f"_agent_code_request_{stamp}.md"
        doc_path = _inbox_path() / filename
        _write_document(doc_path, document)

        summary = f"Claude Code request [{tid}]: {task.strip()[:80]}"
        logger.info("code_request_claude: created %s (task_id=%s)", doc_path, tid)

        return {
            "status": "queued",
            "request_path": str(doc_path),
            "task_id": tid,
            "summary": summary,
        }

    except Exception as exc:  # noqa: BLE001
        logger.error("code_request_claude: unexpected error: %s", exc)
        return {"error": str(exc)}


async def code_request_gemini(
    task: str,
    context: str = "",
    model: str = "gemini-2.0-flash",
) -> dict:
    """Formulate and queue a structured coding request for Gemini CLI.

    Creates a Markdown document (with YAML front-matter) in the Obsidian
    vault inbox that can be copy-pasted into Gemini CLI.

    Args:
        task:    Plain-language description of what needs to be built or
                 changed.
        context: Additional background information.
        model:   Gemini model name to target (default: ``gemini-2.0-flash``).

    Returns:
        A dict with keys:
            status       -- "queued"
            request_path -- absolute path to the generated document
            task_id      -- short unique identifier for this request
            summary      -- one-line human-readable summary
        Or on failure:
            error        -- description of what went wrong
    """
    if not task or not task.strip():
        return {"error": "task must be a non-empty string"}

    try:
        tid = _task_id()
        stamp = _now_stamp()
        iso = _now_iso()

        document = (
            "---\n"
            f"task_id: {tid}\n"
            f"created_at: {iso}\n"
            "agent: gemini-cli\n"
            f"model: {model}\n"
            "status: queued\n"
            "---\n\n"
            f"# Gemini CLI Request — {tid}\n\n"
            "## Task\n\n"
            f"{task.strip()}\n\n"
            "## Context\n\n"
            f"{context.strip() if context.strip() else '_No additional context provided._'}\n\n"
            "## Model\n\n"
            f"`{model}`\n\n"
            "## Suggested Approach\n\n"
            "_Analyse the problem described in the Task section, propose a clear\n"
            "implementation plan, then produce the code.  Keep changes minimal and\n"
            "focused.  Where tests are missing, add them._\n\n"
            "## Expected Outcome\n\n"
            "_The task is fully implemented and documented.  Existing behaviour is\n"
            "preserved.  Any new public API is accompanied by docstrings._\n\n"
            "## How to Use This Document\n\n"
            "1. Open Gemini CLI (`gemini` or `gemini-cli`).\n"
            "2. Optionally set the model: `--model " + model + "`.\n"
            "3. Paste the contents of the **Task** and **Context** sections as your\n"
            "   initial prompt.\n"
            "4. Update the `status` field in the front-matter to `done` when complete.\n"
        )

        filename = f"_agent_gemini_request_{stamp}.md"
        doc_path = _inbox_path() / filename
        _write_document(doc_path, document)

        summary = f"Gemini ({model}) request [{tid}]: {task.strip()[:80]}"
        logger.info("code_request_gemini: created %s (task_id=%s)", doc_path, tid)

        return {
            "status": "queued",
            "request_path": str(doc_path),
            "task_id": tid,
            "summary": summary,
        }

    except Exception as exc:  # noqa: BLE001
        logger.error("code_request_gemini: unexpected error: %s", exc)
        return {"error": str(exc)}


async def code_review(
    description: str,
    diff_or_path: str = "",
    checklist: list[str] | None = None,
) -> dict:
    """Generate a structured code-review checklist document in the vault.

    Creates a Markdown review template at
    ``99_Inbox/_agent_code_review_<timestamp>.md`` so the Operator or a sub-agent
    can work through it systematically.

    Args:
        description:  What was changed and why (the PR / task description).
        diff_or_path: Optional unified diff snippet or path to the changed
                      files.  Included verbatim in the document for reference.
        checklist:    Custom checklist items.  Defaults to a standard set
                      covering correctness, security, tests, etc.

    Returns:
        A dict with keys:
            status         -- "created"
            review_path    -- absolute path to the generated document
            checklist_items -- list of checklist item strings included in the review
        Or on failure:
            error          -- description of what went wrong
    """
    if not description or not description.strip():
        return {"error": "description must be a non-empty string"}

    try:
        stamp = _now_stamp()
        iso = _now_iso()
        items = checklist if checklist else _DEFAULT_REVIEW_CHECKLIST

        checklist_md = "\n".join(f"- [ ] **{item}**" for item in items)

        diff_section = ""
        if diff_or_path.strip():
            diff_section = (
                "\n## Diff / Changed Files\n\n"
                "```\n"
                f"{diff_or_path.strip()}\n"
                "```\n"
            )

        document = (
            "---\n"
            f"created_at: {iso}\n"
            "type: code-review\n"
            "status: in-progress\n"
            "---\n\n"
            "# Code Review\n\n"
            "## Description\n\n"
            f"{description.strip()}\n"
            f"{diff_section}\n"
            "## Checklist\n\n"
            f"{checklist_md}\n\n"
            "## Notes\n\n"
            "_Add review notes here._\n\n"
            "## Decision\n\n"
            "- [ ] Approve\n"
            "- [ ] Request changes\n"
            "- [ ] Reject\n"
        )

        filename = f"_agent_code_review_{stamp}.md"
        doc_path = _inbox_path() / filename
        _write_document(doc_path, document)

        logger.info(
            "code_review: created %s with %d checklist items", doc_path, len(items)
        )

        return {
            "status": "created",
            "review_path": str(doc_path),
            "checklist_items": list(items),
        }

    except Exception as exc:  # noqa: BLE001
        logger.error("code_review: unexpected error: %s", exc)
        return {"error": str(exc)}
