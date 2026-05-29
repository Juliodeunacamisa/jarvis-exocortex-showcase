# Security Notes

This repository is public-safe by design, but the original private system is not public. Do not publish a real deployment without a separate security review.

## Public-Safe Guarantees For This Showcase

- No `.env` file is included.
- The real vault is excluded.
- Logs, runtime data, Python caches, and macOS metadata are excluded.
- Real domains, emails, phone numbers, IPs, and local filesystem paths are replaced with placeholders.
- Credentials in `.env.example` are placeholders only.

## Production Risks

The architecture can interact with private notes, messaging, web access, and model APIs. In a real deployment, these are high-risk capabilities. Keep these controls enabled:

- ring-based access enforcement;
- PII redaction before outbound messages;
- canary token checks;
- explicit approval for external sends, purchases, deploys, and social posting;
- blocked access to credentials and files outside the vault mount;
- kill-switch monitoring.

## Before Deploying

1. Review every value in `.env`.
2. Use a dedicated service account and least-privilege credentials.
3. Keep the private vault out of Git.
4. Run tests and exposure scans.
5. Start with read-only capabilities before enabling write or external actions.

## Reporting

This is a personal showcase repo. If you find a security issue in the public code, open an issue with a minimal description and no secrets.
