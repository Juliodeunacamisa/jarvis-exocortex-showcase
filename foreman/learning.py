"""Learning System — enregistre les patterns d'erreur et solutions.

Permet au Foreman d'apprendre de ses erreurs pour ne plus les refaire.
Les patterns sont stockes dans PostgreSQL (foreman_learnings).
"""

from __future__ import annotations

import logging
import re

import asyncpg

logger = logging.getLogger(__name__)


class LearningSystem:
    """Gestion des apprentissages du Foreman."""

    def __init__(self, db_pool: asyncpg.Pool) -> None:
        self._db = db_pool

    def _normalize_error(self, error: str) -> str:
        """Normalise une erreur pour la deduplication.

        Enleve les chemins specifiques, timestamps, et IDs
        pour ne garder que le pattern general.
        """
        # Enlever les chemins absolus
        normalized = re.sub(r"/[^\s:]+/", "<path>/", error)
        # Enlever les UUIDs
        normalized = re.sub(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            "<uuid>", normalized,
        )
        # Enlever les timestamps
        normalized = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", "<timestamp>", normalized)
        # Enlever les numeros de ligne specifiques
        normalized = re.sub(r"line \d+", "line <N>", normalized)
        # Tronquer
        return normalized[:500]

    def _classify_error(self, error: str) -> str:
        """Classifie le type d'erreur."""
        error_lower = error.lower()
        if "importerror" in error_lower or "modulenotfounderror" in error_lower:
            return "import_error"
        if "syntaxerror" in error_lower:
            return "syntax_error"
        if "indentationerror" in error_lower:
            return "indentation_error"
        if "nameerror" in error_lower:
            return "name_error"
        if "typeerror" in error_lower:
            return "type_error"
        if "filenotfounderror" in error_lower:
            return "file_not_found"
        if "connectionerror" in error_lower or "timeout" in error_lower:
            return "connection_error"
        if "permission" in error_lower:
            return "permission_error"
        if "test" in error_lower and ("fail" in error_lower or "assert" in error_lower):
            return "test_failure"
        return "other"

    async def record_error(
        self, error: str, context: str = ""
    ) -> None:
        """Enregistre un pattern d'erreur. Incremente si deja connu."""
        pattern_type = self._classify_error(error)
        signature = self._normalize_error(error)

        async with self._db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO foreman_learnings (pattern_type, error_signature, context)
                VALUES ($1, $2, $3)
                ON CONFLICT (pattern_type, error_signature) DO UPDATE SET
                    frequency = foreman_learnings.frequency + 1,
                    last_seen = NOW(),
                    context = COALESCE(NULLIF($3, ''), foreman_learnings.context)
                """,
                pattern_type, signature, context[:500],
            )
        logger.info("Erreur enregistree: type=%s signature=%s", pattern_type, signature[:80])

    async def record_solution(
        self, error: str, solution: str
    ) -> None:
        """Enregistre la solution pour un pattern d'erreur connu."""
        pattern_type = self._classify_error(error)
        signature = self._normalize_error(error)

        async with self._db.acquire() as conn:
            await conn.execute(
                """
                UPDATE foreman_learnings
                SET solution = $1
                WHERE pattern_type = $2 AND error_signature = $3
                """,
                solution[:1000], pattern_type, signature,
            )
        logger.info("Solution enregistree pour: %s/%s", pattern_type, signature[:80])

    async def get_relevant_learnings(
        self, task_description: str, max_results: int = 5
    ) -> list[dict]:
        """Recupere les apprentissages pertinents pour une tache.

        Utilise une recherche par mots-cles sur le type et la description.
        """
        # Extraire des mots-cles de la description
        keywords = set(
            word.lower()
            for word in re.findall(r"\w+", task_description)
            if len(word) > 3
        )

        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT pattern_type, error_signature, context, solution, frequency
                FROM foreman_learnings
                WHERE solution IS NOT NULL AND solution != ''
                ORDER BY frequency DESC, last_seen DESC
                LIMIT $1
                """,
                max_results * 3,  # On recupere plus puis on filtre
            )

        # Filtrer par pertinence (mots-cles communs)
        results = []
        for row in rows:
            text = f"{row['pattern_type']} {row['error_signature']} {row['context'] or ''}"
            text_words = set(word.lower() for word in re.findall(r"\w+", text) if len(word) > 3)
            relevance = len(keywords & text_words)
            if relevance > 0 or row["frequency"] >= 3:
                results.append({
                    "type": row["pattern_type"],
                    "error": row["error_signature"],
                    "solution": row["solution"],
                    "frequency": row["frequency"],
                    "relevance": relevance,
                })

        # Trier par pertinence puis frequence
        results.sort(key=lambda x: (x["relevance"], x["frequency"]), reverse=True)
        return results[:max_results]

    async def format_learnings_for_prompt(
        self, task_description: str
    ) -> str:
        """Formate les apprentissages pertinents pour inclusion dans un prompt."""
        learnings = await self.get_relevant_learnings(task_description)
        if not learnings:
            return ""

        lines = ["## Problemes connus et solutions (apprises des executions precedentes)"]
        for learning in learnings:
            lines.append(
                f"- **{learning['type']}**: {learning['error'][:150]}\n"
                f"  Solution: {learning['solution'][:200]}"
            )
        return "\n".join(lines)
