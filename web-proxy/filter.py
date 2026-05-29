"""Web proxy URL filter -- enforces web_access_rules.yaml.

Provides a ``WebAccessFilter`` class that checks URLs against a YAML rule
set of blocked domains, blocked URL patterns, allowed exceptions, and
per-minute / per-hour rate limits.  Every check is logged for audit.
"""

import fnmatch
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import yaml

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class FilterResult:
    """Outcome of a URL filter check."""

    allowed: bool
    reason: str
    rule_matched: Optional[str] = None


# ---------------------------------------------------------------------------
# Rate-limit tracker
# ---------------------------------------------------------------------------


@dataclass
class _RateLimiter:
    """Simple in-memory sliding-window rate limiter."""

    max_per_minute: int = 30
    max_per_hour: int = 500
    _timestamps: list = field(default_factory=list)

    def allow(self) -> bool:
        """Return True if the request is within rate limits."""
        now = time.monotonic()
        # Prune entries older than 1 hour
        cutoff_hour = now - 3600.0
        self._timestamps = [t for t in self._timestamps if t > cutoff_hour]

        # Check per-hour limit
        if len(self._timestamps) >= self.max_per_hour:
            return False

        # Check per-minute limit
        cutoff_minute = now - 60.0
        recent = sum(1 for t in self._timestamps if t > cutoff_minute)
        if recent >= self.max_per_minute:
            return False

        self._timestamps.append(now)
        return True


# ---------------------------------------------------------------------------
# WebAccessFilter
# ---------------------------------------------------------------------------


class WebAccessFilter:
    """Filter URLs against the web access rules configuration.

    Loads ``config/web_access_rules.yaml`` (relative to the project root) and
    provides a ``check_url`` method that returns a ``FilterResult``.
    """

    def __init__(self, config_path: Optional[str] = None) -> None:
        if config_path is None:
            # Default: look for config/web_access_rules.yaml relative to repo root
            project_root = Path(__file__).resolve().parent.parent
            config_path = str(project_root / "config" / "web_access_rules.yaml")

        self._config_path = config_path
        self._blocked_domains: list[str] = []
        self._blocked_patterns: list[str] = []
        self._allowed_exceptions: list[str] = []
        self._rate_limiter = _RateLimiter()
        self._max_page_size_mb: int = 10
        self._max_concurrent: int = 5

        self._load_config()

    # ------------------------------------------------------------------
    # Configuration loading
    # ------------------------------------------------------------------

    def _load_config(self) -> None:
        """Parse the YAML configuration file."""
        path = Path(self._config_path)
        if not path.is_file():
            logger.warning("WebAccessFilter: config not found at %s — using defaults", path)
            return

        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            logger.error("WebAccessFilter: invalid YAML in %s: %s", path, exc)
            return

        if not isinstance(raw, dict):
            logger.error("WebAccessFilter: expected top-level dict in %s", path)
            return

        web = raw.get("web_access", {})
        self._blocked_domains = web.get("blocked_domains", [])
        self._blocked_patterns = web.get("blocked_patterns", [])
        self._allowed_exceptions = web.get("allowed_exceptions", [])

        rate_cfg = web.get("rate_limits", {})
        self._rate_limiter.max_per_minute = rate_cfg.get("requests_per_minute", 30)
        self._rate_limiter.max_per_hour = rate_cfg.get("requests_per_hour", 500)
        self._max_page_size_mb = rate_cfg.get("max_page_size_mb", 10)
        self._max_concurrent = rate_cfg.get("max_concurrent_requests", 5)

        logger.info(
            "WebAccessFilter: loaded %d blocked domains, %d blocked patterns, "
            "%d allowed exceptions from %s",
            len(self._blocked_domains),
            len(self._blocked_patterns),
            len(self._allowed_exceptions),
            path,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def check_url(self, url: str) -> FilterResult:
        """Check whether *url* is allowed by the access rules.

        Evaluation order:
        1. Allowed exceptions (highest priority -- override blocks)
        2. Blocked domains (glob patterns via ``fnmatch``)
        3. Blocked URL patterns (glob patterns against path)
        4. Rate limits

        Returns:
            A ``FilterResult`` indicating whether the URL is allowed.
        """
        if not url:
            return FilterResult(allowed=False, reason="Empty URL")

        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        full_path = parsed.path or "/"

        # Reconstruct a comparable URL-like string: "hostname/path"
        url_for_matching = f"{hostname}{full_path}"

        # 1. Allowed exceptions -----------------------------------------------
        for exc_pattern in self._allowed_exceptions:
            if fnmatch.fnmatch(url_for_matching, exc_pattern):
                return FilterResult(
                    allowed=True,
                    reason="Matched allowed exception",
                    rule_matched=exc_pattern,
                )

        # 2. Blocked domains ---------------------------------------------------
        for domain_pattern in self._blocked_domains:
            # The pattern may contain a path portion (e.g. "stripe.com/dashboard*")
            if "/" in domain_pattern:
                if fnmatch.fnmatch(url_for_matching, domain_pattern):
                    return FilterResult(
                        allowed=False,
                        reason=f"Blocked domain pattern: {domain_pattern}",
                        rule_matched=domain_pattern,
                    )
            else:
                if fnmatch.fnmatch(hostname, domain_pattern):
                    return FilterResult(
                        allowed=False,
                        reason=f"Blocked domain: {domain_pattern}",
                        rule_matched=domain_pattern,
                    )

        # 3. Blocked URL patterns (against path) ------------------------------
        for path_pattern in self._blocked_patterns:
            if fnmatch.fnmatch(full_path, path_pattern):
                return FilterResult(
                    allowed=False,
                    reason=f"Blocked URL pattern: {path_pattern}",
                    rule_matched=path_pattern,
                )

        # 4. Rate limits -------------------------------------------------------
        if not self._rate_limiter.allow():
            return FilterResult(
                allowed=False,
                reason="Rate limit exceeded",
            )

        return FilterResult(allowed=True, reason="Allowed by default policy")

    def log_request(self, url: str, result: FilterResult) -> None:
        """Log a web request for audit purposes."""
        if result.allowed:
            logger.info(
                "WEB_ACCESS ALLOWED url=%s reason=%r rule=%s",
                url,
                result.reason,
                result.rule_matched or "-",
            )
        else:
            logger.warning(
                "WEB_ACCESS BLOCKED url=%s reason=%r rule=%s",
                url,
                result.reason,
                result.rule_matched or "-",
            )
