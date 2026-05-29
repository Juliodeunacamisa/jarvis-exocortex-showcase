"""
Module de transcription audio pour les messages vocaux WhatsApp.

Utilise Faster-Whisper (CTranslate2) pour une transcription locale,
privée et sans dépendance cloud. Aucune audio data ne quitte le serveur.
"""

import logging
import os
import tempfile
from pathlib import Path
from typing import Optional

import httpx

logger = logging.getLogger("whatsapp_bridge.audio_transcriber")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
WHATSAPP_TOKEN: str = os.environ.get("WHATSAPP_TOKEN", "")
WHISPER_MODEL: str = os.environ.get("WHISPER_MODEL", "base")
WHISPER_DEVICE: str = os.environ.get("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE: str = os.environ.get("WHISPER_COMPUTE_TYPE", "int8")

_MAX_AUDIO_BYTES: int = 20_000_000  # 20MB guard — WhatsApp limite à 16MB

_model = None  # singleton lazy-loaded


def _get_model():
    """Charge le modèle Faster-Whisper (une seule fois, mis en cache)."""
    global _model  # noqa: PLW0603
    if _model is None:
        try:
            from faster_whisper import WhisperModel  # noqa: PLC0415
        except ImportError:
            logger.error(
                "faster-whisper n'est pas installé — pip install faster-whisper"
            )
            raise
        logger.info(
            "Chargement du modèle Whisper '%s' device='%s' compute='%s'",
            WHISPER_MODEL, WHISPER_DEVICE, WHISPER_COMPUTE,
        )
        _model = WhisperModel(
            WHISPER_MODEL,
            device=WHISPER_DEVICE,
            compute_type=WHISPER_COMPUTE,
        )
        logger.info("Modèle Whisper chargé.")
    return _model


async def preload_model() -> None:
    """Pré-charge le modèle Whisper au démarrage pour éviter le timeout au premier vocal.

    À appeler dans le lifespan FastAPI. Si le chargement échoue, un warning
    est loggé mais le démarrage n'est pas bloqué.
    """
    try:
        import asyncio  # noqa: PLC0415
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _get_model)
        logger.info("Modèle Whisper pré-chargé avec succès.")
    except Exception as exc:
        logger.warning(
            "Pré-chargement du modèle Whisper échoué (transcription désactivée) : %s", exc
        )


async def _download_media(media_id: str) -> bytes:
    """Télécharge les bytes audio depuis l'API WhatsApp en deux étapes.

    Étape 1 : GET /v21.0/{media_id} → récupère l'URL CDN (expire ~5 min)
    Étape 2 : GET {cdn_url} avec Bearer token → télécharge le binaire audio

    Args:
        media_id: L'identifiant média issu du webhook WhatsApp.

    Returns:
        Bytes bruts du fichier audio.

    Raises:
        ValueError: Si la réponse ne contient pas d'URL CDN, ou si le fichier
                    est trop volumineux.
        httpx.HTTPStatusError: Si l'API WhatsApp retourne une erreur HTTP.
    """
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        # Étape 1 — Résolution de l'URL CDN
        meta_resp = await client.get(
            f"https://graph.facebook.com/v21.0/{media_id}",
            headers=headers,
        )
        meta_resp.raise_for_status()
        cdn_url: Optional[str] = meta_resp.json().get("url")
        if not cdn_url:
            raise ValueError(
                f"Pas d'URL CDN dans les métadonnées pour media_id={media_id}"
            )

        # Étape 2 — Téléchargement du binaire audio
        audio_resp = await client.get(cdn_url, headers=headers)
        audio_resp.raise_for_status()
        audio_bytes = audio_resp.content

    if len(audio_bytes) > _MAX_AUDIO_BYTES:
        raise ValueError(
            f"Fichier audio trop volumineux : {len(audio_bytes)} bytes "
            f"(limite : {_MAX_AUDIO_BYTES} bytes)"
        )

    return audio_bytes


async def transcribe_whatsapp_audio(media_id: str) -> Optional[str]:
    """Télécharge et transcrit un message vocal WhatsApp.

    Args:
        media_id: L'identifiant média issu du webhook WhatsApp.

    Returns:
        Texte transcrit (str), ou None si le téléchargement ou la
        transcription a échoué.
    """
    if not WHATSAPP_TOKEN:
        logger.error(
            "WHATSAPP_TOKEN non défini — impossible de télécharger le média."
        )
        return None

    try:
        logger.info("Téléchargement de l'audio pour media_id=%s", media_id)
        audio_bytes = await _download_media(media_id)
        logger.info("Audio téléchargé : %d bytes.", len(audio_bytes))
    except Exception as exc:
        logger.error(
            "Échec du téléchargement audio (media_id=%s) : %s", media_id, exc
        )
        return None

    # Écriture dans un fichier temporaire (Faster-Whisper attend un chemin)
    # WhatsApp envoie les vocaux en Opus/OGG — l'extension .ogg est correcte.
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(audio_bytes)

        model = _get_model()
        logger.info("Transcription de %s ...", tmp_path)

        segments, info = model.transcribe(
            str(tmp_path),
            language=None,              # détection automatique fr/en/...
            task="transcribe",
            beam_size=5,
            vad_filter=True,            # supprime les silences (réduit hallucinations)
            vad_parameters={"min_silence_duration_ms": 500},
        )

        text_parts = [segment.text.strip() for segment in segments]
        full_text = " ".join(text_parts).strip()

        logger.info(
            "Transcription terminée : lang=%s durée=%.1fs longueur=%d chars",
            info.language,
            info.duration,
            len(full_text),
        )

        return full_text if full_text else None

    except Exception as exc:
        logger.error(
            "Échec de la transcription (media_id=%s) : %s", media_id, exc
        )
        return None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
