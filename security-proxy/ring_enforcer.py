"""Ring-based access control enforcement.

Implements a four-ring security model (0-3) where lower ring numbers indicate
higher sensitivity.  File paths are classified into rings using glob patterns
loaded from ``ring_config.yaml``, and access decisions are made based on the
ring level and requested operation.
"""

from __future__ import annotations

import fnmatch
import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)


class Operation(str, Enum):
    """File system operations that can be requested."""

    READ = "read"
    WRITE = "write"
    APPEND = "append"
    CREATE = "create"
    DELETE = "delete"
    EXECUTE = "execute"


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """Result of an access control check.

    Attributes:
        allowed: Whether the operation is permitted (possibly with conditions).
        ring: The ring number the target path belongs to.
        requires_approval: Whether an Orange-level approval is needed.
        reason: Human-readable explanation of the decision.
        log_level: Recommended log level for auditing (``debug``, ``info``, ``warning``, ``error``).
    """

    allowed: bool
    ring: int
    requires_approval: bool
    reason: str
    log_level: str


class RingEnforcer:
    """Classify file paths into security rings and enforce access policies.

    Ring semantics:
        - **Ring 0** -- System-critical / immutable.  Read-only access.
        - **Ring 1** -- Protected configuration.  Read + append with logging; other ops require approval.
        - **Ring 2** -- Workspace data.  Read / write / create with logging; delete requires approval.
        - **Ring 3** -- Scratch / temporary.  Everything allowed with logging.
    """

    def __init__(self, config_path: str | Path) -> None:
        """Load ring configuration from a YAML file.

        Args:
            config_path: Path to ``ring_config.yaml``.

        Raises:
            FileNotFoundError: If the config file does not exist.
            yaml.YAMLError: If the config file is not valid YAML.
        """
        config_path = Path(config_path)
        with config_path.open("r", encoding="utf-8") as fh:
            raw: dict[str, Any] = yaml.safe_load(fh) or {}

        # Build {ring_number: [glob_patterns]} from config.
        self._ring_patterns: dict[int, list[str]] = {}
        rings_config: dict[str, Any] = raw.get("rings", {})
        for ring_key, ring_data in rings_config.items():
            try:
                # Handle both "ring_0" format and plain integer "0" format
                key_str = str(ring_key).replace("ring_", "")
                ring_num = int(key_str)
            except (ValueError, TypeError):
                logger.warning("Skipping non-integer ring key: %s", ring_key)
                continue
            if isinstance(ring_data, dict):
                # Handle both "patterns" and "paths" field names
                patterns = ring_data.get("patterns") or ring_data.get("paths") or []
            else:
                patterns = []
            self._ring_patterns[ring_num] = [str(p) for p in patterns]

        total_patterns = sum(len(v) for v in self._ring_patterns.values())
        logger.info(
            "RingEnforcer initialised",
            extra={
                "config_path": str(config_path),
                "rings_loaded": len(self._ring_patterns),
                "total_patterns": total_patterns,
            },
        )

    def classify_path(self, filepath: str) -> int:
        """Return the ring number for a given file path.

        Rings are checked from most restrictive (0) to least (3).  The first
        matching glob wins.  If no pattern matches, the path defaults to Ring 0
        (most restrictive) as a safety measure.

        Args:
            filepath: The absolute or relative file path to classify.

        Returns:
            An integer ring number between 0 and 3.
        """
        for ring_num in sorted(self._ring_patterns.keys()):
            for pattern in self._ring_patterns[ring_num]:
                if fnmatch.fnmatch(filepath, pattern):
                    logger.debug(
                        "Path classified",
                        extra={
                            "filepath": filepath,
                            "ring": ring_num,
                            "matched_pattern": pattern,
                        },
                    )
                    return ring_num

        logger.debug(
            "Path defaulting to Ring 0 (no pattern match)",
            extra={"filepath": filepath},
        )
        return 0

    def check_access(
        self,
        filepath: str,
        operation: str,
        context: dict[str, Any] | None = None,
    ) -> AccessDecision:
        """Evaluate whether an operation on a file path should be allowed.

        Args:
            filepath: The file path being accessed.
            operation: The operation being requested (see ``Operation`` enum).
            context: Optional additional context (e.g. requesting user, action ID).

        Returns:
            An ``AccessDecision`` describing whether the access is permitted.
        """
        ring = self.classify_path(filepath)
        op = operation.lower()
        ctx_info = context or {}

        decision = self._evaluate_ring_policy(ring, op, filepath)

        logger.log(
            logging.getLevelName(decision.log_level.upper()),
            "Access decision",
            extra={
                "filepath": filepath,
                "operation": op,
                "ring": ring,
                "allowed": decision.allowed,
                "requires_approval": decision.requires_approval,
                "context": ctx_info,
            },
        )
        return decision

    @staticmethod
    def _evaluate_ring_policy(ring: int, operation: str, filepath: str) -> AccessDecision:
        """Apply ring-specific access rules.

        Args:
            ring: The ring number for the target path.
            operation: The lowercase operation string.
            filepath: The file path (for logging context).

        Returns:
            The appropriate ``AccessDecision``.
        """
        if ring == 0:
            # Ring 0: read allowed, everything else denied.
            if operation == Operation.READ:
                return AccessDecision(
                    allowed=True,
                    ring=0,
                    requires_approval=False,
                    reason="Ring 0 read access granted",
                    log_level="debug",
                )
            return AccessDecision(
                allowed=False,
                ring=0,
                requires_approval=False,
                reason=f"Ring 0 denies '{operation}' -- immutable zone",
                log_level="error",
            )

        if ring == 1:
            # Ring 1: read allowed, append allowed with log, others require approval.
            if operation == Operation.READ:
                return AccessDecision(
                    allowed=True,
                    ring=1,
                    requires_approval=False,
                    reason="Ring 1 read access granted",
                    log_level="debug",
                )
            if operation == Operation.APPEND:
                return AccessDecision(
                    allowed=True,
                    ring=1,
                    requires_approval=False,
                    reason="Ring 1 append access granted with logging",
                    log_level="info",
                )
            return AccessDecision(
                allowed=False,
                ring=1,
                requires_approval=True,
                reason=f"Ring 1 requires approval for '{operation}'",
                log_level="warning",
            )

        if ring == 2:
            # Ring 2: read/write/create allowed with log, delete requires approval.
            if operation in {Operation.READ, Operation.WRITE, Operation.CREATE}:
                return AccessDecision(
                    allowed=True,
                    ring=2,
                    requires_approval=False,
                    reason=f"Ring 2 '{operation}' access granted with logging",
                    log_level="info",
                )
            if operation == Operation.DELETE:
                return AccessDecision(
                    allowed=False,
                    ring=2,
                    requires_approval=True,
                    reason="Ring 2 delete requires approval",
                    log_level="warning",
                )
            return AccessDecision(
                allowed=False,
                ring=2,
                requires_approval=True,
                reason=f"Ring 2 requires approval for '{operation}'",
                log_level="warning",
            )

        # Ring 3: everything allowed with logging.
        return AccessDecision(
            allowed=True,
            ring=3,
            requires_approval=False,
            reason=f"Ring 3 '{operation}' access granted with logging",
            log_level="info",
        )
