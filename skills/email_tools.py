"""Email Tools Skill — Produces structured requests for Orange-classified actions.

All email operations require WhatsApp approval before execution.
This skill produces action requests; the Security Proxy handles actual sending.
"""

import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

MODULE_HASH = "PLACEHOLDER_HASH_REPLACE_AFTER_CREATION"

# Maximum email body length (characters)
MAX_BODY_LENGTH = 10000
MAX_SUBJECT_LENGTH = 200


def email_draft(to: str, subject: str, body: str) -> dict:
    """Create an email draft for approval.

    This always produces an ORANGE action requiring WhatsApp confirmation.

    Args:
        to: Recipient email address.
        subject: Email subject line.
        body: Email body text.

    Returns:
        Structured action request for the Security Proxy.
    """
    # Validate inputs
    if not to or "@" not in to:
        return {"action": "error", "message": "Adresse email invalide."}

    subject = subject[:MAX_SUBJECT_LENGTH]
    body = body[:MAX_BODY_LENGTH]

    logger.info("Email draft created: to=%s, subject=%s", to[:30], subject[:30])

    return {
        "action": "email_send",
        "to": to,
        "subject": subject,
        "body": body,
        "requires_approval": True,
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }


def email_list_drafts() -> dict:
    """Request list of pending email drafts in the approval queue.

    Returns:
        Structured action request for the Security Proxy.
    """
    logger.info("Email draft list requested")
    return {
        "action": "email_list_drafts",
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
