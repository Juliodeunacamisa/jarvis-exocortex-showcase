"""Orange action approval workflow.

Manages an approval queue backed by Redis for actions that require explicit
human authorisation before execution (ORANGE-level actions).  Approval
requests are stored with a 24-hour TTL and can be approved or rejected
via a short identifier derived from a UUID.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from action_classifier import AgentAction

logger = logging.getLogger(__name__)

# Redis key prefix for approval entries.
_APPROVAL_PREFIX: str = "approval:"
# TTL for approval requests (24 hours).
_APPROVAL_TTL: int = 86_400


class ApprovalStatus(str, Enum):
    """Possible states of an approval request."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class PendingAction:
    """Summary of a pending approval request.

    Attributes:
        approval_id: Short (8-char) identifier.
        action_type: The action type awaiting approval.
        target_path: Primary resource affected.
        created_at: Unix timestamp of the request.
        context: Additional context provided at queue time.
    """

    approval_id: str
    action_type: str
    target_path: str
    created_at: float
    context: dict[str, Any] = field(default_factory=dict)


class ApprovalQueue:
    """Redis-backed queue for ORANGE action approvals.

    Each approval request is stored as a JSON blob in Redis with a 24-hour
    TTL.  Approval messages are generated in French using templates loaded
    from ``action_rules.yaml``.
    """

    def __init__(
        self,
        redis_client: Any,
        config_path: str | Path | None = None,
    ) -> None:
        """Initialise the approval queue.

        Args:
            redis_client: An async Redis client instance.
            config_path: Optional path to ``action_rules.yaml`` for message templates.
        """
        self._redis = redis_client
        self._templates: dict[str, str] = {}

        if config_path:
            cfg_path = Path(config_path)
            if cfg_path.exists():
                with cfg_path.open("r", encoding="utf-8") as fh:
                    raw: dict[str, Any] = yaml.safe_load(fh) or {}
                self._templates = raw.get("approval_templates", {})

        # Default French-language template.
        self._default_template: str = (
            "Action en attente d'approbation :\n"
            "Type : {action_type}\n"
            "Cible : {target_path}\n"
            "ID : {approval_id}\n\n"
            "Repondez avec /approuver {approval_id} ou /rejeter {approval_id}"
        )

        logger.info(
            "ApprovalQueue initialised",
            extra={"template_count": len(self._templates)},
        )

    async def queue_action(
        self,
        action: AgentAction,
        context: dict[str, Any] | None = None,
    ) -> str:
        """Add an action to the approval queue.

        Generates a UUID, stores the request in Redis with a 24h TTL, and
        returns a short (8-character) approval ID.

        Args:
            action: The agent action requiring approval.
            context: Optional metadata (sender info, conversation ID, etc.).

        Returns:
            An 8-character approval ID (first 8 chars of the full UUID).
        """
        full_uuid = str(uuid.uuid4())
        approval_id = full_uuid[:8]
        ctx = context or {}

        payload: dict[str, Any] = {
            "full_uuid": full_uuid,
            "approval_id": approval_id,
            "action_type": action.action_type,
            "target_path": action.target_path,
            "content": action.content,
            "affected_files": action.affected_files,
            "is_outbound": action.is_outbound,
            "context": ctx,
            "status": ApprovalStatus.PENDING.value,
            "created_at": time.time(),
            "decided_at": None,
            "decided_by": None,
        }

        redis_key = f"{_APPROVAL_PREFIX}{approval_id}"
        await self._redis.set(redis_key, json.dumps(payload), ex=_APPROVAL_TTL)

        logger.info(
            "Action queued for approval",
            extra={
                "approval_id": approval_id,
                "action_type": action.action_type,
                "target_path": action.target_path,
            },
        )

        return approval_id

    def generate_approval_message(self, action: AgentAction, approval_id: str) -> str:
        """Generate a WhatsApp approval message in French.

        Uses a template from ``action_rules.yaml`` if available, otherwise
        falls back to the default French template.

        Args:
            action: The action awaiting approval.
            approval_id: The short approval identifier.

        Returns:
            A formatted approval message string.
        """
        template = self._templates.get(action.action_type, self._default_template)
        return template.format(
            action_type=action.action_type,
            target_path=action.target_path,
            approval_id=approval_id,
            content=action.content[:200] if action.content else "",
        )

    async def check_approval(self, approval_id: str) -> ApprovalStatus:
        """Check the status of an approval request.

        Args:
            approval_id: The short approval identifier.

        Returns:
            The current ``ApprovalStatus``.
        """
        redis_key = f"{_APPROVAL_PREFIX}{approval_id}"
        raw = await self._redis.get(redis_key)

        if raw is None:
            logger.debug(
                "Approval not found (expired or invalid)",
                extra={"approval_id": approval_id},
            )
            return ApprovalStatus.EXPIRED

        payload: dict[str, Any] = json.loads(raw)
        status_str: str = payload.get("status", ApprovalStatus.EXPIRED.value)

        try:
            return ApprovalStatus(status_str)
        except ValueError:
            logger.error(
                "Unknown approval status in Redis",
                extra={"approval_id": approval_id, "status": status_str},
            )
            return ApprovalStatus.EXPIRED

    async def approve(self, approval_id: str, approved_by: str) -> bool:
        """Mark an approval request as approved.

        Args:
            approval_id: The short approval identifier.
            approved_by: Identifier of the person who approved.

        Returns:
            True if the approval was successfully recorded, False otherwise.
        """
        return await self._update_status(
            approval_id, ApprovalStatus.APPROVED, approved_by
        )

    async def reject(self, approval_id: str, rejected_by: str) -> bool:
        """Mark an approval request as rejected.

        Args:
            approval_id: The short approval identifier.
            rejected_by: Identifier of the person who rejected.

        Returns:
            True if the rejection was successfully recorded, False otherwise.
        """
        return await self._update_status(
            approval_id, ApprovalStatus.REJECTED, rejected_by
        )

    async def get_pending(self) -> list[PendingAction]:
        """Retrieve all pending approval requests.

        Scans Redis for all keys matching the approval prefix and filters
        for those with PENDING status.

        Returns:
            A list of ``PendingAction`` summaries.
        """
        pending: list[PendingAction] = []
        cursor: int = 0

        while True:
            cursor, keys = await self._redis.scan(
                cursor, match=f"{_APPROVAL_PREFIX}*", count=100
            )
            for key in keys:
                raw = await self._redis.get(key)
                if raw is None:
                    continue
                payload: dict[str, Any] = json.loads(raw)
                if payload.get("status") == ApprovalStatus.PENDING.value:
                    pending.append(
                        PendingAction(
                            approval_id=payload["approval_id"],
                            action_type=payload["action_type"],
                            target_path=payload["target_path"],
                            created_at=payload["created_at"],
                            context=payload.get("context", {}),
                        )
                    )
            if cursor == 0:
                break

        logger.info("Retrieved pending approvals", extra={"count": len(pending)})
        return pending

    async def _update_status(
        self,
        approval_id: str,
        new_status: ApprovalStatus,
        decided_by: str,
    ) -> bool:
        """Update the status of an approval request in Redis.

        Args:
            approval_id: The short approval identifier.
            new_status: The new status to set.
            decided_by: Identifier of the decision-maker.

        Returns:
            True if the update succeeded, False otherwise.
        """
        redis_key = f"{_APPROVAL_PREFIX}{approval_id}"
        raw = await self._redis.get(redis_key)

        if raw is None:
            logger.warning(
                "Cannot update approval -- not found or expired",
                extra={"approval_id": approval_id},
            )
            return False

        payload: dict[str, Any] = json.loads(raw)

        if payload.get("status") != ApprovalStatus.PENDING.value:
            logger.warning(
                "Cannot update approval -- not in PENDING state",
                extra={
                    "approval_id": approval_id,
                    "current_status": payload.get("status"),
                },
            )
            return False

        payload["status"] = new_status.value
        payload["decided_at"] = time.time()
        payload["decided_by"] = decided_by

        # Preserve TTL from original entry.
        ttl = await self._redis.ttl(redis_key)
        if ttl < 0:
            ttl = _APPROVAL_TTL

        await self._redis.set(redis_key, json.dumps(payload), ex=ttl)

        logger.info(
            "Approval status updated",
            extra={
                "approval_id": approval_id,
                "new_status": new_status.value,
                "decided_by": decided_by,
            },
        )
        return True
