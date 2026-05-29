"""WhatsApp Notifier — envoie des notifications a the Operator.

Reutilise le pattern de l'improvement-worker.
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

WHATSAPP_PHONE_ID: str = os.getenv("WHATSAPP_PHONE_ID", "")
WHATSAPP_TOKEN: str = os.getenv("WHATSAPP_TOKEN", "")
OPERATOR_PHONE_NUMBER: str = os.getenv(
    "OPERATOR_PHONE_NUMBER", os.getenv("ALLOWED_SENDER", "")
)


class WhatsAppNotifier:
    """Envoie des messages WhatsApp a the Operator."""

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self._http = http_client

    async def send(self, text: str) -> bool:
        """Envoie un message texte a the Operator via WhatsApp Cloud API."""
        if not WHATSAPP_PHONE_ID or not WHATSAPP_TOKEN or not OPERATOR_PHONE_NUMBER:
            logger.warning("WhatsApp non configure — message non envoye: %s", text[:80])
            return False

        url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_ID}/messages"
        try:
            response = await self._http.post(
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
            logger.info("WhatsApp envoye (%d chars)", len(text))
            return True
        except Exception as exc:
            logger.error("Echec envoi WhatsApp: %s", exc)
            return False

    async def notify_blueprint_plan(
        self, blueprint_id: str, title: str, tasks_summary: str
    ) -> bool:
        """Envoie le plan d'un Blueprint pour approbation."""
        short_id = blueprint_id[:8]
        text = (
            f"📋 *Plan du Blueprint : {title}*\n\n"
            f"{tasks_summary}\n\n"
            f"➡️ Reponds *APPROVE FOREMAN {short_id}* pour lancer\n"
            f"   ou *REJECT FOREMAN {short_id}* pour annuler."
        )
        return await self.send(text)

    async def notify_task_progress(
        self, title: str, task_num: int, total_tasks: int, task_title: str
    ) -> bool:
        """Notifie la progression d'une tache."""
        return await self.send(
            f"⚙️ *{title}* — Tache {task_num}/{total_tasks} terminee\n"
            f"✅ {task_title}"
        )

    async def notify_task_failure(
        self, title: str, task_title: str, attempt: int, error: str
    ) -> bool:
        """Notifie l'echec d'une tache apres 5 tentatives."""
        return await self.send(
            f"❌ *{title}* — Tache bloquee apres {attempt} tentatives\n\n"
            f"Tache: {task_title}\n"
            f"Erreur: {error[:300]}\n\n"
            f"J'ai besoin de ton aide pour continuer."
        )

    async def notify_blueprint_complete(
        self, title: str, total_tasks: int, cost_usd: float, diff_summary: str
    ) -> bool:
        """Notifie la completion d'un Blueprint."""
        return await self.send(
            f"✅ *Blueprint termine : {title}*\n\n"
            f"📊 {total_tasks} taches completees\n"
            f"💰 Cout : ${cost_usd:.2f} USD\n\n"
            f"📝 Resume des changements :\n{diff_summary[:500]}"
        )

    async def notify_budget_exceeded(
        self, title: str, budget: float, spent: float
    ) -> bool:
        """Notifie le depassement de budget."""
        return await self.send(
            f"⚠️ *Budget depasse pour : {title}*\n\n"
            f"Budget : ${budget:.2f}\n"
            f"Depense : ${spent:.2f}\n\n"
            f"Execution mise en pause."
        )
