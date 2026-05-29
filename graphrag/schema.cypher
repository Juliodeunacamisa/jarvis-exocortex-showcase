// ============================================================
// GraphRAG Neo4j Schema  --  Exocortex Knowledge Graph
// ============================================================
// This file defines node labels, relationship types, constraints,
// and indexes for the vault knowledge graph.
//
// Run against a fresh Neo4j database:
//   cat schema.cypher | cypher-shell -u neo4j -p <password>
// ============================================================

// ── Node types ──────────────────────────────────────────────
//
// :Note       Primary entity -- one per .md file in the vault.
//   {id, title, path, type, status, ring, last_update, created}
//
// :Tag        Keyword tag extracted from YAML frontmatter.
//   {name}
//
// :Person     Named individual mentioned in note content.
//   {name}
//
// :Technology Programming language, framework, tool, or service.
//   {name}
//
// :Project    Top-level project (maps to 10_Projects/Pj_* dirs).
//   {name, status}
//
// :Concept    Abstract concept or topic linked via wikilinks.
//   {name}
//
// :Task       Markdown checklist item extracted from a note.
//   {id, text, done, line, path}
//
// :AgentMission
//   AgentOps mission contract extracted from mission frontmatter.
//   {id, status, created_by, recommended_agent, risk, budget_policy, path}
//
// :AgentRun
//   Agent handoff/review run extracted from handoff frontmatter.
//   {id, mission_id, agent, status, path, created_at}

// ── Relationship types ──────────────────────────────────────
//
// (:Note)-[:LINKS_TO]->(:Note)
//     Derived from Obsidian [[wikilinks]] in Markdown body.
//
// (:Note)-[:TAGGED_WITH]->(:Tag)
//     Derived from YAML frontmatter `tags` list.
//
// (:Note)-[:MENTIONS]->(:Person | :Technology | :Concept)
//     Derived from NER entity extraction on body text.
//
// (:Note)-[:PART_OF]->(:Project)
//     Inferred from vault path: 10_Projects/Pj_XXX/**
//
// (:Project)-[:USES]->(:Technology)
//     Inferred from tags and content of notes within the project.
//
// (:Note)-[:CONTAINS_TASK]->(:Task)
//     Derived from Markdown checkboxes.
//
// (:Note)-[:DESCRIBES_MISSION]->(:AgentMission)
//     Derived from AgentOps mission frontmatter.
//
// (:Note)-[:REPORTS_RUN]->(:AgentRun)-[:FOR_MISSION]->(:AgentMission)
//     Derived from AgentOps handoff frontmatter.

// ── Constraints (uniqueness + existence) ────────────────────

CREATE CONSTRAINT note_path IF NOT EXISTS
  FOR (n:Note) REQUIRE n.path IS UNIQUE;

CREATE CONSTRAINT tag_name IF NOT EXISTS
  FOR (t:Tag) REQUIRE t.name IS UNIQUE;

CREATE CONSTRAINT person_name IF NOT EXISTS
  FOR (p:Person) REQUIRE p.name IS UNIQUE;

CREATE CONSTRAINT tech_name IF NOT EXISTS
  FOR (t:Technology) REQUIRE t.name IS UNIQUE;

CREATE CONSTRAINT concept_name IF NOT EXISTS
  FOR (c:Concept) REQUIRE c.name IS UNIQUE;

CREATE CONSTRAINT project_name IF NOT EXISTS
  FOR (p:Project) REQUIRE p.name IS UNIQUE;

CREATE CONSTRAINT task_id IF NOT EXISTS
  FOR (t:Task) REQUIRE t.id IS UNIQUE;

CREATE CONSTRAINT agent_mission_id IF NOT EXISTS
  FOR (m:AgentMission) REQUIRE m.id IS UNIQUE;

CREATE CONSTRAINT agent_run_id IF NOT EXISTS
  FOR (r:AgentRun) REQUIRE r.id IS UNIQUE;

// ── Indexes (for fast lookups) ──────────────────────────────

CREATE INDEX note_type IF NOT EXISTS
  FOR (n:Note) ON (n.type);

CREATE INDEX note_status IF NOT EXISTS
  FOR (n:Note) ON (n.status);

CREATE INDEX note_ring IF NOT EXISTS
  FOR (n:Note) ON (n.ring);

CREATE INDEX note_last_update IF NOT EXISTS
  FOR (n:Note) ON (n.last_update);

CREATE INDEX project_status IF NOT EXISTS
  FOR (p:Project) ON (p.status);

CREATE INDEX task_done IF NOT EXISTS
  FOR (t:Task) ON (t.done);

CREATE INDEX agent_mission_status IF NOT EXISTS
  FOR (m:AgentMission) ON (m.status);

CREATE INDEX agent_run_status IF NOT EXISTS
  FOR (r:AgentRun) ON (r.status);
