"""Skill de recherche approfondie multi-sources.

Combine SearXNG (recherche d'URLs) et Browserless (navigation des pages)
pour produire une synthèse structurée avec attribution des sources —
similaire à ce que fait Perplexity mais hébergé localement.

Sécurité : lecture seule. Hérite du filtre web_access_rules.yaml via
web_browse(). Aucun appel LLM interne. Aucune écriture disque directe.

Output : JARVIS reçoit le dict structuré, crée le fichier vault via
vault_create() et envoie un résumé court sur WhatsApp.
"""

import asyncio
import logging
import re
import time
from typing import Any

logger = logging.getLogger("openclaw.skills.deep_research")

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

_DEFAULT_DEPTH: int = 3     # nombre de pages à naviguer par défaut
_MAX_DEPTH: int = 8         # plafond strict (prévenir les boucles runaway)
_SNIPPET_CHARS: int = 800   # chars extraits par page pour la synthèse
_RATE_LIMIT_S: float = 1.5  # délai entre les requêtes Browserless (politesse)

# ---------------------------------------------------------------------------
# Helpers internes
# ---------------------------------------------------------------------------


def _extract_key_sentences(text: str, query: str, max_chars: int = _SNIPPET_CHARS) -> str:
    """Extrait les phrases les plus pertinentes par rapport à la requête.

    Scoring local (pas de LLM) : overlap de tokens entre la phrase et la query,
    pondéré par la longueur de la phrase. Retourne les phrases triées dans
    leur ordre d'apparition original, jusqu'à max_chars.
    """
    if not text:
        return ""

    query_tokens = set(re.findall(r"\w+", query.lower()))
    sentences = re.split(r"(?<=[.!?])\s+", text)

    scored: list[tuple[float, int, str]] = []
    for idx, sent in enumerate(sentences):
        sent_tokens = set(re.findall(r"\w+", sent.lower()))
        if not sent_tokens:
            continue
        overlap = len(query_tokens & sent_tokens) / max(len(query_tokens), 1)
        # Pénalise les phrases trop courtes (liens de navigation, etc.)
        length_factor = min(len(sent) / 80, 1.0)
        scored.append((overlap * length_factor, idx, sent))

    scored.sort(key=lambda x: x[0], reverse=True)

    selected_indices: set[int] = set()
    total = 0
    for _, idx, sent in scored:
        if total + len(sent) > max_chars:
            break
        selected_indices.add(idx)
        total += len(sent)

    # Restitue les phrases dans l'ordre d'apparition (lisibilité)
    ordered = [sent for i, sent in enumerate(sentences) if i in selected_indices]
    return " ".join(ordered)


def _deduplicate_by_domain(results: list[dict]) -> list[dict]:
    """Une URL par domaine — diversité des sources garantie."""
    seen: set[str] = set()
    unique: list[dict] = []
    for r in results:
        url = r.get("url", "")
        m = re.match(r"https?://(?:www\.)?([^/]+)", url)
        domain = m.group(1) if m else url
        if domain not in seen:
            seen.add(domain)
            unique.append(r)
    return unique


def _domain_from_url(url: str) -> str:
    m = re.match(r"https?://(?:www\.)?([^/]+)", url)
    return m.group(1) if m else url


# ---------------------------------------------------------------------------
# API publique
# ---------------------------------------------------------------------------


async def deep_research(
    query: str,
    depth: int = _DEFAULT_DEPTH,
    categories: str = "general",
) -> dict[str, Any]:
    """Effectue une recherche approfondie multi-sources sur une requête.

    Orchestration :
    1. SearXNG → URLs (depth * 2 pour buffer)
    2. Déduplique par domaine
    3. Navigue top `depth` pages (séquentiel + rate limiting)
    4. Extrait les passages pertinents par matching de tokens
    5. Retourne un dict structuré pour que JARVIS crée le fichier vault

    Args:
        query: La question ou le sujet de recherche.
        depth: Nombre de sources à naviguer (1–8, défaut 3).
        categories: Catégories SearXNG (general, news, science, ...).

    Returns:
        dict avec les clés :
            query          — requête originale
            sources        — liste de {url, title, domain, snippet, browsed, error}
            synthesis_text — extraits bruts concaténés (pour que JARVIS synthétise)
            source_count   — sources naviguées avec succès
            failed_count   — sources en échec
            duration_s     — durée totale en secondes
            error          — uniquement en cas d'échec total
    """
    if not query or not query.strip():
        return {
            "query": query,
            "sources": [],
            "synthesis_text": "",
            "source_count": 0,
            "failed_count": 0,
            "duration_s": 0.0,
            "error": "Requête vide",
        }

    depth = max(1, min(depth, _MAX_DEPTH))
    t0 = time.monotonic()

    logger.info(
        "deep_research: démarrage — query=%r depth=%d categories=%s",
        query, depth, categories,
    )

    # ── Étape 1 : Recherche SearXNG ──────────────────────────────────────────
    from web_search import web_search  # noqa: PLC0415 (import local intentionnel)

    search_result = await web_search(
        query=query,
        num_results=depth * 2,
        categories=categories,
    )

    if search_result.get("error"):
        return {
            "query": query,
            "sources": [],
            "synthesis_text": "",
            "source_count": 0,
            "failed_count": 0,
            "duration_s": round(time.monotonic() - t0, 2),
            "error": f"Recherche SearXNG échouée : {search_result['error']}",
        }

    raw_results: list[dict] = search_result.get("results", [])
    if not raw_results:
        return {
            "query": query,
            "sources": [],
            "synthesis_text": "",
            "source_count": 0,
            "failed_count": 0,
            "duration_s": round(time.monotonic() - t0, 2),
            "error": "Aucun résultat de recherche trouvé",
        }

    # ── Étape 2 : Déduplique par domaine ─────────────────────────────────────
    deduped = _deduplicate_by_domain(raw_results)
    targets = deduped[:depth]

    logger.info(
        "deep_research: %d résultats → %d domaines uniques → navigation de %d pages",
        len(raw_results), len(deduped), len(targets),
    )

    # ── Étape 3 : Navigation des pages ───────────────────────────────────────
    from web_browse import web_browse  # noqa: PLC0415 (import local intentionnel)

    sources: list[dict[str, Any]] = []
    synthesis_parts: list[str] = []
    failed_count = 0

    for i, result in enumerate(targets):
        url: str = result.get("url", "")
        title: str = result.get("title", "")
        domain = _domain_from_url(url)

        if i > 0:
            await asyncio.sleep(_RATE_LIMIT_S)

        logger.info(
            "deep_research: navigation [%d/%d] %s", i + 1, len(targets), url
        )

        browse_result = await web_browse(url=url, extract_text=True)

        if browse_result.get("error") or not browse_result.get("text_content"):
            logger.warning(
                "deep_research: échec navigation %s — %s",
                url, browse_result.get("error", "contenu vide"),
            )
            sources.append({
                "url": url,
                "title": title,
                "domain": domain,
                "snippet": result.get("snippet", ""),
                "browsed": False,
                "error": browse_result.get("error", "Contenu vide"),
            })
            failed_count += 1
            continue

        page_title: str = browse_result.get("title") or title
        text_content: str = browse_result.get("text_content", "")
        key_extract = _extract_key_sentences(text_content, query)

        sources.append({
            "url": url,
            "title": page_title,
            "domain": domain,
            "snippet": key_extract[:200],
            "browsed": True,
            "error": None,
        })

        synthesis_parts.append(
            f"--- Source : {page_title} ({domain}) ---\n{key_extract}\n"
        )

        logger.info(
            "deep_research: %s → %d chars extraits", url, len(key_extract)
        )

    synthesis_text = "\n\n".join(synthesis_parts)
    duration = round(time.monotonic() - t0, 2)
    success_count = len(sources) - failed_count

    logger.info(
        "deep_research: terminé — query=%r sources=%d échecs=%d durée=%.1fs",
        query, success_count, failed_count, duration,
    )

    return {
        "query": query,
        "sources": sources,
        "synthesis_text": synthesis_text,
        "source_count": success_count,
        "failed_count": failed_count,
        "duration_s": duration,
    }
