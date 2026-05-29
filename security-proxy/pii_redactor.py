"""PII detection and masking engine.

Detects personally identifiable information (emails, French and international
phone numbers, IBANs, credit-card numbers, and SSNs) and replaces them with
type-specific placeholders while recording an audit trail of redactions.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RedactionRecord:
    """Audit record for a single redaction.

    Attributes:
        pii_type: Category of PII (e.g. ``email``, ``phone_fr``).
        original_hash: SHA-256 hex digest of the original value (never plaintext).
        position: Character offset in the original text where the PII started.
        replacement: The placeholder string that replaced the PII.
    """

    pii_type: str
    original_hash: str
    position: int
    replacement: str


# Type-specific replacement placeholders.
_PLACEHOLDERS: dict[str, str] = {
    "email": "[EMAIL-REDACTE]",
    "phone_fr": "[TEL-REDACTE]",
    "phone_intl": "[TEL-REDACTE]",
    "iban": "[IBAN-REDACTE]",
    "credit_card": "[CB-REDACTE]",
    "ssn": "[SSN-REDACTE]",
}

# Compiled PII detection patterns.
# Order matters: more specific patterns first to avoid partial matches.
_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # Email addresses
    (
        "email",
        re.compile(
            r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
        ),
    ),
    # French phone numbers: 0X XX XX XX XX or +33 X XX XX XX XX
    (
        "phone_fr",
        re.compile(
            r"(?:\+33\s?|0)[1-9](?:[\s.\-]?\d{2}){4}",
        ),
    ),
    # International phone numbers: +XX ... (at least 8 digits after country code)
    (
        "phone_intl",
        re.compile(
            r"\+\d{1,3}[\s.\-]?\d[\s.\-\d]{7,14}\d",
        ),
    ),
    # IBAN: 2 letters + 2 digits + up to 30 alphanumeric (with optional spaces)
    (
        "iban",
        re.compile(
            r"\b[A-Z]{2}\d{2}[\s]?[\dA-Z]{4}(?:[\s]?[\dA-Z]{4}){2,7}(?:[\s]?[\dA-Z]{1,4})?\b",
        ),
    ),
    # Credit-card numbers: 13-19 digits with optional separators
    (
        "credit_card",
        re.compile(
            r"\b\d{4}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{1,7}\b",
        ),
    ),
    # US SSN: XXX-XX-XXXX
    (
        "ssn",
        re.compile(
            r"\b\d{3}-\d{2}-\d{4}\b",
        ),
    ),
]


def _sha256(value: str) -> str:
    """Return the SHA-256 hex digest of *value*."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class PIIRedactor:
    """Detect and mask PII in arbitrary text.

    All redactions are logged with a SHA-256 hash of the original value
    (never the plaintext) so that auditors can verify consistency without
    exposing sensitive data.
    """

    def __init__(self) -> None:
        """Initialise the redactor (patterns are compiled at module level)."""
        logger.info("PIIRedactor initialised with %d pattern types", len(_PII_PATTERNS))

    def redact(self, text: str) -> tuple[str, list[RedactionRecord]]:
        """Find and replace all PII in *text*.

        Args:
            text: The input string to scan and redact.

        Returns:
            A tuple of ``(redacted_text, records)`` where *records* is a list
            of ``RedactionRecord`` instances describing every redaction made.
        """
        records: list[RedactionRecord] = []

        # Collect all matches first, then replace from right to left so that
        # character offsets remain valid for earlier matches.
        all_matches: list[tuple[str, re.Match[str]]] = []

        for pii_type, pattern in _PII_PATTERNS:
            for match in pattern.finditer(text):
                all_matches.append((pii_type, match))

        # Deduplicate overlapping matches: keep the longest / earliest.
        all_matches.sort(key=lambda m: (m[1].start(), -m[1].end()))
        filtered: list[tuple[str, re.Match[str]]] = []
        last_end = -1
        for pii_type, match in all_matches:
            if match.start() >= last_end:
                filtered.append((pii_type, match))
                last_end = match.end()

        # Replace from right to left to preserve offsets.
        for pii_type, match in reversed(filtered):
            original_value = match.group()
            placeholder = _PLACEHOLDERS.get(pii_type, "[PII-REDACTE]")

            record = RedactionRecord(
                pii_type=pii_type,
                original_hash=_sha256(original_value),
                position=match.start(),
                replacement=placeholder,
            )
            records.append(record)

            text = text[: match.start()] + placeholder + text[match.end() :]

        # Reverse records so they appear in document order.
        records.reverse()

        if records:
            logger.info(
                "PII redaction complete",
                extra={
                    "redaction_count": len(records),
                    "types": list({r.pii_type for r in records}),
                },
            )

        return text, records
