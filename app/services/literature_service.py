"""Backwards-compatible re-export shim for ``plugins.literature.lookup``."""

from __future__ import annotations

from plugins.literature.lookup import (
    ALLOWED_WEB_SCRAPER_HOSTS,
    WEB_FALLBACK_ALLOWLIST,
    IsbnLookupProvider,
    LendingError,
    LendingService,
    LiteratureLendingService,
    LiteratureLookupService,
    WebScraperAllowlistError,
    _resolve_web_fallback_order,
    normalize_isbn,
    normalize_literature_tags,
)

__all__ = [
    "ALLOWED_WEB_SCRAPER_HOSTS",
    "IsbnLookupProvider",
    "LendingError",
    "LendingService",
    "LiteratureLendingService",
    "LiteratureLookupService",
    "WEB_FALLBACK_ALLOWLIST",
    "WebScraperAllowlistError",
    "_resolve_web_fallback_order",
    "normalize_isbn",
    "normalize_literature_tags",
]
