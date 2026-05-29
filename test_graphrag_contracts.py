"""Local contract tests for JARVIS GraphRAG.

These tests intentionally avoid real Neo4j, Chroma, OpenRouter, or LLM calls.
They load the production modules with small fakes so the local GraphRAG
contract can be exercised deterministically.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import tempfile
import textwrap
import types
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
GRAPHRAG_DIR = ROOT / "graphrag"
MISSING = object()


def load_module(module_name: str, path: Path):
    """Load a module from a concrete file path under a chosen import name."""
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module {module_name} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class FakeCursor:
    def __init__(self, records: list[dict] | None = None) -> None:
        self._records = records or []

    async def data(self) -> list[dict]:
        return self._records


class FakeSession:
    def __init__(self, driver: "FakeDriver") -> None:
        self.driver = driver

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def run(self, cypher: str, *args, **kwargs) -> FakeCursor:
        self.driver.runs.append({"cypher": cypher, "args": args, "kwargs": kwargs})
        if self.driver.errors:
            error = self.driver.errors.pop(0)
            if error is not None:
                raise error
        records = self.driver.responses.pop(0) if self.driver.responses else []
        return FakeCursor(records)


class FakeDriver:
    instances: list["FakeDriver"] = []
    driver_calls: list[dict] = []

    def __init__(self) -> None:
        self.responses: list[list[dict]] = []
        self.errors: list[Exception | None] = []
        self.runs: list[dict] = []
        self.session_calls: list[dict] = []
        self.closed = False
        FakeDriver.instances.append(self)

    def session(self, **kwargs) -> FakeSession:
        self.session_calls.append(kwargs)
        return FakeSession(self)

    async def close(self) -> None:
        self.closed = True


def make_fake_neo4j_module() -> types.ModuleType:
    FakeDriver.instances = []
    FakeDriver.driver_calls = []
    module = types.ModuleType("neo4j")
    module.READ_ACCESS = "READ"
    module.WRITE_ACCESS = "WRITE"
    module.AsyncDriver = FakeDriver

    class FakeAsyncGraphDatabase:
        @staticmethod
        def driver(uri: str, auth: tuple[str, str]) -> FakeDriver:
            FakeDriver.driver_calls.append({"uri": uri, "auth": auth})
            return FakeDriver()

    module.AsyncGraphDatabase = FakeAsyncGraphDatabase
    return module


class FakeCollection:
    def __init__(
        self,
        response: dict | None = None,
        query_error: Exception | None = None,
        upsert_error: Exception | None = None,
    ) -> None:
        self.response = response if response is not None else {"ids": [[]]}
        self.query_error = query_error
        self.upsert_error = upsert_error
        self.queries: list[dict] = []
        self.upserts: list[dict] = []

    def query(self, **kwargs) -> dict:
        self.queries.append(kwargs)
        if self.query_error is not None:
            raise self.query_error
        return self.response

    def upsert(self, **kwargs) -> None:
        self.upserts.append(kwargs)
        if self.upsert_error is not None:
            raise self.upsert_error


class FakeHttpClient:
    collection = FakeCollection()
    init_calls: list[dict] = []
    collection_calls: list[dict] = []

    def __init__(self, host: str, port: int) -> None:
        FakeHttpClient.init_calls.append({"host": host, "port": port})

    def get_or_create_collection(
        self,
        name: str,
        metadata: dict | None = None,
        embedding_function=None,
    ) -> FakeCollection:
        FakeHttpClient.collection_calls.append({
            "name": name,
            "metadata": metadata or {},
            "embedding_function": embedding_function,
        })
        return FakeHttpClient.collection


def make_fake_chromadb_module(collection: FakeCollection | None = None) -> types.ModuleType:
    FakeHttpClient.collection = collection or FakeCollection()
    FakeHttpClient.init_calls = []
    FakeHttpClient.collection_calls = []
    module = types.ModuleType("chromadb")
    module.HttpClient = FakeHttpClient
    module.Collection = FakeCollection
    return module


@dataclass
class LoadedGraphRAG:
    embeddings: types.ModuleType
    entity: types.ModuleType
    ingestion: types.ModuleType
    search: types.ModuleType
    collection: FakeCollection


def load_graphrag_modules(collection: FakeCollection | None = None) -> LoadedGraphRAG:
    """Load GraphRAG modules with fake Neo4j and Chroma installed."""
    fake_neo4j = make_fake_neo4j_module()
    fake_chroma = make_fake_chromadb_module(collection)
    names = [
        "neo4j",
        "chromadb",
        "graphrag",
        "graphrag.embeddings",
        "graphrag.entity_extractor",
        "graphrag.ingestion",
        "graphrag.search",
    ]
    previous = {name: sys.modules.get(name, MISSING) for name in names}
    try:
        package = types.ModuleType("graphrag")
        package.__path__ = [str(GRAPHRAG_DIR)]
        sys.modules["neo4j"] = fake_neo4j
        sys.modules["chromadb"] = fake_chroma
        sys.modules["graphrag"] = package
        embeddings = load_module("graphrag.embeddings", GRAPHRAG_DIR / "embeddings.py")
        entity = load_module("graphrag.entity_extractor", GRAPHRAG_DIR / "entity_extractor.py")
        ingestion = load_module("graphrag.ingestion", GRAPHRAG_DIR / "ingestion.py")
        search = load_module("graphrag.search", GRAPHRAG_DIR / "search.py")
        return LoadedGraphRAG(
            embeddings=embeddings,
            entity=entity,
            ingestion=ingestion,
            search=search,
            collection=FakeHttpClient.collection,
        )
    finally:
        for name, value in previous.items():
            if value is MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


def make_temp_note(vault: Path, rel_path: str, content: str) -> Path:
    note_path = vault / rel_path
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")
    return note_path


def long_paragraph(label: str) -> str:
    return f"{label} " + ("contexte durable " * 5)


class EntityExtractorContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.modules = load_graphrag_modules()
        self.extractor = self.modules.entity.EntityExtractor()

    def test_extracts_known_technologies_case_insensitive(self) -> None:
        result = self.extractor.extract("Python, FASTAPI, Neo4j et Chroma structurent JARVIS.")
        self.assertEqual(result.technologies, ["chroma", "fastapi", "neo4j", "python"])

    def test_frontmatter_tags_are_strong_technology_signals(self) -> None:
        result = self.extractor.extract("Une note abstraite.", tags=["GraphRAG", "not-a-tech"])
        self.assertEqual(result.technologies, ["graphrag"])

    def test_technology_deduplication_and_sorted_output(self) -> None:
        result = self.extractor.extract("Python python PYTHON Neo4j", tags=["python"])
        self.assertEqual(result.technologies, ["neo4j", "python"])

    def test_detects_dotted_framework_names(self) -> None:
        result = self.extractor.extract("Le front utilise Next.js avec React et TypeScript.")
        self.assertEqual(result.technologies, ["next.js", "react", "typescript"])

    def test_detects_graph_specific_stack(self) -> None:
        result = self.extractor.extract("OpenClaw connecte Exocortex, GraphRAG, Redis et PostgreSQL.")
        self.assertEqual(result.technologies, ["exocortex", "graphrag", "openclaw", "postgresql", "redis"])

    def test_detects_person_after_french_context(self) -> None:
        result = self.extractor.extract("Plan valide avec Operator Example pour la session nocturne.")
        self.assertIn("Operator Example", result.people)

    def test_detects_person_after_title_prefix(self) -> None:
        result = self.extractor.extract("Audit par Dr. Ada Lovelace puis revue par Prof. Alan Turing.")
        self.assertIn("Ada Lovelace", result.people)
        self.assertIn("Alan Turing", result.people)

    def test_rejects_all_caps_as_person(self) -> None:
        result = self.extractor.extract("Travail avec NASA TEAM sur la note.")
        self.assertNotIn("NASA TEAM", result.people)

    def test_rejects_stopword_heading_as_person(self) -> None:
        result = self.extractor.extract("Next Steps\n\nNext Steps contient la suite.")
        self.assertNotIn("Next Steps", result.people)

    def test_wikilinks_become_concepts_when_not_entities(self) -> None:
        result = self.extractor.extract("Voir le dossier.", wikilinks=["Boucle de nuit", "Vision JARVIS"])
        self.assertEqual(result.concepts, ["Boucle de nuit", "Vision JARVIS"])

    def test_wikilinks_skip_paths_short_names_and_existing_entities(self) -> None:
        result = self.extractor.extract(
            "Python avec Operator Example.",
            wikilinks=["10_Projects/Pj_X", "A", "Python", "Operator Example", "AgentOps"],
        )
        self.assertEqual(result.concepts, ["AgentOps"])

    def test_accents_are_supported_in_people(self) -> None:
        result = self.extractor.extract("Entretien avec Émile Durand et Chloé Martin.")
        self.assertIn("Émile Durand", result.people)
        self.assertIn("Chloé Martin", result.people)


class IngestionParserContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.modules = load_graphrag_modules()
        self.ingestion = self.modules.ingestion

    def test_ring_of_system_work_project_inbox_unknown(self) -> None:
        self.assertEqual(self.ingestion._ring_of("00_System/a.md"), 1)
        self.assertEqual(self.ingestion._ring_of("10_Projects/a.md"), 2)
        self.assertEqual(self.ingestion._ring_of("39_Work/a.md"), 2)
        self.assertEqual(self.ingestion._ring_of("40_Inbox/a.md"), 3)
        self.assertEqual(self.ingestion._ring_of("99_Inbox/a.md"), 3)
        self.assertEqual(self.ingestion._ring_of("Loose/a.md"), 0)

    def test_parse_valid_frontmatter_tags_list_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            self.ingestion.VAULT_PATH = vault
            note_path = make_temp_note(
                vault,
                "10_Projects/Pj_JARVIS_World/Spec.md",
                """
                ---
                tags: [Python, GraphRAG]
                type: Blueprint
                status: Draft
                ---

                [[AgentOps]] relie les missions aux handoffs.
                """ + long_paragraph("Paragraphe"),
            )
            parsed = self.ingestion.VaultIngester()._parse_note(note_path)
            self.assertEqual(parsed.path, "10_Projects/Pj_JARVIS_World/Spec.md")
            self.assertEqual(parsed.tags, ["python", "graphrag"])
            self.assertEqual(parsed.note_type, "blueprint")
            self.assertEqual(parsed.status, "draft")
            self.assertEqual(parsed.ring, 2)

    def test_parse_comma_separated_tags_lowercases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            self.ingestion.VAULT_PATH = vault
            note_path = make_temp_note(
                vault,
                "40_Inbox/Idea.md",
                """
                ---
                tags: Python, Neo4j,  GraphRAG
                ---

                """ + long_paragraph("Corps"),
            )
            parsed = self.ingestion.VaultIngester()._parse_note(note_path)
            self.assertEqual(parsed.tags, ["python", "neo4j", "graphrag"])

    def test_bad_yaml_frontmatter_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            self.ingestion.VAULT_PATH = vault
            note_path = make_temp_note(
                vault,
                "10_Projects/Pj_Test/Broken.md",
                """
                ---
                tags: [python
                ---

                """ + long_paragraph("Corps"),
            )
            parsed = self.ingestion.VaultIngester()._parse_note(note_path)
            self.assertEqual(parsed.frontmatter, {})
            self.assertEqual(parsed.tags, [])

    def test_wikilinks_strip_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            self.ingestion.VAULT_PATH = vault
            note_path = make_temp_note(
                vault,
                "10_Projects/Pj_Test/Links.md",
                "[[AgentOps|queue agentique]] et [[JARVIS]] " + long_paragraph("Corps"),
            )
            parsed = self.ingestion.VaultIngester()._parse_note(note_path)
            self.assertEqual(parsed.wikilinks, ["AgentOps", "JARVIS"])

    def test_split_paragraphs_filters_short_blocks(self) -> None:
        paragraphs = self.ingestion.VaultIngester._split_paragraphs(
            "trop court\n\n" + long_paragraph("Bloc long")
        )
        self.assertEqual(len(paragraphs), 1)
        self.assertTrue(paragraphs[0].startswith("Bloc long"))

    def test_split_paragraphs_keeps_exact_threshold(self) -> None:
        paragraphs = self.ingestion.VaultIngester._split_paragraphs("x" * 40)
        self.assertEqual(paragraphs, ["x" * 40])

    def test_parse_uses_replacement_for_bad_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            self.ingestion.VAULT_PATH = vault
            note_path = vault / "10_Projects/Pj_Test/Bytes.md"
            note_path.parent.mkdir(parents=True, exist_ok=True)
            note_path.write_bytes(b"valid\xffinvalid\n\n" + b"a" * 50)
            parsed = self.ingestion.VaultIngester()._parse_note(note_path)
            self.assertIn("\ufffd", parsed.content)

    def test_infer_project_from_project_path(self) -> None:
        project = self.ingestion.VaultIngester._infer_project("10_Projects/Pj_GymBro/notes.md")
        self.assertEqual(project, "Pj_GymBro")

    def test_infer_project_returns_none_outside_project_ring(self) -> None:
        project = self.ingestion.VaultIngester._infer_project("40_Inbox/note.md")
        self.assertIsNone(project)

    def test_embed_to_chroma_no_paragraphs_returns_zero_no_upsert(self) -> None:
        ingester = self.ingestion.VaultIngester()
        note = self.ingestion.ParsedNote("x.md", "x", {}, "", [], [], "", "", 0, [])
        count = asyncio.run(ingester._embed_to_chroma(note))
        self.assertEqual(count, 0)
        self.assertEqual(self.modules.collection.upserts, [])

    def test_embed_to_chroma_upserts_stable_ids_and_string_metadata(self) -> None:
        ingester = self.ingestion.VaultIngester()
        note = self.ingestion.ParsedNote(
            "10_Projects/Pj_X/N.md",
            "N",
            {},
            "",
            [],
            [],
            "blueprint",
            "draft",
            2,
            ["p" * 45, "q" * 45],
        )
        count = asyncio.run(ingester._embed_to_chroma(note))
        self.assertEqual(count, 2)
        upsert = self.modules.collection.upserts[0]
        self.assertEqual(upsert["ids"], ["10_Projects/Pj_X/N.md::p0", "10_Projects/Pj_X/N.md::p1"])
        self.assertEqual(upsert["metadatas"][0]["ring"], "2")
        self.assertEqual(len(upsert["embeddings"]), 2)
        self.assertEqual(len(upsert["embeddings"][0]), self.modules.embeddings.EMBEDDING_DIMENSIONS)

    def test_local_embeddings_are_deterministic_normalized_and_accent_tolerant(self) -> None:
        first = self.modules.embeddings.embed_text("mémoire GraphRAG JARVIS")
        second = self.modules.embeddings.embed_text("memoire graphrag jarvis")
        third = self.modules.embeddings.embed_text("budget agent nocturne")
        self.assertEqual(first, second)
        self.assertNotEqual(first, third)
        self.assertAlmostEqual(sum(value * value for value in first), 1.0, places=4)

    def test_embed_to_chroma_returns_zero_on_chroma_failure(self) -> None:
        modules = load_graphrag_modules(FakeCollection(upsert_error=RuntimeError("down")))
        ingester = modules.ingestion.VaultIngester()
        note = modules.ingestion.ParsedNote("x.md", "x", {}, "", [], [], "", "", 0, ["z" * 45])
        count = asyncio.run(ingester._embed_to_chroma(note))
        self.assertEqual(count, 0)

    def test_extract_tasks_from_markdown_checkboxes(self) -> None:
        tasks = self.ingestion.VaultIngester._extract_tasks(
            "- [ ] Build GraphRAG ingester\n- [x] Add benchmark\n"
        )
        self.assertEqual(tasks[0]["text"], "Build GraphRAG ingester")
        self.assertFalse(tasks[0]["done"])
        self.assertTrue(tasks[1]["done"])


class SearchContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.modules = load_graphrag_modules()
        self.search = self.modules.search

    def test_search_uses_local_neo4j_and_chroma_config(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GRAPHRAG_NEO4J_URL": "bolt://local-neo4j:7687",
                "NEO4J_USER": "jarvis",
                "GRAPHRAG_NEO4J_PASSWORD": "secret",
                "GRAPHRAG_CHROMA_URL": "http://local-chroma:8123",
            },
        ):
            modules = load_graphrag_modules()
            modules.search.GraphRAGSearch()
        self.assertEqual(FakeDriver.driver_calls[-1]["uri"], "bolt://local-neo4j:7687")
        self.assertEqual(FakeDriver.driver_calls[-1]["auth"], ("jarvis", "secret"))
        self.assertEqual(FakeHttpClient.init_calls[-1], {"host": "local-chroma", "port": 8123})

    def test_collection_lazy_initializes_once(self) -> None:
        searcher = self.search.GraphRAGSearch()
        self.assertEqual(FakeHttpClient.collection_calls, [])
        first = searcher.collection
        second = searcher.collection
        self.assertIs(first, second)
        self.assertEqual(len(FakeHttpClient.collection_calls), 1)
        self.assertIsNone(FakeHttpClient.collection_calls[0]["embedding_function"])

    def test_semantic_search_converts_cosine_distance_to_similarity(self) -> None:
        collection = FakeCollection(
            {
                "ids": [["a", "b", "c"]],
                "documents": [["A", "B", "C"]],
                "metadatas": [[{"path": "a.md", "ring": "1"}, {"path": "b.md", "ring": "2"}, {"path": "c.md", "ring": "3"}]],
                "distances": [[0.0, 1.0, 2.0]],
            }
        )
        modules = load_graphrag_modules(collection)
        searcher = modules.search.GraphRAGSearch()
        hits = searcher._semantic_search("jarvis", 3)
        self.assertEqual([hit["semantic_score"] for hit in hits], [1.0, 0.5, 0.0])
        self.assertIn("query_embeddings", collection.queries[0])
        self.assertNotIn("query_texts", collection.queries[0])

    def test_semantic_search_caps_negative_similarity_at_zero(self) -> None:
        collection = FakeCollection(
            {
                "ids": [["a"]],
                "documents": [["A"]],
                "metadatas": [[{"path": "a.md", "ring": "1"}]],
                "distances": [[3.0]],
            }
        )
        modules = load_graphrag_modules(collection)
        hits = modules.search.GraphRAGSearch()._semantic_search("jarvis", 1)
        self.assertEqual(hits[0]["semantic_score"], 0.0)

    def test_semantic_search_handles_missing_documents_metadatas_distances(self) -> None:
        collection = FakeCollection({"ids": [["a"]]})
        modules = load_graphrag_modules(collection)
        hits = modules.search.GraphRAGSearch()._semantic_search("jarvis", 1)
        self.assertEqual(hits[0]["path"], "")
        self.assertEqual(hits[0]["snippet"], "")
        self.assertEqual(hits[0]["semantic_score"], 0.5)

    def test_semantic_search_returns_empty_when_chroma_raises(self) -> None:
        modules = load_graphrag_modules(FakeCollection(query_error=RuntimeError("chroma down")))
        hits = modules.search.GraphRAGSearch()._semantic_search("jarvis", 1)
        self.assertEqual(hits, [])

    def test_semantic_search_returns_empty_without_ids(self) -> None:
        modules = load_graphrag_modules(FakeCollection({"documents": [[]]}))
        hits = modules.search.GraphRAGSearch()._semantic_search("jarvis", 1)
        self.assertEqual(hits, [])

    def test_lexical_search_finds_vault_file_without_chroma(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            make_temp_note(
                vault,
                "10_Projects/Pj_Test/Signal.md",
                "JARVIS mémoire persistante GraphRAG Ferrari " + long_paragraph("Corps"),
            )
            modules = load_graphrag_modules(FakeCollection({"ids": [[]]}))
            modules.search.VAULT_PATH = vault
            hits = modules.search.GraphRAGSearch()._lexical_search("Ferrari GraphRAG", 5)
        self.assertEqual(hits[0]["path"], "10_Projects/Pj_Test/Signal.md")
        self.assertEqual(hits[0]["ring"], 2)

    def test_search_returns_lexical_hit_when_chroma_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            make_temp_note(
                vault,
                "99_Inbox/Memory.md",
                "Sophie Veilleux rendez-vous rédaction mémoire " + long_paragraph("Corps"),
            )
            modules = load_graphrag_modules(FakeCollection({"ids": [[]]}))
            modules.search.VAULT_PATH = vault
            searcher = modules.search.GraphRAGSearch()
            results = asyncio.run(searcher.search("Sophie Veilleux mémoire", max_results=3, expand_graph=False))
        self.assertEqual(results[0].path, "99_Inbox/Memory.md")
        self.assertEqual(results[0].source, "lexical")

    def test_search_does_not_expand_graph_when_disabled(self) -> None:
        collection = FakeCollection(
            {
                "ids": [["a"]],
                "documents": [["A" * 20]],
                "metadatas": [[{"path": "a.md", "title": "A", "ring": "1"}]],
                "distances": [[0.2]],
            }
        )
        modules = load_graphrag_modules(collection)
        searcher = modules.search.GraphRAGSearch()
        results = asyncio.run(searcher.search("agent", max_results=3, expand_graph=False))
        self.assertEqual([r.path for r in results], ["a.md"])
        self.assertEqual(len(FakeDriver.instances[-1].runs), 0)

    def test_search_does_not_expand_graph_when_no_semantic_hits(self) -> None:
        modules = load_graphrag_modules(FakeCollection({"ids": [[]]}))
        searcher = modules.search.GraphRAGSearch()
        results = asyncio.run(searcher.search("agent", max_results=3, expand_graph=True))
        self.assertEqual(results, [])
        self.assertEqual(len(FakeDriver.instances[-1].runs), 0)

    def test_search_expands_unique_seed_paths_with_cap(self) -> None:
        modules = load_graphrag_modules()
        searcher = modules.search.GraphRAGSearch()
        seed_paths = ["same.md", "same.md"] + [f"n{i}.md" for i in range(25)]
        asyncio.run(searcher._graph_expand(seed_paths, max_hops=2))
        run_paths = [run["kwargs"]["path"] for run in FakeDriver.instances[-1].runs]
        self.assertEqual(len(run_paths), modules.search.MAX_GRAPH_SEEDS)
        self.assertEqual(run_paths[0], "same.md")
        self.assertEqual(len(set(run_paths)), modules.search.MAX_GRAPH_SEEDS)

    def test_graph_expand_keeps_shortest_hop_and_seed_set(self) -> None:
        modules = load_graphrag_modules()
        searcher = modules.search.GraphRAGSearch()
        driver = FakeDriver.instances[-1]
        driver.responses = [
            [{"path": "neighbor.md", "title": "N", "ring": 2, "type": "note", "status": "draft", "hops": 2}],
            [{"path": "neighbor.md", "title": "N", "ring": 2, "type": "note", "status": "draft", "hops": 1}],
        ]
        hits = asyncio.run(searcher._graph_expand(["seed1.md", "seed2.md"], max_hops=2))
        self.assertEqual(hits["neighbor.md"].min_hops, 1)
        self.assertEqual(hits["neighbor.md"].seed_paths, {"seed1.md", "seed2.md"})

    def test_graph_expand_skips_records_without_path(self) -> None:
        modules = load_graphrag_modules()
        searcher = modules.search.GraphRAGSearch()
        FakeDriver.instances[-1].responses = [[{"title": "No path", "hops": 1}]]
        hits = asyncio.run(searcher._graph_expand(["seed.md"], max_hops=2))
        self.assertEqual(hits, {})

    def test_graph_expand_continues_after_seed_error(self) -> None:
        modules = load_graphrag_modules()
        searcher = modules.search.GraphRAGSearch()
        driver = FakeDriver.instances[-1]
        driver.errors = [RuntimeError("first seed failed"), None]
        driver.responses = [[{"path": "ok.md", "title": "OK", "hops": 1}]]
        hits = asyncio.run(searcher._graph_expand(["bad.md", "good.md"], max_hops=2))
        self.assertIn("ok.md", hits)

    def test_merge_semantic_only_score_weight(self) -> None:
        result = self.search.GraphRAGSearch()._merge_results(
            [{"path": "a.md", "title": "A", "semantic_score": 0.5, "snippet": "x", "ring": 1}],
            {},
            5,
        )
        self.assertEqual(result[0].score, 0.175)
        self.assertEqual(result[0].source, "semantic")

    def test_merge_graph_only_score_weight(self) -> None:
        graph_hit = self.search._GraphHit("g.md", "G", 2, "note", "draft", 2, {"seed.md"})
        result = self.search.GraphRAGSearch()._merge_results([], {"g.md": graph_hit}, 5)
        self.assertEqual(result[0].score, 0.075)
        self.assertEqual(result[0].source, "graph")

    def test_merge_hybrid_adds_graph_score_and_related_notes(self) -> None:
        graph_hit = self.search._GraphHit("a.md", "A", 2, "note", "draft", 1, {"seed.md"})
        result = self.search.GraphRAGSearch()._merge_results(
            [{"path": "a.md", "title": "A", "semantic_score": 0.5, "snippet": "x", "ring": 1}],
            {"a.md": graph_hit},
            5,
        )
        self.assertEqual(result[0].score, 0.325)
        self.assertEqual(result[0].source, "hybrid")
        self.assertEqual(result[0].related_notes, ["seed.md"])

    def test_merge_deduplicates_semantic_by_highest_score(self) -> None:
        result = self.search.GraphRAGSearch()._merge_results(
            [
                {"path": "a.md", "title": "A", "semantic_score": 0.2, "snippet": "", "ring": 1},
                {"path": "a.md", "title": "A", "semantic_score": 0.9, "snippet": "better", "ring": 1},
            ],
            {},
            5,
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].score, 0.315)
        self.assertEqual(result[0].snippet, "better")

    def test_merge_ignores_empty_semantic_path(self) -> None:
        result = self.search.GraphRAGSearch()._merge_results(
            [{"path": "", "title": "A", "semantic_score": 1.0, "snippet": "x", "ring": 1}],
            {},
            5,
        )
        self.assertEqual(result, [])

    def test_find_related_clamps_hops_to_range(self) -> None:
        modules = load_graphrag_modules()
        searcher = modules.search.GraphRAGSearch()
        asyncio.run(searcher.find_related("seed.md", hops=99))
        cypher = FakeDriver.instances[-1].runs[0]["cypher"]
        self.assertIn("*1..3", cypher)

    def test_find_related_maps_records_to_graph_results(self) -> None:
        modules = load_graphrag_modules()
        searcher = modules.search.GraphRAGSearch()
        FakeDriver.instances[-1].responses = [[{"path": "a.md", "title": "A", "ring": 1, "type": "note", "status": "ok", "dist": 2}]]
        results = asyncio.run(searcher.find_related("seed.md", hops=2))
        self.assertEqual(results[0].path, "a.md")
        self.assertEqual(results[0].score, 0.5)
        self.assertEqual(results[0].source, "graph")

    def test_query_graph_passes_parameters_and_returns_data(self) -> None:
        modules = load_graphrag_modules()
        searcher = modules.search.GraphRAGSearch()
        FakeDriver.instances[-1].responses = [[{"n": {"path": "a.md"}}]]
        records = asyncio.run(searcher.query_graph("MATCH (n) RETURN n", {"limit": 1}))
        self.assertEqual(records, [{"n": {"path": "a.md"}}])
        self.assertEqual(FakeDriver.instances[-1].runs[0]["kwargs"], {"parameters": {"limit": 1}})

    def test_close_closes_neo4j_driver(self) -> None:
        searcher = self.search.GraphRAGSearch()
        driver = FakeDriver.instances[-1]
        asyncio.run(searcher.close())
        self.assertTrue(driver.closed)

    def test_schema_contains_operational_memory_nodes(self) -> None:
        schema = (ROOT / "graphrag" / "schema.cypher").read_text(encoding="utf-8")
        self.assertIn("AgentMission", schema)
        self.assertIn("AgentRun", schema)
        self.assertIn("Task", schema)


class VaultToolContractTests(unittest.TestCase):
    def load_vault_tools(self):
        return load_module("vault_tools_under_test", ROOT / "skills" / "vault_tools.py")

    def test_vault_search_uses_graphrag_and_maps_results(self) -> None:
        vault_tools = self.load_vault_tools()
        fake_search = types.ModuleType("graphrag.search")

        class FakeSearchResult:
            path = "10_Projects/Pj_X/N.md"
            title = "N"
            score = 0.9
            snippet = "important"
            source = "hybrid"
            ring = 2
            note_type = "note"
            status = "draft"
            related_notes = ["seed.md"]

        class FakeGraphRAGSearch:
            async def search(self, query: str, max_results: int, expand_graph: bool):
                self.query = query
                self.max_results = max_results
                self.expand_graph = expand_graph
                return [FakeSearchResult()]

            async def close(self) -> None:
                self.closed = True

        fake_search.GraphRAGSearch = FakeGraphRAGSearch
        previous = sys.modules.get("graphrag.search", MISSING)
        sys.modules["graphrag.search"] = fake_search
        try:
            results = asyncio.run(vault_tools.vault_search("agent", max_results=1, use_graph=True))
        finally:
            if previous is MISSING:
                sys.modules.pop("graphrag.search", None)
            else:
                sys.modules["graphrag.search"] = previous
        self.assertEqual(results[0]["source"], "hybrid")
        self.assertEqual(results[0]["related"], ["seed.md"])

    def test_vault_search_falls_back_to_regex_when_graphrag_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            note = vault / "40_Inbox" / "fallback.md"
            note.parent.mkdir(parents=True)
            note.write_text("GraphRAG fallback marker\n", encoding="utf-8")
            vault_tools = self.load_vault_tools()
            vault_tools.VAULT_PATH = str(vault)

            fake_search = types.ModuleType("graphrag.search")

            class BrokenGraphRAGSearch:
                def __init__(self) -> None:
                    raise RuntimeError("offline")

            fake_search.GraphRAGSearch = BrokenGraphRAGSearch
            previous = sys.modules.get("graphrag.search", MISSING)
            sys.modules["graphrag.search"] = fake_search
            try:
                results = asyncio.run(vault_tools.vault_search("marker", max_results=5))
            finally:
                if previous is MISSING:
                    sys.modules.pop("graphrag.search", None)
                else:
                    sys.modules["graphrag.search"] = previous
        self.assertEqual(results[0]["path"], "40_Inbox/fallback.md")
        self.assertEqual(results[0]["ring"], 3)

    def test_vault_search_empty_query_never_instantiates_graphrag(self) -> None:
        vault_tools = self.load_vault_tools()
        fake_search = types.ModuleType("graphrag.search")

        class ExplodingGraphRAGSearch:
            def __init__(self) -> None:
                raise AssertionError("GraphRAG should not be instantiated for empty queries")

        fake_search.GraphRAGSearch = ExplodingGraphRAGSearch
        previous = sys.modules.get("graphrag.search", MISSING)
        sys.modules["graphrag.search"] = fake_search
        try:
            results = asyncio.run(vault_tools.vault_search("", max_results=5))
        finally:
            if previous is MISSING:
                sys.modules.pop("graphrag.search", None)
            else:
                sys.modules["graphrag.search"] = previous
        self.assertEqual(results, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
