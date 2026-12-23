from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Request

from app.config import get_settings
from app.models import User

SUPPORTED_LOCALES = ("en", "de")
LOCALE_COOKIE_NAME = "beaker_locale"


class I18nService:
    """Server-side and client-side bilingual translation service (en default, de)."""

    def __init__(self, locales_dir: Path | None = None) -> None:
        self.settings = get_settings()
        self.locales_dir = locales_dir or self.settings.locales_dir
        self._catalogs: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        from app.services.dashboard_widget_service import get_dashboard_widget_loader_service
        from app.services.plugin_service import get_plugin_loader_service
        from app.services.tool_loader_service import get_tool_loader_service

        self._catalogs.clear()
        for code in SUPPORTED_LOCALES:
            path = self.locales_dir / f"{code}.json"
            merged: dict[str, Any] = (
                json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            )
            try:
                for frag in get_plugin_loader_service().collect_locale_fragments(code):
                    merged = self._deep_merge(merged, frag)
                for frag in get_tool_loader_service().collect_locale_fragments(code):
                    merged = self._deep_merge(merged, frag)
                for frag in get_dashboard_widget_loader_service().collect_locale_fragments(code):
                    merged = self._deep_merge(merged, frag)
            except Exception:
                pass
            self._catalogs[code] = merged

    def normalize_locale(self, candidate: str | None) -> str | None:
        if not candidate:
            return None
        clean = candidate.strip().lower()[:2]
        return clean if clean in SUPPORTED_LOCALES else None

    def resolve_locale(
        self,
        request: Request | None = None,
        user: User | None = None,
        default_locale_override: str | None = None,
    ) -> str:
        """
        Locale Resolution Priority (SPEC.md Section 3.2):
        1. Authenticated user's preferred locale (`User.locale`, when set).
        2. Kiosk terminal session / cookie override (`beaker_locale`).
        3. Runtime default (`kiosk.default_locale` in SystemSetting) or `.env` (`DEFAULT_LOCALE=en`).
        """
        if user and user.locale:
            resolved = self.normalize_locale(user.locale)
            if resolved:
                return resolved

        if request is not None:
            cookie_val = self.normalize_locale(request.cookies.get(LOCALE_COOKIE_NAME))
            if cookie_val:
                return cookie_val

        if default_locale_override:
            override_val = self.normalize_locale(default_locale_override)
            if override_val:
                return override_val

        return self.normalize_locale(get_settings().default_locale) or "en"

    def _lookup(self, catalog: dict[str, Any], dotted_key: str) -> str | None:
        node: Any = catalog
        for part in dotted_key.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return None
        return str(node) if isinstance(node, (str, int, float)) else None

    def translate(self, key: str, locale: str = "en", **kwargs: Any) -> str:
        loc = self.normalize_locale(locale) or "en"
        text = self._lookup(self._catalogs.get(loc, {}), key)
        if text is None and loc != "en":
            text = self._lookup(self._catalogs.get("en", {}), key)
        if text is None:
            return key
        if kwargs:
            try:
                return text.format(**kwargs)
            except (KeyError, ValueError):
                return text
        return text

    def make_translator(self, locale: str):
        def _t(key: str, **kwargs: Any) -> str:
            return self.translate(key, locale=locale, **kwargs)

        return _t

    def get_client_dictionary(self, locale: str = "en") -> dict[str, Any]:
        loc = self.normalize_locale(locale) or "en"
        base = self._catalogs.get("en", {})
        if loc == "en":
            merged = base
        else:
            merged = self._deep_merge(base, self._catalogs.get(loc, {}))
        return {k: v for k, v in merged.items() if k != "inventory_filters"}

    def _deep_merge(self, base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for k, v in override.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k] = self._deep_merge(merged[k], v)
            else:
                merged[k] = v
        return merged


@lru_cache
def get_i18n_service() -> I18nService:
    return I18nService()
