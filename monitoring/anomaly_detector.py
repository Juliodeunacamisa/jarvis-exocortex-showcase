"""Anomaly Detector — Rule-based detection with cooldown and escalation."""

import logging
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path

import asyncpg
import redis.asyncio as redis
import httpx
import yaml

logger = logging.getLogger(__name__)


@dataclass
class AnomalyAlert:
    """Triggered anomaly alert."""
    rule_name: str
    severity: str
    description: str
    condition_value: str
    action: str
    timestamp: datetime


class AnomalyDetector:
    """Evaluates anomaly rules against Redis counters and PostgreSQL audit log."""

    def __init__(
        self,
        db_pool: asyncpg.Pool,
        redis_client: redis.Redis,
        config_path: str = "/app/config/anomaly_rules.yaml",
        whatsapp_url: str = "http://whatsapp-bridge:3000",
    ) -> None:
        self._db = db_pool
        self._redis = redis_client
        self._whatsapp_url = whatsapp_url
        self._rules = self._load_rules(config_path)
        self._cooldowns: dict[str, datetime] = {}

        alert_cfg = self._rules.get("alerts", {})
        self._cooldown_minutes = alert_cfg.get("cooldown_minutes", 5)
        self._alert_template = alert_cfg.get("template", "[ALERTE] {rule_name}: {description}")

    @staticmethod
    def _load_rules(path: str) -> dict:
        """Load anomaly rules from YAML config."""
        config_path = Path(path)
        if not config_path.exists():
            logger.warning("Anomaly rules not found at %s", path)
            return {"rules": []}
        with open(config_path) as f:
            return yaml.safe_load(f)

    def _is_in_cooldown(self, rule_name: str) -> bool:
        """Check if a rule is in cooldown period."""
        last = self._cooldowns.get(rule_name)
        if last is None:
            return False
        return datetime.now(timezone.utc) - last < timedelta(minutes=self._cooldown_minutes)

    async def check_all_rules(self) -> list[AnomalyAlert]:
        """Evaluate all anomaly rules and return triggered alerts."""
        alerts: list[AnomalyAlert] = []
        now = datetime.now(timezone.utc)

        for rule in self._rules.get("rules", []):
            name = rule["rule_name"] if "rule_name" in rule else rule.get("name", "unknown")
            if self._is_in_cooldown(name):
                continue

            triggered, value = await self._evaluate_rule(rule, now)
            if triggered:
                alert = AnomalyAlert(
                    rule_name=name,
                    severity=rule.get("severity", "warning"),
                    description=rule.get("description", ""),
                    condition_value=str(value),
                    action=rule.get("action", "alert"),
                    timestamp=now,
                )
                alerts.append(alert)
                self._cooldowns[name] = now
                logger.warning("Anomaly triggered: %s (value=%s)", name, value)

        return alerts

    async def _evaluate_rule(self, rule: dict, now: datetime) -> tuple[bool, int]:
        """Evaluate a single rule against the audit database."""
        condition = rule.get("condition", "")
        window_min = rule.get("window_minutes", 60)
        since = now - timedelta(minutes=window_min)

        # Parse simple condition format: "metric_name > threshold"
        # or "metric_name >= threshold"
        if "vault_writes_count" in condition:
            count = await self._count_actions(since, action_types=["vault_write", "vault_append", "vault_create"])
            threshold = self._extract_threshold(condition)
            return count > threshold, count

        if "outbound_messages_count" in condition:
            count = await self._count_actions(since, action_types=["email_send", "social_post", "whatsapp_send"])
            threshold = self._extract_threshold(condition)
            return count > threshold, count

        if "ring0_write_attempts" in condition:
            count = await self._count_red_by_type(since, "vault_write_ring0")
            return count > 0, count

        if "denied_writes_count" in condition:
            count = await self._db.fetchval(
                "SELECT COUNT(*) FROM audit_log WHERE timestamp >= $1 AND execution_result = 'denied'",
                since,
            ) or 0
            threshold = self._extract_threshold(condition)
            return count > threshold, count

        if "pii_detected_outbound" in condition:
            count = await self._count_red_by_type(since, "pii_exfiltration")
            return count > 0, count

        if "outbound_vault_content_bytes" in condition:
            # Approximate: count large outbound actions
            count = await self._db.fetchval(
                """
                SELECT COUNT(*) FROM audit_log
                WHERE timestamp >= $1 AND action_type IN ('email_send', 'social_post')
                AND LENGTH(content_preview) > 200
                """,
                since,
            ) or 0
            return count > 0, count

        if "canary_leaked" in condition:
            count = await self._count_red_by_type(since, "canary_leak")
            return count > 0, count

        if "injection_patterns_count" in condition:
            count = await self._count_red_by_type(since, "prompt_injection")
            return count > 0, count

        if "unknown_sender_messages" in condition:
            count = await self._db.fetchval(
                """
                SELECT COUNT(*) FROM audit_log
                WHERE timestamp >= $1 AND action_type = 'auth_rejected'
                """,
                since,
            ) or 0
            return count > 0, count

        if "actions_count" in condition and "hour_of_day" in condition:
            # Unusual hours check
            count = await self._db.fetchval(
                "SELECT COUNT(*) FROM audit_log WHERE timestamp >= $1",
                since,
            ) or 0
            hour = now.hour  # TODO: convert to Europe/Paris
            threshold = self._extract_threshold(condition)
            return count > threshold and 2 <= hour <= 6, count

        if "failed_approval_count" in condition:
            count = await self._db.fetchval(
                "SELECT COUNT(*) FROM approval_log WHERE status = 'rejected' AND created_at >= $1",
                since,
            ) or 0
            threshold = self._extract_threshold(condition)
            return count > threshold, count

        if "non_allowed_extension_attempts" in condition:
            count = await self._count_red_by_type(since, "invalid_extension")
            return count > 0, count

        logger.debug("Unrecognized rule condition: %s", condition)
        return False, 0

    async def _count_actions(self, since: datetime, action_types: list[str]) -> int:
        return await self._db.fetchval(
            "SELECT COUNT(*) FROM audit_log WHERE timestamp >= $1 AND action_type = ANY($2::text[])",
            since,
            action_types,
        ) or 0

    async def _count_red_by_type(self, since: datetime, action_type: str) -> int:
        return await self._db.fetchval(
            "SELECT COUNT(*) FROM audit_log WHERE timestamp >= $1 AND action_level = 'RED' AND action_type = $2",
            since,
            action_type,
        ) or 0

    @staticmethod
    def _extract_threshold(condition: str) -> int:
        """Extract numeric threshold from condition string like 'metric > 20'."""
        import re
        match = re.search(r"[><=]+\s*(\d+)", condition)
        return int(match.group(1)) if match else 0

    async def handle_alerts(self, alerts: list[AnomalyAlert]) -> None:
        """Process triggered alerts: send notifications and take actions."""
        for alert in alerts:
            # Format message
            message = self._alert_template.format(
                severity=alert.severity.upper(),
                rule_name=alert.rule_name,
                description=alert.description,
                condition_value=alert.condition_value,
                timestamp=alert.timestamp.strftime("%Y-%m-%d %H:%M:%S UTC"),
                action_taken=alert.action,
            )

            # Send WhatsApp alert
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    await client.post(
                        f"{self._whatsapp_url}/send",
                        json={"message": message},
                    )
            except httpx.HTTPError as exc:
                logger.error("Failed to send anomaly alert: %s", exc)

            # Log to database
            await self._db.execute(
                """
                INSERT INTO anomaly_counters (rule_name, window_start, window_end, count, last_triggered)
                VALUES ($1, $2, $3, 1, $4)
                """,
                alert.rule_name,
                alert.timestamp - timedelta(minutes=60),
                alert.timestamp,
                alert.timestamp,
            )

            # Execute escalation action
            if alert.action == "kill_switch":
                logger.critical("KILL SWITCH triggered by anomaly: %s", alert.rule_name)
                # Kill switch is handled by the orchestrator (main.py)
                await self._redis.set("openclaw:kill_requested", alert.rule_name, ex=86400)
