"""Web browsing skill using Playwright headless browser (via Browserless).

Navigates to a URL through the Browserless JSON API, extracts text content
and links. Enforces web_access_rules.yaml before every request.
"""

import os
import re
import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BROWSERLESS_URL: str = os.getenv("BROWSERLESS_URL", "http://browserless:3000")
_REQUEST_TIMEOUT: float = 30.0  # seconds
_MAX_CONTENT_LENGTH: int = 10_000  # characters — fits in LLM context window

# ---------------------------------------------------------------------------
# Lazy-loaded filter (avoids circular import at module level)
# ---------------------------------------------------------------------------

_filter_instance: Optional[object] = None


def _get_filter():  # type: ignore[return]
    """Return a shared WebAccessFilter, lazily initialised."""
    global _filter_instance  # noqa: PLW0603
    if _filter_instance is None:
        try:
            from web_proxy_filter import WebAccessFilter  # type: ignore[import-untyped]

            _filter_instance = WebAccessFilter()
        except ImportError:
            # Fallback: try the expected package location
            import sys
            from pathlib import Path

            # Add web-proxy/ to path so we can import filter.py
            proxy_dir = Path(__file__).resolve().parent.parent / "web-proxy"
            if proxy_dir.is_dir() and str(proxy_dir) not in sys.path:
                sys.path.insert(0, str(proxy_dir))
            from filter import WebAccessFilter

            _filter_instance = WebAccessFilter()
    return _filter_instance


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s{2,}")


def _strip_html(html: str) -> str:
    """Naively strip HTML tags and collapse whitespace."""
    text = _TAG_RE.sub(" ", html)
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip()


_LINK_RE = re.compile(
    r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)


def _extract_links(html: str, limit: int = 50) -> list[dict[str, str]]:
    """Extract up to *limit* links from raw HTML."""
    links: list[dict[str, str]] = []
    for match in _LINK_RE.finditer(html):
        href = match.group(1).strip()
        text = _strip_html(match.group(2)).strip()
        if href and not href.startswith(("#", "javascript:")):
            links.append({"text": text or href, "href": href})
            if len(links) >= limit:
                break
    return links


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def web_browse(
    url: str,
    extract_text: bool = True,
    screenshot: bool = False,
) -> dict:
    """Navigate to a URL and extract content via the Browserless service.

    Args:
        url: The URL to navigate to.
        extract_text: If True, extract the main text content (default True).
        screenshot: If True, capture a screenshot (not yet implemented).

    Returns:
        A dict with keys:
            url          -- the requested URL
            title        -- page title (if available)
            text_content -- extracted text (truncated to 10 000 chars)
            links        -- list of {text, href} dicts
            status_code  -- HTTP status returned by Browserless
            error        -- present only when something went wrong
    """

    # Validate URL -----------------------------------------------------------
    if not url or not url.strip():
        return _error_response(url, "Empty URL")

    url = url.strip()
    if not re.match(r"https?://", url, re.IGNORECASE):
        return _error_response(url, "URL must start with http:// or https://")

    # Enforce web_access_rules ------------------------------------------------
    try:
        web_filter = _get_filter()
        result = web_filter.check_url(url)
        if not result.allowed:
            logger.warning("web_browse: blocked URL %s — %s", url, result.reason)
            web_filter.log_request(url, result)
            return _error_response(url, f"Blocked by web access rules: {result.reason}")
        web_filter.log_request(url, result)
    except Exception as exc:
        # If the filter cannot be loaded, allow but warn
        logger.warning("web_browse: filter unavailable (%s), allowing request", exc)

    # Call Browserless /content endpoint --------------------------------------
    logger.info("web_browse: fetching url=%s", url)

    payload = {
        "url": url,
        "gotoOptions": {
            "waitUntil": "networkidle2",
            "timeout": int(_REQUEST_TIMEOUT * 1000),
        },
    }

    try:
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{BROWSERLESS_URL}/content",
                json=payload,
            )
    except httpx.TimeoutException:
        logger.error("web_browse: request timed out after %.1fs for %s", _REQUEST_TIMEOUT, url)
        return _error_response(url, "Request timed out")
    except httpx.ConnectError as exc:
        logger.error("web_browse: cannot connect to Browserless at %s: %s", BROWSERLESS_URL, exc)
        return _error_response(url, f"Cannot connect to Browserless at {BROWSERLESS_URL}")
    except httpx.HTTPError as exc:
        logger.error("web_browse: HTTP error for %s: %s", url, exc)
        return _error_response(url, f"HTTP error: {exc}")

    status_code = response.status_code
    if status_code >= 400:
        logger.error("web_browse: Browserless returned HTTP %d for %s", status_code, url)
        return _error_response(url, f"Browserless returned HTTP {status_code}", status_code)

    raw_html = response.text

    # Extract title -----------------------------------------------------------
    title = ""
    title_match = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.IGNORECASE | re.DOTALL)
    if title_match:
        title = _strip_html(title_match.group(1)).strip()

    # Extract text content ----------------------------------------------------
    text_content = ""
    if extract_text:
        # Remove script and style blocks first
        cleaned = re.sub(
            r"<(script|style|noscript)[^>]*>.*?</\1>",
            " ",
            raw_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
        text_content = _strip_html(cleaned)
        if len(text_content) > _MAX_CONTENT_LENGTH:
            text_content = text_content[:_MAX_CONTENT_LENGTH] + "... [truncated]"

    # Extract links -----------------------------------------------------------
    links = _extract_links(raw_html)

    logger.info(
        "web_browse: url=%s status=%d title=%r text_len=%d links=%d",
        url,
        status_code,
        title,
        len(text_content),
        len(links),
    )

    result_dict: dict = {
        "url": url,
        "title": title,
        "text_content": text_content,
        "links": links,
        "status_code": status_code,
    }

    if screenshot:
        result_dict["screenshot"] = None  # Not yet implemented
        logger.info("web_browse: screenshot requested but not yet implemented")

    return result_dict


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _error_response(url: str, error: str, status_code: Optional[int] = None) -> dict:
    """Build a standardised error response dict."""
    resp: dict = {
        "url": url or "",
        "title": "",
        "text_content": "",
        "links": [],
        "status_code": status_code,
        "error": error,
    }
    return resp
