"""Improvement Worker — boucle d'auto-amélioration autonome de JARVIS.

Ce service surveille Redis pour des demandes d'amélioration signalées par JARVIS,
appelle Claude API pour générer des correctifs, notifie the Operator via WhatsApp pour
validation, puis déploie le correctif sur approbation.

Flux complet :
1. Poll Redis `improvement:queue` toutes les 30s
2. Pour chaque demande : appelle skill_generator.generate_skill()
3. Safety check sur le code généré
4. Envoie WhatsApp à the Operator : "🔧 Correctif proposé. APPROVE {id} pour déployer."
5. Poll Redis `improvement:decision:{id}` (attente jusqu'à 24h)
6. Sur APPROVE : écrit le skill, redémarre le container security-proxy
7. Sur REJECT : archive la demande

Variables d'environnement requises :
  REDIS_URL              redis://:password@redis:6379/0
  OPENROUTER_API_KEY     clé OpenRouter
  WHATSAPP_PHONE_ID      ID du numéro WhatsApp Business
  WHATSAPP_TOKEN         Token WhatsApp Cloud API
  OPERATOR_PHONE_NUMBER     Numéro de the Operator (format international sans +)
  SKILLS_DIR             /opt/openclaw/skills (dossier de déploiement des skills)
  DOCKER_CONTAINER_NAME  jarvis-proxy (container à redémarrer après déploiement)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import redis.asyncio as aioredis

from skill_generator import generate_skill, safety_check

# ---------------------------------------------------------------------------
# Configuration du logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("improvement_worker")

# ---------------------------------------------------------------------------
# Variables d'environnement
# ---------------------------------------------------------------------------
REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")
WHATSAPP_PHONE_ID: str = os.getenv("WHATSAPP_PHONE_ID", "")
WHATSAPP_TOKEN: str = os.getenv("WHATSAPP_TOKEN", "")
OPERATOR_PHONE_NUMBER: str = os.getenv("OPERATOR_PHONE_NUMBER", os.getenv("ALLOWED_SENDER", ""))
SKILLS_DIR: Path = Path(os.getenv("SKILLS_DIR", "/opt/openclaw/skills"))
SKILL_HASHES_PATH: Path = Path(os.getenv("SKILL_HASHES_PATH", "/opt/openclaw/config/skill_hashes.json"))
DOCKER_CONTAINER_NAME: str = os.getenv("DOCKER_CONTAINER_NAME", "jarvis-proxy")

# Intervalle de poll Redis (secondes)
_POLL_INTERVAL: int = 30
# Délai maximum d'attente pour l'approbation de the Operator (secondes = 24h)
_APPROVAL_TIMEOUT: int = 86400
# Intervalle de vérification de l'approbation (secondes)
_APPROVAL_POLL_INTERVAL: int = 10


# ---------------------------------------------------------------------------
# WhatsApp
# ---------------------------------------------------------------------------

async def send_whatsapp(client: httpx.AsyncClient, text: str) -> bool:
    """Envoie un message texte WhatsApp à the Operator."""
    if not WHATSAPP_PHONE_ID or not WHATSAPP_TOKEN or not OPERATOR_PHONE_NUMBER:
        logger.warning("WhatsApp non configuré — message non envoyé: %s", text[:80])
        return False

    url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_ID}/messages"
    try:
        response = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {WHATSAPP_TOKEN}",
                "Content-Type": "application/json",
            },
            json={
                "messaging_product": "whatsapp",
                "to": OPERATOR_PHONE_NUMBER,
                "type": "text",
                "text": {"body": text},
            },
            timeout=15.0,
        )
        response.raise_for_status()
        logger.info("WhatsApp envoyé (%d chars)", len(text))
        return True
    except Exception as exc:
        logger.error("Echec envoi WhatsApp: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Déploiement du skill
# ---------------------------------------------------------------------------

def _compute_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def deploy_skill(skill_name: str, code: str) -> tuple[bool, str]:
    """Écrit le skill dans SKILLS_DIR et met à jour skill_hashes.json.

    Returns:
        (success, message)
    """
    try:
        SKILLS_DIR.mkdir(parents=True, exist_ok=True)

        # Nom de fichier sécurisé
        safe_name = skill_name.replace("-", "_").lower()
        if not safe_name.endswith(".py"):
            safe_name += ".py"
        skill_path = SKILLS_DIR / safe_name

        # Écriture du fichier
        skill_path.write_text(code, encoding="utf-8")
        logger.info("Skill écrit: %s", skill_path)

        # Mise à jour skill_hashes.json
        sha = _compute_sha256(code)
        hashes: dict = {}
        if SKILL_HASHES_PATH.exists():
            try:
                hashes = json.loads(SKILL_HASHES_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass

        hashes[safe_name] = sha
        hashes["_last_verified"] = datetime.now(timezone.utc).isoformat()
        SKILL_HASHES_PATH.parent.mkdir(parents=True, exist_ok=True)
        SKILL_HASHES_PATH.write_text(json.dumps(hashes, indent=2), encoding="utf-8")
        logger.info("skill_hashes.json mis à jour: %s → %s", safe_name, sha[:16])

        return True, f"Skill '{safe_name}' déployé avec succès."

    except Exception as exc:
        logger.exception("Erreur lors du déploiement du skill")
        return False, f"Erreur déploiement: {exc}"


async def restart_security_proxy() -> bool:
    """Redémarre le container security-proxy via Docker socket."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "restart", DOCKER_CONTAINER_NAME,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        if proc.returncode == 0:
            logger.info("Container %s redémarré avec succès.", DOCKER_CONTAINER_NAME)
            return True
        else:
            logger.error(
                "Echec redémarrage container: returncode=%d stderr=%s",
                proc.returncode,
                stderr.decode()[:200],
            )
            return False
    except asyncio.TimeoutError:
        logger.error("Timeout lors du redémarrage du container")
        return False
    except FileNotFoundError:
        logger.error("docker CLI non disponible — socket Docker non monté ?")
        return False
    except Exception as exc:
        logger.exception("Erreur lors du redémarrage: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Boucle principale
# ---------------------------------------------------------------------------

async def process_improvement(
    redis: aioredis.Redis,
    http: httpx.AsyncClient,
    improvement_id: str,
) -> None:
    """Traite une demande d'amélioration de bout en bout."""
    key = f"improvement:pending:{improvement_id}"
    raw = await redis.get(key)
    if not raw:
        logger.warning("Demande %s introuvable dans Redis.", improvement_id)
        return

    try:
        request = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("JSON invalide pour demande %s", improvement_id)
        return

    gap = request.get("gap", "")
    context = request.get("context", "")
    urgency = request.get("urgency", "medium")

    logger.info(
        "Traitement demande improvement %s — urgency=%s gap=%s",
        improvement_id, urgency, gap[:80],
    )

    # -- 1. Générer le skill via Claude API --
    await send_whatsapp(
        http,
        f"🔧 *Demande d'amélioration reçue (ID: {improvement_id})*\n"
        f"Problème : {gap[:120]}\n"
        f"⏳ Génération du correctif en cours...",
    )

    result = await generate_skill(gap=gap, context=context)

    if not result["success"]:
        error_msg = result.get("error", "Erreur inconnue")
        logger.error("Génération échouée pour %s: %s", improvement_id, error_msg)
        await send_whatsapp(
            http,
            f"❌ Impossible de générer un correctif pour la demande {improvement_id}.\n"
            f"Raison : {error_msg[:200]}\n"
            f"Problème original : {gap[:120]}",
        )
        # Archive comme failed
        await redis.set(
            f"improvement:failed:{improvement_id}",
            json.dumps({**request, "error": error_msg}),
            ex=86400 * 30,
        )
        return

    skill_name = result["skill_name"]
    description = result["description"]
    code = result["code"]
    code_preview = code[:500] + ("..." if len(code) > 500 else "")

    # -- 2. Notifier the Operator pour approbation --
    await send_whatsapp(
        http,
        f"✅ *Correctif généré (ID: {improvement_id})*\n\n"
        f"📋 *Skill :* `{skill_name}`\n"
        f"📝 *Ce qu'il fait :* {description}\n\n"
        f"```\n{code_preview}\n```\n\n"
        f"➡️ Réponds *APPROVE {improvement_id}* pour déployer\n"
        f"   ou *REJECT {improvement_id}* pour ignorer.",
    )

    logger.info(
        "Proposition envoyée à the Operator pour %s — skill=%s",
        improvement_id,
        skill_name,
    )

    # Sauvegarde la proposition générée pour le déploiement ultérieur
    await redis.set(
        f"improvement:generated:{improvement_id}",
        json.dumps({"skill_name": skill_name, "code": code, "description": description}),
        ex=_APPROVAL_TIMEOUT + 3600,
    )

    # -- 3. Attendre la décision de the Operator --
    decision_key = f"improvement:decision:{improvement_id}"
    deadline = time.time() + _APPROVAL_TIMEOUT
    decision = None

    while time.time() < deadline:
        raw_decision = await redis.get(decision_key)
        if raw_decision:
            try:
                decision = json.loads(raw_decision)
            except json.JSONDecodeError:
                pass
            break
        await asyncio.sleep(_APPROVAL_POLL_INTERVAL)

    if decision is None:
        logger.info("Timeout approbation pour %s — demande expirée.", improvement_id)
        await send_whatsapp(
            http,
            f"⏰ La demande d'amélioration {improvement_id} a expiré (24h sans réponse).\n"
            f"Envoie à nouveau ta demande si tu veux réessayer.",
        )
        return

    action = decision.get("action", "reject")

    if action == "reject":
        logger.info("Demande %s rejetée par the Operator.", improvement_id)
        await send_whatsapp(
            http,
            f"❌ Demande {improvement_id} annulée. Aucun changement effectué.",
        )
        return

    # -- 4. Déployer le skill --
    logger.info("Déploiement du skill '%s' pour demande %s", skill_name, improvement_id)

    # Récupère le code généré depuis Redis
    raw_generated = await redis.get(f"improvement:generated:{improvement_id}")
    if not raw_generated:
        await send_whatsapp(http, f"❌ Erreur : données de déploiement introuvables pour {improvement_id}.")
        return

    generated = json.loads(raw_generated)
    success, deploy_msg = deploy_skill(generated["skill_name"], generated["code"])

    if not success:
        await send_whatsapp(
            http,
            f"❌ Erreur lors du déploiement du skill.\n{deploy_msg}",
        )
        return

    # -- 5. Redémarrer le security-proxy --
    await send_whatsapp(
        http,
        f"⚙️ Skill déployé. Redémarrage de JARVIS en cours...",
    )

    restarted = await restart_security_proxy()

    if restarted:
        await send_whatsapp(
            http,
            f"✅ *Déploiement réussi ! (ID: {improvement_id})*\n"
            f"JARVIS peut maintenant : {generated['description']}\n\n"
            f"🔄 Il est prêt à utiliser le nouveau skill.",
        )
        logger.info("Improvement %s déployé avec succès.", improvement_id)
    else:
        await send_whatsapp(
            http,
            f"⚠️ Skill écrit mais redémarrage automatique impossible.\n"
            f"Lance manuellement : `docker restart {DOCKER_CONTAINER_NAME}`\n"
            f"Skill : {generated['skill_name']}",
        )

    # Marque comme terminé
    await redis.set(
        f"improvement:done:{improvement_id}",
        json.dumps({**request, "deployed": True, "skill_name": skill_name}),
        ex=86400 * 30,
    )


async def run() -> None:
    """Boucle principale du worker."""
    logger.info(
        "Improvement Worker démarré — poll_interval=%.0fs skills_dir=%s",
        _POLL_INTERVAL,
        SKILLS_DIR,
    )

    redis = aioredis.from_url(REDIS_URL, decode_responses=True)

    # Test de connexion Redis
    try:
        await redis.ping()
        logger.info("Redis connecté : %s", REDIS_URL)
    except Exception as exc:
        logger.error("Impossible de se connecter à Redis: %s", exc)
        sys.exit(1)

    async with httpx.AsyncClient() as http:
        while True:
            try:
                # Poll: récupère le prochain ID en attente (LPOP = FIFO)
                improvement_id = await redis.lpop("improvement:queue")
                if improvement_id:
                    logger.info("Nouvelle demande : %s", improvement_id)
                    # Lance le traitement sans bloquer le poll
                    asyncio.create_task(
                        process_improvement(redis, http, improvement_id)
                    )
                else:
                    # Rien en attente — on attend le prochain cycle
                    await asyncio.sleep(_POLL_INTERVAL)

            except aioredis.RedisError as exc:
                logger.error("Erreur Redis: %s — retry dans 60s", exc)
                await asyncio.sleep(60.0)

            except Exception as exc:
                logger.exception("Erreur inattendue dans la boucle principale: %s", exc)
                await asyncio.sleep(10.0)


if __name__ == "__main__":
    asyncio.run(run())
