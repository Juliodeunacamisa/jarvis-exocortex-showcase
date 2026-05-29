"""
WhatsApp Bridge — Pont entre WhatsApp et le Security Proxy.

Recoit les webhooks WhatsApp, verifie l'identite de l'expediteur,
transmet les messages au Security Proxy et renvoie les reponses
via l'API WhatsApp Cloud.
"""

import logging
import os
import re
import sys
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel

from audio_transcriber import preload_model, transcribe_whatsapp_audio
from auth_handler import AuthHandler
from voice_sender import send_voice_message

# ---------------------------------------------------------------------------
# Configuration du logging structure
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("whatsapp_bridge")

# ---------------------------------------------------------------------------
# Variables d'environnement
# ---------------------------------------------------------------------------
WHATSAPP_PHONE_ID: str = os.environ.get("WHATSAPP_PHONE_ID", "")
WHATSAPP_TOKEN: str = os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_VERIFY_TOKEN: str = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
ALLOWED_SENDER: str = os.environ.get("ALLOWED_SENDER", "")
SECURITY_PROXY_URL: str = os.environ.get("SECURITY_PROXY_URL", "http://security-proxy:8000")
RED_OVERRIDE_PASSWORD: str = os.environ.get("RED_OVERRIDE_PASSWORD", "")

# Pattern pour les reponses d'approbation ORANGE: "oui <id>" ou "non"
APPROVAL_PATTERN = re.compile(r"^oui\s+(\S+)$", re.IGNORECASE)
REJECTION_PATTERN = re.compile(r"^non$", re.IGNORECASE)

# Pattern pour les approbations improvement-worker: "APPROVE <id>" ou "REJECT <id>"
IMPROVE_APPROVE_PATTERN = re.compile(r"^APPROVE\s+(\S+)$", re.IGNORECASE)
IMPROVE_REJECT_PATTERN = re.compile(r"^REJECT\s+(\S+)$", re.IGNORECASE)

# Pattern pour les approbations Foreman: "APPROVE FOREMAN <id>" ou "REJECT FOREMAN <id>"
FOREMAN_APPROVE_PATTERN = re.compile(r"^APPROVE\s+FOREMAN\s+(\S+)$", re.IGNORECASE)
FOREMAN_REJECT_PATTERN = re.compile(r"^REJECT\s+FOREMAN\s+(\S+)$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Deduplication des messages entrants
# ---------------------------------------------------------------------------
# WhatsApp retente les webhooks si la reponse est lente (ex: transcription
# vocale). On stocke les message_id recents pour ignorer les doublons.
_DEDUP_WINDOW_SECONDS: int = 1800  # 30 minutes
_seen_messages: dict[str, float] = {}  # {message_id: timestamp}


def _is_duplicate(message_id: str) -> bool:
    """Verifie si un message_id a deja ete traite dans la fenetre de dedup.

    Nettoie aussi les entrees expirees pour eviter les fuites memoire.
    """
    now = time.monotonic()

    # Nettoyage des entrees expirees (max ~100 entrees en pratique)
    expired = [
        mid for mid, ts in _seen_messages.items()
        if now - ts > _DEDUP_WINDOW_SECONDS
    ]
    for mid in expired:
        del _seen_messages[mid]

    if message_id in _seen_messages:
        logger.info("Message duplique ignore — message_id=%s", message_id)
        return True

    _seen_messages[message_id] = now
    return False

# ---------------------------------------------------------------------------
# Modeles Pydantic
# ---------------------------------------------------------------------------


class ProxyRequest(BaseModel):
    """Requete envoyee au Security Proxy — correspond au schema ProcessRequest du proxy."""

    sender_id: str
    message_text: str


class ProxyResponse(BaseModel):
    """Reponse recue du Security Proxy — correspond au schema ProcessResponse du proxy."""

    response: str
    processing_time_ms: float


class HealthResponse(BaseModel):
    """Reponse du endpoint de sante."""

    status: str
    service: str
    version: str


# ---------------------------------------------------------------------------
# Client HTTP partage
# ---------------------------------------------------------------------------
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    """Renvoie le client HTTP partage (deja initialise)."""
    assert _http_client is not None, "Le client HTTP n'est pas initialise."
    return _http_client


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    """Gere le cycle de vie de l'application (demarrage / arret)."""
    global _http_client  # noqa: PLW0603
    _http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=90.0, write=10.0, pool=10.0)
    )
    logger.info("WhatsApp Bridge demarre")

    await preload_model()

    if not WHATSAPP_PHONE_ID or not WHATSAPP_TOKEN:
        logger.warning(
            "WHATSAPP_PHONE_ID ou WHATSAPP_TOKEN manquant — "
            "l'envoi de messages sera impossible."
        )
    if not ALLOWED_SENDER:
        logger.warning(
            "ALLOWED_SENDER non defini — tous les messages seront rejetes."
        )

    yield

    await _http_client.aclose()
    logger.info("WhatsApp Bridge arrete")


# ---------------------------------------------------------------------------
# Application FastAPI
# ---------------------------------------------------------------------------
app = FastAPI(
    title="WhatsApp Bridge",
    description="Pont WhatsApp vers le Security Proxy de l'Exocortex.",
    version="1.0.0",
    lifespan=lifespan,
)

auth_handler = AuthHandler(allowed_sender=ALLOWED_SENDER)


# ---------------------------------------------------------------------------
# Utilitaires WhatsApp
# ---------------------------------------------------------------------------
async def send_whatsapp_message(recipient: str, text: str) -> None:
    """Envoie un message texte via l'API WhatsApp Cloud.

    Args:
        recipient: Numero du destinataire (format international sans +).
        text: Contenu du message a envoyer.
    """
    url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "text",
        "text": {"body": text},
    }

    client = _get_http_client()
    try:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        logger.info("Message envoye a %s (%d caracteres)", recipient, len(text))
    except httpx.HTTPStatusError as exc:
        logger.error(
            "Echec de l'envoi WhatsApp — HTTP %d: %s",
            exc.response.status_code,
            exc.response.text,
        )
        raise
    except httpx.RequestError as exc:
        logger.error("Erreur reseau lors de l'envoi WhatsApp: %s", exc)
        raise


async def extract_message(payload: dict[str, Any]) -> tuple[str, str] | None:
    """Extrait le texte et le numero de l'expediteur du webhook WhatsApp.

    Supporte les messages de type ``text`` et ``audio`` (vocaux).
    Les messages audio sont téléchargés et transcrits via Faster-Whisper.

    Args:
        payload: Corps JSON du webhook WhatsApp.

    Returns:
        Tuple ``(sender, text)`` ou ``None`` si le payload ne contient
        pas de message exploitable.
    """
    try:
        entry = payload.get("entry", [])
        if not entry:
            return None

        changes = entry[0].get("changes", [])
        if not changes:
            return None

        value = changes[0].get("value", {})
        messages = value.get("messages", [])
        if not messages:
            return None

        message = messages[0]
        msg_type: str = message.get("type", "")

        if msg_type == "text":
            sender: str = message.get("from", "")
            text: str = message.get("text", {}).get("body", "")
            if not sender or not text:
                return None
            return sender, text

        if msg_type == "audio":
            sender = message.get("from", "")
            audio_info = message.get("audio", {})
            media_id: str = audio_info.get("id", "")
            if not sender or not media_id:
                logger.warning("Message audio sans expediteur ou sans media_id.")
                return None
            transcription = await transcribe_whatsapp_audio(media_id)
            if not transcription:
                logger.warning(
                    "Transcription vide ou echouee pour media_id=%s.", media_id
                )
                return (
                    sender,
                    "[Message vocal recu mais transcription impossible. "
                    "Peux-tu renvoyer en texte ?]",
                )
            logger.info(
                "Message vocal de %s transcrit (%d chars) : %s",
                sender,
                len(transcription),
                transcription[:80],
            )
            return sender, f"[Message vocal transcrit]: {transcription}"

        logger.info(
            "Message de type '%s' ignore (types supportes : text, audio).",
            msg_type,
        )
        return None

    except (IndexError, KeyError, TypeError) as exc:
        logger.warning("Erreur lors de l'extraction du message: %s", exc)
        return None


async def forward_to_proxy(message: str, sender: str, red_override: bool = False) -> str:
    """Transmet un message au Security Proxy et renvoie la reponse.

    Args:
        message: Texte du message utilisateur.
        sender: Numero de telephone de l'expediteur.
        red_override: Si True, demande au proxy de passer les actions RED.

    Returns:
        Texte de la reponse du Security Proxy.
    """
    client = _get_http_client()
    request_body = {"sender_id": sender, "message_text": message, "red_override": red_override}

    try:
        response = await client.post(
            f"{SECURITY_PROXY_URL}/process",
            json=request_body,
        )
        response.raise_for_status()
        proxy_response = ProxyResponse.model_validate(response.json())
        return proxy_response.response

    except httpx.HTTPStatusError as exc:
        logger.error(
            "Security Proxy a repondu HTTP %d: %s",
            exc.response.status_code,
            exc.response.text,
        )
        return "Erreur interne du systeme. Reessaie dans quelques instants."

    except httpx.RequestError as exc:
        logger.error("Impossible de joindre le Security Proxy: %s", exc)
        return "Le systeme est temporairement indisponible."


async def handle_improvement_approval(improvement_id: str, approved: bool, sender: str) -> str:
    """Envoie une decision d'approbation au Security Proxy pour l'improvement-worker.

    Args:
        improvement_id: Identifiant de la demande d'amélioration (8 chars).
        approved: True pour APPROVE, False pour REJECT.
        sender: Numero de telephone de l'expediteur.

    Returns:
        Texte de confirmation.
    """
    client = _get_http_client()
    payload: dict[str, Any] = {
        "approved_by": sender,
        "action": "approve" if approved else "reject",
    }

    try:
        response = await client.post(
            f"{SECURITY_PROXY_URL}/improvement/approve/{improvement_id}",
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
        return data.get("response", "Décision enregistrée.")

    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return f"Demande '{improvement_id}' introuvable ou expirée."
        logger.error(
            "Erreur d'approbation improvement — HTTP %d: %s",
            exc.response.status_code,
            exc.response.text,
        )
        return "Erreur lors de l'enregistrement de la décision."

    except httpx.RequestError as exc:
        logger.error("Impossible de joindre le Security Proxy pour improvement: %s", exc)
        return "Le système est temporairement indisponible."


async def handle_foreman_approval(foreman_id: str, approved: bool, sender: str) -> str:
    """Envoie une decision d'approbation au Security Proxy pour le Foreman.

    Args:
        foreman_id: Identifiant du Blueprint (8 chars).
        approved: True pour APPROVE, False pour REJECT.
        sender: Numero de telephone de l'expediteur.

    Returns:
        Texte de confirmation.
    """
    client = _get_http_client()
    payload: dict[str, Any] = {
        "approved_by": sender,
        "action": "approve" if approved else "reject",
    }

    try:
        response = await client.post(
            f"{SECURITY_PROXY_URL}/foreman/approve/{foreman_id}",
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
        return data.get("response", "Decision enregistree.")

    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return f"Blueprint '{foreman_id}' introuvable ou expire."
        logger.error(
            "Erreur d'approbation Foreman — HTTP %d: %s",
            exc.response.status_code,
            exc.response.text,
        )
        return "Erreur lors de l'enregistrement de la decision."

    except httpx.RequestError as exc:
        logger.error("Impossible de joindre le Security Proxy pour Foreman: %s", exc)
        return "Le systeme est temporairement indisponible."


async def handle_approval(action_id: str, approved: bool, sender: str) -> str:
    """Envoie une decision d'approbation au Security Proxy.

    Args:
        action_id: Identifiant de l'action a approuver/rejeter.
        approved: ``True`` pour approuver, ``False`` pour rejeter.
        sender: Numero de telephone de l'expediteur.

    Returns:
        Texte de confirmation du Security Proxy.
    """
    client = _get_http_client()
    payload: dict[str, Any] = {
        "approved_by": sender,
        "action": "approve" if approved else "reject",
    }

    try:
        response = await client.post(
            f"{SECURITY_PROXY_URL}/approve/{action_id}",
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
        return data.get("response", "Decision enregistree.")

    except httpx.HTTPStatusError as exc:
        logger.error(
            "Erreur d'approbation — HTTP %d: %s",
            exc.response.status_code,
            exc.response.text,
        )
        return "Erreur lors de l'enregistrement de la decision."

    except httpx.RequestError as exc:
        logger.error("Impossible de joindre le Security Proxy pour approbation: %s", exc)
        return "Le systeme est temporairement indisponible."


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/webhook")
async def webhook_verify(
    hub_mode: str = Query(alias="hub.mode", default=""),
    hub_verify_token: str = Query(alias="hub.verify_token", default=""),
    hub_challenge: str = Query(alias="hub.challenge", default=""),
) -> Response:
    """Verification du webhook WhatsApp (handshake initial).

    WhatsApp envoie une requete GET avec un token de verification.
    On repond avec le challenge si le token correspond.
    """
    if hub_mode == "subscribe" and hub_verify_token == WHATSAPP_VERIFY_TOKEN:
        logger.info("Webhook verifie avec succes.")
        return Response(content=hub_challenge, media_type="text/plain")

    logger.warning(
        "Echec de la verification du webhook — mode=%s, token=%s",
        hub_mode,
        hub_verify_token[:4] + "***" if hub_verify_token else "(vide)",
    )
    raise HTTPException(status_code=403, detail="Token de verification invalide.")


@app.post("/webhook")
async def webhook_receive(request: Request) -> dict[str, str]:
    """Reception et traitement des messages WhatsApp entrants.

    Flux:
    1. Extraction du message et de l'expediteur
    2. Verification de l'identite de l'expediteur
    3. Detection des patterns d'approbation (oui/non)
    4. Transmission au Security Proxy
    5. Renvoi de la reponse via WhatsApp
    """
    try:
        payload: dict[str, Any] = await request.json()
    except Exception:
        logger.warning("Payload JSON invalide recu sur /webhook.")
        raise HTTPException(status_code=400, detail="Payload JSON invalide.")

    # -- Deduplication: extraire le message_id WhatsApp et ignorer les doublons --
    try:
        wa_message_id = (
            payload.get("entry", [{}])[0]
            .get("changes", [{}])[0]
            .get("value", {})
            .get("messages", [{}])[0]
            .get("id", "")
        )
    except (IndexError, AttributeError):
        wa_message_id = ""

    if wa_message_id and _is_duplicate(wa_message_id):
        return {"status": "duplicate"}

    # WhatsApp envoie parfois des notifications de statut (delivered, read, etc.)
    extracted = await extract_message(payload)
    if extracted is None:
        return {"status": "ignored"}

    sender, text = extracted
    logger.info("Message recu de %s: %s", sender, text[:80])

    # -- Verification de l'expediteur ---
    if not auth_handler.verify_sender(sender):
        logger.warning(
            "SECURITE — message rejete de %s: %s",
            sender,
            text[:40],
        )
        return {"status": "unauthorized"}

    # -- Detection du mot de passe RED override ---
    text_stripped = text.strip()
    red_override = False
    if RED_OVERRIDE_PASSWORD and text_stripped.startswith(RED_OVERRIDE_PASSWORD):
        remainder = text_stripped[len(RED_OVERRIDE_PASSWORD):].strip()
        if remainder:
            logger.info("RED override password detecte — mode permissif active")
            text = remainder
            text_stripped = remainder
            red_override = True

    # -- Detection des patterns d'approbation ---
    # Foreman patterns (testes AVANT improve car "APPROVE FOREMAN x" matcherait IMPROVE_APPROVE)
    foreman_approve_match = FOREMAN_APPROVE_PATTERN.match(text_stripped)
    foreman_reject_match = FOREMAN_REJECT_PATTERN.match(text_stripped)
    improve_approve_match = IMPROVE_APPROVE_PATTERN.match(text_stripped) if not foreman_approve_match else None
    improve_reject_match = IMPROVE_REJECT_PATTERN.match(text_stripped) if not foreman_reject_match else None
    approval_match = APPROVAL_PATTERN.match(text_stripped)
    rejection_match = REJECTION_PATTERN.match(text_stripped)

    if foreman_approve_match:
        foreman_id = foreman_approve_match.group(1)
        logger.info("Approbation Foreman detectee pour: %s", foreman_id)
        response_text = await handle_foreman_approval(foreman_id, approved=True, sender=sender)
    elif foreman_reject_match:
        foreman_id = foreman_reject_match.group(1)
        logger.info("Rejet Foreman detecte pour: %s", foreman_id)
        response_text = await handle_foreman_approval(foreman_id, approved=False, sender=sender)
    elif improve_approve_match:
        improvement_id = improve_approve_match.group(1)
        logger.info("Approbation improvement detectee pour: %s", improvement_id)
        response_text = await handle_improvement_approval(improvement_id, approved=True, sender=sender)
    elif improve_reject_match:
        improvement_id = improve_reject_match.group(1)
        logger.info("Rejet improvement detecte pour: %s", improvement_id)
        response_text = await handle_improvement_approval(improvement_id, approved=False, sender=sender)
    elif approval_match:
        action_id = approval_match.group(1)
        logger.info("Approbation detectee pour l'action: %s", action_id)
        response_text = await handle_approval(action_id, approved=True, sender=sender)
    elif rejection_match:
        logger.info("Rejet detecte.")
        response_text = await handle_approval("last", approved=False, sender=sender)
    else:
        # -- Message standard: transmission au Security Proxy ---
        response_text = await forward_to_proxy(message=text, sender=sender, red_override=red_override)

    # -- Envoi de la reponse via WhatsApp ---
    # Si la réponse commence par [VOCAL]: → envoyer en message audio TTS
    _VOICE_PREFIX = "[VOCAL]:"
    if response_text.startswith(_VOICE_PREFIX):
        voice_text = response_text[len(_VOICE_PREFIX):].strip()
        logger.info("Réponse vocale détectée (%d chars) pour %s", len(voice_text), sender)
        sent = await send_voice_message(recipient=sender, text=voice_text)
        if not sent:
            # Fallback texte si le TTS échoue
            logger.warning("TTS échoué — fallback texte pour %s", sender)
            try:
                await send_whatsapp_message(recipient=sender, text=voice_text)
            except Exception:
                logger.error("Impossible d'envoyer la réponse fallback à %s.", sender)
    else:
        try:
            await send_whatsapp_message(recipient=sender, text=response_text)
        except Exception:
            logger.error("Impossible d'envoyer la reponse WhatsApp a %s.", sender)

    return {"status": "processed"}


@app.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Endpoint de verification de sante du service."""
    return HealthResponse(
        status="ok",
        service="whatsapp-bridge",
        version="1.0.0",
    )
