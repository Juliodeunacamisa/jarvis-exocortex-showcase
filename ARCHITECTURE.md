# Architecture

JARVIS is structured as a personal AI operating system with a strict boundary between the assistant, the private vault, and external actions.

## Core Flow

1. The operator sends a request through WhatsApp or a local interface.
2. The message enters the security proxy.
3. The proxy classifies the action as green, yellow, orange, or red.
4. Approved actions call skills for vault search, memory, web reading, AgentOps, Foreman, or messaging.
5. GraphRAG retrieves context from a local knowledge graph and vector store.
6. Monitoring records anomalies and can trigger the kill switch.

## Safety Model

The vault is split into four rings:

| Ring | Policy | Examples |
| --- | --- | --- |
| Ring 0 | Read-only | identity, dashboards, legal, finance, security configs |
| Ring 1 | Append-only | logs, meeting notes, admin notes |
| Ring 2 | Read/write with logging | active project workspaces and technical notes |
| Ring 3 | Sandbox | inbox, archives, attachments |

External-facing actions require approval. Credential access, filesystem escape, instruction override, PII exfiltration, and bulk destructive operations are blocked.

## Memory Layer

GraphRAG combines:

- Markdown note ingestion from a mounted vault;
- Neo4j nodes for notes, tags, projects, people, technologies, and operational memory;
- Chroma paragraph embeddings for semantic recall;
- lexical fallback for exact facts, names, dates, and status queries;
- a model-free evaluator for hit@5, MRR, and latency checks.

## AgentOps

AgentOps is a file-based mission queue. It lets JARVIS prepare structured handoffs for other agents or humans without immediately granting production access or spending API credits. Missions include scope, context, success criteria, risk, budget policy, and expected handoff.

## Foreman

Foreman is an escalation path for autonomous implementation. It parses blueprints, tracks budget, manages tasks, and verifies outcomes. In the public showcase, it should be read as scaffolding rather than a production guarantee.
