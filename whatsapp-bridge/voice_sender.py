"""
Envoi de messages vocaux WhatsApp avec TTS (Text-to-Speech).

Flux :
1. Génère l'audio MP3 via gTTS (Google Translate TTS, gratuit, voix française)
2. Convertit en OGG Opus via ffmpeg (format requis par WhatsApp)
3. Uploade le fichier sur l'API WhatsApp Media
4. Envoie un message audio WhatsApp avec le media_id obtenu

Aucune clé API requise — gTTS utilise l'API Google Translate sans auth.
"""

import asyncio
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import httpx

logger = logging.getLogger("whatsapp_bridge.voice_sender")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WHATSAPP_PHONE_ID: str = os.environ.get("WHATSAPP_PHONE_ID", "")
WHATSAPP_TOKEN: str = os.environ.get("WHATSAPP_TOKEN", "")

# Langue pour gTTS (fr = français)
TTS_LANG: str = os.environ.get("TTS_LANG", "fr")

_MAX_TEXT_LENGTH: int = 3000  # WhatsApp audio max ~3 minutes → ~3000 chars


async def _generate_audio_ogg(text: str) -> bytes:
    """Génère un fichier OGG Opus à partir du texte via gTTS + ffmpeg.

    Args:
        text: Texte à synthétiser.

    Returns:
        Bytes du fichier audio OGG Opus.

    Raises:
        RuntimeError: Si gTTS ou ffmpeg échouent.
    """
    from gtts import gTTS  # noqa: PLC0415

    if len(text) > _MAX_TEXT_LENGTH:
        text = text[:_MAX_TEXT_LENGTH] + "..."
        logger.warning("TTS: texte tronqué à %d chars", _MAX_TEXT_LENGTH)

    mp3_path: Optional[Path] = None
    ogg_path: Optional[Path] = None

    try:
        # Étape 1 : Générer MP3 via gTTS (Google Translate TTS)
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            mp3_path = Path(f.name)

        loop = asyncio.get_event_loop()
        tts = gTTS(text=text, lang=TTS_LANG, slow=False)
        await loop.run_in_executor(None, tts.save, str(mp3_path))

        if not mp3_path.exists() or mp3_path.stat().st_size == 0:
            raise RuntimeError("gTTS n'a pas généré de fichier audio")

        logger.info("TTS: MP3 généré — %d bytes", mp3_path.stat().st_size)

        # Étape 2 : Convertir en OGG Opus (format natif WhatsApp vocal)
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as f:
            ogg_path = Path(f.name)

        result = subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", str(mp3_path),
                "-c:a", "libopus",
                "-b:a", "32k",
                "-ar", "24000",
                str(ogg_path),
            ],
            capture_output=True,
            timeout=30,
        )

        if result.returncode != 0:
            raise RuntimeError(
                f"ffmpeg a échoué (code {result.returncode}): "
                f"{result.stderr.decode('utf-8', errors='replace')[:200]}"
            )

        audio_bytes = ogg_path.read_bytes()
        logger.info("TTS: OGG généré — %d bytes", len(audio_bytes))
        return audio_bytes

    finally:
        if mp3_path and mp3_path.exists():
            mp3_path.unlink(missing_ok=True)
        if ogg_path and ogg_path.exists():
            ogg_path.unlink(missing_ok=True)


async def _upload_media(audio_bytes: bytes) -> str:
    """Uploade l'audio sur l'API WhatsApp et retourne le media_id.

    Args:
        audio_bytes: Bytes du fichier OGG Opus.

    Returns:
        Le media_id WhatsApp (str).

    Raises:
        httpx.HTTPStatusError: Si l'upload échoue.
        ValueError: Si la réponse ne contient pas de media_id.
    """
    url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_ID}/media"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}

    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        response = await client.post(
            url,
            headers=headers,
            data={"messaging_product": "whatsapp", "type": "audio/ogg"},
            files={"file": ("voice.ogg", audio_bytes, "audio/ogg; codecs=opus")},
        )
        response.raise_for_status()

    media_id: Optional[str] = response.json().get("id")
    if not media_id:
        raise ValueError(
            f"Pas de media_id dans la réponse WhatsApp: {response.text[:200]}"
        )

    logger.info("TTS: media uploadé — id=%s", media_id)
    return media_id


async def _send_audio_message(recipient: str, media_id: str) -> None:
    """Envoie un message audio WhatsApp avec le media_id.

    Args:
        recipient: Numéro du destinataire (format international sans +).
        media_id: L'identifiant média uploadé.
    """
    url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "audio",
        "audio": {"id": media_id},
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()

    logger.info("TTS: message audio envoyé à %s", recipient)


async def send_voice_message(recipient: str, text: str) -> bool:
    """Point d'entrée principal : génère et envoie un message vocal WhatsApp.

    Args:
        recipient: Numéro du destinataire (format international sans +).
        text: Texte à synthétiser et envoyer en vocal.

    Returns:
        True si l'envoi a réussi, False sinon.
    """
    if not WHATSAPP_PHONE_ID or not WHATSAPP_TOKEN:
        logger.error("TTS: WHATSAPP_PHONE_ID ou WHATSAPP_TOKEN manquant.")
        return False

    if not text.strip():
        logger.warning("TTS: texte vide, pas d'envoi.")
        return False

    try:
        logger.info("TTS: génération vocale pour %s (%d chars)", recipient, len(text))
        audio_bytes = await _generate_audio_ogg(text)
        media_id = await _upload_media(audio_bytes)
        await _send_audio_message(recipient, media_id)
        return True

    except Exception as exc:
        logger.error("TTS: échec de l'envoi vocal à %s — %s", recipient, exc)
        return False
