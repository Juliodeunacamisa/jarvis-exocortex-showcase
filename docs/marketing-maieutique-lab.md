# Marketing Maieutique Lab

Marketing Factory is a future public lab, not a production SaaS claim.

## Positioning

The right framing is a creative AI marketing lab: a small architecture that explores how brand memory, campaign briefs, generated assets, and human approval can fit into one controlled pipeline.

## Source Material To Reuse Later

- The Marketing Maieutique doctrine from the private knowledge base.
- The existing private `MarketingAI` prototype branch with a Flask pipeline, mock orchestrator, mock generator, guardian, assembler, Dockerfile, and GCP setup notes.
- Sanitized n8n workflow ideas for lead research and campaign operations.

## What Must Stay Private Or Be Cleaned

- Any real RevUP strategy, finances, partner names, or contact data.
- Raw scraping workflows that imply aggressive collection of emails or social profiles.
- API tokens, OAuth credentials, Google Sheet IDs, account IDs, and real domains.
- Claims that the system is production-ready or truly connected to Vertex AI if it is still mocked.

## Recommended Public Repo

Name: `marketing-maieutique-lab`

Public framing:

> A creative AI marketing lab exploring campaign orchestration, brand-memory validation, and human-in-the-loop asset generation.

The first public version should include:

- README with honest prototype status;
- a mock pipeline that runs locally;
- `GCP_SETUP.md` as future deployment notes;
- sanitized examples;
- tests that pass without cloud credentials.
