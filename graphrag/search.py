"""
Hybrid search combining Chroma vector similarity and Neo4j graph traversal.

The search pipeline:

1. **Semantic phase** -- query Chroma for paragraphs similar to the input.
2. **Lexical phase** -- scan the local vault with a lightweight keyword
   ranker so JARVIS still retrieves useful context if Chroma is cold/down.
3. **Graph expansion** -- for each seed hit, traverse 1-2 hops in Neo4j to
   discover structurally related notes (wikilinks, shared tags, same project,
   shared technologies, etc.).
4. **Merge & rank** -- deduplicate, compute a combined score, and return
   the top results.

Scoring:
    Direct evidence dominates. Lexical and vector hits rank the answer; graph
    proximity enriches related context without drowning the seed evidence.
"""

from __future__ import annotations

import asyncio
import os
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import neo4j
import chromadb

from graphrag.embeddings import embed_text

logger = logging.getLogger("openclaw.graphrag.search")

# ── Configuration ────────────────────────────────────────────────────────────

# Support both GRAPHRAG_* (docker-compose) and direct env var names (dev)
NEO4J_URI = os.getenv("GRAPHRAG_NEO4J_URL") or os.getenv("NEO4J_URI", "bolt://neo4j:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("GRAPHRAG_NEO4J_PASSWORD") or os.getenv("NEO4J_PASSWORD", "changeme")

# Parse CHROMA_HOST/PORT from GRAPHRAG_CHROMA_URL if available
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
VAULT_PATH = Path(os.getenv("VAULT_PATH", "/vault"))
ENABLE_LEXICAL = os.getenv("GRAPHRAG_ENABLE_LEXICAL", "true").lower() not in {
    "0",
    "false",
    "no",
}

# Scoring weights. The graph is deliberately conservative: personal vaults
# contain many broad hub notes, and those hubs should not outrank direct hits.
SEMANTIC_WEIGHT = 0.35
LEXICAL_WEIGHT = 0.65
GRAPH_WEIGHT = 0.15
MAX_GRAPH_SEEDS = 8
GRAPH_NEIGHBORS_PER_SEED = 5

_TOKEN_RE = re.compile(r"[a-zA-ZÀ-ÿ0-9_#+.-]{2,}")
_STOPWORDS = {
    "avec", "dans", "pour", "des", "les", "une", "que", "qui", "sur",
    "the", "and", "or", "de", "du", "la", "le", "un", "to", "of",
    "en", "et", "est", "ce", "ces", "son", "ses", "aux", "au", "par",
    "pas", "plus", "mais", "donc", "comme", "from", "this", "that",
}

_RING1_PREFIXES = tuple(f"{i:02d}_" for i in range(0, 10))
_RING2_PREFIXES = tuple(f"{i:02d}_" for i in range(10, 40))
_RING3_PREFIXES = tuple(f"{i:02d}_" for i in range(40, 100))
_IGNORED_DIRS = {".git", ".obsidian", ".trash", "node_modules", "__pycache__"}


# ── Result container ─────────────────────────────────────────────────────────


@dataclass
class SearchResult:
    """A single search result from the hybrid pipeline."""

    path: str
    title: str
    score: float                                   # Combined relevance (0-1)
    snippet: str                                   # Relevant text excerpt
    source: str                                    # "semantic", "lexical", "graph", or "hybrid"
    ring: int = 0                                  # Ring level (1-3)
    note_type: str = ""                            # From frontmatter type
    status: str = ""                               # From frontmatter status
    related_notes: list[str] = field(default_factory=list)


# ── Search engine ────────────────────────────────────────────────────────────


class GraphRAGSearch:
    """Hybrid search across the Exocortex knowledge graph and vector store."""

    def __init__(self) -> None:
        """Initialise Neo4j async driver and Chroma HTTP client.

        The Chroma collection is created lazily on first access to avoid
        blocking the async event loop during FastAPI startup.
        """
        self._neo4j_driver: neo4j.AsyncDriver = neo4j.AsyncGraphDatabase.driver(
            NEO4J_URI,
            auth=(NEO4J_USER, NEO4J_PASSWORD),
        )
        self._chroma_client: chromadb.HttpClient = chromadb.HttpClient(
            host=CHROMA_HOST,
            port=CHROMA_PORT,
        )
        self._collection: chromadb.Collection | None = None

    @property
    def collection(self) -> chromadb.Collection:
        """Lazy-initialised Chroma collection (created on first access)."""
        if self._collection is None:
            self._collection = self._chroma_client.get_or_create_collection(
                name=CHROMA_COLLECTION,
                metadata={"hnsw:space": "cosine"},
                embedding_function=None,
            )
        return self._collection

    # ── Public API ───────────────────────────────────────────────────────────

    async def search(
        self,
        query: str,
        max_results: int = 10,
        expand_graph: bool = True,
    ) -> list[SearchResult]:
        """Perform hybrid search combining semantic similarity and graph context.

        Args:
            query: Natural language search query.
            max_results: Maximum results to return.
            expand_graph: If ``True``, expand results via graph relationships.

        Returns:
            Ranked list of :class:`SearchResult` instances.
        """
        # Phase 1 -- semantic + lexical search (run in executor to avoid
        # blocking the async event loop — both clients are synchronous).
        loop = asyncio.get_event_loop()
        semantic_hits = await loop.run_in_executor(
            None, self._semantic_search, query, max_results * 2
        )
        lexical_hits: list[dict[str, Any]] = []
        if ENABLE_LEXICAL:
            lexical_hits = await loop.run_in_executor(
                None, self._lexical_search, query, max_results * 2
            )

        # Phase 2 -- graph expansion (optional)
        graph_hits: dict[str, _GraphHit] = {}
        if expand_graph and (semantic_hits or lexical_hits):
            seed_paths = [
                h["path"]
                for h in [*semantic_hits, *lexical_hits]
                if h.get("path")
            ]
            graph_hits = await self._graph_expand(seed_paths, max_hops=2)

        # Phase 3 -- merge and rank
        merged = self._merge_results(
            semantic_hits, graph_hits, max_results, lexical_hits=lexical_hits
        )
        return merged

    async def query_graph(
        self, cypher: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Execute a raw Cypher query on the knowledge graph.

        Useful for structured queries such as:
        - ``MATCH (n:Note)-[:PART_OF]->(p:Project {name: 'Pj_GymBro'}) RETURN n``
        - ``MATCH (n:Note)-[:TAGGED_WITH]->(t:Tag {name: 'swift'}) RETURN n``

        Args:
            cypher: A valid Cypher query string.
            params: Optional parameter dict for the query.

        Returns:
            List of record dicts.
        """
        results: list[dict[str, Any]] = []
        async with self._neo4j_driver.session(
            database="neo4j",
            default_access_mode=neo4j.READ_ACCESS,
        ) as session:
            cursor = await session.run(cypher, parameters=params or {})
            records = await cursor.data()
            results.extend(records)
        return results

    async def find_related(
        self, note_path: str, hops: int = 2
    ) -> list[SearchResult]:
        """Find notes related to a given note via graph traversal.

        Args:
            note_path: Vault-relative path of the seed note.
            hops: Maximum relationship hops (1-3).

        Returns:
            Sorted list of related :class:`SearchResult` instances.
        """
        hops = max(1, min(hops, 3))
        results: list[SearchResult] = []

        async with self._neo4j_driver.session(
            database="neo4j",
            default_access_mode=neo4j.READ_ACCESS,
        ) as session:
            # Variable-length path query capped at requested hops.
            cursor = await session.run(
                """
                MATCH (seed:Note {path: $path})-[r*1..""" + str(hops) + """]->(related:Note)
                WHERE related.path <> $path
                WITH DISTINCT related, min(length(r)) AS dist
                RETURN related.path  AS path,
                       related.title AS title,
                       related.ring  AS ring,
                       related.type  AS type,
                       related.status AS status,
                       dist
                ORDER BY dist ASC
                LIMIT 20
                """,
                path=note_path,
            )
            records = await cursor.data()
            for rec in records:
                distance = rec.get("dist", 1) or 1
                score = 1.0 / distance
                results.append(
                    SearchResult(
                        path=rec.get("path", ""),
                        title=rec.get("title", ""),
                        score=round(score, 4),
                        snippet="",
                        source="graph",
                        ring=rec.get("ring", 0) or 0,
                        note_type=rec.get("type", "") or "",
                        status=rec.get("status", "") or "",
                    )
                )

        return results

    async def close(self) -> None:
        """Release Neo4j driver resources."""
        await self._neo4j_driver.close()

    # ── Private helpers ──────────────────────────────────────────────────────

    def _semantic_search(
        self, query: str, n_results: int = 20
    ) -> list[dict[str, Any]]:
        """Query Chroma for paragraphs semantically similar to *query*.

        Returns a list of dicts with keys: path, title, type, status, ring,
        snippet, semantic_score.
        """
        try:
            response = self.collection.query(
                query_embeddings=[embed_text(query)],
                n_results=n_results,
                include=["documents", "metadatas", "distances"],
            )
        except Exception:
            logger.exception("Chroma query failed")
            return []

        hits: list[dict[str, Any]] = []
        if not response or not response.get("ids"):
            return hits

        ids = response["ids"][0]
        documents = (response.get("documents") or [[]])[0]
        metadatas = (response.get("metadatas") or [[]])[0]
        distances = (response.get("distances") or [[]])[0]

        for i, doc_id in enumerate(ids):
            # Chroma returns cosine *distance* (0 = identical, 2 = opposite).
            # Convert to a similarity score in [0, 1].
            distance = distances[i] if i < len(distances) else 1.0
            similarity = max(0.0, 1.0 - (distance / 2.0))

            meta = metadatas[i] if i < len(metadatas) else {}
            snippet = (documents[i] if i < len(documents) else "")[:200]

            hits.append({
                "path": meta.get("path", ""),
                "title": meta.get("title", ""),
                "type": meta.get("type", ""),
                "status": meta.get("status", ""),
                "ring": _safe_int(meta.get("ring", 0)),
                "snippet": snippet,
                "semantic_score": round(similarity, 4),
            })

        return hits

    def _lexical_search(
        self, query: str, n_results: int = 20
    ) -> list[dict[str, Any]]:
        """Fast local keyword retrieval over Markdown files in ``VAULT_PATH``.

        This is not a replacement for vector search. It is the seatbelt that
        keeps JARVIS useful when the vector index is cold, stale, or offline,
        and it often wins for exact personal facts such as names, dates, and
        project counters.
        """
        tokens = _tokenize(query)
        if not tokens or not VAULT_PATH.exists():
            return []

        token_set = set(tokens)
        raw_hits: list[tuple[float, dict[str, Any]]] = []
        for filepath in _iter_markdown_files(VAULT_PATH):
            try:
                text = filepath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            lower = text.lower()
            rel_path = str(filepath.relative_to(VAULT_PATH))
            path_lower = rel_path.lower()
            score = 0.0

            if query.lower() in lower:
                score += 12.0

            for token in token_set:
                occurrences = lower.count(token)
                if occurrences:
                    score += min(occurrences, 8)
                if token in path_lower:
                    score += 2.5

            if score <= 0.0:
                continue

            first_match = min(
                (lower.find(t) for t in token_set if lower.find(t) >= 0),
                default=0,
            )
            start = max(0, first_match - 90)
            snippet = re.sub(r"\s+", " ", text[start:start + 260]).strip()
            raw_hits.append(
                (
                    score,
                    {
                        "path": rel_path,
                        "title": filepath.stem,
                        "type": "",
                        "status": "",
                        "ring": _ring_of(rel_path),
                        "snippet": snippet[:200],
                    },
                )
            )

        if not raw_hits:
            return []

        raw_hits.sort(key=lambda item: item[0], reverse=True)
        max_score = raw_hits[0][0] or 1.0
        hits: list[dict[str, Any]] = []
        for raw_score, payload in raw_hits[:n_results]:
            payload["lexical_score"] = round(min(1.0, raw_score / max_score), 4)
            hits.append(payload)
        return hits

    async def _graph_expand(
        self, seed_paths: list[str], max_hops: int = 2
    ) -> dict[str, "_GraphHit"]:
        """Expand seed note paths through the knowledge graph.

        For each seed, find notes within *max_hops* relationships.

        Returns:
            Dict mapping note path -> _GraphHit(min_hops, related_paths).
        """
        hits: dict[str, _GraphHit] = {}
        unique_seeds = list(dict.fromkeys(seed_paths))[:MAX_GRAPH_SEEDS]
        max_hops = max(1, min(max_hops, 3))

        async with self._neo4j_driver.session(
            database="neo4j",
            default_access_mode=neo4j.READ_ACCESS,
        ) as session:
            for seed_path in unique_seeds:
                try:
                    cursor = await session.run(
                        """
                        MATCH p=(seed:Note {path: $path})-[*1..""" + str(max_hops) + """]-(neighbor:Note)
                        WHERE neighbor.path <> $path
                        WITH neighbor, min(length(p)) AS hops
                        RETURN neighbor.path  AS path,
                               neighbor.title AS title,
                               neighbor.ring  AS ring,
                               neighbor.type  AS type,
                               neighbor.status AS status,
                               hops
                        LIMIT """ + str(GRAPH_NEIGHBORS_PER_SEED) + """
                        """,
                        path=seed_path,
                    )
                    records = await cursor.data()
                except Exception:
                    logger.debug(
                        "Graph expansion failed for seed %s", seed_path
                    )
                    continue

                for rec in records:
                    n_path = rec.get("path", "")
                    if not n_path:
                        continue
                    hop_count = rec.get("hops", 2) or 2
                    if n_path in hits:
                        # Keep the shortest path observed.
                        if hop_count < hits[n_path].min_hops:
                            hits[n_path].min_hops = hop_count
                        hits[n_path].seed_paths.add(seed_path)
                    else:
                        hits[n_path] = _GraphHit(
                            path=n_path,
                            title=rec.get("title", ""),
                            ring=rec.get("ring", 0) or 0,
                            note_type=rec.get("type", "") or "",
                            status=rec.get("status", "") or "",
                            min_hops=hop_count,
                            seed_paths={seed_path},
                        )

        return hits

    def _merge_results(
        self,
        semantic_hits: list[dict[str, Any]],
        graph_hits: dict[str, "_GraphHit"],
        max_results: int,
        lexical_hits: list[dict[str, Any]] | None = None,
    ) -> list[SearchResult]:
        """Merge semantic and graph results into a ranked list.

        Scoring:
            - Semantic hits: ``SEMANTIC_WEIGHT * semantic_score``
            - Lexical hits: ``LEXICAL_WEIGHT * lexical_score``
            - Graph-only hits: ``GRAPH_WEIGHT * (1 / hops)``
            - Hybrid hits: additive, capped at 1.0
        """
        merged: dict[str, SearchResult] = {}

        # Add semantic hits
        for hit in semantic_hits:
            path = hit["path"]
            if not path:
                continue
            semantic_score = hit.get("semantic_score", 0.0)

            if path in merged:
                # Update if this occurrence has a higher semantic score.
                existing = merged[path]
                new_semantic = max(semantic_score, (existing.score / SEMANTIC_WEIGHT) if existing.source == "semantic" else 0)
                existing.score = round(SEMANTIC_WEIGHT * new_semantic, 4)
                if not existing.snippet and hit.get("snippet"):
                    existing.snippet = hit["snippet"]
            else:
                merged[path] = SearchResult(
                    path=path,
                    title=hit.get("title", ""),
                    score=round(SEMANTIC_WEIGHT * semantic_score, 4),
                    snippet=hit.get("snippet", ""),
                    source="semantic",
                    ring=hit.get("ring", 0),
                    note_type=hit.get("type", ""),
                    status=hit.get("status", ""),
                )

        # Add lexical hits. These complement vector search and provide an
        # exact-match backbone for personal facts, names, counters, and dates.
        for hit in lexical_hits or []:
            path = hit["path"]
            if not path:
                continue
            lexical_score = hit.get("lexical_score", 0.0)
            contribution = LEXICAL_WEIGHT * lexical_score

            if path in merged:
                existing = merged[path]
                existing.score = round(min(1.0, existing.score + contribution), 4)
                existing.source = "hybrid"
                if not existing.snippet and hit.get("snippet"):
                    existing.snippet = hit["snippet"]
                if not existing.title and hit.get("title"):
                    existing.title = hit["title"]
            else:
                merged[path] = SearchResult(
                    path=path,
                    title=hit.get("title", ""),
                    score=round(contribution, 4),
                    snippet=hit.get("snippet", ""),
                    source="lexical",
                    ring=hit.get("ring", 0),
                    note_type=hit.get("type", ""),
                    status=hit.get("status", ""),
                )

        # Fold in graph hits
        for g_path, g_hit in graph_hits.items():
            graph_score = 1.0 / max(g_hit.min_hops, 1)

            if g_path in merged:
                # Hybrid: add graph contribution
                existing = merged[g_path]
                existing.score = round(
                    min(1.0, existing.score + GRAPH_WEIGHT * graph_score), 4
                )
                existing.source = "hybrid"
                existing.related_notes = list(g_hit.seed_paths)[:5]
            else:
                merged[g_path] = SearchResult(
                    path=g_path,
                    title=g_hit.title,
                    score=round(GRAPH_WEIGHT * graph_score, 4),
                    snippet="",
                    source="graph",
                    ring=g_hit.ring,
                    note_type=g_hit.note_type,
                    status=g_hit.status,
                    related_notes=list(g_hit.seed_paths)[:5],
                )

        # Sort by score descending, truncate
        ranked = sorted(merged.values(), key=lambda r: r.score, reverse=True)
        return ranked[:max_results]


# ── Internal data structure ──────────────────────────────────────────────────


@dataclass
class _GraphHit:
    """Intermediate container for a graph-expansion result."""

    path: str
    title: str
    ring: int
    note_type: str
    status: str
    min_hops: int
    seed_paths: set[str] = field(default_factory=set)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tokenize(text: str) -> list[str]:
    return [
        token.lower()
        for token in _TOKEN_RE.findall(text)
        if token.lower() not in _STOPWORDS
    ]


def _iter_markdown_files(root: Path) -> list[Path]:
    files: list[Path] = []
    try:
        iterator = root.rglob("*.md")
        for path in iterator:
            if any(part in _IGNORED_DIRS for part in path.parts):
                continue
            if path.is_file():
                files.append(path)
    except OSError:
        return []
    return sorted(files)


def _ring_of(path: str) -> int:
    first_segment = path.lstrip("/").split("/")[0]
    if first_segment.startswith(_RING1_PREFIXES):
        return 1
    if first_segment.startswith(_RING2_PREFIXES):
        return 2
    if first_segment.startswith(_RING3_PREFIXES):
        return 3
    return 0
