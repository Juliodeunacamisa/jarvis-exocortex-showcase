"""
Memory tools for OpenClaw agent.

Provides persistent memory creation, learning logging, and recall operations
on the Obsidian vault's 99_Inbox directory.  Recall uses GraphRAG hybrid
search when available and falls back to naive text search otherwise.

Allowed imports: os, pathlib, datetime, logging, re, urllib.parse
"""

from __future__ import annotations

import os
import re
import logging
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

VAULT_PATH = os.environ.get("VAULT_PATH", "/vault")
GRAPHRAG_NEO4J_URL = os.environ.get("GRAPHRAG_NEO4J_URL", "bolt://localhost:7687")
GRAPHRAG_CHROMA_URL = os.environ.get("GRAPHRAG_CHROMA_URL", "http://localhost:8000")

try:
    from graphrag.search import GraphRAGSearch as _GraphRAGSearch
    _GRAPHRAG_AVAILABLE = True
except Exception:
    _GRAPHRAG_AVAILABLE = False
    _GraphRAGSearch = None  # type: ignore[assignment,misc]


# ---------------------------------------------------------------------------
# Internal helper
# ---------------------------------------------------------------------------

async def _simple_recall(query: str, limit: int) -> list[dict]:
    """Fallback: naive text search in 99_Inbox when GraphRAG unavailable."""
    inbox = Path(VAULT_PATH) / "99_Inbox"
    if not inbox.exists():
        return []

    results = []
    query_lower = query.lower()
    for md_file in inbox.glob("_agent_*.md"):
        try:
            text = md_file.read_text(encoding="utf-8")
            if query_lower in text.lower():
                snippet = text[:300].strip()
                results.append({
                    "path": str(md_file),
                    "title": md_file.stem,
                    "snippet": snippet,
                    "score": 0.5,
                })
        except Exception:
            continue
    return results[:limit]


# ---------------------------------------------------------------------------
# Public tool functions
# ---------------------------------------------------------------------------

async def memory_note(
    content: str,
    category: str = "general",
    tags: list[str] | None = None,
) -> dict:
    """Save a quick memory/note for later recall.

    Args:
        content: The memory content to store.
        category: Category label for the memory (default 'general').
        tags: Optional list of tag strings.

    Returns:
        Dict with keys: status, memory_path, category, char_count.
        On error: {'error': str}.
    """
    try:
        if tags is None:
            tags = []

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        created_at = datetime.now(timezone.utc).isoformat()

        filename = f"_agent_memory_{timestamp}.md"
        inbox = Path(VAULT_PATH) / "99_Inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        memory_path = inbox / filename

        tags_yaml = "[" + ", ".join(f'"{t}"' for t in tags) + "]" if tags else "[]"
        frontmatter = (
            "---\n"
            f"created_at: {created_at}\n"
            f"category: {category}\n"
            f"tags: {tags_yaml}\n"
            "type: memory\n"
            "status: new\n"
            "---\n\n"
        )

        full_content = frontmatter + content
        memory_path.write_text(full_content, encoding="utf-8")

        logger.info("memory_note saved: %s (%d chars)", str(memory_path), len(content))
        return {
            "status": "saved",
            "memory_path": str(memory_path),
            "category": category,
            "char_count": len(content),
        }
    except Exception as exc:
        logger.error("memory_note error: %s", exc)
        return {"error": str(exc)}


async def learning_log(
    topic: str,
    insight: str,
    source: str = "",
    confidence: str = "medium",
) -> dict:
    """Log something the Operator (or the agent) learned.

    Args:
        topic: Subject or area of the learning.
        insight: The insight or lesson learned.
        source: Origin of the learning (URL, book, conversation, etc.).
        confidence: Confidence level: 'low', 'medium', or 'high'.

    Returns:
        Dict with keys: status, log_path, topic, confidence.
        On error: {'error': str}.
    """
    try:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        created_at = datetime.now(timezone.utc).isoformat()

        filename = f"_agent_learning_{timestamp}.md"
        inbox = Path(VAULT_PATH) / "99_Inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        log_path = inbox / filename

        source_display = source if source else "Non spécifié"

        frontmatter = (
            "---\n"
            f"created_at: {created_at}\n"
            f"topic: {topic}\n"
            f"confidence: {confidence}\n"
            f"source: {source_display}\n"
            "type: learning-log\n"
            "---\n\n"
        )

        body = (
            f"## Insight\n\n"
            f"{insight}\n\n"
            f"## Source\n\n"
            f"{source_display}\n\n"
            f"## À retenir\n\n"
            f"- \n"
        )

        full_content = frontmatter + body
        log_path.write_text(full_content, encoding="utf-8")

        logger.info("learning_log saved: %s (topic=%s)", str(log_path), topic)
        return {
            "status": "logged",
            "log_path": str(log_path),
            "topic": topic,
            "confidence": confidence,
        }
    except Exception as exc:
        logger.error("learning_log error: %s", exc)
        return {"error": str(exc)}


async def recall(query: str, limit: int = 5) -> dict:
    """Search memories and learnings in the vault using GraphRAG.

    Uses GraphRAG hybrid search (semantic + graph) when available.  Falls back
    to naive text search in 99_Inbox when GraphRAG services are unreachable.
    Results are filtered to files under 99_Inbox/ (agent-created memories).

    Args:
        query: Natural language or keyword search query.
        limit: Maximum number of results to return (default 5).

    Returns:
        Dict with keys: query, results (list of {path, title, snippet, score}),
        result_count.
        On error: {'error': str, 'query': query}.
    """
    try:
        raw_results: list[dict] = []

        try:
            if not _GRAPHRAG_AVAILABLE or _GraphRAGSearch is None:
                raise ImportError("GraphRAG not available")

            # GraphRAGSearch reads config from env vars (NEO4J_URI, CHROMA_HOST, etc.)
            search_engine = _GraphRAGSearch()
            try:
                results = await search_engine.search(query, max_results=limit)
            finally:
                await search_engine.close()

            for r in results:
                path_str = r.path if hasattr(r, "path") else str(r.get("path", ""))
                title = r.title if hasattr(r, "title") else str(r.get("title", ""))
                snippet = r.snippet if hasattr(r, "snippet") else str(r.get("snippet", ""))
                score = r.score if hasattr(r, "score") else float(r.get("score", 0.0))
                raw_results.append({
                    "path": path_str,
                    "title": title,
                    "snippet": snippet,
                    "score": score,
                })

        except Exception as graphrag_exc:
            logger.warning(
                "GraphRAG unavailable for recall, falling back to simple search: %s",
                graphrag_exc,
            )
            raw_results = await _simple_recall(query, limit)

        filtered = [
            r for r in raw_results
            if "99_Inbox" in r.get("path", "")
        ][:limit]

        logger.info(
            "recall query=%r total=%d filtered=%d",
            query,
            len(raw_results),
            len(filtered),
        )
        return {
            "query": query,
            "results": filtered,
            "result_count": len(filtered),
        }
    except Exception as exc:
        logger.error("recall error: %s", exc)
        return {"error": str(exc), "query": query}


async def summarize_recent_memories(days: int = 7) -> dict:
    """List recent memory and learning notes created in the last N days.

    Scans 99_Inbox/ for files matching _agent_memory_*.md or
    _agent_learning_*.md, filters by modification time, and returns a
    snippet (first 200 chars of body, skipping YAML frontmatter) for each.

    Args:
        days: Number of days to look back (default 7).

    Returns:
        Dict with keys: days, total_found, memories (list of
        {path, filename, snippet, mtime_iso}).
        On error: {'error': str}.
    """
    try:
        inbox = Path(VAULT_PATH) / "99_Inbox"
        if not inbox.exists():
            return {"days": days, "total_found": 0, "memories": []}

        cutoff = datetime.now(timezone.utc).timestamp() - days * 86400

        pattern = re.compile(r"^_agent_(memory|learning)_.*\.md$")
        candidates = [
            f for f in inbox.iterdir()
            if f.is_file() and pattern.match(f.name)
        ]

        recent = [f for f in candidates if f.stat().st_mtime >= cutoff]
        recent.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        recent = recent[:20]

        memories = []
        for f in recent:
            try:
                text = f.read_text(encoding="utf-8")
                lines = text.splitlines()

                body_lines: list[str] = []
                in_frontmatter = False
                frontmatter_closed = False
                for i, line in enumerate(lines):
                    if i == 0 and line.strip() == "---":
                        in_frontmatter = True
                        continue
                    if in_frontmatter and line.strip() == "---":
                        frontmatter_closed = True
                        in_frontmatter = False
                        continue
                    if not in_frontmatter and frontmatter_closed:
                        body_lines.append(line)

                body_text = "\n".join(body_lines).strip()
                snippet = body_text[:200]

                mtime_iso = datetime.fromtimestamp(
                    f.stat().st_mtime, tz=timezone.utc
                ).isoformat()

                memories.append({
                    "path": str(f),
                    "filename": f.name,
                    "snippet": snippet,
                    "mtime_iso": mtime_iso,
                })
            except Exception as file_exc:
                logger.warning("summarize_recent_memories: skipping %s: %s", f.name, file_exc)
                continue

        logger.info(
            "summarize_recent_memories days=%d found=%d",
            days,
            len(memories),
        )
        return {
            "days": days,
            "total_found": len(memories),
            "memories": memories,
        }
    except Exception as exc:
        logger.error("summarize_recent_memories error: %s", exc)
        return {"error": str(exc)}
