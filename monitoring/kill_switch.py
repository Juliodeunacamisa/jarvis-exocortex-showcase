"""Kill Switch — Emergency shutdown mechanism for OpenClaw agent."""

import logging
from datetime import datetime, timezone

import asyncpg
import redis.asyncio as redis
import httpx

logger = logging.getLogger(__name__)

REDIS_KILL_KEY = "openclaw:killed"
REDIS_KILL_REQUEST_KEY = "openclaw:kill_requested"


class KillSwitch:
    """Emergency shutdown with WhatsApp notification and audit trail."""

    def __init__(
        self,
        db_pool: asyncpg.Pool,
        redis_client: redis.Redis,
        whatsapp_url: str = "http://whatsapp-bridge:3000",
    ) -> None:
        self._db = db_pool
        self._redis = redis_client
        self._whatsapp_url = whatsapp_url

    async def activate(self, reason: str) -> None:
        """Activate kill switch: halt agent, alert the Operator, log to audit."""
        now = datetime.now(timezone.utc)
        logger.critical("KILL SWITCH ACTIVATED: %s", reason)

        # 1. Set Redis flag (24h TTL)
        await self._redis.set(REDIS_KILL_KEY, reason, ex=86400)

        # 2. Send WhatsApp alert
        message = (
            f"[ALERTE CRITIQUE] OpenClaw arrete.\n"
            f"Raison: {reason}\n"
            f"Heure: {now.strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
            f"\n"
            f"Envoie RESTART OPENCLAW pour relancer."
        )
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{self._whatsapp_url}/send",
                    json={"message": message},
                )
        except httpx.HTTPError as exc:
            logger.error("Failed to send kill switch alert: %s", exc)

        # 3. Log to audit
        await self._db.execute(
            """
            INSERT INTO audit_log (action_type, action_level, execution_result, error_message, sender_id)
            VALUES ('kill_switch', 'RED', 'success', $1, 'system')
            """,
            reason,
        )

    async def check_killed(self) -> tuple[bool, str | None]:
        """Check if kill switch is active. Returns (is_killed, reason)."""
        reason = await self._redis.get(REDIS_KILL_KEY)
        if reason:
            return True, reason.decode() if isinstance(reason, bytes) else str(reason)
        return False, None

    async def check_kill_requested(self) -> str | None:
        """Check if an anomaly detector requested a kill. Returns reason or None."""
        reason = await self._redis.get(REDIS_KILL_REQUEST_KEY)
        if reason:
            await self._redis.delete(REDIS_KILL_REQUEST_KEY)
            return reason.decode() if isinstance(reason, bytes) else str(reason)
        return None

    async def deactivate(self, authorized_by: str) -> None:
        """Deactivate kill switch and restart agent."""
        logger.info("Kill switch deactivated by %s", authorized_by)

        # Remove Redis flag
        await self._redis.delete(REDIS_KILL_KEY)

        # Send confirmation
        message = (
            f"OpenClaw relance par {authorized_by}.\n"
            f"Heure: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}"
        )
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{self._whatsapp_url}/send",
                    json={"message": message},
                )
        except httpx.HTTPError as exc:
            logger.error("Failed to send restart confirmation: %s", exc)

        # Log to audit
        await self._db.execute(
            """
            INSERT INTO audit_log (action_type, action_level, execution_result, sender_id)
            VALUES ('kill_switch_deactivated', 'YELLOW', 'success', $1)
            """,
            authorized_by,
        )

    async def check_dead_man_switch(self) -> bool:
        """Ping WhatsApp bridge. Returns True if reachable, False if dead."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{self._whatsapp_url}/health")
                return resp.status_code == 200
        except (httpx.HTTPError, httpx.ConnectError):
            return False
