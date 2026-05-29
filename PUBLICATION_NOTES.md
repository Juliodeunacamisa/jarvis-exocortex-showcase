# Publication Notes

This export was prepared as a public showcase, not as a full publication of the private source system.

## Included

- Security proxy and policy examples.
- GraphRAG ingestion, search, evaluator, and course-resource utilities.
- AgentOps mission queue tools.
- WhatsApp bridge scaffolding.
- Foreman, monitoring, and vault-sync service skeletons.
- Unit tests for key contracts and fallback behavior.

## Excluded

- Real `.env` and secrets.
- Real vault content.
- Runtime logs and caches.
- Production deployment state.
- Private domains, phone numbers, email, IP addresses, and local user paths.
- Business-sensitive RevUP strategy, finances, legal docs, and meeting notes.

## Local vs Private Repo

The private `jarvis-openclaw` repository remains private. This showcase includes the local GraphRAG and AgentOps work that was not yet committed to the private GitHub `main` branch at the time of export.

## Pre-Publish Checklist

- [ ] Tests pass.
- [ ] No `.env` file exists.
- [ ] No `vault/`, `logs/`, `.DS_Store`, or `__pycache__/` directories exist.
- [ ] Secret and PII scans are clean or only show placeholder variable names.
- [ ] README states what is real, what is scaffolded, and what is private.
