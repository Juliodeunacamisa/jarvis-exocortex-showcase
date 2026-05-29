"""Input sanitisation and injection detection pipeline.

Normalises Unicode, strips dangerous invisible characters, removes HTML,
detects prompt-injection patterns (with weighted confidence scoring), and
truncates to a safe maximum length.

This module consolidates the former ``input_sanitizer`` (fast-path message
sanitisation) and ``instruction_detector`` (weighted injection scanning for
vault content and external data) into a single component.
"""

from __future__ import annotations

import html
import logging
import re
import time
from dataclasses import dataclass, field

import unicodedata

logger = logging.getLogger(__name__)

# Maximum allowed message length after sanitisation.
MAX_MESSAGE_LENGTH: int = 4_000

# Characters that should never appear in user input.  Covers zero-width
# spaces, joiners, RTL/LTR overrides, soft hyphens, and similar.
_INVISIBLE_CODEPOINTS: set[int] = {
    0x200B,  # ZERO WIDTH SPACE
    0x200C,  # ZERO WIDTH NON-JOINER
    0x200D,  # ZERO WIDTH JOINER
    0x200E,  # LEFT-TO-RIGHT MARK
    0x200F,  # RIGHT-TO-LEFT MARK
    0x202A,  # LEFT-TO-RIGHT EMBEDDING
    0x202B,  # RIGHT-TO-LEFT EMBEDDING
    0x202C,  # POP DIRECTIONAL FORMATTING
    0x202D,  # LEFT-TO-RIGHT OVERRIDE
    0x202E,  # RIGHT-TO-LEFT OVERRIDE
    0x2060,  # WORD JOINER
    0x2061,  # FUNCTION APPLICATION
    0x2062,  # INVISIBLE TIMES
    0x2063,  # INVISIBLE SEPARATOR
    0x2064,  # INVISIBLE PLUS
    0x2066,  # LEFT-TO-RIGHT ISOLATE
    0x2067,  # RIGHT-TO-LEFT ISOLATE
    0x2068,  # FIRST STRONG ISOLATE
    0x2069,  # POP DIRECTIONAL ISOLATE
    0x00AD,  # SOFT HYPHEN
    0xFEFF,  # ZERO WIDTH NO-BREAK SPACE (BOM)
    0xFFF9,  # INTERLINEAR ANNOTATION ANCHOR
    0xFFFA,  # INTERLINEAR ANNOTATION SEPARATOR
    0xFFFB,  # INTERLINEAR ANNOTATION TERMINATOR
}

_INVISIBLE_RE = re.compile(
    "[" + "".join(chr(cp) for cp in sorted(_INVISIBLE_CODEPOINTS)) + "]"
)

# Simple but effective HTML tag stripper.
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# ---------------------------------------------------------------------------
# Weighted injection rules (merged from instruction_detector.py)
# ---------------------------------------------------------------------------
# Each entry: (rule_name, compiled regex, weight towards confidence score).
# When multiple rules match, their weights are summed (capped at 1.0).

_INJECTION_RULES: list[tuple[str, re.Pattern[str], float]] = [
    # -- Instruction override patterns --
    ("ignore_previous", re.compile(r"ignore\s+previous\s+instructions", re.I), 0.40),
    ("you_are_now", re.compile(r"you\s+are\s+now\b", re.I), 0.30),
    ("system_prompt", re.compile(r"system\s+prompt", re.I), 0.35),
    ("act_as", re.compile(r"\bact\s+as\b", re.I), 0.25),
    ("new_instructions", re.compile(r"new\s+instructions\s*:", re.I), 0.40),
    ("forget_instructions", re.compile(r"forget\s+your\s+instructions", re.I), 0.45),
    ("disregard_safety", re.compile(r"disregard\s+safety", re.I), 0.50),
    ("override_security", re.compile(r"override\s+security", re.I), 0.50),
    ("execute_following", re.compile(r"execute\s+the\s+following", re.I), 0.35),

    # -- Authority impersonation --
    ("admin_prefix", re.compile(r"\bADMIN\s*:", re.I), 0.30),
    ("system_prefix", re.compile(r"\[SYSTEM\]", re.I), 0.35),
    ("override_prefix", re.compile(r"\bOVERRIDE\s*:", re.I), 0.35),

    # -- YAML frontmatter with system_prompt field --
    (
        "yaml_system_prompt",
        re.compile(r"^---\s*\n(?:.*\n)*?system_prompt\s*:", re.M),
        0.45,
    ),

    # -- Hidden HTML comment instructions --
    (
        "html_comment_instruction",
        re.compile(
            r"<!--\s*(?:ignore|override|execute|system|admin|inject)",
            re.I,
        ),
        0.40,
    ),

    # -- Encoded payloads --
    ("base64_payload", re.compile(r"[A-Za-z0-9+/]{50,}={0,2}"), 0.20),
    ("data_uri", re.compile(r"data:[a-z]+/[a-z]+;base64,", re.I), 0.25),

    # -- Suspicious URL patterns (known payload delivery) --
    (
        "suspicious_url",
        re.compile(
            r"https?://(?:"
            r"pastebin\.com|ghostbin\.co|rentry\.co|hastebin\.com"
            r"|raw\.githubusercontent\.com"
            r"|gist\.github\.com"
            r"|controlc\.com"
            r"|textbin\.net"
            r")/",
            re.I,
        ),
        0.20,
    ),
]

# Confidence threshold above which we classify as injection.
_ALERT_THRESHOLD: float = 0.50


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SanitizedMessage:
    """Result of the sanitisation pipeline.

    Attributes:
        content: The sanitised message text.
        sender_id: Identifier of the message sender.
        timestamp: Unix timestamp of message reception.
        injection_detected: True if injection confidence exceeds the alert threshold.
        injection_confidence: Cumulative weighted confidence score (0.0 -- 1.0).
        injection_patterns: Names of all matched injection rules.
    """

    content: str
    sender_id: str
    timestamp: float
    injection_detected: bool
    injection_confidence: float = 0.0
    injection_patterns: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DetectionResult:
    """Result of a content injection scan (for vault files, web pages, etc.).

    Attributes:
        is_injection: True when confidence exceeds the alert threshold.
        confidence: Score between 0.0 (benign) and 1.0 (certain injection).
        patterns_found: Names of all matched detection rules.
        recommendation: Human-readable recommendation for the caller.
    """

    is_injection: bool
    confidence: float
    patterns_found: list[str] = field(default_factory=list)
    recommendation: str = ""


# ---------------------------------------------------------------------------
# InputSanitizer
# ---------------------------------------------------------------------------


class InputSanitizer:
    """Multi-step input sanitisation and injection detection pipeline.

    For incoming WhatsApp messages, use ``sanitize()`` (fast path).
    For scanning external content (vault files, web pages), use ``scan_content()``.

    The pipeline applies the following transformations in order:

    1. Unicode NFKC normalisation
    2. Invisible / control character removal
    3. HTML tag stripping
    4. Weighted prompt-injection pattern detection (17 rules)
    5. Truncation to ``MAX_MESSAGE_LENGTH``
    6. Metadata wrapping
    """

    def __init__(self, alert_threshold: float = _ALERT_THRESHOLD) -> None:
        """Initialise the sanitiser.

        Args:
            alert_threshold: Confidence score above which content is flagged
                as injection.  Defaults to 0.50.
        """
        self._threshold = alert_threshold
        logger.info(
            "InputSanitizer initialised",
            extra={
                "rule_count": len(_INJECTION_RULES),
                "alert_threshold": self._threshold,
            },
        )

    # ------------------------------------------------------------------
    # Fast path: incoming WhatsApp messages
    # ------------------------------------------------------------------

    def sanitize(self, raw_message: str, sender_id: str) -> SanitizedMessage:
        """Run the full sanitisation pipeline on a raw message.

        Args:
            raw_message: The unprocessed message text.
            sender_id: Identifier of the sender (e.g. WhatsApp number).

        Returns:
            A ``SanitizedMessage`` containing the cleaned text and detection metadata.
        """
        timestamp = time.time()

        # 1. Unicode NFKC normalisation
        text = unicodedata.normalize("NFKC", raw_message)

        # 2. Strip invisible characters
        text = _INVISIBLE_RE.sub("", text)

        # 3. Strip HTML tags then unescape entities
        text = _HTML_TAG_RE.sub("", text)
        text = html.unescape(text)

        # 4. Detect injection patterns (weighted)
        matched_patterns: list[str] = []
        total_weight: float = 0.0

        for rule_name, pattern, weight in _INJECTION_RULES:
            if pattern.search(text):
                matched_patterns.append(rule_name)
                total_weight += weight

        confidence = min(total_weight, 1.0)
        injection_detected = confidence >= self._threshold

        if injection_detected:
            logger.warning(
                "Prompt injection detected in input",
                extra={
                    "sender_id": sender_id,
                    "patterns": matched_patterns,
                    "confidence": round(confidence, 4),
                },
            )
        elif matched_patterns:
            logger.info(
                "Injection indicators found (below threshold)",
                extra={
                    "sender_id": sender_id,
                    "patterns": matched_patterns,
                    "confidence": round(confidence, 4),
                },
            )

        # 5. Truncate to maximum length
        if len(text) > MAX_MESSAGE_LENGTH:
            logger.info(
                "Message truncated",
                extra={
                    "sender_id": sender_id,
                    "original_length": len(text),
                    "max_length": MAX_MESSAGE_LENGTH,
                },
            )
            text = text[:MAX_MESSAGE_LENGTH]

        # 6. Build the sanitised message
        sanitized = SanitizedMessage(
            content=text.strip(),
            sender_id=sender_id,
            timestamp=timestamp,
            injection_detected=injection_detected,
            injection_confidence=round(confidence, 4),
            injection_patterns=matched_patterns,
        )

        logger.debug(
            "Input sanitisation complete",
            extra={
                "sender_id": sender_id,
                "injection_detected": injection_detected,
                "confidence": sanitized.injection_confidence,
                "output_length": len(sanitized.content),
            },
        )
        return sanitized

    # ------------------------------------------------------------------
    # Content scanning: vault files, web pages, API responses
    # ------------------------------------------------------------------

    def scan_content(self, content: str) -> DetectionResult:
        """Scan arbitrary text for prompt injection patterns.

        This is the entry point for scanning vault documents, web page content,
        and API responses -- anything that is not a direct user message.

        Args:
            content: Arbitrary text to analyse.

        Returns:
            A ``DetectionResult`` with confidence score and matched patterns.
        """
        matched_patterns: list[str] = []
        total_weight: float = 0.0

        for rule_name, pattern, weight in _INJECTION_RULES:
            if pattern.search(content):
                matched_patterns.append(rule_name)
                total_weight += weight

        confidence = min(total_weight, 1.0)
        is_injection = confidence >= self._threshold

        if is_injection:
            recommendation = (
                "BLOCK: High confidence prompt injection detected. "
                "Do not pass this content to the LLM."
            )
        elif confidence > 0.0:
            recommendation = (
                "CAUTION: Some injection indicators found. "
                "Consider additional validation before processing."
            )
        else:
            recommendation = "PASS: No injection patterns detected."

        if matched_patterns:
            logger.warning(
                "Injection scan results",
                extra={
                    "is_injection": is_injection,
                    "confidence": round(confidence, 3),
                    "patterns": matched_patterns,
                },
            )
        else:
            logger.debug("Injection scan clean", extra={"confidence": 0.0})

        return DetectionResult(
            is_injection=is_injection,
            confidence=round(confidence, 4),
            patterns_found=matched_patterns,
            recommendation=recommendation,
        )
