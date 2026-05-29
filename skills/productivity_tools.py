"""Productivity tools skill for the OpenClaw / JARVIS v2 agent.

Provides four utility functions that help the Operator with common
productivity tasks:

- summarize_url   : Fetch a URL and return the first N words of its text.
- translate       : Queue a translation request as a Markdown note in the vault.
- pdf_extract     : Extract raw text from a local PDF using PyMuPDF (fitz).
- create_learning_note : Persist a structured learning note in the vault inbox.

All functions are async, never raise, and always return a JSON-serialisable dict.
"""

from __future__ import annotations

import os
import re
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VAULT_PATH: str = os.getenv("VAULT_PATH", "/vault")

_HTTP_TIMEOUT: float = 20.0  # seconds, for summarize_url

# ---------------------------------------------------------------------------
# Optional dependency: PyMuPDF (fitz)
# ---------------------------------------------------------------------------

try:
    import fitz as _fitz  # type: ignore

    _FITZ_AVAILABLE = True
except ImportError:
    _fitz = None  # type: ignore
    _FITZ_AVAILABLE = False

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    """Remove HTML tags and collapse whitespace."""
    text = _HTML_TAG_RE.sub(" ", text)
    return " ".join(text.split())


def _utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short_id() -> str:
    """Return an 8-character hex unique ID."""
    return uuid.uuid4().hex[:8]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def summarize_url(url: str, max_words: int = 200) -> dict:
    """Fetch a URL's text content and return a structured summary.

    The summary is the first *max_words* words of the stripped body text
    (MVP implementation; a real LLM summarisation step would replace this).

    Args:
        url:       The URL to fetch.
        max_words: Maximum number of words to include in the summary.

    Returns:
        On success: ``{url, word_count, summary, status: "ok"}``
        On error:   ``{error: str, url: str}``
    """
    if not url or not url.strip():
        return {"error": "Empty URL provided", "url": url}

    logger.info("summarize_url: fetching url=%r max_words=%d", url, max_words)

    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            response = await client.get(url, follow_redirects=True)
            response.raise_for_status()
            raw_html = response.text
    except httpx.TimeoutException:
        logger.error("summarize_url: request timed out for url=%r", url)
        return {"error": "Request timed out", "url": url}
    except httpx.ConnectError as exc:
        logger.error("summarize_url: connection error for url=%r: %s", url, exc)
        return {"error": f"Connection error: {exc}", "url": url}
    except httpx.HTTPStatusError as exc:
        logger.error(
            "summarize_url: HTTP %s for url=%r", exc.response.status_code, url
        )
        return {"error": f"HTTP {exc.response.status_code}", "url": url}
    except httpx.HTTPError as exc:
        logger.error("summarize_url: HTTP error for url=%r: %s", url, exc)
        return {"error": f"HTTP error: {exc}", "url": url}
    except Exception as exc:  # pragma: no cover
        logger.exception("summarize_url: unexpected error for url=%r", url)
        return {"error": str(exc), "url": url}

    # Strip HTML and truncate before "summarising"
    stripped = _strip_html(raw_html)[:8000]
    words = stripped.split()
    summary_words = words[:max_words]
    summary = " ".join(summary_words)

    logger.info(
        "summarize_url: url=%r total_words=%d summary_words=%d",
        url,
        len(words),
        len(summary_words),
    )

    return {
        "url": url,
        "word_count": len(words),
        "summary": summary,
        "status": "ok",
    }


async def translate(
    text: str,
    target_language: str = "fr",
    source_language: str = "auto",
) -> dict:
    """Queue a translation request as a Markdown note in the vault inbox.

    No external translation API is called; instead a structured Markdown file
    is created so that it can be picked up by an LLM or human later.

    Args:
        text:            The text to translate.
        target_language: BCP-47 language code of the desired output language.
        source_language: BCP-47 language code of the source text, or "auto".

    Returns:
        On success: ``{status: "queued", request_path: str,
                        char_count: int, target_language: str}``
        On error:   ``{error: str}``
    """
    if not text or not text.strip():
        return {"error": "Empty text provided"}

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    uid = _short_id()
    filename = f"_agent_translate_{timestamp}.md"
    inbox_dir = Path(VAULT_PATH) / "99_Inbox"
    request_path = inbox_dir / filename

    created_at = _utc_now_iso()

    note_content = (
        f"---\n"
        f"created_at: {created_at}\n"
        f"source_language: {source_language}\n"
        f"target_language: {target_language}\n"
        f"status: pending\n"
        f"---\n"
        f"\n"
        f"## Text to Translate\n"
        f"\n"
        f"{text}\n"
        f"\n"
        f"## Translation\n"
        f"\n"
        f"[À compléter]\n"
    )

    logger.info(
        "translate: creating request note=%s target=%s", request_path, target_language
    )

    try:
        inbox_dir.mkdir(parents=True, exist_ok=True)
        request_path.write_text(note_content, encoding="utf-8")
    except OSError as exc:
        logger.error("translate: failed to write note %s: %s", request_path, exc)
        return {"error": str(exc)}
    except Exception as exc:  # pragma: no cover
        logger.exception("translate: unexpected error")
        return {"error": str(exc)}

    return {
        "status": "queued",
        "request_path": str(request_path),
        "char_count": len(text),
        "target_language": target_language,
    }


async def pdf_extract(file_path: str, max_pages: int = 10) -> dict:
    """Extract text from a local PDF file using PyMuPDF (fitz).

    Args:
        file_path: Absolute path to the PDF file on disk.
        max_pages: Maximum number of pages to extract text from.

    Returns:
        On success: ``{file_path, pages_extracted, total_pages, text, status: "ok"}``
        On error:   ``{error: str, file_path: str}``
    """
    if not _FITZ_AVAILABLE:
        logger.error("pdf_extract: PyMuPDF (fitz) is not installed")
        return {
            "error": "PyMuPDF (fitz) is not installed; run `pip install pymupdf`",
            "file_path": file_path,
        }

    pdf_path = Path(file_path)

    if not pdf_path.exists():
        logger.error("pdf_extract: file not found: %s", file_path)
        return {"error": f"File not found: {file_path}", "file_path": file_path}

    logger.info("pdf_extract: opening file=%r max_pages=%d", file_path, max_pages)

    try:
        doc = _fitz.open(str(pdf_path))
    except Exception as exc:
        logger.error("pdf_extract: cannot open %r: %s", file_path, exc)
        return {"error": f"Cannot open PDF: {exc}", "file_path": file_path}

    try:
        total_pages: int = len(doc)
        pages_to_read = min(max_pages, total_pages)
        text_parts: list[str] = []

        for page_num in range(pages_to_read):
            try:
                page = doc.load_page(page_num)
                text_parts.append(page.get_text())
            except Exception as exc:
                logger.warning(
                    "pdf_extract: error reading page %d of %r: %s",
                    page_num,
                    file_path,
                    exc,
                )

        full_text = "\n".join(text_parts)
    except Exception as exc:
        logger.error("pdf_extract: extraction error for %r: %s", file_path, exc)
        return {"error": f"Extraction error: {exc}", "file_path": file_path}
    finally:
        try:
            doc.close()
        except Exception:
            pass

    logger.info(
        "pdf_extract: file=%r pages_extracted=%d total_pages=%d chars=%d",
        file_path,
        pages_to_read,
        total_pages,
        len(full_text),
    )

    return {
        "file_path": file_path,
        "pages_extracted": pages_to_read,
        "total_pages": total_pages,
        "text": full_text,
        "status": "ok",
    }


async def create_learning_note(
    topic: str,
    content: str,
    tags: list[str] | None = None,
) -> dict:
    """Create a structured learning note in the vault inbox.

    Saves a Markdown file with YAML frontmatter and predefined sections so
    that the Operator can later review and expand it.

    Args:
        topic:   Subject of the learning note (used as title and filename slug).
        content: Initial notes / body text.
        tags:    Optional list of Obsidian tags to attach to the note.

    Returns:
        On success: ``{status: "created", note_path: str,
                        topic: str, tag_count: int}``
        On error:   ``{error: str}``
    """
    if not topic or not topic.strip():
        return {"error": "Empty topic provided"}

    if tags is None:
        tags = []

    slug = topic.lower().replace(" ", "_")[:30]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    uid = _short_id()
    filename = f"_agent_learn_{slug}_{timestamp}.md"
    inbox_dir = Path(VAULT_PATH) / "99_Inbox"
    note_path = inbox_dir / filename

    created_at = _utc_now_iso()

    # Build YAML tags list
    if tags:
        yaml_tags = "tags:\n" + "".join(f"  - {t}\n" for t in tags)
    else:
        yaml_tags = "tags: []\n"

    note_content = (
        f"---\n"
        f"title: {topic}\n"
        f"created_at: {created_at}\n"
        f"{yaml_tags}"
        f"type: learning-note\n"
        f"status: new\n"
        f"---\n"
        f"\n"
        f"## Sujet\n"
        f"\n"
        f"{topic}\n"
        f"\n"
        f"## Notes\n"
        f"\n"
        f"{content}\n"
        f"\n"
        f"## Questions à approfondir\n"
        f"\n"
        f"- [ ] \n"
        f"\n"
        f"## Sources\n"
        f"\n"
        f"- \n"
    )

    logger.info(
        "create_learning_note: creating note=%s topic=%r tags=%d",
        note_path,
        topic,
        len(tags),
    )

    try:
        inbox_dir.mkdir(parents=True, exist_ok=True)
        note_path.write_text(note_content, encoding="utf-8")
    except OSError as exc:
        logger.error(
            "create_learning_note: failed to write note %s: %s", note_path, exc
        )
        return {"error": str(exc)}
    except Exception as exc:  # pragma: no cover
        logger.exception("create_learning_note: unexpected error")
        return {"error": str(exc)}

    return {
        "status": "created",
        "note_path": str(note_path),
        "topic": topic,
        "tag_count": len(tags),
    }
