"""Live GraphRAG evaluator for the EXOCORTEX vault.

This is deliberately model-free: it does not call OpenRouter, Anthropic,
OpenAI, Gemini, or any other LLM API. It compares the live GraphRAG service
against a simple local lexical baseline on a fixed set of vault-derived
queries with expected anchor files.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import socket
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VAULT = Path(os.getenv("VAULT_PATH", "/app/vault"))


@dataclass(frozen=True)
class EvalQuery:
    id: str
    query: str
    expected_paths: tuple[str, ...]
    why: str


@dataclass
class RankedHit:
    path: str
    title: str
    score: float
    source: str
    snippet: str


@dataclass
class QueryResult:
    id: str
    query: str
    expected_paths: tuple[str, ...]
    lexical_hits: list[RankedHit]
    graphrag_hits: list[RankedHit]
    lexical_ms: float
    graphrag_ms: float | None
    lexical_hit_at_5: bool
    graphrag_hit_at_5: bool | None
    lexical_mrr: float
    graphrag_mrr: float | None


@dataclass
class LoadedDocuments:
    files: list[Path]
    documents: list[tuple[str, str]]
    unreadable: list[dict[str, str]]


GOLDEN_QUERIES: tuple[EvalQuery, ...] = (
    EvalQuery(
        id="jarvis_ideal_voice_autopilot",
        query="vision de l'assistant idéal JARVIS appel voix autopilote coûts API plan journée",
        expected_paths=("10_Projects/Pj_JARVIS_World/_agent_vision_assistant_ideal.md",),
        why="Mémoire personnelle stratégique, pas seulement mot-clé technique.",
    ),
    EvalQuery(
        id="agentops_paperclip_handoff",
        query="AgentOps mission queue handoff Paperclip budget guard Codex Claude Code",
        expected_paths=(
            "10_Projects/Pj_JARVIS_World/agentops/README.md",
            "10_Projects/Pj_JARVIS_World/agentops/AUTOMATIONS.md",
        ),
        why="Vérifie la mémoire opérationnelle récente et le pont entreprise-agent.",
    ),
    EvalQuery(
        id="claude_code_context_discovery",
        query="Claude Code context discovery GraphRAG remplace scanner fichiers transcript compaction",
        expected_paths=("30_Resources/_agent_analysis_claw_code.md",),
        why="Demande multi-concepts où les liens entre patterns comptent.",
    ),
    EvalQuery(
        id="revup_core_strategy",
        query="RevUP roulette avis Google TPE gamification e-réputation AEO restaurateurs",
        expected_paths=("10_Projects/Pj_RevUP/00_Index.md",),
        why="Projet business actif avec vocabulaire produit.",
    ),
    EvalQuery(
        id="revup_dashboard_persistence_gap",
        query="RevUP dashboard marchand données hardcodées aucune persistance login accepte n'importe quel mot de passe",
        expected_paths=(
            "10_Projects/Pj_RevUP/Site web/TECHNICAL_OVERVIEW.md",
            "10_Projects/Pj_RevUP/Site web/TECHNICAL_OVERVIEW_2.md",
        ),
        why="Question concrète sur un défaut produit enfoui dans une doc longue.",
    ),
    EvalQuery(
        id="gymbro_technical_stack",
        query="GYMBRO SwiftUI Firebase MapKit Firestore modèles navigation matching sportif",
        expected_paths=(
            "10_Projects/Pj_GYMBRO_MVP/03_Tech_Development/00_Stack_Technique.md",
            "10_Projects/Pj_GYMBRO_MVP/01_Product_Specs/01_Data_Structure.md",
            "10_Projects/Pj_GYMBRO_MVP/01_Product_Specs/02_Flux_Navigation.md",
        ),
        why="Vérifie un projet code/produit avec plusieurs fichiers pertinents.",
    ),
    EvalQuery(
        id="body_transformation",
        query="transformation physique 2026 corps résilient habitudes santé longévité",
        expected_paths=("40_Archives/Pj_Body_Transformation_2026/00_Index.md",),
        why="Mémoire long terme archivée, utile pour tester la couverture hors projets actifs.",
    ),
    EvalQuery(
        id="persistent_memory_architecture",
        query="assistant proactive mémoire persistante knowledge graph vector stores personal knowledge graph moat",
        expected_paths=("10_Projects/Pj_IA_Protagonist/Rapport_Analyse_Systemique.md",),
        why="Requête conceptuelle où un simple mot-clé peut être insuffisant.",
    ),
    EvalQuery(
        id="thesis_todo_sophie",
        query="Sophie Veilleux rendez-vous rédaction mémoire tâche à traiter",
        expected_paths=("00_Meta_OS/Daily_Logs/_agent_todos_2026-03-16.md",),
        why="Rappel personnel précis, typique d'un assistant majordome.",
    ),
    EvalQuery(
        id="n8n_hetzner_setup",
        query="n8n serveur Hetzner Helsinki n8n-sandbox Docker Caddy sauvegardes volume persistant",
        expected_paths=("30_Resources/Res_Tech_Documentation/Création et mise en place du serveur n8n avec Perplexity.md",),
        why="Doc longue et technique, bruit élevé.",
    ),
    EvalQuery(
        id="costar_persistent_prompting",
        query="Cadre CO-STAR réduire entropie réponses persistance contexte prompting",
        expected_paths=("00_Meta_OS/Mental_Models/Cadre_CO_STAR.md",),
        why="Modèle mental central de formulation et contexte.",
    ),
    EvalQuery(
        id="project_tracker_status",
        query="project tracker RevUP 30% GYMBRO 20% Instagram 5% deadline MVP",
        expected_paths=("00_Meta_OS/_project_tracker.md",),
        why="État projet synthétique, doit être récupérable vite.",
    ),
)


TOKEN_RE = re.compile(r"[a-zA-ZÀ-ÿ0-9_#+.-]{2,}")
STOPWORDS = {
    "avec", "dans", "pour", "des", "les", "une", "que", "qui", "sur", "the",
    "and", "or", "de", "du", "la", "le", "un", "to", "of", "en", "et",
    "est", "ce", "ces", "son", "ses", "aux", "au", "par", "pas",
}


def tokenize(text: str) -> list[str]:
    return [t.lower() for t in TOKEN_RE.findall(text) if t.lower() not in STOPWORDS]


def iter_markdown_files(vault_path: Path) -> list[Path]:
    ignored = {".git", ".obsidian", ".trash", "node_modules", "__pycache__"}
    files: list[Path] = []
    for path in vault_path.rglob("*.md"):
        if any(part in ignored for part in path.parts):
            continue
        files.append(path)
    return sorted(files)


def load_documents(vault_path: Path) -> LoadedDocuments:
    files = iter_markdown_files(vault_path)
    documents: list[tuple[str, str]] = []
    unreadable: list[dict[str, str]] = []

    for path in files:
        rel_path = str(path.relative_to(vault_path))
        try:
            documents.append(
                (rel_path, path.read_text(encoding="utf-8", errors="replace"))
            )
        except OSError as exc:
            unreadable.append({
                "path": rel_path,
                "error": f"{type(exc).__name__}: {exc}",
            })
            documents.append((rel_path, ""))

    return LoadedDocuments(files=files, documents=documents, unreadable=unreadable)


def lexical_search(
    query: str,
    documents: list[tuple[str, str]],
    max_results: int = 10,
) -> list[RankedHit]:
    q_tokens = tokenize(query)
    q_unique = set(q_tokens)
    ranked: list[RankedHit] = []

    for rel_path, text in documents:
        lower = text.lower()
        path_lower = rel_path.lower()
        score = 0.0
        exact_phrase = query.lower() in lower
        if exact_phrase:
            score += 12.0

        for token in q_unique:
            occurrences = lower.count(token)
            if occurrences:
                score += min(occurrences, 8) * 1.0
            if token in path_lower:
                score += 2.5

        if score <= 0:
            continue

        first_match = min((lower.find(t) for t in q_unique if lower.find(t) >= 0), default=0)
        start = max(0, first_match - 90)
        snippet = re.sub(r"\s+", " ", text[start:start + 260]).strip()
        ranked.append(
            RankedHit(
                path=rel_path,
                title=Path(rel_path).stem,
                score=round(score, 4),
                source="lexical",
                snippet=snippet,
            )
        )

    ranked.sort(key=lambda hit: hit.score, reverse=True)
    return ranked[:max_results]


def expected_rank(hits: list[RankedHit], expected_paths: tuple[str, ...]) -> int | None:
    expected = set(expected_paths)
    for index, hit in enumerate(hits, start=1):
        if hit.path in expected:
            return index
    return None


def reciprocal_rank(hits: list[RankedHit], expected_paths: tuple[str, ...]) -> float:
    rank = expected_rank(hits, expected_paths)
    return 0.0 if rank is None else round(1.0 / rank, 4)


def tcp_check(host: str, port: int, timeout: float = 1.0) -> dict[str, Any]:
    started = time.perf_counter()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        ok = True
        error = ""
    except Exception as exc:
        ok = False
        error = f"{type(exc).__name__}: {exc}"
    finally:
        sock.close()
    return {
        "host": host,
        "port": port,
        "ok": ok,
        "error": error,
        "ms": round((time.perf_counter() - started) * 1000, 2),
    }


def parse_service_targets() -> dict[str, tuple[str, int]]:
    neo4j_url = os.getenv("GRAPHRAG_NEO4J_URL") or os.getenv("NEO4J_URI", "bolt://127.0.0.1:7687")
    chroma_url = os.getenv("GRAPHRAG_CHROMA_URL", "http://127.0.0.1:8001")

    neo = urlparse(neo4j_url)
    chroma = urlparse(chroma_url)
    return {
        "neo4j": (neo.hostname or "127.0.0.1", neo.port or 7687),
        "chroma": (chroma.hostname or "127.0.0.1", chroma.port or 8000),
    }


def dependency_status() -> dict[str, bool]:
    return {
        "neo4j": importlib.util.find_spec("neo4j") is not None,
        "chromadb": importlib.util.find_spec("chromadb") is not None,
    }


async def run_graphrag_query(searcher: Any, query: str, max_results: int) -> tuple[list[RankedHit], float]:
    started = time.perf_counter()
    results = await searcher.search(query, max_results=max_results, expand_graph=True)
    elapsed = round((time.perf_counter() - started) * 1000, 2)
    hits = [
        RankedHit(
            path=result.path,
            title=result.title,
            score=float(result.score),
            source=result.source,
            snippet=result.snippet,
        )
        for result in results
    ]
    return hits, elapsed


async def graph_counts(searcher: Any) -> dict[str, Any]:
    counts: dict[str, Any] = {}
    queries = {
        "notes": "MATCH (n:Note) RETURN count(n) AS count",
        "relationships": "MATCH ()-[r]->() RETURN count(r) AS count",
        "technologies": "MATCH (n:Technology) RETURN count(n) AS count",
        "people": "MATCH (n:Person) RETURN count(n) AS count",
        "concepts": "MATCH (n:Concept) RETURN count(n) AS count",
        "tasks": "MATCH (n:Task) RETURN count(n) AS count",
        "agent_missions": "MATCH (n:AgentMission) RETURN count(n) AS count",
        "agent_runs": "MATCH (n:AgentRun) RETURN count(n) AS count",
    }
    for label, cypher in queries.items():
        try:
            records = await searcher.query_graph(cypher)
            counts[label] = records[0].get("count", 0) if records else 0
        except Exception as exc:
            counts[label] = {"error": f"{type(exc).__name__}: {exc}"}
    return counts


def chroma_count(searcher: Any) -> dict[str, Any]:
    try:
        collection = searcher.collection
        count_fn = getattr(collection, "count", None)
        if callable(count_fn):
            return {"paragraphs": count_fn()}
        return {"paragraphs": None, "note": "collection.count() unavailable"}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


async def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    vault_path = Path(args.vault).expanduser().resolve()
    if not vault_path.exists():
        raise SystemExit(f"Vault path not found: {vault_path}")

    os.environ.setdefault("VAULT_PATH", str(vault_path))
    os.environ.setdefault("GRAPHRAG_NEO4J_URL", args.neo4j)
    os.environ.setdefault("GRAPHRAG_CHROMA_URL", args.chroma)

    loaded = load_documents(vault_path)
    md_files = loaded.files
    documents = loaded.documents
    service_targets = parse_service_targets()
    services = {name: tcp_check(*target) for name, target in service_targets.items()}
    deps = dependency_status()

    graphrag_available = False
    graphrag_error = ""
    searcher = None
    graph_stats: dict[str, Any] = {}
    chroma_stats: dict[str, Any] = {}

    if deps["neo4j"] and deps["chromadb"]:
        try:
            sys.path.insert(0, str(REPO_ROOT))
            from graphrag.search import GraphRAGSearch

            searcher = GraphRAGSearch()
            graph_stats = await graph_counts(searcher)
            chroma_stats = chroma_count(searcher)
            graphrag_available = not (
                isinstance(graph_stats.get("notes"), dict)
                or isinstance(chroma_stats.get("error"), str)
            )
        except Exception as exc:
            graphrag_error = f"{type(exc).__name__}: {exc}"
            graphrag_available = False
    else:
        missing = [name for name, ok in deps.items() if not ok]
        graphrag_error = f"Missing Python dependencies: {', '.join(missing)}"

    query_results: list[QueryResult] = []
    for golden in GOLDEN_QUERIES:
        started = time.perf_counter()
        lexical_hits = lexical_search(golden.query, documents, max_results=args.max_results)
        lexical_ms = round((time.perf_counter() - started) * 1000, 2)

        graphrag_hits: list[RankedHit] = []
        graphrag_ms: float | None = None
        graphrag_hit: bool | None = None
        graphrag_mrr: float | None = None

        if graphrag_available and searcher is not None:
            try:
                graphrag_hits, graphrag_ms = await run_graphrag_query(searcher, golden.query, args.max_results)
                graphrag_hit = expected_rank(graphrag_hits[:5], golden.expected_paths) is not None
                graphrag_mrr = reciprocal_rank(graphrag_hits, golden.expected_paths)
            except Exception as exc:
                graphrag_error = f"GraphRAG query failed on {golden.id}: {type(exc).__name__}: {exc}"
                graphrag_available = False

        query_results.append(
            QueryResult(
                id=golden.id,
                query=golden.query,
                expected_paths=golden.expected_paths,
                lexical_hits=lexical_hits,
                graphrag_hits=graphrag_hits,
                lexical_ms=lexical_ms,
                graphrag_ms=graphrag_ms,
                lexical_hit_at_5=expected_rank(lexical_hits[:5], golden.expected_paths) is not None,
                graphrag_hit_at_5=graphrag_hit,
                lexical_mrr=reciprocal_rank(lexical_hits, golden.expected_paths),
                graphrag_mrr=graphrag_mrr,
            )
        )

    if searcher is not None:
        try:
            await searcher.close()
        except Exception:
            pass

    lexical_hit_rate = sum(1 for result in query_results if result.lexical_hit_at_5) / len(query_results)
    lexical_mrr = statistics.mean(result.lexical_mrr for result in query_results)
    lexical_latency = statistics.mean(result.lexical_ms for result in query_results)

    graph_hit_values = [result.graphrag_hit_at_5 for result in query_results if result.graphrag_hit_at_5 is not None]
    graph_mrr_values = [result.graphrag_mrr for result in query_results if result.graphrag_mrr is not None]
    graph_latencies = [result.graphrag_ms for result in query_results if result.graphrag_ms is not None]

    summary = {
        "vault_path": str(vault_path),
        "markdown_files": len(md_files),
        "readable_markdown_files": len(md_files) - len(loaded.unreadable),
        "unreadable_markdown_files": loaded.unreadable,
        "dependencies": deps,
        "services": services,
        "graph_stats": graph_stats,
        "chroma_stats": chroma_stats,
        "graphrag_available": graphrag_available,
        "graphrag_error": graphrag_error,
        "lexical": {
            "hit_at_5": round(lexical_hit_rate, 4),
            "mrr": round(lexical_mrr, 4),
            "avg_ms": round(lexical_latency, 2),
        },
        "graphrag": {
            "hit_at_5": None if not graph_hit_values else round(sum(1 for v in graph_hit_values if v) / len(graph_hit_values), 4),
            "mrr": None if not graph_mrr_values else round(statistics.mean(graph_mrr_values), 4),
            "avg_ms": None if not graph_latencies else round(statistics.mean(graph_latencies), 2),
        },
        "results": [asdict(result) for result in query_results],
    }

    return summary


def print_human(summary: dict[str, Any]) -> None:
    print("# GraphRAG Live Evaluation")
    print()
    print(f"Vault: {summary['vault_path']}")
    print(f"Markdown files: {summary['markdown_files']}")
    unreadable = summary.get("unreadable_markdown_files") or []
    print(f"Readable files: {summary.get('readable_markdown_files', summary['markdown_files'])}")
    if unreadable:
        print(f"Unreadable files: {len(unreadable)}")
        for item in unreadable[:10]:
            print(f"- {item['path']}: {item['error']}")
        if len(unreadable) > 10:
            print(f"- ... {len(unreadable) - 10} more")
    print(f"Python deps: neo4j={summary['dependencies']['neo4j']} chromadb={summary['dependencies']['chromadb']}")
    print()
    print("## Services")
    for name, data in summary["services"].items():
        status = "OK" if data["ok"] else "DOWN"
        error = f" ({data['error']})" if data["error"] else ""
        print(f"- {name}: {status} {data['host']}:{data['port']} in {data['ms']} ms{error}")
    print()
    print("## Index Stats")
    print(f"- Neo4j: {summary['graph_stats'] or 'unavailable'}")
    print(f"- Chroma: {summary['chroma_stats'] or 'unavailable'}")
    if summary["graphrag_error"]:
        print(f"- GraphRAG error: {summary['graphrag_error']}")
    print()
    print("## Scores")
    print(f"- Lexical baseline: hit@5={summary['lexical']['hit_at_5']} mrr={summary['lexical']['mrr']} avg={summary['lexical']['avg_ms']} ms")
    print(f"- GraphRAG live: hit@5={summary['graphrag']['hit_at_5']} mrr={summary['graphrag']['mrr']} avg={summary['graphrag']['avg_ms']} ms")
    print()
    print("## Query Detail")
    for result in summary["results"]:
        print(f"### {result['id']}")
        print(f"Query: {result['query']}")
        print(f"Expected: {', '.join(result['expected_paths'])}")
        lex = result["lexical_hits"][:3]
        graph = result["graphrag_hits"][:3]
        print(f"Lexical hit@5={result['lexical_hit_at_5']} mrr={result['lexical_mrr']} ms={result['lexical_ms']}")
        for index, hit in enumerate(lex, 1):
            print(f"  L{index}. {hit['path']} score={hit['score']}")
        if graph:
            print(f"GraphRAG hit@5={result['graphrag_hit_at_5']} mrr={result['graphrag_mrr']} ms={result['graphrag_ms']}")
            for index, hit in enumerate(graph, 1):
                print(f"  G{index}. {hit['path']} score={hit['score']} source={hit['source']}")
        else:
            print("GraphRAG: unavailable for this query")
        print()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate live GraphRAG vs local lexical search.")
    parser.add_argument("--vault", default=str(DEFAULT_VAULT), help="Path to the EXOCORTEX vault.")
    parser.add_argument("--neo4j", default="bolt://127.0.0.1:7687", help="Neo4j Bolt URL.")
    parser.add_argument("--chroma", default="http://127.0.0.1:8001", help="Chroma HTTP URL.")
    parser.add_argument("--max-results", type=int, default=10, help="Results per query.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of human-readable Markdown.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    summary = asyncio.run(evaluate(args))
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print_human(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
