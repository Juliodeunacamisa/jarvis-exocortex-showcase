# JARVIS Exocortex Showcase

JARVIS is a public, sanitized showcase of a personal AI operating system: a local-first assistant that connects a knowledge vault, a retrieval layer, a security proxy, messaging, monitoring, and task delegation.

This repository is not a dump of a private assistant. It is the cleaned engineering skeleton: enough to inspect the architecture, tests, and safety model without exposing the operator's real vault, phone number, domains, credentials, or business notes.

## What This Demonstrates

- **Personal AI OS architecture**: a modular assistant built around an Obsidian-style vault and tool-based skills.
- **GraphRAG memory substrate**: Markdown ingestion, Neo4j graph modeling, Chroma paragraph recall, lexical fallback, and live evaluation.
- **Security proxy**: ring-based access control, PII redaction, canary tokens, action classification, approval queues, and kill-switch monitoring.
- **AgentOps relay**: file-based mission queues for delegating work to coding/research agents without immediately spending API credits.
- **Messaging interface**: a WhatsApp bridge with sender validation, voice transcription hooks, and optional voice replies.
- **Foreman service**: blueprint parsing and autonomous task execution scaffolding with budget tracking and verification.

## Architecture

```mermaid
flowchart LR
    User["Operator"] --> WA["WhatsApp Bridge"]
    WA --> Proxy["Security Proxy"]
    Proxy --> Skills["Skill Layer"]
    Skills --> Vault["Knowledge Vault"]
    Skills --> AgentOps["AgentOps Mission Queue"]
    Skills --> Foreman["Foreman Executor"]
    Vault --> Graph["GraphRAG Ingestion"]
    Graph --> Neo4j["Neo4j Graph"]
    Graph --> Chroma["Chroma Vectors"]
    Skills --> Search["GraphRAG Search"]
    Search --> Neo4j
    Search --> Chroma
    Proxy --> Monitor["Monitoring + Kill Switch"]
```

## Repository Map

| Area | Purpose |
| --- | --- |
| `security-proxy/` | Tool routing, ring enforcement, approval queues, PII redaction, model tiering |
| `graphrag/` | Vault ingestion, embeddings, graph schema, retrieval, live evaluator |
| `skills/` | Assistant tools for vault, memory, search, productivity, AgentOps, and messaging |
| `whatsapp-bridge/` | Inbound/outbound WhatsApp handling, sender auth, audio transcription, voice replies |
| `foreman/` | Blueprint execution service, cost tracking, verification, sandbox helpers |
| `monitoring/` | Anomaly detection, daily digest, kill switch |
| `vault-sync/` | Vault synchronization and memory manager scaffolding |
| `config/` | Sanitized policy examples for rings, actions, web access, proactive tasks |

## What Works Here

- Unit tests for the security proxy, JARVIS integration behavior, GraphRAG contracts, and fallback paths.
- A sanitized Docker Compose topology for local inspection.
- A model-free GraphRAG evaluator that compares graph/vector recall against lexical search.
- A file-based AgentOps queue design that is useful even without external API spend.

## What Is Deliberately Private

- The real knowledge vault.
- The real `.env` file and API credentials.
- Real domains, phone numbers, account IDs, production IPs, and personal email.
- Business-sensitive notes, finances, legal docs, meeting transcripts, and private strategy.
- Any production deployment state.

## Quick Local Inspection

This repo is best reviewed as architecture and code. To run the Python contract tests:

```bash
python3 -m unittest test_jarvis_fixes.py test_graphrag_contracts.py
```

To inspect the sanitized service topology:

```bash
docker compose config
```

To adapt it for a real deployment, copy `.env.example` to `.env`, replace every placeholder, and review `SECURITY.md` first.

## Status

This is a recruiter-facing showcase extracted from a private working system. The private source system remains private; this version is intentionally anonymized and trimmed for public review.
