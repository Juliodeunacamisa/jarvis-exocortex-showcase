"""Task Engine — execute les taches d'un Blueprint sequentiellement.

Gere le cycle : prompt → execution → verification → commit/retry.
Max 5 tentatives par tache, puis escalade via WhatsApp.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import asyncpg
import redis.asyncio as aioredis

from cost_tracker import CostTracker
from git_manager import GitManager
from learning import LearningSystem
from sandbox import Sandbox
from verifier import Verifier
from whatsapp_notifier import WhatsAppNotifier
from worker import Worker

logger = logging.getLogger(__name__)


# Prompt systeme pour le Worker
_WORKER_SYSTEM_PROMPT: str = """Tu es un developpeur Python/Docker/FastAPI senior.
Tu travailles dans un workspace isole pour implementer une tache precise.

## Outils disponibles
- read_file(path): Lire un fichier. Prefixe 'jarvis/' pour le code source existant.
- write_file(path, content): Ecrire un fichier dans le workspace.
- list_directory(path): Lister un repertoire.
- bash_command(command): Executer une commande bash.
- search_files(pattern, path): Chercher un pattern dans les fichiers.

## Regles
- Ecris du code propre, avec des docstrings en francais.
- Utilise les patterns existants du projet JARVIS (lis le code source avec 'jarvis/...').
- Gere les erreurs explicitement.
- Ne supprime JAMAIS de fichier (regle absolue du projet).
- Si tu as besoin de comprendre le code existant, lis-le d'abord avec read_file.
- Quand tu as termine, explique ce que tu as fait.

## Contexte projet
JARVIS est un agent IA autonome tourne sur un serveur Hetzner avec Docker Compose.
Stack: FastAPI (Python), WhatsApp Cloud API, Redis, PostgreSQL, Neo4j, Chroma.
Les skills sont dans /opt/openclaw/skills/ (accede via 'jarvis/skills/').
La config est dans /opt/openclaw/config/ (accede via 'jarvis/config/').
"""


class TaskEngine:
    """Moteur d'execution des taches du Foreman."""

    def __init__(
        self,
        db_pool: asyncpg.Pool,
        redis_client: aioredis.Redis,
        worker: Worker,
        verifier: Verifier,
        learning: LearningSystem,
        git: GitManager,
        notifier: WhatsAppNotifier,
        cost_tracker: CostTracker,
        sandbox: Sandbox,
    ) -> None:
        self._db = db_pool
        self._redis = redis_client
        self._worker = worker
        self._verifier = verifier
        self._learning = learning
        self._git = git
        self._notifier = notifier
        self._cost_tracker = cost_tracker
        self._sandbox = sandbox

    async def execute_blueprint(self, blueprint_id: str, title: str) -> None:
        """Execute toutes les taches d'un Blueprint approuve."""
        # Creer une branche Git pour ce Blueprint
        branch_name = f"blueprint/{blueprint_id[:8]}"
        self._git.create_branch(branch_name)

        # Mettre a jour le statut
        async with self._db.acquire() as conn:
            await conn.execute(
                "UPDATE foreman_blueprints SET status = 'in_progress', "
                "git_branch = $1 WHERE id = $2::uuid",
                branch_name, blueprint_id,
            )
            # Recuperer les taches
            tasks = await conn.fetch(
                """
                SELECT id, sequence_num, title, description,
                       expected_files, verification, difficulty,
                       status, attempt_count, max_attempts
                FROM foreman_tasks
                WHERE blueprint_id = $1::uuid
                ORDER BY sequence_num
                """,
                blueprint_id,
            )

        total_tasks = len(tasks)
        logger.info("Execution Blueprint %s: %d taches", blueprint_id, total_tasks)

        for task_row in tasks:
            task_id = str(task_row["id"])
            seq = task_row["sequence_num"]
            task_title = task_row["title"]
            task_desc = task_row["description"]
            expected_files = json.loads(task_row["expected_files"] or "[]")
            verification = json.loads(task_row["verification"] or "{}")
            difficulty = task_row["difficulty"] or "medium"
            max_attempts = task_row["max_attempts"] or 5

            # Skip les taches deja completees
            if task_row["status"] == "completed":
                logger.info("Tache %d/%d deja completee, skip.", seq, total_tasks)
                continue

            logger.info(
                "Tache %d/%d: %s (difficulty=%s)",
                seq, total_tasks, task_title, difficulty,
            )

            # Verifier le budget avant chaque tache
            if not await self._cost_tracker.check_budget(blueprint_id):
                budget_info = await self._get_budget_info(blueprint_id)
                await self._notifier.notify_budget_exceeded(
                    title, budget_info["budget"], budget_info["spent"]
                )
                async with self._db.acquire() as conn:
                    await conn.execute(
                        "UPDATE foreman_blueprints SET status = 'paused', "
                        "error_summary = 'Budget depasse' WHERE id = $1::uuid",
                        blueprint_id,
                    )
                return

            # Executer la tache avec retry
            success = await self._execute_task(
                blueprint_id=blueprint_id,
                task_id=task_id,
                task_title=task_title,
                task_description=task_desc,
                expected_files=expected_files,
                verification=verification,
                difficulty=difficulty,
                max_attempts=max_attempts,
                sequence_num=seq,
                total_tasks=total_tasks,
                blueprint_title=title,
            )

            if not success:
                # La tache a echoue apres toutes les tentatives
                async with self._db.acquire() as conn:
                    await conn.execute(
                        "UPDATE foreman_blueprints SET status = 'paused', "
                        "error_summary = $1 WHERE id = $2::uuid",
                        f"Tache {seq} echouee: {task_title}",
                        blueprint_id,
                    )
                return  # Stop l'execution du Blueprint

        # Toutes les taches terminees !
        async with self._db.acquire() as conn:
            await conn.execute(
                "UPDATE foreman_blueprints SET status = 'completed', "
                "completed_at = NOW() WHERE id = $1::uuid",
                blueprint_id,
            )

        # Envoyer le resume
        cost = await self._cost_tracker.get_total_cost(blueprint_id)
        diff = self._git.get_diff("main", "HEAD")
        diff_summary = diff[:500] if diff else "(aucun changement)"

        await self._notifier.notify_blueprint_complete(
            title, total_tasks, cost, diff_summary
        )
        logger.info("Blueprint %s termine avec succes!", blueprint_id)

    async def _execute_task(
        self,
        blueprint_id: str,
        task_id: str,
        task_title: str,
        task_description: str,
        expected_files: list[str],
        verification: dict,
        difficulty: str,
        max_attempts: int,
        sequence_num: int,
        total_tasks: int,
        blueprint_title: str,
    ) -> bool:
        """Execute une tache avec retry. Retourne True si succes."""
        previous_errors: list[str] = []

        # Marquer la tache comme en cours
        async with self._db.acquire() as conn:
            await conn.execute(
                "UPDATE foreman_tasks SET status = 'in_progress', "
                "started_at = NOW() WHERE id = $1::uuid",
                task_id,
            )

        for attempt in range(1, max_attempts + 1):
            logger.info(
                "Tache %s — tentative %d/%d",
                task_title[:40], attempt, max_attempts,
            )

            # Mettre a jour le compteur
            async with self._db.acquire() as conn:
                await conn.execute(
                    "UPDATE foreman_tasks SET attempt_count = $1 WHERE id = $2::uuid",
                    attempt, task_id,
                )

            # Construire le prompt
            task_prompt = await self._build_task_prompt(
                task_description, expected_files, previous_errors
            )

            # Executer via le Worker
            start_ms = int(time.time() * 1000)
            worker_result = await self._worker.execute_task(
                system_prompt=_WORKER_SYSTEM_PROMPT,
                task_prompt=task_prompt,
                difficulty=difficulty,
                blueprint_id=blueprint_id,
                task_id=task_id,
            )
            duration_ms = int(time.time() * 1000) - start_ms

            # Verifier le resultat
            async with self._db.acquire() as conn:
                await conn.execute(
                    "UPDATE foreman_tasks SET status = 'verifying' WHERE id = $1::uuid",
                    task_id,
                )

            v_result = await self._verifier.verify(expected_files, verification)

            # Logger la tentative
            async with self._db.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO foreman_attempts
                        (task_id, attempt_num, prompt_tokens, completion_tokens,
                         model_used, tool_calls, verification_result,
                         cost_usd, duration_ms)
                    VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9)
                    """,
                    task_id, attempt,
                    worker_result.prompt_tokens,
                    worker_result.completion_tokens,
                    worker_result.model_used,
                    json.dumps(worker_result.tool_calls_log),
                    json.dumps({"passed": v_result.passed, "errors": v_result.errors}),
                    worker_result.cost_usd,
                    duration_ms,
                )

            if v_result.passed:
                # Succes !
                sha = self._git.commit(
                    f"[Foreman] Tache {sequence_num}: {task_title}"
                )
                async with self._db.acquire() as conn:
                    await conn.execute(
                        "UPDATE foreman_tasks SET status = 'completed', "
                        "completed_at = NOW(), git_commit_sha = $1 WHERE id = $2::uuid",
                        sha, task_id,
                    )

                # Apprendre de la reussite si on avait des erreurs avant
                if previous_errors:
                    for error in previous_errors:
                        await self._learning.record_solution(
                            error,
                            f"Resolu a la tentative {attempt} pour: {task_title}"
                        )

                # Notifier
                await self._notifier.notify_task_progress(
                    blueprint_title, sequence_num, total_tasks, task_title
                )
                logger.info("Tache %s reussie (tentative %d)", task_title[:40], attempt)
                return True

            # Echec — analyser et preparer le retry
            error_summary = "; ".join(v_result.errors[:3])
            previous_errors.append(error_summary)

            # Enregistrer l'erreur dans le learning system
            await self._learning.record_error(error_summary, task_description[:200])

            logger.warning(
                "Tache %s echouee (tentative %d/%d): %s",
                task_title[:40], attempt, max_attempts, error_summary[:100],
            )

            # Annuler les fichiers modifies avant retry (sans toucher a git)
            if attempt < max_attempts:
                try:
                    self._git._run("checkout", "--", ".", check=False)
                    self._git._run("clean", "-fd", check=False)
                except Exception:
                    pass

        # Toutes les tentatives epuisees
        async with self._db.acquire() as conn:
            await conn.execute(
                "UPDATE foreman_tasks SET status = 'failed' WHERE id = $1::uuid",
                task_id,
            )

        await self._notifier.notify_task_failure(
            blueprint_title, task_title, max_attempts,
            "; ".join(previous_errors[-2:])
        )
        logger.error("Tache %s echouee apres %d tentatives.", task_title[:40], max_attempts)
        return False

    async def _build_task_prompt(
        self,
        task_description: str,
        expected_files: list[str],
        previous_errors: list[str],
    ) -> str:
        """Construit le prompt pour une tache."""
        parts: list[str] = []

        parts.append(f"## Tache a realiser\n{task_description}")

        if expected_files:
            parts.append(
                f"## Fichiers attendus\n"
                + "\n".join(f"- {f}" for f in expected_files)
            )

        # Ajouter les erreurs des tentatives precedentes
        if previous_errors:
            parts.append(
                "## Erreurs des tentatives precedentes (NE PAS les reproduire)\n"
                + "\n".join(
                    f"- Tentative {i+1}: {err[:200]}"
                    for i, err in enumerate(previous_errors)
                )
            )

        # Ajouter les apprentissages pertinents
        learnings = await self._learning.format_learnings_for_prompt(task_description)
        if learnings:
            parts.append(learnings)

        parts.append(
            "## Instructions\n"
            "1. Lis le code source existant si necessaire (prefixe 'jarvis/')\n"
            "2. Implemente la tache en ecrivant les fichiers dans le workspace\n"
            "3. Verifie que le code fonctionne (syntaxe, imports)\n"
            "4. Explique ce que tu as fait a la fin"
        )

        return "\n\n".join(parts)

    async def _get_budget_info(self, blueprint_id: str) -> dict:
        """Recupere les infos de budget d'un Blueprint."""
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT budget_usd, cost_spent_usd FROM foreman_blueprints "
                "WHERE id = $1::uuid",
                blueprint_id,
            )
            return {
                "budget": float(row["budget_usd"]) if row else 0.0,
                "spent": float(row["cost_spent_usd"]) if row else 0.0,
            }
