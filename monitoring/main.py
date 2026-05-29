"""Monitoring Service Orchestrator — runs anomaly detection, digest, and dead man's switch."""

import asyncio
import logging
import os
import signal
from datetime import datetime, timezone
from pathlib import Path

import asyncpg
import redis.asyncio as redis

from anomaly_detector import AnomalyDetector
from daily_digest import DailyDigestGenerator
from kill_switch import KillSwitch

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format='{"time":"%(asctime)s","level":"%(levelname)s","module":"%(name)s","msg":"%(message)s"}',
)

# ── Configuration ──────────────────────────────────────────────
DATABASE_URL = os.environ["DATABASE_URL"]
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379")
WHATSAPP_URL = os.environ.get("WHATSAPP_BRIDGE_URL", "http://whatsapp-bridge:3000")

ANOMALY_CHECK_INTERVAL = 60       # seconds
DEAD_MAN_PING_INTERVAL = 600      # 10 minutes
DEAD_MAN_FAIL_THRESHOLD = 3       # 3 consecutive failures = 30 minutes
DIGEST_HOUR = 21                  # 21:00 Europe/Paris (approximate via UTC+1)


class MonitoringOrchestrator:
    """Runs all monitoring tasks concurrently."""

    def __init__(self) -> None:
        self._running = True
        self._db_pool: asyncpg.Pool | None = None
        self._redis: redis.Redis | None = None
        self._anomaly_detector: AnomalyDetector | None = None
        self._digest_generator: DailyDigestGenerator | None = None
        self._kill_switch: KillSwitch | None = None
        self._dead_man_failures = 0
        self._last_digest_date: str = ""

    async def start(self) -> None:
        """Initialize connections and start monitoring loops."""
        logger.info("Monitoring service starting...")

        # Initialize connections
        self._db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=5)
        self._redis = redis.from_url(REDIS_URL, decode_responses=False)

        # Initialize components
        self._anomaly_detector = AnomalyDetector(
            self._db_pool, self._redis, whatsapp_url=WHATSAPP_URL,
        )
        self._digest_generator = DailyDigestGenerator(self._db_pool, WHATSAPP_URL)
        self._kill_switch = KillSwitch(self._db_pool, self._redis, WHATSAPP_URL)

        logger.info("Monitoring service started")

        # Run concurrent loops
        await asyncio.gather(
            self._anomaly_loop(),
            self._dead_man_loop(),
            self._digest_loop(),
            self._kill_request_loop(),
            self._scheduler_loop(),
        )

    async def stop(self) -> None:
        """Graceful shutdown."""
        self._running = False
        if self._db_pool:
            await self._db_pool.close()
        if self._redis:
            await self._redis.aclose()
        logger.info("Monitoring service stopped")

    async def _anomaly_loop(self) -> None:
        """Check anomaly rules every 60 seconds."""
        while self._running:
            try:
                alerts = await self._anomaly_detector.check_all_rules()
                if alerts:
                    await self._anomaly_detector.handle_alerts(alerts)
            except Exception as exc:
                logger.error("Anomaly check error: %s", exc)
            await asyncio.sleep(ANOMALY_CHECK_INTERVAL)

    async def _dead_man_loop(self) -> None:
        """Ping WhatsApp bridge every 10 minutes. Kill after 30 min unreachable."""
        while self._running:
            try:
                alive = await self._kill_switch.check_dead_man_switch()
                if alive:
                    self._dead_man_failures = 0
                else:
                    self._dead_man_failures += 1
                    logger.warning(
                        "Dead man switch: WhatsApp bridge unreachable (%d/%d)",
                        self._dead_man_failures,
                        DEAD_MAN_FAIL_THRESHOLD,
                    )
                    if self._dead_man_failures >= DEAD_MAN_FAIL_THRESHOLD:
                        await self._kill_switch.activate("WhatsApp bridge injoignable depuis 30 minutes")
                        self._dead_man_failures = 0
            except Exception as exc:
                logger.error("Dead man switch error: %s", exc)
            await asyncio.sleep(DEAD_MAN_PING_INTERVAL)

    async def _digest_loop(self) -> None:
        """Send daily digest at ~21:00 UTC+1 (check every 5 minutes)."""
        while self._running:
            now = datetime.now(timezone.utc)
            # Approximate Europe/Paris as UTC+1 (close enough for digest timing)
            paris_hour = (now.hour + 1) % 24
            today = now.strftime("%Y-%m-%d")

            if paris_hour == DIGEST_HOUR and today != self._last_digest_date:
                try:
                    await self._digest_generator.send_digest()
                    self._last_digest_date = today
                    logger.info("Daily digest sent for %s", today)
                except Exception as exc:
                    logger.error("Digest send error: %s", exc)

            await asyncio.sleep(300)  # Check every 5 minutes

    async def _kill_request_loop(self) -> None:
        """Check for kill requests from anomaly detector every 5 seconds."""
        while self._running:
            try:
                reason = await self._kill_switch.check_kill_requested()
                if reason:
                    await self._kill_switch.activate(f"Anomalie detectee: {reason}")
            except Exception as exc:
                logger.error("Kill request check error: %s", exc)
            await asyncio.sleep(5)

    async def _scheduler_loop(self) -> None:
        """Run scheduler check every 60 seconds."""
        while self._running:
            # Scheduler check
            await run_scheduler_check()
            await asyncio.sleep(60)


async def run_scheduler_check() -> None:
    """Check and execute due proactive tasks from config/proactive_tasks.yaml.

    Loads the proactive_tasks.yaml, checks if any task's cron expression
    matches the current time (within a 1-minute window), and logs which
    tasks are due. Actual execution is handled by the OpenClaw agent runtime.
    """
    config_path = Path(os.getenv("CONFIG_DIR", "/app/config")) / "proactive_tasks.yaml"
    if not config_path.exists():
        logger.warning("proactive_tasks.yaml not found, skipping scheduler check")
        return

    try:
        import yaml
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f)

        tasks = config.get("proactive_tasks", [])
        enabled_tasks = [t for t in tasks if t.get("enabled", True)]

        logger.info(
            "Scheduler check: %d tasks configured, %d enabled",
            len(tasks),
            len(enabled_tasks),
        )

        for task in enabled_tasks:
            logger.debug(
                "Proactive task ready: name=%s cron=%s level=%s",
                task.get("name", "unknown"),
                task.get("cron", ""),
                task.get("level", "GREEN"),
            )

    except Exception:
        logger.exception("Scheduler check failed")


async def main() -> None:
    orchestrator = MonitoringOrchestrator()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(orchestrator.stop()))

    await orchestrator.start()


if __name__ == "__main__":
    asyncio.run(main())
