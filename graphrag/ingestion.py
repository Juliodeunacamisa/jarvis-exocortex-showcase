"""
GraphRAG ingestion pipeline.

Transforms an Obsidian vault into a queryable knowledge graph (Neo4j) paired
with a vector store (Chroma).  Designed for idempotent full and incremental
ingestion so it can be run repeatedly without duplicating data.

Usage::

    ingester = VaultIngester()
    stats = await ingester.ingest_full()
    print(stats)
    await ingester.close()
"""

from __future__ import annotations

import os
import re
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

import yaml
import neo4j
import chromadb

from graphrag.embeddings import embed_texts
from graphrag.entity_extractor import EntityExtractor, ExtractedEntities

logger = logging.getLogger("openclaw.graphrag.ingestion")

# ── Configuration from environment ───────────────────────────────────────────

VAULT_PATH = Path(os.getenv("VAULT_PATH", "/opt/vault"))
# Support both GRAPHRAG_* (docker-compose) and direct env var names (dev)
NEO4J_URI = os.getenv("GRAPHRAG_NEO4J_URL") or os.getenv("NEO4J_URI", "bolt://neo4j:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("GRAPHRAG_NEO4J_PASSWORD") or os.getenv("NEO4J_PASSWORD", "changeme")

_chroma_url = os.getenv("GRAPHRAG_CHROMA_URL", "")
if _chroma_url:
    from urllib.parse import urlparse as _urlparse
    _parsed = _urlparse(_chroma_url)
    CHROMA_HOST = _parsed.hostname or "chroma"
    CHROMA_PORT = _parsed.port or 8000
else:
    CHROMA_HOST = os.getenv("CHROMA_HOST", "chroma")
    CHROMA_PORT = int(os.getenv("CHROMA_PORT", "8000"))

CHROMA_COLLECTION = os.getenv("CHROMA_COLLECTION", "vault_paragraphs")

# ── Frontmatter / wikilink parsing ───────────────────────────────────────────

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
_TASK_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$", re.MULTILINE)

# Minimum paragraph length to embed (skip tiny fragments).
_MIN_PARAGRAPH_LEN = 40
_IGNORED_DIRS = {
    ".git",
    ".obsidian",
    ".trash",
    "node_modules",
    "__pycache__",
}

# ── Ring determination (mirrors skills/vault_tools.py) ───────────────────────

_RING1_PREFIXES = tuple(f"{i:02d}_" for i in range(0, 10))
_RING2_PREFIXES = tuple(f"{i:02d}_" for i in range(10, 40))
_RING3_PREFIXES = tuple(f"{i:02d}_" for i in range(40, 100))


def _ring_of(path: str) -> int:
    """Return ring number (1, 2, 3) for a vault-relative path, 0 if unknown."""
    first_segment = path.lstrip("/").split("/")[0]
    if first_segment.startswith(_RING1_PREFIXES):
        return 1
    if first_segment.startswith(_RING2_PREFIXES):
        return 2
    if first_segment.startswith(_RING3_PREFIXES):
        return 3
    return 0


def _iter_markdown_files(vault_path: Path) -> list[Path]:
    """Return Markdown files worth indexing from the vault."""
    files: list[Path] = []
    for filepath in vault_path.rglob("*.md"):
        if any(part in _IGNORED_DIRS for part in filepath.relative_to(vault_path).parts):
            continue
        if filepath.is_file():
            files.append(filepath)
    return sorted(files)


# ── Data container ───────────────────────────────────────────────────────────


@dataclass
class ParsedNote:
    """Structured representation of a single Markdown note."""

    path: str                             # Relative path from vault root
    title: str                            # Filename without .md extension
    frontmatter: dict[str, Any]           # Parsed YAML frontmatter
    content: str                          # Body text (frontmatter stripped)
    wikilinks: list[str]                  # Extracted [[link]] targets
    tags: list[str]                       # From frontmatter ``tags`` field
    note_type: str                        # From frontmatter ``type`` field
    status: str                           # From frontmatter ``status`` field
    ring: int                             # Inferred ring (1-3)
    paragraphs: list[str]                 # Content split for embedding
    entities: ExtractedEntities | None = None  # Filled after NER pass


# ── Ingestion engine ─────────────────────────────────────────────────────────


class VaultIngester:
    """Ingest an Obsidian vault into Neo4j (graph) and Chroma (embeddings).

    Both datastores are treated as append-friendly: nodes and documents are
    upserted (MERGE in Cypher, upsert in Chroma) so running the pipeline
    multiple times is safe.
    """

    def __init__(self) -> None:
        """Initialise Neo4j async driver and Chroma HTTP client."""
        self._neo4j_driver: neo4j.AsyncDriver = neo4j.AsyncGraphDatabase.driver(
            NEO4J_URI,
            auth=(NEO4J_USER, NEO4J_PASSWORD),
        )
        self._chroma_client: chromadb.HttpClient = chromadb.HttpClient(
            host=CHROMA_HOST,
            port=CHROMA_PORT,
        )
        # get_or_create_collection is idempotent.
        self._collection: chromadb.Collection = (
            self._chroma_client.get_or_create_collection(
                name=CHROMA_COLLECTION,
                metadata={"hnsw:space": "cosine"},
                embedding_function=None,
            )
        )
        self._entity_extractor = EntityExtractor()

    # ── Public API ───────────────────────────────────────────────────────────

    async def ingest_full(self) -> dict[str, int]:
        """Full vault ingestion -- process every ``.md`` file.

        Returns:
            A stats dict: ``{notes_processed, nodes_created,
            relationships_created, embeddings_created, errors}``.
        """
        stats = {
            "notes_processed": 0,
            "nodes_created": 0,
            "relationships_created": 0,
            "embeddings_created": 0,
            "errors": 0,
        }

        md_files = _iter_markdown_files(VAULT_PATH)
        logger.info("Starting full ingestion: %d .md files found", len(md_files))

        for filepath in md_files:
            try:
                file_stats = await self._ingest_single_file(filepath)
                stats["notes_processed"] += 1
                stats["nodes_created"] += file_stats.get("nodes", 0)
                stats["relationships_created"] += file_stats.get("rels", 0)
                stats["embeddings_created"] += file_stats.get("embeddings", 0)
            except OSError as exc:
                stats["errors"] += 1
                logger.warning(
                    "Failed to read %s -- skipping (%s: %s)",
                    filepath,
                    type(exc).__name__,
                    exc,
                )
            except Exception:
                stats["errors"] += 1
                logger.exception("Failed to ingest %s -- skipping", filepath)

        logger.info("Full ingestion complete: %s", stats)
        return stats

    async def ingest_file(self, filepath: Path) -> dict[str, int]:
        """Ingest (or re-ingest) a single file.

        Suitable for incremental updates triggered by a file-watcher.

        Args:
            filepath: Absolute or vault-relative path to an ``.md`` file.

        Returns:
            Per-file stats dict.
        """
        if not filepath.is_absolute():
            filepath = VAULT_PATH / filepath
        if not filepath.exists():
            logger.warning("File does not exist, skipping: %s", filepath)
            return {"notes": 0, "nodes": 0, "rels": 0, "embeddings": 0}

        return await self._ingest_single_file(filepath)

    async def close(self) -> None:
        """Release Neo4j driver resources."""
        await self._neo4j_driver.close()

    async def delete_file(self, rel_path: str) -> dict[str, int]:
        """Remove a deleted vault note from Neo4j and Chroma.

        Args:
            rel_path: Vault-relative Markdown path.

        Returns:
            Best-effort deletion stats.
        """
        stats = {"nodes": 0, "embeddings": 0}

        try:
            async with self._neo4j_driver.session(
                database="neo4j",
                default_access_mode=neo4j.WRITE_ACCESS,
            ) as session:
                await session.run(
                    """
                    MATCH (n:Note {path: $path})
                    DETACH DELETE n
                    """,
                    path=rel_path,
                )
                stats["nodes"] = 1
        except Exception:
            logger.exception("Neo4j delete failed for %s", rel_path)

        try:
            self._collection.delete(where={"path": rel_path})
            stats["embeddings"] = 1
        except Exception:
            logger.exception("Chroma delete failed for %s", rel_path)

        return stats

    # ── Internal pipeline ────────────────────────────────────────────────────

    async def _ingest_single_file(self, filepath: Path) -> dict[str, int]:
        """Parse, extract entities, upsert to Neo4j, and embed to Chroma."""
        note = self._parse_note(filepath)
        note.entities = self._entity_extractor.extract(
            note.content, tags=note.tags, wikilinks=note.wikilinks
        )

        neo4j_stats = await self._upsert_note_to_neo4j(note)
        embed_count = await self._embed_to_chroma(note)

        return {
            "nodes": neo4j_stats.get("nodes", 0),
            "rels": neo4j_stats.get("rels", 0),
            "embeddings": embed_count,
        }

    # ── Parsing ──────────────────────────────────────────────────────────────

    def _parse_note(self, filepath: Path) -> ParsedNote:
        """Parse a single ``.md`` file into a :class:`ParsedNote`.

        1. Extract YAML frontmatter (between ``---`` markers).
        2. Extract ``[[wikilinks]]`` from the body.
        3. Split body into paragraphs for embedding.
        4. Pull metadata fields (tags, type, status) from frontmatter.
        """
        raw = filepath.read_text(encoding="utf-8", errors="replace")
        rel_path = str(filepath.relative_to(VAULT_PATH))

        # -- Frontmatter ---
        frontmatter: dict[str, Any] = {}
        body = raw
        fm_match = _FRONTMATTER_RE.match(raw)
        if fm_match:
            try:
                frontmatter = yaml.safe_load(fm_match.group(1)) or {}
            except yaml.YAMLError:
                logger.warning("Bad YAML frontmatter in %s", rel_path)
                frontmatter = {}
            body = raw[fm_match.end():]

        # -- Wikilinks ---
        wikilinks = _WIKILINK_RE.findall(body)

        # -- Tags ---
        raw_tags = frontmatter.get("tags", [])
        if isinstance(raw_tags, str):
            raw_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        tags: list[str] = [str(t).lower().strip() for t in (raw_tags or [])]

        # -- Paragraphs for embedding ---
        paragraphs = self._split_paragraphs(body)

        # -- Ring ---
        ring = _ring_of(rel_path)

        return ParsedNote(
            path=rel_path,
            title=filepath.stem,
            frontmatter=frontmatter,
            content=body,
            wikilinks=wikilinks,
            tags=tags,
            note_type=str(frontmatter.get("type", "")).lower(),
            status=str(frontmatter.get("status", "")).lower(),
            ring=ring,
            paragraphs=paragraphs,
        )

    @staticmethod
    def _split_paragraphs(text: str) -> list[str]:
        """Split Markdown body into non-trivial paragraphs."""
        raw_blocks = re.split(r"\n{2,}", text)
        paragraphs: list[str] = []
        for block in raw_blocks:
            cleaned = block.strip()
            if len(cleaned) >= _MIN_PARAGRAPH_LEN:
                paragraphs.append(cleaned)
        return paragraphs

    # ── Neo4j upsert ─────────────────────────────────────────────────────────

    async def _upsert_note_to_neo4j(self, note: ParsedNote) -> dict[str, int]:
        """Create or update the note node and its relationships in Neo4j.

        Uses ``MERGE`` on ``note.path`` (unique constraint) for idempotency.

        Returns:
            Counts: ``{"nodes": N, "rels": N}``.
        """
        node_count = 0
        rel_count = 0

        async with self._neo4j_driver.session(
            database="neo4j",
            default_access_mode=neo4j.WRITE_ACCESS,
        ) as session:

            # 1. Upsert the :Note node ----------------------------------------
            await session.run(
                """
                MERGE (n:Note {path: $path})
                SET n.title      = $title,
                    n.type       = $type,
                    n.status     = $status,
                    n.ring       = $ring,
                    n.last_update = $last_update,
                    n.id         = $id
                """,
                path=note.path,
                title=note.title,
                type=note.note_type,
                status=note.status,
                ring=note.ring,
                last_update=str(note.frontmatter.get("last_update", "")),
                id=str(note.frontmatter.get("id", note.path)),
            )
            node_count += 1

            # Clear outgoing derived relationships before rebuilding them.
            # Without this, edited frontmatter/wikilinks/entities leave stale
            # graph edges behind and JARVIS slowly develops false memories.
            await session.run(
                """
                MATCH (n:Note {path: $path})-[:CONTAINS_TASK]->(t:Task)
                DETACH DELETE t
                """,
                path=note.path,
            )
            await session.run(
                """
                MATCH (n:Note {path: $path})-[:REPORTS_RUN]->(r:AgentRun)
                DETACH DELETE r
                """,
                path=note.path,
            )
            await session.run(
                """
                MATCH (n:Note {path: $path})-[r:TAGGED_WITH|LINKS_TO|PART_OF|MENTIONS|DESCRIBES_MISSION]->()
                DELETE r
                """,
                path=note.path,
            )

            # 2. :TAGGED_WITH relationships ------------------------------------
            for tag in note.tags:
                await session.run(
                    """
                    MERGE (t:Tag {name: $tag})
                    WITH t
                    MATCH (n:Note {path: $path})
                    MERGE (n)-[:TAGGED_WITH]->(t)
                    """,
                    tag=tag,
                    path=note.path,
                )
                node_count += 1
                rel_count += 1

            # 3. :LINKS_TO relationships (wikilinks) --------------------------
            for link_target in note.wikilinks:
                # Try to resolve the wikilink to an existing note path.
                # Wikilinks in Obsidian are typically just the title (stem).
                await session.run(
                    """
                    MATCH (src:Note {path: $src_path})
                    MERGE (tgt:Note {title: $link_title})
                    ON CREATE SET tgt.path = $link_title
                    MERGE (src)-[:LINKS_TO]->(tgt)
                    """,
                    src_path=note.path,
                    link_title=link_target.strip(),
                )
                rel_count += 1

            # 4. :PART_OF relationship (project membership) -------------------
            project_name = self._infer_project(note.path)
            if project_name:
                await session.run(
                    """
                    MERGE (p:Project {name: $project})
                    WITH p
                    MATCH (n:Note {path: $path})
                    MERGE (n)-[:PART_OF]->(p)
                    """,
                    project=project_name,
                    path=note.path,
                )
                node_count += 1
                rel_count += 1

            # 5. Entity-based relationships ------------------------------------
            if note.entities:
                # Technologies
                for tech in note.entities.technologies:
                    await session.run(
                        """
                        MERGE (t:Technology {name: $tech})
                        WITH t
                        MATCH (n:Note {path: $path})
                        MERGE (n)-[:MENTIONS]->(t)
                        """,
                        tech=tech,
                        path=note.path,
                    )
                    node_count += 1
                    rel_count += 1

                    # If inside a project, the project USES this technology.
                    if project_name:
                        await session.run(
                            """
                            MATCH (p:Project {name: $project})
                            MERGE (t:Technology {name: $tech})
                            MERGE (p)-[:USES]->(t)
                            """,
                            project=project_name,
                            tech=tech,
                        )
                        rel_count += 1

                # People
                for person in note.entities.people:
                    await session.run(
                        """
                        MERGE (p:Person {name: $person})
                        WITH p
                        MATCH (n:Note {path: $path})
                        MERGE (n)-[:MENTIONS]->(p)
                        """,
                        person=person,
                        path=note.path,
                    )
                    node_count += 1
                    rel_count += 1

                # Concepts
                for concept in note.entities.concepts:
                    await session.run(
                        """
                        MERGE (c:Concept {name: $concept})
                        WITH c
                        MATCH (n:Note {path: $path})
                        MERGE (n)-[:MENTIONS]->(c)
                        """,
                        concept=concept,
                        path=note.path,
                    )
                    node_count += 1
                    rel_count += 1

            # 6. Operational memory: markdown checklist tasks ------------------
            for task in self._extract_tasks(note.content):
                task_id = f"{note.path}::task{task['index']}"
                await session.run(
                    """
                    MERGE (t:Task {id: $id})
                    SET t.text = $text,
                        t.done = $done,
                        t.line = $line,
                        t.path = $path
                    WITH t
                    MATCH (n:Note {path: $path})
                    MERGE (n)-[:CONTAINS_TASK]->(t)
                    """,
                    id=task_id,
                    text=task["text"],
                    done=task["done"],
                    line=task["line"],
                    path=note.path,
                )
                node_count += 1
                rel_count += 1

            # 7. AgentOps contracts: missions and handoffs ----------------------
            agentops_stats = await self._upsert_agentops_metadata(session, note)
            node_count += agentops_stats["nodes"]
            rel_count += agentops_stats["rels"]

        return {"nodes": node_count, "rels": rel_count}

    @staticmethod
    def _extract_tasks(content: str) -> list[dict[str, Any]]:
        """Extract Markdown checklist items into graph-friendly task records."""
        tasks: list[dict[str, Any]] = []
        for index, match in enumerate(_TASK_RE.finditer(content), start=1):
            line = content.count("\n", 0, match.start()) + 1
            marker = match.group(1)
            text = match.group(2).strip()
            if not text:
                continue
            tasks.append({
                "index": index,
                "text": text[:500],
                "done": marker.lower() == "x",
                "line": line,
            })
        return tasks

    async def _upsert_agentops_metadata(
        self,
        session: neo4j.AsyncSession,
        note: ParsedNote,
    ) -> dict[str, int]:
        """Promote AgentOps mission/handoff frontmatter into graph nodes."""
        mission_id = str(note.frontmatter.get("mission_id", "") or "").strip()
        if not mission_id:
            return {"nodes": 0, "rels": 0}

        node_count = 0
        rel_count = 0
        agent = str(note.frontmatter.get("agent", "") or "").strip()

        await session.run(
            """
            MERGE (m:AgentMission {id: $mission_id})
            SET m.status = $status,
                m.created_by = $created_by,
                m.recommended_agent = $recommended_agent,
                m.risk = $risk,
                m.budget_policy = $budget_policy,
                m.path = CASE
                    WHEN $is_mission_note THEN $path
                    ELSE coalesce(m.path, $path)
                END
            """,
            mission_id=mission_id,
            status=str(note.frontmatter.get("status", "") or ""),
            created_by=str(note.frontmatter.get("created_by", "") or ""),
            recommended_agent=str(note.frontmatter.get("recommended_agent", "") or ""),
            risk=str(note.frontmatter.get("risk", "") or ""),
            budget_policy=str(note.frontmatter.get("budget_policy", "") or ""),
            path=note.path,
            is_mission_note=not bool(agent),
        )
        node_count += 1

        if agent:
            run_id = f"{note.path}::run"
            await session.run(
                """
                MERGE (r:AgentRun {id: $run_id})
                SET r.mission_id = $mission_id,
                    r.agent = $agent,
                    r.status = $status,
                    r.path = $path,
                    r.created_at = $created_at
                WITH r
                MATCH (n:Note {path: $path})
                MERGE (n)-[:REPORTS_RUN]->(r)
                WITH r
                MATCH (m:AgentMission {id: $mission_id})
                MERGE (r)-[:FOR_MISSION]->(m)
                """,
                run_id=run_id,
                mission_id=mission_id,
                agent=agent,
                status=str(note.frontmatter.get("status", "") or ""),
                path=note.path,
                created_at=str(note.frontmatter.get("created_at", "") or ""),
            )
            node_count += 1
            rel_count += 2
        else:
            await session.run(
                """
                MATCH (n:Note {path: $path})
                MATCH (m:AgentMission {id: $mission_id})
                MERGE (n)-[:DESCRIBES_MISSION]->(m)
                """,
                path=note.path,
                mission_id=mission_id,
            )
            rel_count += 1

        return {"nodes": node_count, "rels": rel_count}

    @staticmethod
    def _infer_project(rel_path: str) -> str | None:
        """Infer project name from a vault-relative path.

        Paths like ``10_Projects/Pj_GymBro/notes.md`` produce ``Pj_GymBro``.
        Returns ``None`` if the file is not inside a recognised project folder.
        """
        parts = rel_path.split("/")
        if len(parts) >= 2 and parts[0].startswith("10_"):
            return parts[1]
        return None

    # ── Chroma embedding ─────────────────────────────────────────────────────

    async def _embed_to_chroma(self, note: ParsedNote) -> int:
        """Embed note paragraphs into the Chroma vector store.

        Each paragraph becomes a separate document with metadata linking it
        back to the source note. Embeddings are generated locally with a
        deterministic hashing embedder so ingestion never depends on an API or
        a runtime model download.

        Returns:
            Number of paragraphs embedded.
        """
        if not note.paragraphs:
            return 0

        ids: list[str] = []
        documents: list[str] = []
        metadatas: list[dict[str, str]] = []

        for idx, paragraph in enumerate(note.paragraphs):
            doc_id = f"{note.path}::p{idx}"
            ids.append(doc_id)
            documents.append(paragraph)
            metadatas.append({
                "path": note.path,
                "title": note.title,
                "type": note.note_type,
                "status": note.status,
                "ring": str(note.ring),
                "paragraph_index": str(idx),
            })

        try:
            # Remove previous paragraphs for this path before upserting. This
            # keeps the vector store coherent when a note shrinks or sections
            # are deleted.
            try:
                self._collection.delete(where={"path": note.path})
            except Exception:
                logger.debug("Chroma pre-delete skipped for %s", note.path)

            # upsert is idempotent -- safe to run repeatedly.
            self._collection.upsert(
                ids=ids,
                documents=documents,
                metadatas=metadatas,
                embeddings=embed_texts(documents),
            )
        except Exception:
            logger.exception("Chroma upsert failed for %s", note.path)
            return 0

        return len(documents)
