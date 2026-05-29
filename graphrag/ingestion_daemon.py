"""Keep the live GraphRAG index aligned with the EXOCORTEX vault.

The daemon is intentionally model-free: it never calls a LLM API. It owns only
the knowledge substrate:

- apply Neo4j schema constraints/indexes;
- run a full vault ingestion at startup;
- poll Markdown changes and incrementally update Neo4j + Chroma;
- periodically reconcile the whole vault to repair missed events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import neo4j

from graphrag.ingestion import VAULT_PATH, VaultIngester


SCHEMA_PATH = Path(os.getenv("GRAPH_SCHEMA_PATH", "/app/graphrag/schema.cypher"))
POLL_INTERVAL_SECONDS = float(os.getenv("GRAPHRAG_POLL_INTERVAL_SECONDS", "15"))
FULL_REINGEST_INTERVAL_SECONDS = float(
    os.getenv("GRAPHRAG_FULL_REINGEST_INTERVAL_SECONDS", "21600")
)
STARTUP_RETRIES = int(os.getenv("GRAPHRAG_STARTUP_RETRIES", "40"))
STARTUP_RETRY_SECONDS = float(os.getenv("GRAPHRAG_STARTUP_RETRY_SECONDS", "3"))
IGNORED_DIRS = {".git", ".obsidian", ".trash", "node_modules", "__pycache__"}


class JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logger() -> logging.Logger:
    logger = logging.getLogger("openclaw.graphrag.ingestion_daemon")
    logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JSONFormatter())
        logger.addHandler(handler)
    return logger


logger = configure_logger()


def iter_markdown_files(vault_path: Path) -> list[Path]:
    if not vault_path.exists():
        return []
    files: list[Path] = []
    for path in vault_path.rglob("*.md"):
        if any(part in IGNORED_DIRS for part in path.parts):
            continue
        if path.is_file():
            files.append(path)
    return sorted(files)


def snapshot_manifest(vault_path: Path) -> dict[str, float]:
    manifest: dict[str, float] = {}
    for path in iter_markdown_files(vault_path):
        try:
            manifest[str(path.relative_to(vault_path))] = path.stat().st_mtime
        except OSError:
            continue
    return manifest


def split_cypher_statements(text: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        current.append(line)
        if stripped.endswith(";"):
            statement = "\n".join(current).strip().rstrip(";").strip()
            if statement:
                statements.append(statement)
            current = []
    if current:
        statement = "\n".join(current).strip().rstrip(";").strip()
        if statement:
            statements.append(statement)
    return statements


async def wait_for_ingester() -> VaultIngester:
    last_error: Exception | None = None
    for attempt in range(1, STARTUP_RETRIES + 1):
        try:
            ingester = VaultIngester()
            await ingester._neo4j_driver.verify_connectivity()
            # Touch Chroma collection. If Chroma is still booting, this raises.
            ingester._collection.count()
            logger.info("GraphRAG stores ready on attempt %d", attempt)
            return ingester
        except Exception as exc:
            last_error = exc
            logger.warning(
                "GraphRAG stores not ready yet (%d/%d): %s",
                attempt,
                STARTUP_RETRIES,
                exc,
            )
            await asyncio.sleep(STARTUP_RETRY_SECONDS)
    raise RuntimeError(f"GraphRAG stores unavailable: {last_error}")


async def apply_schema(ingester: VaultIngester) -> None:
    if not SCHEMA_PATH.exists():
        logger.warning("Schema file not found: %s", SCHEMA_PATH)
        return

    statements = split_cypher_statements(SCHEMA_PATH.read_text(encoding="utf-8"))
    if not statements:
        logger.warning("No schema statements found in %s", SCHEMA_PATH)
        return

    async with ingester._neo4j_driver.session(
        database="neo4j",
        default_access_mode=neo4j.WRITE_ACCESS,
    ) as session:
        for statement in statements:
            await session.run(statement)
    logger.info("Applied %d Neo4j schema statement(s)", len(statements))


async def ingest_full(ingester: VaultIngester) -> dict[str, int]:
    started = time.perf_counter()
    stats = await ingester.ingest_full()
    elapsed = round(time.perf_counter() - started, 2)
    logger.info("Full GraphRAG ingestion complete in %.2fs: %s", elapsed, stats)
    return stats


async def ingest_changed_files(
    ingester: VaultIngester,
    old_manifest: dict[str, float],
    new_manifest: dict[str, float],
) -> dict[str, int]:
    stats = {
        "created_or_modified": 0,
        "deleted": 0,
        "errors": 0,
    }

    old_paths = set(old_manifest)
    new_paths = set(new_manifest)

    for rel_path in sorted(new_paths):
        if old_manifest.get(rel_path) == new_manifest.get(rel_path):
            continue
        try:
            await ingester.ingest_file(Path(rel_path))
            stats["created_or_modified"] += 1
            logger.info("Incrementally ingested %s", rel_path)
        except Exception:
            stats["errors"] += 1
            logger.exception("Incremental ingestion failed for %s", rel_path)

    for rel_path in sorted(old_paths - new_paths):
        try:
            await ingester.delete_file(rel_path)
            stats["deleted"] += 1
            logger.info("Removed deleted note from GraphRAG index: %s", rel_path)
        except Exception:
            stats["errors"] += 1
            logger.exception("GraphRAG delete failed for %s", rel_path)

    return stats


async def run_daemon() -> None:
    vault_path = Path(VAULT_PATH)
    logger.info("GraphRAG ingestion daemon starting (vault=%s)", vault_path)

    ingester = await wait_for_ingester()
    try:
        await apply_schema(ingester)
        await ingest_full(ingester)
        manifest = snapshot_manifest(vault_path)
        last_full_ingest = time.monotonic()
        logger.info("Initial vault manifest contains %d Markdown file(s)", len(manifest))

        while True:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

            if time.monotonic() - last_full_ingest >= FULL_REINGEST_INTERVAL_SECONDS:
                await ingest_full(ingester)
                manifest = snapshot_manifest(vault_path)
                last_full_ingest = time.monotonic()
                continue

            new_manifest = snapshot_manifest(vault_path)
            if new_manifest == manifest:
                continue

            stats = await ingest_changed_files(ingester, manifest, new_manifest)
            manifest = new_manifest
            logger.info("GraphRAG incremental sync stats: %s", stats)
    finally:
        await ingester.close()


def main() -> int:
    asyncio.run(run_daemon())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
