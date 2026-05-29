"""Improvement tools skill — boucle d'auto-amélioration de JARVIS.

Permet à JARVIS de signaler un manque de capacité et de déclencher
automatiquement une boucle d'amélioration :
  JARVIS → request_improvement() → Redis queue
  → improvement-worker → Claude API → the Operator approuve via WhatsApp
  → déploiement automatique du correctif

À appeler IMMÉDIATEMENT quand un outil échoue ou est indisponible.
Ne jamais dire "je ne peux pas" sans appeler ce skill d'abord.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# TTL des demandes dans Redis : 7 jours
_IMPROVEMENT_TTL_SECONDS: int = 86400 * 7


def request_improvement(
    gap: str,
    context: str = "",
    urgency: str = "medium",
) -> dict:
    """Signaler un manque de capacité et déclencher une demande d'amélioration.

    L'improvement-worker surveille Redis et traitera automatiquement cette
    demande : appel Claude API pour générer un correctif, puis notification
    WhatsApp à the Operator pour approbation (commande "APPROVE {id}").

    Args:
        gap: Description précise du manque ou de l'erreur.
             Ex: "pdf_extract échoue: ImportError PyMuPDF non installé"
             Ex: "vault_search retourne 'GraphRAG indisponible'"
        context: Ce que the Operator voulait faire quand le problème est survenu.
        urgency: Niveau d'urgence — "low", "medium" ou "high".

    Returns:
        {"status": "queued", "id": "<id>", "message": "<message pour the Operator>"}
        ou {"status": "error", "error": "...", "message": "..."}
    """
    try:
        import redis as _redis

        r = _redis.from_url(REDIS_URL, decode_responses=True)

        request_id = str(uuid.uuid4())[:8]
        timestamp = datetime.now(timezone.utc).isoformat()

        payload = {
            "id": request_id,
            "gap": gap,
            "context": context,
            "urgency": urgency,
            "timestamp": timestamp,
            "status": "pending",
        }

        # Persiste la demande (clé individuelle pour lookup par id)
        key = f"improvement:pending:{request_id}"
        r.set(key, json.dumps(payload, ensure_ascii=False))
        r.expire(key, _IMPROVEMENT_TTL_SECONDS)

        # Ajoute à la liste de traitement pour le worker (FIFO)
        r.rpush("improvement:queue", request_id)

        logger.info(
            "Improvement request queued — id=%s urgency=%s gap=%s",
            request_id,
            urgency,
            gap[:80],
        )

        return {
            "status": "queued",
            "id": request_id,
            "message": (
                f"Demande d'amélioration enregistrée (ID: {request_id}). "
                "L'improvement-worker va analyser le problème et proposer "
                "un correctif à the Operator dans quelques minutes."
            ),
        }

    except ImportError:
        logger.error("redis package not available in this environment")
        return {
            "status": "error",
            "error": "Redis non disponible",
            "message": "Impossible de mettre en file la demande (Redis non disponible).",
        }

    except Exception as exc:
        logger.exception("Failed to queue improvement request: %s", exc)
        return {
            "status": "error",
            "error": str(exc),
            "message": "Impossible de mettre en file la demande d'amélioration.",
        }
