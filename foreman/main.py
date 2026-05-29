"""Foreman — Chef de Chantier autonome de JARVIS.

Ce service orchestre Claude API pour implementer des projets
(Blueprints) de maniere autonome, etape par etape.

Flux :
1. Poll Redis `foreman:queue` toutes les 30s
2. Parse le Blueprint (Markdown → plan de taches)
3. Envoie le plan a the Operator via WhatsApp pour approbation
4. Sur APPROVE : execute chaque tache via Claude API + outils
5. Verifie chaque tache, retry si echec (max 5)
6. Apprend des erreurs pour ne plus les refaire

Variables d'environnement requises :
  DATABASE_URL           postgresql://...
  REDIS_URL              redis://...
  OPENROUTER_API_KEY     cle OpenRouter
  WHATSAPP_PHONE_ID      ID du numero WhatsApp Business
  WHATSAPP_TOKEN         Token WhatsApp Cloud API
  OPERATOR_PHONE_NUMBER     Numero de the Operator
  WORKSPACE_DIR          /opt/foreman/workspace
  JARVIS_DIR             /opt/jarvis (lecture seule)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

import asyncpg
import httpx
import redis.asyncio as aioredis

from blueprint_parser import BlueprintParser
from cost_tracker import CostTracker
from git_manager import GitManager
from learning import LearningSystem
from sandbox import Sandbox
from task_engine import TaskEngine
from verifier import Verifier
from whatsapp_notifier import WhatsAppNotifier
from worker import Worker

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("foreman")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DATABASE_URL: str = os.getenv("DATABASE_URL", "")
REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")
WORKSPACE_DIR: Path = Path(os.getenv("WORKSPACE_DIR", "/opt/foreman/workspace"))
JARVIS_DIR: Path = Path(os.getenv("JARVIS_DIR", "/opt/jarvis"))

_POLL_INTERVAL: float = 30.0


def _task_done_callback(task: asyncio.Task) -> None:
    """Log les exceptions des taches en arriere-plan."""
    if task.cancelled():
        logger.warning("Tache Blueprint annulee.")
        return
    exc = task.exception()
    if exc:
        logger.exception("Erreur dans le traitement du Blueprint: %s", exc, exc_info=exc)
_APPROVAL_TIMEOUT: float = 86400.0  # 24h
_APPROVAL_POLL_INTERVAL: float = 15.0


# ---------------------------------------------------------------------------
# Initialisation de la base de donnees
# ---------------------------------------------------------------------------

async def _apply_schema(pool: asyncpg.Pool) -> None:
    """Applique le schema SQL si les tables n'existent pas."""
    schema_path = Path(__file__).parent / "schema.sql"
    if not schema_path.exists():
        logger.warning("schema.sql introuvable, tables non creees.")
        return

    async with pool.acquire() as conn:
        # Verifier si les tables existent deja
        exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM information_schema.tables "
            "WHERE table_name = 'foreman_blueprints')"
        )
        if exists:
            logger.info("Tables Foreman deja presentes.")
            return

        sql = schema_path.read_text(encoding="utf-8")
        await conn.execute(sql)
        logger.info("Schema Foreman applique avec succes.")


# ---------------------------------------------------------------------------
# Traitement d'un Blueprint
# ---------------------------------------------------------------------------

async def process_blueprint(
    redis_client: aioredis.Redis,
    db_pool: asyncpg.Pool,
    http: httpx.AsyncClient,
    blueprint_id: str,
) -> None:
    """Traite un Blueprint de bout en bout."""
    notifier = WhatsAppNotifier(http)

    # -- 1. Recuperer le Blueprint depuis Redis --
    raw = await redis_client.get(f"foreman:blueprint:{blueprint_id}")
    if not raw:
        logger.warning("Blueprint %s introuvable dans Redis.", blueprint_id)
        return

    try:
        blueprint_data = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("JSON invalide pour Blueprint %s", blueprint_id)
        return

    title = blueprint_data.get("title", "Sans titre")
    markdown = blueprint_data.get("markdown", "")
    budget = float(blueprint_data.get("budget_usd", 10.0))

    logger.info("Traitement Blueprint: %s (id=%s, budget=$%.2f)", title, blueprint_id, budget)

    # -- 2. Sauvegarder dans PostgreSQL --
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO foreman_blueprints (id, title, raw_markdown, budget_usd, status)
            VALUES ($1::uuid, $2, $3, $4, 'planning')
            ON CONFLICT (id) DO UPDATE SET status = 'planning'
            """,
            blueprint_id, title, markdown, budget,
        )

    # -- 3. Parser le Blueprint et generer le plan --
    await notifier.send(
        f"📋 *Blueprint recu : {title}*\n"
        f"⏳ Analyse et generation du plan en cours..."
    )

    parser = BlueprintParser(OPENROUTER_API_KEY)
    sandbox = Sandbox(WORKSPACE_DIR, JARVIS_DIR)

    # Lire le contexte du code JARVIS pour enrichir le plan
    jarvis_context = ""
    try:
        jarvis_files = sandbox.list_directory(str(JARVIS_DIR))
        jarvis_context = f"Structure du projet JARVIS:\n{jarvis_files[:2000]}"
    except Exception:
        pass

    parse_result = await parser.parse_and_plan(markdown, jarvis_context)

    if not parse_result["success"]:
        error = parse_result.get("error", "Erreur inconnue")
        logger.error("Parsing echoue pour Blueprint %s: %s", blueprint_id, error)
        await notifier.send(
            f"❌ Impossible d'analyser le Blueprint *{title}*.\n"
            f"Erreur: {error[:200]}"
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE foreman_blueprints SET status = 'failed', error_summary = $1 "
                "WHERE id = $2::uuid",
                error[:500], blueprint_id,
            )
        return

    tasks = parse_result["tasks"]
    goal = parse_result.get("goal", "")
    constraints = parse_result.get("constraints", [])
    acceptance = parse_result.get("acceptance_criteria", [])

    # Sauvegarder le goal/constraints dans PostgreSQL
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE foreman_blueprints
            SET parsed_goal = $1, parsed_constraints = $2, parsed_acceptance = $3,
                status = 'awaiting_approval'
            WHERE id = $4::uuid
            """,
            goal,
            json.dumps(constraints),
            json.dumps(acceptance),
            blueprint_id,
        )
        # Inserer les taches
        for i, task in enumerate(tasks):
            await conn.execute(
                """
                INSERT INTO foreman_tasks
                    (blueprint_id, sequence_num, title, description,
                     expected_files, verification, difficulty)
                VALUES ($1::uuid, $2, $3, $4, $5, $6, $7)
                """,
                blueprint_id,
                i + 1,
                task["title"],
                task["description"],
                json.dumps(task.get("expected_files", [])),
                json.dumps(task.get("verification", {})),
                task.get("difficulty", "medium"),
            )

    # -- 4. Envoyer le plan a the Operator pour approbation --
    tasks_summary_lines = []
    for i, task in enumerate(tasks, 1):
        diff = task.get("difficulty", "medium")
        tasks_summary_lines.append(f"{i}. [{diff}] {task['title']}")
    tasks_summary = "\n".join(tasks_summary_lines)

    risk_note = ""
    if budget > 0:
        risk_note = f"\n💰 Budget max: ${budget:.2f} USD"

    await notifier.notify_blueprint_plan(
        blueprint_id, title, tasks_summary + risk_note
    )

    logger.info(
        "Plan envoye a the Operator: %d taches pour Blueprint %s",
        len(tasks), blueprint_id,
    )

    # -- 5. Attendre l'approbation --
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE foreman_blueprints SET status = 'awaiting_approval' WHERE id = $1::uuid",
            blueprint_id,
        )

    decision_key = f"foreman:decision:{blueprint_id[:8]}"
    deadline = time.time() + _APPROVAL_TIMEOUT
    decision = None

    while time.time() < deadline:
        raw_decision = await redis_client.get(decision_key)
        if raw_decision:
            try:
                decision = json.loads(raw_decision)
            except json.JSONDecodeError:
                pass
            break
        await asyncio.sleep(_APPROVAL_POLL_INTERVAL)

    if decision is None:
        logger.info("Timeout approbation pour Blueprint %s", blueprint_id)
        await notifier.send(
            f"⏰ Le Blueprint *{title}* a expire (24h sans reponse)."
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE foreman_blueprints SET status = 'failed', "
                "error_summary = 'Timeout approbation' WHERE id = $1::uuid",
                blueprint_id,
            )
        return

    if decision.get("action") == "reject":
        logger.info("Blueprint %s rejete par the Operator.", blueprint_id)
        await notifier.send(f"❌ Blueprint *{title}* annule.")
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE foreman_blueprints SET status = 'failed', "
                "error_summary = 'Rejete par the Operator' WHERE id = $1::uuid",
                blueprint_id,
            )
        return

    # -- 6. Blueprint approuve → execution --
    logger.info("Blueprint %s approuve. Lancement de l'execution.", blueprint_id)

    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE foreman_blueprints SET status = 'approved', "
            "approved_at = NOW(), approved_by = $1 WHERE id = $2::uuid",
            decision.get("approved_by", "the Operator"), blueprint_id,
        )

    await notifier.send(
        f"✅ Blueprint *{title}* approuve. Execution lancee !\n"
        f"Je t'enverrai des mises a jour a chaque tache terminee."
    )

    # Initialiser les composants pour l'execution
    git = GitManager(WORKSPACE_DIR)
    git.init_repo()

    cost_tracker = CostTracker(db_pool)
    learning = LearningSystem(db_pool)
    worker = Worker(OPENROUTER_API_KEY, sandbox, cost_tracker)
    verifier = Verifier(sandbox)

    engine = TaskEngine(
        db_pool=db_pool,
        redis_client=redis_client,
        worker=worker,
        verifier=verifier,
        learning=learning,
        git=git,
        notifier=notifier,
        cost_tracker=cost_tracker,
        sandbox=sandbox,
    )

    await engine.execute_blueprint(blueprint_id, title)


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------

async def run() -> None:
    """Boucle principale du Foreman."""
    logger.info("Foreman demarre — workspace=%s", WORKSPACE_DIR)

    if not DATABASE_URL:
        logger.error("DATABASE_URL non configure. Arret.")
        sys.exit(1)
    if not OPENROUTER_API_KEY:
        logger.error("OPENROUTER_API_KEY non configure. Arret.")
        sys.exit(1)

    # Connexions
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=5)
    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)

    try:
        await redis_client.ping()
        logger.info("Redis connecte: %s", REDIS_URL)
    except Exception as exc:
        logger.error("Impossible de se connecter a Redis: %s", exc)
        sys.exit(1)

    # Appliquer le schema
    await _apply_schema(db_pool)

    # Initialiser le workspace Git
    git = GitManager(WORKSPACE_DIR)
    git.init_repo()

    logger.info("Foreman pret. En attente de Blueprints...")

    async with httpx.AsyncClient() as http:
        while True:
            try:
                blueprint_id = await redis_client.lpop("foreman:queue")
                if blueprint_id:
                    logger.info("Nouveau Blueprint: %s", blueprint_id)
                    # Traiter dans une tache separee avec gestion d'erreur
                    task = asyncio.create_task(
                        process_blueprint(redis_client, db_pool, http, blueprint_id)
                    )
                    task.add_done_callback(_task_done_callback)
                else:
                    await asyncio.sleep(_POLL_INTERVAL)

            except aioredis.RedisError as exc:
                logger.error("Erreur Redis: %s — retry dans 60s", exc)
                await asyncio.sleep(60.0)

            except Exception as exc:
                logger.exception("Erreur inattendue: %s", exc)
                await asyncio.sleep(10.0)


if __name__ == "__main__":
    asyncio.run(run())
