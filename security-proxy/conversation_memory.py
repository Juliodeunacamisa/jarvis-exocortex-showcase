"""Mémoire de conversation Redis pour JARVIS.

Stocke l'historique des échanges par sender_id afin que le LLM dispose
du contexte des messages précédents à chaque appel.

Clé Redis : ``conv:{sender_id}``
Valeur     : liste JSON de dicts ``{"role": "user"|"assistant", "content": str}``
TTL        : 86 400 s (24 h) — reset quotidien naturel
Max        : 20 messages (10 tours) — les plus anciens sont supprimés en FIFO
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

_MAX_MESSAGES: int = 20
_TTL_SECONDS: int = 86_400  # 24 h


class ConversationMemory:
    """Gestion de l'historique de conversation par utilisateur dans Redis.

    Si Redis est indisponible, les appels se dégradent silencieusement
    (historique vide retourné, écritures ignorées).
    """

    def __init__(self, redis_client: Any | None = None) -> None:
        """Initialise la mémoire avec un client Redis optionnel.

        Args:
            redis_client: Client ``redis.asyncio`` déjà connecté, ou ``None``
                          pour fonctionner sans persistance.
        """
        self._redis = redis_client

    # ------------------------------------------------------------------
    # Clé Redis
    # ------------------------------------------------------------------

    @staticmethod
    def _key(sender_id: str) -> str:
        return f"conv:{sender_id}"

    # ------------------------------------------------------------------
    # Lecture
    # ------------------------------------------------------------------

    async def get_history(self, sender_id: str) -> list[dict[str, str]]:
        """Retourne l'historique de conversation pour un utilisateur.

        Args:
            sender_id: Identifiant de l'utilisateur (numéro WhatsApp).

        Returns:
            Liste de dicts ``{"role": ..., "content": ...}`` du plus ancien
            au plus récent. Liste vide si Redis indisponible ou aucun historique.
        """
        if self._redis is None:
            return []

        try:
            raw: str | None = await self._redis.get(self._key(sender_id))
            if not raw:
                return []
            history: list[dict[str, str]] = json.loads(raw)
            return history
        except Exception as exc:
            logger.warning(
                "ConversationMemory: échec de lecture pour %s — %s", sender_id, exc
            )
            return []

    # ------------------------------------------------------------------
    # Écriture
    # ------------------------------------------------------------------

    async def add_exchange(
        self, sender_id: str, user_message: str, assistant_message: str
    ) -> None:
        """Ajoute un échange utilisateur/assistant à l'historique.

        Si l'historique dépasse _MAX_MESSAGES, les messages les plus anciens
        sont supprimés (politique FIFO).

        Args:
            sender_id: Identifiant de l'utilisateur.
            user_message: Message de l'utilisateur.
            assistant_message: Réponse de l'assistant.
        """
        if self._redis is None:
            return

        try:
            history = await self.get_history(sender_id)

            history.append({"role": "user", "content": user_message})
            history.append({"role": "assistant", "content": assistant_message})

            # Tronque en FIFO si nécessaire
            if len(history) > _MAX_MESSAGES:
                history = history[len(history) - _MAX_MESSAGES :]

            await self._redis.set(
                self._key(sender_id),
                json.dumps(history, ensure_ascii=False),
                ex=_TTL_SECONDS,
            )
            logger.debug(
                "ConversationMemory: historique mis à jour pour %s (%d messages)",
                sender_id,
                len(history),
            )
        except Exception as exc:
            logger.warning(
                "ConversationMemory: échec d'écriture pour %s — %s", sender_id, exc
            )

    async def clear(self, sender_id: str) -> None:
        """Efface l'historique d'un utilisateur.

        Args:
            sender_id: Identifiant de l'utilisateur.
        """
        if self._redis is None:
            return
        try:
            await self._redis.delete(self._key(sender_id))
            logger.info("ConversationMemory: historique effacé pour %s", sender_id)
        except Exception as exc:
            logger.warning(
                "ConversationMemory: échec de suppression pour %s — %s", sender_id, exc
            )
