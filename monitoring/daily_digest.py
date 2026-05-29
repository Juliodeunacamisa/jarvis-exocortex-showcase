"""Daily Digest Generator — Summarizes agent activity for WhatsApp report."""

import logging
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field

import asyncpg
import httpx

logger = logging.getLogger(__name__)


@dataclass
class DigestData:
    """Aggregated data for the daily digest."""
    date: str = ""
    files_read: int = 0
    files_modified: int = 0
    modified_paths: list[str] = field(default_factory=list)
    orange_approved: int = 0
    orange_rejected: int = 0
    orange_expired: int = 0
    orange_details: list[str] = field(default_factory=list)
    red_blocked: int = 0
    security_alerts: int = 0
    total_actions: int = 0


class DailyDigestGenerator:
    """Generates and sends daily activity summaries via WhatsApp."""

    def __init__(self, db_pool: asyncpg.Pool, whatsapp_url: str) -> None:
        self._db = db_pool
        self._whatsapp_url = whatsapp_url

    async def generate_digest(self) -> str:
        """Query audit log for last 24h and format as French WhatsApp message."""
        now = datetime.now(timezone.utc)
        since = now - timedelta(hours=24)
        data = DigestData(date=now.strftime("%d %B %Y"))

        # Count actions by level
        rows = await self._db.fetch(
            """
            SELECT action_level, COUNT(*) as cnt
            FROM audit_log
            WHERE timestamp >= $1
            GROUP BY action_level
            """,
            since,
        )
        level_counts = {r["action_level"]: r["cnt"] for r in rows}
        data.total_actions = sum(level_counts.values())

        # Files read (GREEN vault_read)
        data.files_read = await self._db.fetchval(
            """
            SELECT COUNT(*) FROM audit_log
            WHERE timestamp >= $1 AND action_level = 'GREEN'
            AND action_type = 'vault_read'
            """,
            since,
        ) or 0

        # Files modified (YELLOW vault writes)
        modified_rows = await self._db.fetch(
            """
            SELECT DISTINCT target_path FROM audit_log
            WHERE timestamp >= $1
            AND action_level = 'YELLOW'
            AND action_type IN ('vault_write', 'vault_append', 'vault_create')
            AND execution_result = 'success'
            LIMIT 20
            """,
            since,
        )
        data.files_modified = len(modified_rows)
        data.modified_paths = [r["target_path"] for r in modified_rows if r["target_path"]]

        # Orange actions from approval_log
        orange_rows = await self._db.fetch(
            """
            SELECT status, action_type, target, resolved_at
            FROM approval_log
            WHERE created_at >= $1
            ORDER BY created_at
            """,
            since,
        )
        for row in orange_rows:
            status = row["status"]
            if status == "approved":
                data.orange_approved += 1
                time_str = row["resolved_at"].strftime("%H:%M") if row["resolved_at"] else "?"
                data.orange_details.append(
                    f"  - {row['action_type']} -> {row['target'] or '?'} (approuve {time_str})"
                )
            elif status == "rejected":
                data.orange_rejected += 1
            elif status == "expired":
                data.orange_expired += 1

        # RED blocked
        data.red_blocked = level_counts.get("RED", 0)

        # Security alerts (anomaly counters)
        data.security_alerts = await self._db.fetchval(
            """
            SELECT COUNT(*) FROM anomaly_counters
            WHERE last_triggered >= $1
            """,
            since,
        ) or 0

        return self._format_message(data)

    def _format_message(self, data: DigestData) -> str:
        """Format digest as French WhatsApp message."""
        lines = [
            f"[OPENCLAW - Bilan Quotidien - {data.date}]",
            "",
            f"Actions totales: {data.total_actions}",
            f"Fichiers lus: {data.files_read}",
            f"Fichiers modifies: {data.files_modified}",
        ]

        if data.modified_paths:
            for path in data.modified_paths[:10]:
                lines.append(f"  - {path}")
            if len(data.modified_paths) > 10:
                lines.append(f"  ... et {len(data.modified_paths) - 10} autres")

        lines.append("")
        lines.append(
            f"Actions Orange: {data.orange_approved} approuvees, "
            f"{data.orange_rejected} refusees, {data.orange_expired} expirees"
        )
        for detail in data.orange_details[:5]:
            lines.append(detail)

        lines.append("")
        lines.append(f"Actions RED bloquees: {data.red_blocked}")
        lines.append(f"Alertes securite: {data.security_alerts}")

        if data.red_blocked > 0 or data.security_alerts > 0:
            lines.append("")
            lines.append("Consulte les logs pour plus de details.")

        return "\n".join(lines)

    async def send_digest(self) -> None:
        """Generate and send the daily digest via WhatsApp bridge."""
        try:
            message = await self.generate_digest()
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{self._whatsapp_url}/send",
                    json={"message": message},
                )
            logger.info("Daily digest sent successfully")
        except Exception as exc:
            logger.error("Failed to send daily digest: %s", exc)
