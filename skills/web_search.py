"""Web search skill using self-hosted SearXNG meta-search engine.

Queries a local SearXNG instance for web search results and returns
structured data suitable for LLM consumption. Includes rate limiting,
timeout handling, and audit logging.
"""

import os
import time
import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SEARXNG_URL: str = os.getenv("SEARXNG_URL", "http://searxng:8080")
_REQUEST_TIMEOUT: float = 10.0  # seconds

# ---------------------------------------------------------------------------
# In-memory rate limiter (per-process, no Redis required)
# ---------------------------------------------------------------------------

_MAX_REQUESTS_PER_MINUTE: int = 30
_request_timestamps: list[float] = []


def _check_rate_limit() -> bool:
    """Return True if we are within the per-minute rate limit.

    Prunes timestamps older than 60 seconds and checks the count.
    """
    now = time.monotonic()
    cutoff = now - 60.0
    # Remove expired entries
    while _request_timestamps and _request_timestamps[0] < cutoff:
        _request_timestamps.pop(0)
    if len(_request_timestamps) >= _MAX_REQUESTS_PER_MINUTE:
        return False
    _request_timestamps.append(now)
    return True


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def web_search(
    query: str,
    num_results: int = 10,
    categories: str = "general",
) -> dict:
    """Search the web via a self-hosted SearXNG instance.

    Args:
        query: Search query string.
        num_results: Maximum number of results to return (default 10, capped at 50).
        categories: Comma-separated SearXNG categories
                    (general, news, science, files, images, etc.).

    Returns:
        A dict with keys:
            query        -- the original query string
            results      -- list of dicts with {title, url, snippet}
            result_count -- number of results returned
            error        -- present only when something went wrong
    """
    if not query or not query.strip():
        return {"query": query, "results": [], "result_count": 0, "error": "Empty query"}

    num_results = max(1, min(num_results, 50))

    # Rate-limit check -------------------------------------------------------
    if not _check_rate_limit():
        logger.warning("web_search rate limit exceeded for query: %s", query)
        return {
            "query": query,
            "results": [],
            "result_count": 0,
            "error": "Rate limit exceeded (max %d requests/minute)" % _MAX_REQUESTS_PER_MINUTE,
        }

    # Build the SearXNG request ----------------------------------------------
    params = {
        "q": query.strip(),
        "format": "json",
        "categories": categories,
    }

    logger.info("web_search: querying SearXNG query=%r categories=%s", query, categories)

    try:
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            response = await client.get(f"{SEARXNG_URL}/search", params=params)
            response.raise_for_status()
    except httpx.TimeoutException:
        logger.error("web_search: SearXNG request timed out after %.1fs", _REQUEST_TIMEOUT)
        return {
            "query": query,
            "results": [],
            "result_count": 0,
            "error": "Search request timed out",
        }
    except httpx.ConnectError as exc:
        logger.error("web_search: cannot connect to SearXNG at %s: %s", SEARXNG_URL, exc)
        return {
            "query": query,
            "results": [],
            "result_count": 0,
            "error": f"Cannot connect to SearXNG at {SEARXNG_URL}",
        }
    except httpx.HTTPStatusError as exc:
        logger.error("web_search: SearXNG returned HTTP %s", exc.response.status_code)
        return {
            "query": query,
            "results": [],
            "result_count": 0,
            "error": f"SearXNG returned HTTP {exc.response.status_code}",
        }
    except httpx.HTTPError as exc:
        logger.error("web_search: HTTP error: %s", exc)
        return {
            "query": query,
            "results": [],
            "result_count": 0,
            "error": f"HTTP error: {exc}",
        }

    # Parse the JSON response -------------------------------------------------
    try:
        data = response.json()
    except ValueError:
        logger.error("web_search: invalid JSON from SearXNG")
        return {
            "query": query,
            "results": [],
            "result_count": 0,
            "error": "Invalid JSON response from SearXNG",
        }

    raw_results = data.get("results", [])
    results: list[dict] = []
    for item in raw_results[:num_results]:
        results.append(
            {
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": item.get("content", ""),
            }
        )

    logger.info(
        "web_search: query=%r returned %d results (requested %d)",
        query,
        len(results),
        num_results,
    )

    return {
        "query": query,
        "results": results,
        "result_count": len(results),
    }
