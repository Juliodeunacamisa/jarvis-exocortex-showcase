"""Output PII redaction for outbound messages.

Scans LLM output for personally identifiable information and redacts it
before the content is sent outside the system boundary.  Internal messages
are passed through unmodified.  A PII whitelist (e.g. the user's own
sender identity) can be loaded to avoid redacting known-safe values.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from pii_redactor import PIIRedactor, RedactionRecord

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PIIMatch:
    """A single PII occurrence found in content.

    Attributes:
        pii_type: Category of PII (e.g. ``email``, ``phone_fr``).
        value: The matched PII string.
        start_pos: Start character offset in the scanned text.
        end_pos: End character offset in the scanned text.
    """

    pii_type: str
    value: str
    start_pos: int
    end_pos: int


class OutputSanitizer:
    """Sanitise LLM output by redacting PII for outbound messages.

    For outbound content (``is_outbound=True``), all PII is redacted except
    values that appear on a configured whitelist (typically the sender's own
    identity).  Internal content is returned as-is.
    """

    def __init__(
        self,
        ring_config_path: str | Path | None = None,
        pii_whitelist_path: str | Path | None = None,
    ) -> None:
        """Initialise the output sanitiser.

        Args:
            ring_config_path: Path to ``ring_config.yaml`` for PII pattern config.
            pii_whitelist_path: Path to ``pii_whitelist.yaml`` for whitelisted values.
        """
        self._redactor = PIIRedactor()
        self._whitelist: set[str] = set()

        # Load whitelist if available.
        if pii_whitelist_path:
            wl_path = Path(pii_whitelist_path)
            if wl_path.exists():
                with wl_path.open("r", encoding="utf-8") as fh:
                    raw: dict[str, Any] = yaml.safe_load(fh) or {}
                whitelist_entries: list[str] = raw.get("whitelist", [])
                self._whitelist = {str(entry).strip() for entry in whitelist_entries}
                logger.info(
                    "PII whitelist loaded",
                    extra={
                        "path": str(wl_path),
                        "entry_count": len(self._whitelist),
                    },
                )
            else:
                logger.warning(
                    "PII whitelist file not found -- no exceptions will apply",
                    extra={"path": str(wl_path)},
                )

        # Load extra PII configuration from ring_config if provided.
        if ring_config_path:
            rc_path = Path(ring_config_path)
            if rc_path.exists():
                with rc_path.open("r", encoding="utf-8") as fh:
                    ring_cfg: dict[str, Any] = yaml.safe_load(fh) or {}
                # Future: extend patterns from ring_config.yaml PII section.
                pii_section = ring_cfg.get("pii_patterns", {})
                if pii_section:
                    logger.info(
                        "Additional PII patterns loaded from ring_config",
                        extra={"pattern_count": len(pii_section)},
                    )

        logger.info("OutputSanitizer initialised")

    def sanitize(self, content: str, is_outbound: bool) -> str:
        """Sanitise content, redacting PII if it is outbound.

        Args:
            content: The text to sanitise.
            is_outbound: Whether the content will leave the system boundary.

        Returns:
            The (possibly redacted) text.
        """
        if not is_outbound:
            logger.debug("Internal content -- skipping PII redaction")
            return content

        # First pass: redact using the standard redactor.
        redacted_text, records = self._redactor.redact(content)

        # Second pass: restore whitelisted values.
        # Since the redactor replaces PII with placeholders, we need to check
        # the original content for whitelisted values and put them back.
        if self._whitelist and records:
            redacted_text = self._restore_whitelisted(content, redacted_text, records)

        if records:
            logger.info(
                "Outbound PII redaction complete",
                extra={
                    "redaction_count": len(records),
                    "types": list({r.pii_type for r in records}),
                },
            )

        return redacted_text

    def scan_for_pii(self, content: str) -> list[PIIMatch]:
        """Scan content for PII without redacting.

        Args:
            content: The text to scan.

        Returns:
            A list of ``PIIMatch`` instances describing each occurrence.
        """
        import re

        from pii_redactor import _PII_PATTERNS

        matches: list[PIIMatch] = []
        for pii_type, pattern in _PII_PATTERNS:
            for m in pattern.finditer(content):
                matches.append(
                    PIIMatch(
                        pii_type=pii_type,
                        value=m.group(),
                        start_pos=m.start(),
                        end_pos=m.end(),
                    )
                )

        matches.sort(key=lambda x: x.start_pos)
        return matches

    def _restore_whitelisted(
        self,
        original: str,
        redacted: str,
        records: list[RedactionRecord],
    ) -> str:
        """Put back whitelisted PII values that were redacted.

        Compares redaction records against the whitelist using the original
        text to extract the matched value and restore it.

        Args:
            original: The original (pre-redaction) text.
            redacted: The redacted text.
            records: The list of redaction records.

        Returns:
            The redacted text with whitelisted values restored.
        """
        result = redacted
        for record in reversed(records):
            # Extract original value from the original text.
            # We need to find the original value at the recorded position.
            # This is an approximation -- works best when the text before the
            # redaction point hasn't shifted.
            original_value = self._extract_original_value(original, record)
            if original_value and original_value.strip() in self._whitelist:
                # Replace the placeholder back with the original value.
                result = result.replace(record.replacement, original_value, 1)
                logger.debug(
                    "Restored whitelisted PII",
                    extra={"pii_type": record.pii_type},
                )

        return result

    @staticmethod
    def _extract_original_value(original: str, record: RedactionRecord) -> str | None:
        """Attempt to extract the original PII value using position data.

        Args:
            original: The original text.
            record: A redaction record with position information.

        Returns:
            The original PII string, or None if extraction fails.
        """
        import re

        from pii_redactor import _PII_PATTERNS

        # Find the PII pattern for this type and search near the recorded position.
        for pii_type, pattern in _PII_PATTERNS:
            if pii_type == record.pii_type:
                # Search in a window around the recorded position.
                start = max(0, record.position - 5)
                end = min(len(original), record.position + 100)
                window = original[start:end]
                m = pattern.search(window)
                if m:
                    return m.group()

        return None
