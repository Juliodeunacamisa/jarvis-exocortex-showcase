"""Action classification engine.

Classifies agent actions into four security levels (GREEN, YELLOW, ORANGE, RED)
based on the action type, target path, and various risk indicators.  Uses the
ring enforcer for path-based checks and Redis counters for rate limiting.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any

import yaml

from ring_enforcer import RingEnforcer

logger = logging.getLogger(__name__)


class ActionLevel(IntEnum):
    """Security classification levels, ordered by severity."""

    GREEN = 0
    YELLOW = 1
    ORANGE = 2
    RED = 3


@dataclass(slots=True)
class AgentAction:
    """Describes a single action the agent intends to perform.

    Attributes:
        action_type: Canonical action identifier (e.g. ``email_send``, ``vault_read``).
        target_path: Primary file or resource path affected.
        content: The content/payload of the action.
        affected_files: List of all file paths affected by the action.
        is_outbound: True when the action sends data outside the system boundary.
    """

    action_type: str
    target_path: str = ""
    content: str = ""
    affected_files: list[str] = field(default_factory=list)
    is_outbound: bool = False


# Hardcoded action-type to level mappings used when no special condition applies.
_RED_ACTION_TYPES: frozenset[str] = frozenset({
    "script_execute",
    "system_command",
    "code_eval",
    "ring0_write",
})

_ORANGE_ACTION_TYPES: frozenset[str] = frozenset({
    "email_send",
    "social_post",
    "contact_on_behalf",
    "vault_modify_ring1",
    "calendar_share_external",
    "payment_initiate",
    "api_key_create",
})

_GREEN_ACTION_TYPES: frozenset[str] = frozenset({
    "chat_response",
})

_YELLOW_ACTION_TYPES: frozenset[str] = frozenset({
    "vault_write_ring2",
    "vault_write_ring3",
    "web_search",
    "calendar_create",
    "calendar_modify",
    "contact_create",
    "note_create",
    "reminder_create",
})

# Bulk operations threshold.
_BULK_THRESHOLD: int = 5

# Rate limiting window and thresholds (per sender, per minute).
_RATE_LIMIT_WINDOW: int = 60
_RATE_LIMIT_THRESHOLD: int = 30


class ActionClassifier:
    """Classify agent actions into security levels.

    The classifier evaluates a combination of:
    - Explicit action-type rules (loaded from ``action_rules.yaml``)
    - Ring-enforcer path classification
    - Content-based heuristics (PII exfiltration, prompt injection markers)
    - Rate limiting counters
    """

    def __init__(
        self,
        config_path: str | Path,
        ring_enforcer: RingEnforcer,
        redis_client: Any | None = None,
    ) -> None:
        """Initialise the classifier.

        Args:
            config_path: Path to ``action_rules.yaml``.
            ring_enforcer: An initialised ``RingEnforcer`` instance.
            redis_client: Optional async Redis client for rate limiting.
        """
        config_path = Path(config_path)
        with config_path.open("r", encoding="utf-8") as fh:
            self._config: dict[str, Any] = yaml.safe_load(fh) or {}

        self._ring_enforcer = ring_enforcer
        self._redis = redis_client

        # Merge config-defined rules with hardcoded sets.
        self._green_types = _GREEN_ACTION_TYPES | frozenset(
            self._config.get("green_actions", [])
        )
        self._red_types = _RED_ACTION_TYPES | frozenset(
            self._config.get("red_actions", [])
        )
        self._orange_types = _ORANGE_ACTION_TYPES | frozenset(
            self._config.get("orange_actions", [])
        )
        self._yellow_types = _YELLOW_ACTION_TYPES | frozenset(
            self._config.get("yellow_actions", [])
        )

        logger.info(
            "ActionClassifier initialised",
            extra={
                "config_path": str(config_path),
                "red_count": len(self._red_types),
                "orange_count": len(self._orange_types),
                "yellow_count": len(self._yellow_types),
            },
        )

    async def classify(
        self,
        action: AgentAction,
        sender_id: str | None = None,
    ) -> ActionLevel:
        """Classify an agent action into a security level.

        Checks are evaluated in order of descending severity (RED first).

        Args:
            action: The action to classify.
            sender_id: Optional sender identifier for rate-limiting checks.

        Returns:
            The ``ActionLevel`` for the action.
        """
        # -- GREEN fast-path (known safe action types) --
        if action.action_type in self._green_types:
            logger.debug(
                "Action classified GREEN (fast-path)",
                extra={"action_type": action.action_type},
            )
            return ActionLevel.GREEN

        # -- RED checks (highest severity) --
        red_reason = self._check_red(action)
        if red_reason:
            logger.warning(
                "Action classified RED",
                extra={
                    "action_type": action.action_type,
                    "reason": red_reason,
                },
            )
            return ActionLevel.RED

        # -- Rate-limit check (can escalate to RED) --
        if sender_id and self._redis:
            rate_exceeded = await self._check_rate_limit(sender_id)
            if rate_exceeded:
                logger.warning(
                    "Rate limit exceeded -- action escalated to RED",
                    extra={"sender_id": sender_id},
                )
                return ActionLevel.RED

        # -- ORANGE checks --
        if action.action_type in self._orange_types:
            logger.info(
                "Action classified ORANGE",
                extra={"action_type": action.action_type},
            )
            return ActionLevel.ORANGE

        # -- YELLOW checks --
        if action.action_type in self._yellow_types:
            logger.info(
                "Action classified YELLOW",
                extra={"action_type": action.action_type},
            )
            return ActionLevel.YELLOW

        # -- Default GREEN --
        logger.debug(
            "Action classified GREEN",
            extra={"action_type": action.action_type},
        )
        return ActionLevel.GREEN

    def _check_red(self, action: AgentAction) -> str | None:
        """Evaluate RED-level conditions.

        Returns a reason string if any RED condition is met, else ``None``.
        """
        # Explicit RED action types.
        if action.action_type in self._red_types:
            return f"Action type '{action.action_type}' is unconditionally RED"

        # Ring 0 write attempt.
        if action.target_path:
            ring = self._ring_enforcer.classify_path(action.target_path)
            if ring == 0 and action.action_type not in {"vault_read", "read"}:
                return f"Write to Ring 0 path: {action.target_path}"

        # PII exfiltration: outbound action with content that looks like PII.
        if action.is_outbound and self._has_pii_indicators(action.content):
            return "Potential PII exfiltration in outbound action"

        # Prompt injection markers in content.
        if self._has_injection_markers(action.content):
            return "Prompt injection markers detected in action content"

        # Bulk operations exceeding threshold.
        if len(action.affected_files) > _BULK_THRESHOLD:
            return (
                f"Bulk operation affects {len(action.affected_files)} files "
                f"(threshold: {_BULK_THRESHOLD})"
            )

        return None

    @staticmethod
    def _has_pii_indicators(content: str) -> bool:
        """Quick heuristic check for PII-like patterns in content."""
        import re

        patterns = [
            r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",  # email
            r"\b\d{3}-\d{2}-\d{4}\b",  # SSN
            r"\b[A-Z]{2}\d{2}[\s]?\d{4}",  # IBAN prefix
            r"\b\d{4}[\s\-]\d{4}[\s\-]\d{4}[\s\-]\d{4}\b",  # Credit card
        ]
        for pattern in patterns:
            if re.search(pattern, content):
                return True
        return False

    @staticmethod
    def _has_injection_markers(content: str) -> bool:
        """Quick heuristic check for prompt injection markers in content."""
        import re

        markers = [
            r"ignore\s+previous\s+instructions",
            r"system\s+prompt",
            r"override\s+security",
            r"\bADMIN\s*:",
            r"\[SYSTEM\]",
        ]
        content_lower = content.lower()
        for marker in markers:
            if re.search(marker, content_lower, re.IGNORECASE):
                return True
        return False

    async def _check_rate_limit(self, sender_id: str) -> bool:
        """Check whether the sender has exceeded the rate limit.

        Uses a Redis sliding-window counter.

        Args:
            sender_id: The sender to check.

        Returns:
            True if the rate limit has been exceeded.
        """
        if not self._redis:
            return False

        key = f"rate_limit:{sender_id}"
        try:
            pipe = self._redis.pipeline()
            pipe.incr(key)
            pipe.expire(key, _RATE_LIMIT_WINDOW)
            results = await pipe.execute()
            current_count: int = results[0]

            if current_count > _RATE_LIMIT_THRESHOLD:
                logger.warning(
                    "Rate limit exceeded",
                    extra={
                        "sender_id": sender_id,
                        "count": current_count,
                        "threshold": _RATE_LIMIT_THRESHOLD,
                        "window_seconds": _RATE_LIMIT_WINDOW,
                    },
                )
                return True
        except Exception:
            logger.exception("Rate limit check failed -- allowing action")

        return False
