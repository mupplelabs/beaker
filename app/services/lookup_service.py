"""Unified Lookup / Enrichment Registry (`LookupProvider`) for capture & plugins.

Standardizes ``Code / Query -> Metadata + Image -> LLMCaptureResult`` so built-in
and custom domain plugins can resolve barcodes, ISBNs, EANs, MPNs, or external IDs
into pre-filled ``capture_review`` drafts without duplicating flow logic.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
import importlib.util
import ipaddress
import logging
import os
from pathlib import Path
import re
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.schemas.llm import LLMCaptureResult

logger = logging.getLogger(__name__)


class LookupError(ValueError):
    """Base error for lookup registry failures."""


class LookupProviderNotFoundError(LookupError):
    """Raised when a requested lookup provider is not registered."""


@dataclass
class LookupResult:
    """Normalized metadata + image result returned by any ``LookupProvider``."""

    found: bool
    provider: str
    query: str
    name: str = ""
    description: str = ""
    category_slug: str | None = None
    category_path: list[str] = field(default_factory=list)
    suggested_unit: str | None = None
    detected_quantity: float = 1.0
    attributes: dict[str, Any] = field(default_factory=dict)
    image_url: str | None = None
    local_image_path: str | None = None
    source_url: str | None = None
    confidence: float = 1.0
    error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def staged_image_url(self) -> str | None:
        if self.local_image_path:
            rel = str(self.local_image_path).lstrip("/")
            if rel.startswith("uploads/"):
                return f"/{rel}"
            return f"/uploads/{rel}"
        return self.image_url

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "provider": self.provider,
            "query": self.query,
            "name": self.name,
            "description": self.description,
            "category_slug": self.category_slug,
            "category_path": list(self.category_path),
            "suggested_unit": self.suggested_unit,
            "detected_quantity": self.detected_quantity,
            "attributes": dict(self.attributes),
            "image_url": self.image_url,
            "local_image_path": self.local_image_path,
            "staged_image_url": self.staged_image_url,
            "source_url": self.source_url,
            "confidence": self.confidence,
            "error": self.error,
        }

    def to_capture_result(
        self,
        plugin_type: str,
        *,
        default_unit: str = "pcs",
        default_category_path: list[str] | None = None,
    ) -> LLMCaptureResult:
        """Convert this lookup result into a pre-filled ``LLMCaptureResult`` for ``capture_review``."""
        cat_path = list(self.category_path) if self.category_path else list(default_category_path or [])
        qty = float(self.detected_quantity) if self.detected_quantity and self.detected_quantity > 0 else 1.0
        return LLMCaptureResult(
            plugin_type=plugin_type,
            ocr_text=self.query or None,
            suggested_name=(self.name or self.query or plugin_type).strip()[:200],
            description=(self.description or "").strip(),
            category_slug=self.category_slug,
            category_path=cat_path,
            is_new_category=False,
            suggested_unit=(self.suggested_unit or default_unit or "pcs").strip(),
            detected_quantity=qty,
            attributes=dict(self.attributes),
            bbox=None,
            boxes=[],
            confidence=max(0.0, min(1.0, float(self.confidence))),
        )


@runtime_checkable
class LookupProvider(Protocol):
    """Protocol implemented by all built-in and custom lookup providers."""

    name: str
    domains: tuple[str, ...]
    description: str

    async def lookup(
        self,
        session: AsyncSession,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> LookupResult: ...


class IsbnLookupProvider:
    """Adapter wrapping ``LiteratureLookupService`` for ISBN -> book metadata + cover."""

    name: str = "isbn"
    domains: tuple[str, ...] = ("literature",)
    description: str = "ISBN lookup via OpenLibrary, Google Books, DNB, and local cache."

    def __init__(self, service: Any | None = None) -> None:
        self._service = service

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        from app.services.literature_service import LiteratureLookupService

        self._service = LiteratureLookupService()
        return self._service

    async def lookup(
        self,
        session: AsyncSession,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> LookupResult:
        from app.services.inventory_service import InventoryService
        from app.services.literature_service import LiteratureLookupService, normalize_isbn
        from app.services.settings_service import SettingsService

        raw_query = (query or "").strip()
        norm = normalize_isbn(raw_query)
        if norm is None:
            return LookupResult(
                found=False,
                provider=self.name,
                query=raw_query,
                error="Invalid ISBN",
            )

        lit_cfg = await SettingsService.get_effective_literature_config(session)
        refresh = bool((options or {}).get("refresh", False))
        svc = self._get_service()
        meta = await svc.lookup(
            norm,
            use_cache=not refresh,
            google_books_api_key=lit_cfg.google_books_api_key,
            preferred_provider=lit_cfg.preferred_provider,
            merge_fallback=lit_cfg.merge_fallback,
            web_fallback=lit_cfg.web_fallback,
            web_fallback_order=lit_cfg.web_fallback_order,
            session=session,
        )
        if not meta:
            return LookupResult(
                found=False,
                provider=self.name,
                query=norm,
                error="ISBN not found",
            )

        lit_categories = await InventoryService.list_categories(session, plugin_type="literature")
        suggested_cat = LiteratureLookupService.resolve_category(lit_categories, meta)
        attrs = LiteratureLookupService.to_item_attributes(meta)
        title = str(meta.get("title") or norm).strip()
        summary = str(meta.get("summary") or meta.get("subtitle") or "").strip()
        cover_path = str(meta.get("cover_path") or "").strip() or None
        cover_url = str(meta.get("cover_url") or "").strip() or None

        return LookupResult(
            found=True,
            provider=self.name,
            query=norm,
            name=title,
            description=summary,
            category_slug=suggested_cat.slug if suggested_cat is not None else "literature",
            category_path=[suggested_cat.name] if suggested_cat is not None else ["Literature"],
            suggested_unit="pcs",
            detected_quantity=1.0,
            attributes=attrs,
            image_url=cover_url,
            local_image_path=cover_path,
            source_url=str(meta.get("info_url") or "").strip() or None,
            confidence=1.0,
            raw=dict(meta),
        )


class FilamentEanLookupProvider:
    """Adapter wrapping ``FilamentLookupChain`` for EAN/GTIN -> spool metadata."""

    name: str = "filament_ean"
    domains: tuple[str, ...] = ("filament",)
    description: str = "Filament EAN/GTIN lookup via OpenFilamentDB, SpoolmanDB, and local cache."

    def __init__(self, chain: Any | None = None) -> None:
        self._chain = chain

    def _get_chain(self) -> Any:
        if self._chain is not None:
            return self._chain
        from plugins.filament.hooks import FilamentLookupChain

        self._chain = FilamentLookupChain()
        return self._chain

    async def lookup(
        self,
        session: AsyncSession,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> LookupResult:
        raw_query = (query or "").strip()
        hint_text = str((options or {}).get("hint_text") or "").strip()
        chain = self._get_chain()
        res = await chain.lookup_ean(session, raw_query, hint_text=hint_text)
        if not isinstance(res, dict) or not res.get("valid", True) or res.get("source") == "none":
            return LookupResult(
                found=False,
                provider=self.name,
                query=raw_query,
                error="Invalid or unknown EAN",
                raw=dict(res) if isinstance(res, dict) else {},
            )

        attrs = dict(res.get("attributes") or {})
        manufacturer = str(attrs.get("manufacturer") or "").strip()
        material = str(attrs.get("material") or "").strip()
        color_name = str(attrs.get("color_name") or "").strip()
        name_parts = [p for p in (manufacturer, material, color_name) if p]
        item_name = str(res.get("name") or " ".join(name_parts) or raw_query).strip()
        net_g = attrs.get("net_weight_g")
        try:
            qty = float(net_g) if net_g not in (None, "") else 1000.0
        except (TypeError, ValueError):
            qty = 1000.0

        return LookupResult(
            found=bool(attrs or res.get("name")),
            provider=self.name,
            query=str(res.get("ean") or raw_query),
            name=item_name,
            description="",
            category_slug="filament",
            category_path=["Filament"],
            suggested_unit="g",
            detected_quantity=qty,
            attributes=attrs,
            confidence=0.95 if res.get("source") not in ("heuristic", "none") else 0.6,
            raw=dict(res),
        )


class DatasheetLookupProvider:
    """Adapter wrapping ``DatasheetProvider`` for MPN -> datasheet URL & part metadata."""

    name: str = "datasheet"
    domains: tuple[str, ...] = ("electronics",)
    description: str = "Electronic component datasheet lookup by MPN across configured distributors."

    def __init__(self, provider_factory: Any | None = None) -> None:
        self._provider_factory = provider_factory

    async def lookup(
        self,
        session: AsyncSession,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> LookupResult:
        from app.services.datasheet_provider import DatasheetProvider
        from app.services.settings_service import SettingsService

        mpn = (query or "").strip()
        if not mpn:
            return LookupResult(
                found=False,
                provider=self.name,
                query="",
                error="Empty MPN query",
            )

        manufacturer = str((options or {}).get("manufacturer") or "").strip() or None
        if self._provider_factory is not None:
            ds_provider = self._provider_factory()
        else:
            cfg = await SettingsService.get_effective_distributor_config(session)
            ds_provider = DatasheetProvider(cfg)

        ds_lookup = await ds_provider.find(mpn, manufacturer=manufacturer)
        attrs: dict[str, Any] = {"mpn": ds_lookup.mpn or mpn}
        if manufacturer:
            attrs["manufacturer"] = manufacturer
        if ds_lookup.url:
            attrs["datasheet_url"] = ds_lookup.url
        if ds_lookup.lang:
            attrs["datasheet_lang"] = ds_lookup.lang

        return LookupResult(
            found=ds_lookup.found,
            provider=self.name,
            query=mpn,
            name=ds_lookup.mpn or mpn,
            category_slug=None,
            category_path=["Electronics"],
            suggested_unit="pcs",
            detected_quantity=1.0,
            attributes=attrs,
            source_url=ds_lookup.url or ds_lookup.fallback_url,
            confidence=1.0 if ds_lookup.found else 0.0,
            error=None if ds_lookup.found else "Datasheet not found",
            raw=ds_lookup.to_dict(),
        )


_ENV_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

JsonHttpFetcher = Callable[[str, dict[str, str], float], Awaitable[Any]]


def _validate_public_http_url(url: str) -> str:
    clean = (url or "").strip()
    parts = urlsplit(clean)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise LookupError("Only http(s) lookup URLs are allowed.")
    host = parts.hostname.lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        raise LookupError("Local/private lookup hosts are not allowed.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return clean
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        raise LookupError("Local/private lookup hosts are not allowed.")
    return clean


_SETTING_PLACEHOLDER_RE = re.compile(r"\{(?:settings\.|setting:)([A-Za-z0-9_]+)\}")


def _expand_settings_placeholders(
    text: str,
    plugin_settings: dict[str, Any] | None,
    *,
    url_encode: bool = False,
) -> str:
    if not text or not plugin_settings:
        return text
    def _repl(match: re.Match[str]) -> str:
        val = plugin_settings.get(match.group(1), "")
        s = "" if val is None else str(val)
        return quote(s, safe="") if url_encode else s
    return _SETTING_PLACEHOLDER_RE.sub(_repl, text)


def _expand_env_headers(
    headers: dict[str, str],
    plugin_settings: dict[str, Any] | None = None,
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for k, v in headers.items():
        expanded = _ENV_PLACEHOLDER_RE.sub(lambda m: os.environ.get(m.group(1), ""), v)
        resolved[k] = _expand_settings_placeholders(expanded, plugin_settings, url_encode=False)
    return resolved


def _extract_dot_path(data: Any, path: str) -> Any:
    if not path:
        return data
    cur = data
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, list):
            if part.isdigit():
                idx = int(part)
                cur = cur[idx] if 0 <= idx < len(cur) else None
            else:
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _resolve_mapping_value(root: Any, expr: Any) -> Any:
    if not isinstance(expr, str):
        return expr
    if expr.startswith("="):
        return expr[1:]
    for candidate in expr.split("|"):
        cand = candidate.strip()
        if not cand:
            continue
        if cand.startswith("="):
            return cand[1:]
        val = _extract_dot_path(root, cand)
        if isinstance(val, list):
            joined = ", ".join(str(x) for x in val if x not in (None, ""))
            if joined:
                return joined
        elif val not in (None, ""):
            return val
    return None


async def _default_json_fetch(url: str, headers: dict[str, str], timeout_s: float) -> Any:
    async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=False) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        return resp.json()


async def stage_remote_image(
    url: str,
    *,
    timeout_s: float = 10.0,
    max_bytes: int = 5 * 1024 * 1024,
    fetch_bytes: Callable[[str, float], Awaitable[bytes]] | None = None,
) -> str | None:
    """Download a public remote image URL and stage it under ``/uploads/staged_*``."""
    from app.services.image_service import ImageService

    try:
        safe_url = _validate_public_http_url(url)
    except LookupError as exc:
        logger.warning("Skipping unsafe lookup image URL %s: %s", url, exc)
        return None

    try:
        if fetch_bytes is not None:
            raw_bytes = await fetch_bytes(safe_url, timeout_s)
        else:
            async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=True) as client:
                resp = await client.get(safe_url, headers={"User-Agent": "Beaker/1.0"})
                resp.raise_for_status()
                raw_bytes = resp.content
        if not raw_bytes or len(raw_bytes) > max_bytes:
            return None
        processed = ImageService.normalize_and_compress(raw_bytes)
        return ImageService.save_staged_capture(processed, raw_bytes=raw_bytes)
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        logger.warning("Failed to stage remote lookup image %s: %s", safe_url, err_msg)
        return None


class HttpJsonLookupProvider:
    """Declarative REST/JSON lookup provider configured via ``manifest.yaml``."""

    def __init__(
        self,
        *,
        name: str,
        domain: str,
        config: Any,
        fetch_json: JsonHttpFetcher | None = None,
    ) -> None:
        self.name = str(name).strip().lower()
        self.domains = (str(domain).strip().lower(),) if domain else ()
        self.description = f"Declarative HTTP/JSON lookup for {domain or self.name}."
        self._config = config
        self._fetch_json = fetch_json or _default_json_fetch

    async def lookup(
        self,
        session: AsyncSession,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> LookupResult:
        raw_query = (query or "").strip()
        if not raw_query:
            return LookupResult(found=False, provider=self.name, query="", error="Empty query")

        plugin_settings = dict((options or {}).get("plugin_settings") or {})
        target_url = _expand_settings_placeholders(
            str(self._config.url), plugin_settings, url_encode=True
        ).replace("{query}", quote(raw_query, safe=""))
        try:
            safe_url = _validate_public_http_url(target_url)
        except LookupError as exc:
            return LookupResult(found=False, provider=self.name, query=raw_query, error=str(exc))

        headers = _expand_env_headers(
            dict(getattr(self._config, "headers", {}) or {}),
            plugin_settings=plugin_settings,
        )
        timeout_s = float(getattr(self._config, "timeout_s", 8.0) or 8.0)
        try:
            payload = await self._fetch_json(safe_url, headers, timeout_s)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return LookupResult(
                    found=False,
                    provider=self.name,
                    query=raw_query,
                    error="No matching result found",
                )
            err_msg = f"HTTP {exc.response.status_code}"
            logger.warning("HTTP/JSON lookup '%s' failed: %s", self.name, err_msg)
            return LookupResult(
                found=False,
                provider=self.name,
                query=raw_query,
                error=f"Lookup request failed: {err_msg}",
            )
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            logger.warning("HTTP/JSON lookup '%s' failed: %s", self.name, err_msg)
            return LookupResult(
                found=False,
                provider=self.name,
                query=raw_query,
                error=f"Lookup request failed: {err_msg}",
            )

        root = _extract_dot_path(payload, str(getattr(self._config, "result_path", "") or ""))
        if not root or not isinstance(root, dict):
            return LookupResult(
                found=False,
                provider=self.name,
                query=raw_query,
                error="No matching result found",
            )

        mapping = dict(getattr(self._config, "mapping", {}) or {})
        name_val = _resolve_mapping_value(root, mapping.get("name", "title"))
        desc_val = _resolve_mapping_value(root, mapping.get("description", "description"))
        img_val = _resolve_mapping_value(root, mapping.get("image_url", "image_url"))
        src_val = _resolve_mapping_value(root, mapping.get("source_url", "url"))
        cat_val = _resolve_mapping_value(root, mapping.get("category_slug")) if "category_slug" in mapping else None
        unit_val = _resolve_mapping_value(root, mapping.get("suggested_unit")) if "suggested_unit" in mapping else None

        attrs: dict[str, Any] = {}
        attr_map = mapping.get("attributes")
        if isinstance(attr_map, dict):
            for attr_key, expr in attr_map.items():
                val = _resolve_mapping_value(root, expr)
                if val not in (None, ""):
                    attrs[str(attr_key)] = val

        return LookupResult(
            found=bool(name_val or attrs),
            provider=self.name,
            query=raw_query,
            name=str(name_val or raw_query).strip(),
            description=str(desc_val or "").strip(),
            category_slug=str(cat_val).strip() if cat_val else None,
            suggested_unit=str(unit_val).strip() if unit_val else None,
            attributes=attrs,
            image_url=str(img_val).strip() if img_val else None,
            source_url=str(src_val).strip() if src_val else None,
            confidence=0.9,
            raw=root,
        )


class LookupRegistry:
    """Central registry of ``LookupProvider`` instances."""

    def __init__(self, *, register_builtins: bool = True) -> None:
        self._providers: dict[str, LookupProvider] = {}
        self._plugin_registered_names: set[str] = set()
        if register_builtins:
            self.register(IsbnLookupProvider())
            self.register(FilamentEanLookupProvider())
            self.register(DatasheetLookupProvider())

    def sync_plugin_providers(self, plugins: Iterable[Any]) -> None:
        """Synchronize declarative ``http_json`` and optional ``lookup.py`` plugin providers."""
        for old_name in list(self._plugin_registered_names):
            self._providers.pop(old_name, None)
        self._plugin_registered_names.clear()

        allow_scripts = bool(get_settings().allow_plugin_lookup_scripts)
        for plugin in plugins:
            lookup_cfg = getattr(plugin, "lookup", None)
            if lookup_cfg is not None and getattr(lookup_cfg, "http_json", None) is not None:
                prov_name = (lookup_cfg.provider or f"{plugin.name}_http").strip().lower()
                self.register(
                    HttpJsonLookupProvider(
                        name=prov_name,
                        domain=plugin.name,
                        config=lookup_cfg.http_json,
                    )
                )
                self._plugin_registered_names.add(prov_name)

            plugin_dir = getattr(plugin, "plugin_dir", None)
            if isinstance(plugin_dir, Path):
                script_path = plugin_dir / "lookup.py"
                if script_path.is_file():
                    if allow_scripts:
                        self._load_plugin_lookup_script(plugin.name, script_path)
                    else:
                        logger.info(
                            "Skipping plugin lookup script %s (ALLOW_PLUGIN_LOOKUP_SCRIPTS=false)",
                            script_path,
                        )

    def _load_plugin_lookup_script(self, domain: str, script_path: Path) -> None:
        mod_name = f"beaker_plugin_lookup_{domain}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, script_path)
            if spec is None or spec.loader is None:
                return
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            added: set[str] = set()
            if callable(getattr(module, "register_lookup_providers", None)):
                before = set(self._providers.keys())
                module.register_lookup_providers(self)
                added = set(self._providers.keys()) - before
            elif callable(getattr(module, "get_provider", None)):
                prov = module.get_provider()
                if prov is not None:
                    self.register(prov)
                    added.add(str(prov.name).strip().lower())
            elif getattr(module, "PROVIDER", None) is not None:
                prov = module.PROVIDER
                self.register(prov)
                added.add(str(prov.name).strip().lower())
            if added:
                self._plugin_registered_names.update(added)
                logger.info(
                    "Loaded plugin lookup script %s (domain=%s, providers=%s)",
                    script_path,
                    domain,
                    sorted(added),
                )
        except Exception as exc:
            logger.warning("Failed to load plugin lookup script %s: %s", script_path, exc)

    def register(self, provider: LookupProvider, *, replace: bool = True) -> None:
        key = str(provider.name).strip().lower()
        if not key:
            raise ValueError("LookupProvider.name must not be empty")
        if not replace and key in self._providers:
            raise ValueError(f"LookupProvider '{key}' is already registered")
        self._providers[key] = provider

    def unregister(self, name: str) -> bool:
        return self._providers.pop(str(name or "").strip().lower(), None) is not None

    def get(self, name: str) -> LookupProvider | None:
        return self._providers.get(str(name or "").strip().lower())

    def list_providers(self, domain: str | None = None) -> list[dict[str, Any]]:
        target = (domain or "").strip().lower() or None
        out: list[dict[str, Any]] = []
        for key in sorted(self._providers):
            p = self._providers[key]
            domains = tuple(getattr(p, "domains", ()) or ())
            if target and domains and target not in domains:
                continue
            out.append(
                {
                    "name": p.name,
                    "domains": list(domains),
                    "description": getattr(p, "description", "") or "",
                }
            )
        return out

    async def lookup(
        self,
        session: AsyncSession,
        provider_name: str,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> LookupResult:
        provider = self.get(provider_name)
        if provider is None:
            raise LookupProviderNotFoundError(f"Unknown lookup provider: {provider_name}")
        merged_options = dict(options or {})
        if "plugin_settings" not in merged_options and session is not None:
            prov_domains = tuple(getattr(provider, "domains", ()) or ())
            target_domain = (domain or "").strip().lower() or (
                str(prov_domains[0]).strip().lower() if len(prov_domains) == 1 else ""
            )
            if target_domain:
                try:
                    from app.services.settings_service import SettingsService

                    merged_options["plugin_settings"] = (
                        await SettingsService.get_effective_plugin_settings(
                            session, target_domain
                        )
                    )
                except Exception as exc:
                    logger.debug(
                        "Could not load plugin settings for '%s': %s", target_domain, exc
                    )
        return await provider.lookup(session, query, domain=domain, options=merged_options)


@lru_cache
def get_lookup_registry() -> LookupRegistry:
    """Return the process-wide ``LookupRegistry`` singleton."""
    return LookupRegistry(register_builtins=True)
