"""Foreman tools — permet a JARVIS de soumettre des Blueprints au Chef de Chantier.

Skills JARVIS pour l'interaction avec le service Foreman :
- foreman_submit_blueprint : soumettre un Blueprint pour implementation autonome
- foreman_status : voir le statut des Blueprints en cours
- foreman_pause : mettre en pause un Blueprint
- foreman_resume : reprendre un Blueprint en pause
"""

from __future__ import annotations

import json
import logging
import os
import uuid

import redis

logger = logging.getLogger(__name__)

REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")


def _get_redis() -> redis.Redis:
    """Connexion Redis synchrone."""
    return redis.from_url(REDIS_URL, decode_responses=True)


async def foreman_submit_blueprint(
    title: str,
    blueprint_markdown: str,
    budget_usd: float = 10.0,
) -> dict:
    """Soumettre un Blueprint au Foreman pour planification et execution autonome.

    Le Foreman analysera le Blueprint, creera un plan d'implementation,
    et demandera l'approbation de the Operator avant de commencer le travail.

    Args:
        title: Titre du projet.
        blueprint_markdown: Contenu Markdown du Blueprint.
        budget_usd: Budget maximum en USD (defaut 10).

    Returns:
        Statut de la soumission avec l'ID du Blueprint.
    """
    try:
        r = _get_redis()
        blueprint_id = str(uuid.uuid4())

        # Sauvegarder le Blueprint dans Redis
        r.set(
            f"foreman:blueprint:{blueprint_id}",
            json.dumps({
                "title": title,
                "markdown": blueprint_markdown,
                "budget_usd": budget_usd,
            }),
            ex=86400 * 7,  # TTL 7 jours
        )

        # Ajouter a la queue
        r.rpush("foreman:queue", blueprint_id)

        logger.info(
            "Blueprint soumis au Foreman: %s (id=%s, budget=$%.2f)",
            title, blueprint_id[:8], budget_usd,
        )

        return {
            "status": "queued",
            "blueprint_id": blueprint_id,
            "short_id": blueprint_id[:8],
            "message": (
                f"Blueprint '{title}' soumis au Foreman. "
                f"ID: {blueprint_id[:8]}. Budget: ${budget_usd:.2f}. "
                f"Le Foreman va analyser le Blueprint et generer un plan. "
                f"the Operator recevra le plan pour approbation via WhatsApp."
            ),
        }
    except Exception as exc:
        logger.error("Erreur soumission Blueprint: %s", exc)
        return {
            "status": "error",
            "message": f"Impossible de soumettre le Blueprint: {exc}",
        }


async def foreman_status(blueprint_id: str = "") -> dict:
    """Voir le statut d'un Blueprint ou de tous les Blueprints actifs.

    Args:
        blueprint_id: ID du Blueprint (optionnel, vide = tous).

    Returns:
        Statut du/des Blueprint(s).
    """
    try:
        # On interroge PostgreSQL via une connexion directe
        # Pour simplifier, on utilise Redis comme cache de statut
        r = _get_redis()

        if blueprint_id:
            raw = r.get(f"foreman:blueprint:{blueprint_id}")
            if raw:
                data = json.loads(raw)
                return {
                    "status": "found",
                    "blueprint_id": blueprint_id[:8],
                    "title": data.get("title", ""),
                    "message": (
                        f"Blueprint '{data.get('title', '')}' est en cours de traitement. "
                        f"Consulte WhatsApp pour les mises a jour en temps reel."
                    ),
                }
            return {
                "status": "not_found",
                "message": f"Blueprint '{blueprint_id[:8]}' introuvable.",
            }

        # Lister la queue
        queue_length = r.llen("foreman:queue")
        return {
            "status": "ok",
            "queue_length": queue_length,
            "message": (
                f"{queue_length} Blueprint(s) en attente dans la queue du Foreman."
                if queue_length > 0
                else "Aucun Blueprint en attente. Le Foreman est disponible."
            ),
        }
    except Exception as exc:
        logger.error("Erreur statut Foreman: %s", exc)
        return {"status": "error", "message": f"Erreur: {exc}"}


async def foreman_pause(blueprint_id: str) -> dict:
    """Mettre en pause un Blueprint en cours d'execution.

    Args:
        blueprint_id: ID du Blueprint a mettre en pause.

    Returns:
        Confirmation de la mise en pause.
    """
    try:
        r = _get_redis()
        r.set(
            f"foreman:pause:{blueprint_id[:8]}",
            json.dumps({"action": "pause"}),
            ex=86400,
        )
        return {
            "status": "paused",
            "message": f"Signal de pause envoye pour le Blueprint {blueprint_id[:8]}.",
        }
    except Exception as exc:
        return {"status": "error", "message": f"Erreur: {exc}"}


async def foreman_resume(blueprint_id: str) -> dict:
    """Reprendre un Blueprint en pause.

    Args:
        blueprint_id: ID du Blueprint a reprendre.

    Returns:
        Confirmation de la reprise.
    """
    try:
        r = _get_redis()
        r.delete(f"foreman:pause:{blueprint_id[:8]}")
        # Re-ajouter a la queue pour reprise
        r.rpush("foreman:queue", blueprint_id)
        return {
            "status": "resumed",
            "message": f"Blueprint {blueprint_id[:8]} remis dans la queue.",
        }
    except Exception as exc:
        return {"status": "error", "message": f"Erreur: {exc}"}
