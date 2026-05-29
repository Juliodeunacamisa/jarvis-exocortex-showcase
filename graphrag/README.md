# JARVIS GraphRAG

GraphRAG is the memory substrate for JARVIS. It is not the LLM. It is the local
retrieval layer that turns the EXOCORTEX vault into:

- Chroma paragraph retrieval for semantic recall;
- Neo4j graph traversal for links, tags, projects, technologies, people, concepts;
- lexical fallback for exact personal facts, dates, names, counters, and project status;
- operational memory nodes for tasks, AgentOps missions, and handoffs.

No OpenRouter, Anthropic, OpenAI, Gemini, or other LLM API call is required for
indexing or evaluation.

## Services

The Docker service `graphrag-ingester` owns the live index:

1. waits for Neo4j and Chroma;
2. applies `schema.cypher`;
3. runs a full ingestion of the mounted vault;
4. polls Markdown changes and incrementally updates Neo4j + Chroma;
5. periodically runs a full reconciliation.

Local compose mounts the real EXOCORTEX by default:

```bash
VAULT_HOST_PATH=/path/to/EXOCORTEX \
docker compose up -d neo4j chroma graphrag-ingester
```

Server compose keeps the existing default:

```bash
VAULT_HOST_PATH=/opt/jarvis/vault \
docker compose -f docker-compose.server.yml up -d neo4j chroma graphrag-ingester
```

## Evaluation

Use the live evaluator as the judge, not vibes:

```bash
python3 -B -m graphrag.live_eval
```

A useful GraphRAG must beat or complement the lexical baseline:

- Neo4j notes should roughly match the Markdown file count.
- Chroma paragraphs should be greater than the note count.
- GraphRAG `hit@5` should be at least as good as lexical on conceptual queries.
- Average GraphRAG latency should stay below about 500-1000 ms for interactive use.

If GraphRAG loses to lexical search on most queries, use lexical-first retrieval
and treat GraphRAG as a second-stage context expander until the schema and
ingestion rules improve.

## Course Folder Reconciliation

Use the bulk course importer when course PDFs, PowerPoints, Word files, and
spreadsheets are already downloaded in a local folder, including iCloud Drive.
It writes a Markdown plan and JSON manifest in dry-run mode by default:

```bash
python3 -B -m graphrag.course_bulk_import \
  --source "/path/to/downloaded/course/folder" \
  --vault /path/to/EXOCORTEX \
  --output /tmp/import_cours_plan.md
```

The plan classifies files as exact duplicates, possible duplicates, ghost-link
repairs, new course resources, unsorted review items, or unreadable files.
After review, copy files into a safe staging batch:

```bash
python3 -B -m graphrag.course_bulk_import \
  --source "/path/to/downloaded/course/folder" \
  --vault /path/to/EXOCORTEX \
  --output /tmp/import_cours_plan.md \
  --apply --copy-mode staged
```

For a surgical repair pass, only copy files that exactly match broken Obsidian
resource links:

```bash
python3 -B -m graphrag.course_bulk_import \
  --source "/path/to/downloaded/course/folder" \
  --vault /path/to/EXOCORTEX \
  --output /tmp/import_cours_repairs.md \
  --apply --copy-mode repairs
```

## Source Enrichment For Course Memory

Use the resource enricher after a course folder has attachments in Obsidian.
It extracts full PPTX/PDF/DOCX text into Markdown files that GraphRAG can index,
and can convert PPT/PPTX files into PDF previews for Obsidian.

```bash
python3 -B -m graphrag.course_resource_enrich \
  --course-dir /path/to/EXOCORTEX/30_Resources/Res_Laval_Courses/Approvisionnement_Partenariats \
  --output /tmp/approvisionnement_resource_enrich.md \
  --apply --convert-pdf --prune-stale
```

The generated `Text_Extracts/*.md` files are the durable memory layer. The
original PPTX/PDF/DOCX files remain attached for source fidelity, while PDF
previews make slide decks readable inside Obsidian.
