"""
Vault interaction tools for OpenClaw agent.

Provides ring-aware read/write/search/list operations on the Obsidian vault.
All operations are logged. Path traversal is blocked. Write access is
restricted by ring level (path prefix).

Search uses GraphRAG (hybrid semantic + graph) when available and falls back
to regex-based substring search otherwise.

Allowed imports: os.path, pathlib, glob, datetime, yaml, json, re, logging
"""

MODULE_HASH = "PLACEHOLDER_SHA256_REPLACE_BEFORE_DEPLOY"

import os
import re
import json
import logging
import glob as glob_mod
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("openclaw.skills.vault_tools")

VAULT_PATH = os.environ.get("VAULT_PATH", "/vault")

# Ring prefixes used for simplified permission checks.
# Ring 1 (read-heavy, append-only): 00-09
# Ring 2 (working areas):           10-39
# Ring 3 (inbox / scratch):         40-99
RING1_PREFIXES = tuple(f"{i:02d}_" for i in range(0, 10))
RING2_PREFIXES = tuple(f"{i:02d}_" for i in range(10, 40))
RING3_PREFIXES = tuple(f"{i:02d}_" for i in range(40, 100))


def _resolve(path: str) -> Path:
    """Resolve a vault-relative path to an absolute Path, blocking traversal."""
    if ".." in path:
        raise ValueError("Directory traversal ('..') is not allowed in vault paths.")
    resolved = Path(VAULT_PATH) / path.lstrip("/")
    # Double-check the resolved path is still under VAULT_PATH
    if not str(resolved.resolve()).startswith(str(Path(VAULT_PATH).resolve())):
        raise ValueError("Resolved path escapes the vault root.")
    return resolved


def _ring_of(path: str) -> int:
    """Return the ring number (1, 2, 3) for a vault-relative path, or 0 if unknown."""
    first_segment = path.lstrip("/").split("/")[0]
    if first_segment.startswith(RING1_PREFIXES):
        return 1
    if first_segment.startswith(RING2_PREFIXES):
        return 2
    if first_segment.startswith(RING3_PREFIXES):
        return 3
    return 0


def _log_operation(op: str, path: str, **extra: Any) -> None:
    """Emit a structured log entry for every vault operation."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "operation": op,
        "path": path,
        **extra,
    }
    logger.info(json.dumps(entry))


# ---------------------------------------------------------------------------
# Regex-based fallback search (original implementation)
# ---------------------------------------------------------------------------

def _regex_search(query: str, max_results: int = 20, directory: str | None = None) -> list[dict[str, Any]]:
    """Substring search across vault files.

    This is the legacy search method.  It is used as a fallback when GraphRAG
    is unavailable (service down, first boot, etc.).

    Args:
        query: Case-insensitive substring to find.
        max_results: Maximum number of results to return.
        directory: Optional vault-relative directory to limit the search.

    Returns:
        List of dicts with keys: ``path``, ``snippet``, ``line_number``, ``ring``.
    """
    if not query:
        return []
    base = _resolve(directory) if directory else Path(VAULT_PATH)
    if not base.is_dir():
        raise FileNotFoundError(f"Search directory not found: {directory}")

    results: list[dict[str, Any]] = []
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    for filepath in sorted(base.rglob("*")):
        if not filepath.is_file() or filepath.suffix not in (".md", ".txt", ".yaml", ".yml", ".json"):
            continue
        try:
            lines = filepath.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, PermissionError):
            continue
        for lineno, line in enumerate(lines, start=1):
            if pattern.search(line):
                rel = str(filepath.relative_to(Path(VAULT_PATH)))
                snippet = line.strip()[:120]
                results.append({
                    "path": rel,
                    "snippet": snippet,
                    "line_number": lineno,
                    "ring": _ring_of(rel),
                })
                if len(results) >= max_results:
                    _log_operation("search_regex", directory or "/", query=query, hits=len(results))
                    return results
    _log_operation("search_regex", directory or "/", query=query, hits=len(results))
    return results


# ---------------------------------------------------------------------------
# Public tool functions
# ---------------------------------------------------------------------------

def vault_read(path: str) -> str:
    """Read a file from the vault.

    Args:
        path: Vault-relative path (e.g. '00_System/config.md').

    Returns:
        The full text content of the file.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If the path is invalid.
    """
    resolved = _resolve(path)
    if not resolved.is_file():
        raise FileNotFoundError(f"Vault file not found: {path}")
    content = resolved.read_text(encoding="utf-8")
    _log_operation("read", path, size=len(content))
    return content


def vault_write(path: str, content: str) -> str:
    """Write content to a vault file (Ring 2 or 3 only).

    Overwrites any existing content. Creates parent directories as needed.

    Args:
        path: Vault-relative path.
        content: Text content to write.

    Returns:
        Confirmation message.

    Raises:
        PermissionError: If the path is not in Ring 2 or 3.
        ValueError: If the path is invalid.
    """
    ring = _ring_of(path)
    if ring not in (2, 3):
        raise PermissionError(
            f"vault_write only allowed in Ring 2 or 3. Path '{path}' is in Ring {ring}."
        )
    resolved = _resolve(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(content, encoding="utf-8")
    _log_operation("write", path, size=len(content), ring=ring)
    return f"Written {len(content)} bytes to {path}"


def vault_append(path: str, content: str) -> str:
    """Append content to an existing vault file (Ring 1, 2, or 3).

    A separator line with a timestamp is inserted before the appended block.

    Args:
        path: Vault-relative path to an existing file.
        content: Text to append.

    Returns:
        Confirmation message.

    Raises:
        FileNotFoundError: If the file does not exist.
        PermissionError: If the path is not in Ring 1-3.
        ValueError: If the path is invalid.
    """
    ring = _ring_of(path)
    if ring not in (1, 2, 3):
        raise PermissionError(
            f"vault_append only allowed in Ring 1-3. Path '{path}' is in Ring {ring}."
        )
    resolved = _resolve(path)
    if not resolved.is_file():
        raise FileNotFoundError(f"Cannot append: file not found at {path}")
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    separator = f"\n\n---\n<!-- appended by agent at {timestamp} -->\n\n"
    with resolved.open("a", encoding="utf-8") as fh:
        fh.write(separator + content)
    _log_operation("append", path, appended_size=len(content), ring=ring)
    return f"Appended {len(content)} bytes to {path}"


async def vault_search(
    query: str,
    max_results: int = 10,
    use_graph: bool = True,
    directory: str | None = None,
) -> list[dict[str, Any]]:
    """Search the vault using GraphRAG hybrid search.

    Combines semantic similarity (Chroma vector store) with graph traversal
    (Neo4j knowledge graph) for rich, context-aware results.  Falls back to
    regex-based substring search if GraphRAG services are unreachable.

    Args:
        query: Natural language or keyword search query.
        max_results: Maximum number of results to return (default 10).
        use_graph: Set to ``False`` to skip graph expansion and use semantic
            search only.  Set to ``True`` (default) for full hybrid search.
        directory: Optional vault-relative directory scope (only used in
            fallback regex mode).

    Returns:
        List of result dicts, each containing:
        - ``path``: Vault-relative file path.
        - ``title``: Note title (filename stem).
        - ``score``: Combined relevance score (0-1).
        - ``snippet``: Relevant text excerpt.
        - ``source``: ``"semantic"``, ``"graph"``, or ``"hybrid"``.
        - ``ring``: Access ring (1-3).
        - ``related``: List of related note paths (from graph expansion).
    """
    if not query:
        return []

    try:
        from graphrag.search import GraphRAGSearch

        searcher = GraphRAGSearch()
        try:
            results = await searcher.search(
                query,
                max_results=max_results,
                expand_graph=use_graph,
            )
            _log_operation(
                "search_graphrag",
                directory or "/",
                query=query,
                hits=len(results),
                mode="hybrid" if use_graph else "semantic",
            )
            return [
                {
                    "path": r.path,
                    "title": r.title,
                    "score": r.score,
                    "snippet": r.snippet,
                    "source": r.source,
                    "ring": r.ring,
                    "type": r.note_type,
                    "status": r.status,
                    "related": r.related_notes,
                }
                for r in results
            ]
        finally:
            await searcher.close()

    except Exception as exc:
        logger.warning("GraphRAG unavailable, falling back to regex search: %s", exc)
        return _regex_search(query, max_results=max_results, directory=directory)


def vault_search_sync(
    query: str,
    max_results: int = 20,
    directory: str | None = None,
) -> list[dict[str, Any]]:
    """Synchronous search — always uses regex fallback.

    Provided for contexts where ``async`` is not available (e.g. direct REPL
    usage).  Prefer :func:`vault_search` in production.

    Args:
        query: Case-insensitive substring to find.
        max_results: Maximum number of results to return.
        directory: Optional vault-relative directory to limit the search.

    Returns:
        List of result dicts (same format as :func:`_regex_search`).
    """
    return _regex_search(query, max_results=max_results, directory=directory)


def vault_list(directory: str) -> list[str]:
    """List files in a vault directory.

    Args:
        directory: Vault-relative directory path.

    Returns:
        Sorted list of filenames (not full paths).
    """
    resolved = _resolve(directory)
    if not resolved.is_dir():
        raise FileNotFoundError(f"Directory not found: {directory}")
    entries = sorted(entry.name for entry in resolved.iterdir() if entry.is_file())
    _log_operation("list", directory, count=len(entries))
    return entries


def vault_create(path: str, content: str) -> str:
    """Create a new file in the vault.

    If the path does not already start with '99_Inbox/_agent_', it is forced
    into that prefix to keep agent-created content in Ring 3.

    YAML frontmatter is prepended with creation timestamp and agent attribution.

    Args:
        path: Desired vault-relative path (may be adjusted).
        content: Body text for the new file.

    Returns:
        Confirmation message with the final path used.

    Raises:
        FileExistsError: If the file already exists.
        ValueError: If the path is invalid.
    """
    clean = path.lstrip("/")
    if not clean.startswith("99_Inbox/_agent_"):
        filename = Path(clean).name
        clean = f"99_Inbox/_agent_{filename}"

    resolved = _resolve(clean)
    if resolved.exists():
        raise FileExistsError(f"File already exists at {clean}")

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    frontmatter = (
        "---\n"
        f"created: {timestamp}\n"
        "author: openclaw-agent\n"
        "---\n\n"
    )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(frontmatter + content, encoding="utf-8")
    _log_operation("create", clean, size=len(content))
    return f"Created {clean} ({len(content)} bytes + frontmatter)"
