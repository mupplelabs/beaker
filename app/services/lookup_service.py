"""Unified Lookup / Enrichment Registry (`LookupProvider`) for capture & plugins.

Standardizes ``Code / Query -> Metadata + Image -> LLMCaptureResult`` so built-in
and custom domain plugins can resolve barcodes, ISBNs, EANs, MPNs, or external IDs
into pre-filled ``capture_review`` drafts without duplicating flow logic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import logging
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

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


class LookupRegistry:
    """Central registry of ``LookupProvider`` instances."""

    def __init__(self, *, register_builtins: bool = True) -> None:
        self._providers: dict[str, LookupProvider] = {}
        if register_builtins:
            self.register(IsbnLookupProvider())
            self.register(FilamentEanLookupProvider())
            self.register(DatasheetLookupProvider())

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
        return await provider.lookup(session, query, domain=domain, options=options)


@lru_cache
def get_lookup_registry() -> LookupRegistry:
    """Return the process-wide ``LookupRegistry`` singleton."""
    return LookupRegistry(register_builtins=True)
