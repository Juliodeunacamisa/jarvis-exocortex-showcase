"""Social media management skills for the JARVIS / OpenClaw agent.

Gestion des publications sur les reseaux sociaux (Instagram prioritaire
pour le projet Instagram Launch de the Operator).

Toute publication effective est classee ORANGE et necessite une approbation
WhatsApp avant execution.  Les brouillons sont crees dans 99_Inbox/ avec
le prefixe ``_agent_social_draft_*``.

Allowed imports: os, logging, time, re, json, pathlib, datetime, httpx
"""

MODULE_HASH = "PLACEHOLDER_SHA256_REPLACE_BEFORE_DEPLOY"

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("openclaw.skills.social_tools")

VAULT_PATH = Path(os.environ.get("VAULT_PATH", "/opt/vault"))
INBOX_PATH = VAULT_PATH / "99_Inbox"

# Instagram Graph API configuration
INSTAGRAM_ACCESS_TOKEN: str = os.getenv("INSTAGRAM_ACCESS_TOKEN", "")
INSTAGRAM_BUSINESS_ID: str = os.getenv("INSTAGRAM_BUSINESS_ID", "")
INSTAGRAM_API_BASE: str = "https://graph.facebook.com/v18.0"

_REQUEST_TIMEOUT: float = 30.0  # seconds
_MAX_CAPTION_LENGTH: int = 2200  # Instagram caption limit
_MAX_HASHTAGS: int = 30  # Instagram hashtag limit


# ---------------------------------------------------------------------------
# Data containers
# ---------------------------------------------------------------------------


@dataclass
class SocialPost:
    """Representation d'un post sur les reseaux sociaux."""

    platform: str
    content: str
    media_urls: list[str] = field(default_factory=list)
    scheduled_time: str | None = None
    status: str = "draft"  # "draft", "pending_approval", "posted", "failed"


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _sanitize_for_filename(text: str, max_length: int = 40) -> str:
    """Nettoie une chaine pour l'utiliser dans un nom de fichier."""
    safe = "".join(c if c.isalnum() or c in "-_ " else "" for c in text)
    safe = safe.strip().replace(" ", "_")
    return safe[:max_length] if safe else "untitled"


def _build_frontmatter(metadata: dict[str, Any]) -> str:
    """Genere un bloc YAML frontmatter pour un fichier Markdown."""
    lines = ["---"]
    for key, value in metadata.items():
        if isinstance(value, list):
            lines.append(f"{key}:")
            for item in value:
                lines.append(f"  - {item}")
        elif isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        else:
            lines.append(f'{key}: "{value}"')
    lines.append("---\n")
    return "\n".join(lines)


def _format_hashtags(hashtags: list[str] | None) -> str:
    """Formate les hashtags en ajoutant le prefixe # si necessaire."""
    if not hashtags:
        return ""
    cleaned: list[str] = []
    for tag in hashtags[:_MAX_HASHTAGS]:
        tag = tag.strip().lstrip("#")
        if tag:
            cleaned.append(f"#{tag}")
    return " ".join(cleaned)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def instagram_draft(
    content: str,
    caption: str,
    hashtags: list[str] | None = None,
) -> dict[str, Any]:
    """Cree un brouillon de post Instagram (necessite une approbation ORANGE).

    Le brouillon est sauvegarde en tant que fichier Markdown dans
    ``99_Inbox/_agent_social_draft_*.md``.

    Args:
        content: Description du contenu visuel ou URL de l'image.
        caption: Texte de la legende du post.
        hashtags: Liste optionnelle de hashtags.

    Returns:
        dict avec les details du brouillon et le chemin du fichier cree.
    """
    if not content or not content.strip():
        return {"action": "error", "message": "Le contenu ne peut pas etre vide."}

    if not caption or not caption.strip():
        return {"action": "error", "message": "La legende ne peut pas etre vide."}

    # Tronquer la legende si elle depasse la limite Instagram
    caption = caption.strip()[:_MAX_CAPTION_LENGTH]
    formatted_hashtags = _format_hashtags(hashtags)

    # Construire la legende finale
    full_caption = caption
    if formatted_hashtags:
        full_caption = f"{caption}\n\n{formatted_hashtags}"

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_caption = _sanitize_for_filename(caption[:30])
    filename = f"_agent_social_draft_{timestamp}_{safe_caption}.md"
    filepath = INBOX_PATH / filename

    frontmatter = _build_frontmatter({
        "type": "social_draft",
        "platform": "instagram",
        "status": "draft",
        "created": datetime.now(timezone.utc).isoformat(),
        "created_by": "openclaw-agent",
        "requires_approval": True,
        "action_level": "ORANGE",
    })

    body = (
        f"# Brouillon Instagram\n\n"
        f"## Contenu visuel\n\n{content.strip()}\n\n"
        f"## Legende\n\n{full_caption}\n\n"
    )
    if hashtags:
        body += f"## Hashtags\n\n{formatted_hashtags}\n"

    try:
        INBOX_PATH.mkdir(parents=True, exist_ok=True)
        filepath.write_text(frontmatter + body, encoding="utf-8")
    except OSError as exc:
        logger.error("Impossible de creer le brouillon Instagram: %s", exc)
        return {"action": "error", "message": f"Erreur ecriture fichier: {exc}"}

    logger.info("Brouillon Instagram cree: %s", filepath)

    return {
        "action": "social_post",
        "platform": "instagram",
        "requires_approval": True,
        "draft_path": str(filepath),
        "caption_preview": full_caption[:120],
        "hashtag_count": len(hashtags) if hashtags else 0,
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }


async def instagram_post(draft_path: str) -> dict[str, Any]:
    """Publie un brouillon Instagram approuve via l'API Instagram Graph.

    Cette fonction est appelee APRES approbation utilisateur via WhatsApp.
    Necessite la variable d'environnement ``INSTAGRAM_ACCESS_TOKEN``.

    Args:
        draft_path: Chemin vers le fichier brouillon dans le vault.

    Returns:
        dict avec le resultat de la publication ou une erreur.
    """
    if not INSTAGRAM_ACCESS_TOKEN:
        return {
            "action": "error",
            "message": "INSTAGRAM_ACCESS_TOKEN non configure. Publication impossible.",
        }

    if not INSTAGRAM_BUSINESS_ID:
        return {
            "action": "error",
            "message": "INSTAGRAM_BUSINESS_ID non configure. Publication impossible.",
        }

    # Lire le brouillon
    draft_file = Path(draft_path)
    if not draft_file.is_file():
        return {"action": "error", "message": f"Brouillon introuvable: {draft_path}"}

    try:
        draft_content = draft_file.read_text(encoding="utf-8")
    except OSError as exc:
        logger.error("Impossible de lire le brouillon: %s", exc)
        return {"action": "error", "message": f"Erreur lecture brouillon: {exc}"}

    # Extraire l'URL de l'image et la legende depuis le brouillon
    image_url = ""
    caption = ""

    # Extraction basique depuis le Markdown
    sections = draft_content.split("##")
    for section in sections:
        section_stripped = section.strip()
        if section_stripped.startswith("Contenu visuel"):
            image_url = section_stripped.replace("Contenu visuel", "").strip()
        elif section_stripped.startswith("Legende"):
            caption = section_stripped.replace("Legende", "").strip()

    if not image_url:
        return {"action": "error", "message": "URL de l'image non trouvee dans le brouillon."}

    # Etape 1 : Creer le media container via l'API
    try:
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            # Creer le container media
            container_resp = await client.post(
                f"{INSTAGRAM_API_BASE}/{INSTAGRAM_BUSINESS_ID}/media",
                params={
                    "image_url": image_url,
                    "caption": caption,
                    "access_token": INSTAGRAM_ACCESS_TOKEN,
                },
            )
            container_resp.raise_for_status()
            container_data = container_resp.json()
            creation_id = container_data.get("id")

            if not creation_id:
                return {
                    "action": "error",
                    "message": "L'API Instagram n'a pas retourne d'ID de container.",
                }

            # Etape 2 : Publier le container
            publish_resp = await client.post(
                f"{INSTAGRAM_API_BASE}/{INSTAGRAM_BUSINESS_ID}/media_publish",
                params={
                    "creation_id": creation_id,
                    "access_token": INSTAGRAM_ACCESS_TOKEN,
                },
            )
            publish_resp.raise_for_status()
            publish_data = publish_resp.json()

    except httpx.TimeoutException:
        logger.error("Timeout lors de la publication Instagram")
        return {"action": "error", "message": "Timeout API Instagram."}
    except httpx.HTTPStatusError as exc:
        logger.error("Erreur HTTP Instagram: %s", exc.response.status_code)
        return {
            "action": "error",
            "message": f"Erreur API Instagram HTTP {exc.response.status_code}",
        }
    except httpx.HTTPError as exc:
        logger.error("Erreur HTTP: %s", exc)
        return {"action": "error", "message": f"Erreur HTTP: {exc}"}

    post_id = publish_data.get("id", "unknown")
    logger.info("Post Instagram publie avec succes: %s", post_id)

    return {
        "action": "social_post_published",
        "platform": "instagram",
        "post_id": post_id,
        "published_at": datetime.now(timezone.utc).isoformat(),
    }


async def social_analytics(
    platform: str = "instagram",
    period: str = "7d",
) -> dict[str, Any]:
    """Recupere les analytics des reseaux sociaux pour la plateforme donnee.

    Args:
        platform: Plateforme cible (actuellement seul "instagram" est supporte).
        period: Periode d'analyse ("7d", "30d", "90d").

    Returns:
        dict avec les metriques d'engagement : followers, likes, comments, reach.
    """
    if platform != "instagram":
        return {
            "action": "error",
            "message": f"Plateforme '{platform}' non supportee. Seul 'instagram' est disponible.",
        }

    if not INSTAGRAM_ACCESS_TOKEN or not INSTAGRAM_BUSINESS_ID:
        return {
            "action": "error",
            "message": "Tokens Instagram non configures. Analytics indisponibles.",
        }

    # Mapper la periode en nombre de jours
    period_map = {"7d": 7, "30d": 30, "90d": 90}
    days = period_map.get(period)
    if days is None:
        return {
            "action": "error",
            "message": f"Periode '{period}' invalide. Valeurs acceptees : 7d, 30d, 90d.",
        }

    # Recuperer les metriques via l'API Instagram Insights
    metrics = "impressions,reach,profile_views"
    try:
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            resp = await client.get(
                f"{INSTAGRAM_API_BASE}/{INSTAGRAM_BUSINESS_ID}/insights",
                params={
                    "metric": metrics,
                    "period": "day",
                    "since": int(time.time()) - (days * 86400),
                    "until": int(time.time()),
                    "access_token": INSTAGRAM_ACCESS_TOKEN,
                },
            )
            resp.raise_for_status()
            data = resp.json()

    except httpx.TimeoutException:
        logger.error("Timeout lors de la recuperation des analytics Instagram")
        return {"action": "error", "message": "Timeout API Instagram Insights."}
    except httpx.HTTPStatusError as exc:
        logger.error("Erreur HTTP Instagram Insights: %s", exc.response.status_code)
        return {
            "action": "error",
            "message": f"Erreur API Instagram Insights HTTP {exc.response.status_code}",
        }
    except httpx.HTTPError as exc:
        logger.error("Erreur HTTP: %s", exc)
        return {"action": "error", "message": f"Erreur HTTP: {exc}"}

    # Parser les resultats
    analytics: dict[str, Any] = {
        "platform": platform,
        "period": period,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "metrics": {},
    }

    insights = data.get("data", [])
    for insight in insights:
        metric_name = insight.get("name", "")
        values = insight.get("values", [])
        total = sum(v.get("value", 0) for v in values)
        analytics["metrics"][metric_name] = {
            "total": total,
            "daily_average": round(total / max(days, 1), 2),
        }

    logger.info(
        "Analytics Instagram recuperees: periode=%s, metriques=%d",
        period,
        len(analytics["metrics"]),
    )

    return analytics
