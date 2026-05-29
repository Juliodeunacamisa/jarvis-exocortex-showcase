"""Cost Tracker — suivi des tokens et couts par Blueprint.

Tarifs OpenRouter (prix par million de tokens, approximatifs).
"""

from __future__ import annotations

import logging
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

# Tarifs approximatifs par million de tokens (USD)
_PRICING: dict[str, dict[str, float]] = {
    "anthropic/claude-sonnet-4-6": {"input": 3.00, "output": 15.00},
    "anthropic/claude-haiku-4-5-20251001": {"input": 0.80, "output": 4.00},
    "anthropic/claude-opus-4-6": {"input": 15.00, "output": 75.00},
}


class CostTracker:
    """Suivi des couts API par Blueprint."""

    def __init__(self, db_pool: asyncpg.Pool) -> None:
        self._db = db_pool

    def estimate_cost(
        self, model: str, prompt_tokens: int, completion_tokens: int
    ) -> float:
        """Estime le cout en USD pour un appel API."""
        pricing = _PRICING.get(model, {"input": 5.0, "output": 25.0})
        input_cost = (prompt_tokens / 1_000_000) * pricing["input"]
        output_cost = (completion_tokens / 1_000_000) * pricing["output"]
        return round(input_cost + output_cost, 4)

    async def record_usage(
        self,
        blueprint_id: str,
        task_id: str | None,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> float:
        """Enregistre l'utilisation et met a jour le cout du Blueprint."""
        cost = self.estimate_cost(model, prompt_tokens, completion_tokens)

        async with self._db.acquire() as conn:
            # Mettre a jour le cout total du Blueprint
            await conn.execute(
                """
                UPDATE foreman_blueprints
                SET cost_spent_usd = cost_spent_usd + $1
                WHERE id = $2::uuid
                """,
                cost,
                blueprint_id,
            )

        logger.info(
            "Cout enregistre: $%.4f (model=%s, prompt=%d, completion=%d)",
            cost, model, prompt_tokens, completion_tokens,
        )
        return cost

    async def get_total_cost(self, blueprint_id: str) -> float:
        """Recupere le cout total d'un Blueprint."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT cost_spent_usd FROM foreman_blueprints WHERE id = $1::uuid",
                blueprint_id,
            )
            return float(row["cost_spent_usd"]) if row else 0.0

    async def check_budget(self, blueprint_id: str) -> bool:
        """Verifie si le Blueprint est dans son budget. True = OK."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT budget_usd, cost_spent_usd
                FROM foreman_blueprints WHERE id = $1::uuid
                """,
                blueprint_id,
            )
            if not row:
                return False
            budget = float(row["budget_usd"] or 999.0)
            spent = float(row["cost_spent_usd"] or 0.0)
            if spent >= budget:
                logger.warning(
                    "Budget depasse pour Blueprint %s: $%.2f / $%.2f",
                    blueprint_id, spent, budget,
                )
                return False
            return True
