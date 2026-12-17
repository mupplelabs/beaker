"""Modular async distributor plugin layer."""

from __future__ import annotations

import asyncio

from app.services.distributors.base import (
    BaseDistributorClient,
    DistributorOffer,
    PriceBreak,
    ProviderResult,
    ProviderTestOutcome,
    clear_cache,
    set_transport_override,
)
from app.services.distributors.config import (
    CUSTOM_SHOP_LINKS_KEY,
    DEFAULT_SHOP_LINKS,
    DISTRIBUTOR_STATES_KEY,
    EffectiveDistributorConfig,
    ShopLinkEntry,
    add_shop_link,
    delete_shop_link,
    get_effective_distributor_config,
    reset_shop_links,
    save_distributor_settings,
    set_distributor_enabled,
    toggle_shop_link,
    update_shop_link,
)
from app.services.distributors.loader import (
    CredentialFieldSpec,
    DistributorLoaderService,
    DistributorPlugin,
    get_distributor_loader_service,
)


class BoundDistributorPlugin:
    """Thin bound wrapper pairing a loaded DistributorPlugin with EffectiveDistributorConfig."""

    def __init__(self, plugin: DistributorPlugin, cfg: EffectiveDistributorConfig) -> None:
        self.plugin = plugin
        self.cfg = cfg
        self.name = plugin.id
        self.label = plugin.name

    @property
    def enabled(self) -> bool:
        return self.cfg.is_provider_enabled(self.plugin.id, default=self.plugin.enabled_by_default)

    @property
    def configured(self) -> bool:
        return self.cfg.is_provider_configured(self.plugin)

    async def search(self, query: str, limit: int = 5) -> ProviderResult:
        return await self.plugin.search(query, self.cfg, limit=limit)

    async def test_connection(self) -> ProviderTestOutcome:
        return await self.plugin.test_connection(self.cfg)

    async def resolve_datasheet_url(self, offer: DistributorOffer) -> str | None:
        return await self.plugin.resolve_datasheet_url(offer, self.cfg)


def list_provider_ids(loader: DistributorLoaderService | None = None) -> tuple[str, ...]:
    svc = loader or get_distributor_loader_service()
    return svc.plugin_ids()


def get_client(
    name: str,
    cfg: EffectiveDistributorConfig,
    *,
    loader: DistributorLoaderService | None = None,
) -> BoundDistributorPlugin:
    svc = loader or get_distributor_loader_service()
    plugin = svc.get_plugin(name)
    if plugin is None:
        raise ValueError(f"Unknown distributor '{name}'.")
    return BoundDistributorPlugin(plugin, cfg)


async def search_all(
    query: str,
    cfg: EffectiveDistributorConfig,
    *,
    providers: tuple[str, ...] | None = None,
    limit: int = 5,
    loader: DistributorLoaderService | None = None,
) -> list[ProviderResult]:
    """Query enabled distributor plugins concurrently; disabled plugins are strictly skipped."""
    svc = loader or get_distributor_loader_service()
    if providers is not None:
        selected = []
        for pid in providers:
            plug = svc.get_plugin(pid)
            if plug is None:
                raise ValueError(f"Unknown distributor '{pid}'.")
            selected.append(plug)
    else:
        selected = svc.list_plugins()

    enabled_plugins = [
        p for p in selected if cfg.is_provider_enabled(p.id, default=p.enabled_by_default)
    ]
    return list(
        await asyncio.gather(*(p.search(query, cfg, limit=limit) for p in enabled_plugins))
    )


# Backward-compatible tuple snapshot for legacy imports; dynamic callers should use list_provider_ids()
PROVIDERS: tuple[str, ...] = ("digikey", "mouser", "tme", "lcsc")


__all__ = [
    "BaseDistributorClient",
    "BoundDistributorPlugin",
    "CUSTOM_SHOP_LINKS_KEY",
    "CredentialFieldSpec",
    "DEFAULT_SHOP_LINKS",
    "DISTRIBUTOR_STATES_KEY",
    "DistributorLoaderService",
    "DistributorOffer",
    "DistributorPlugin",
    "EffectiveDistributorConfig",
    "PROVIDERS",
    "PriceBreak",
    "ProviderResult",
    "ProviderTestOutcome",
    "ShopLinkEntry",
    "add_shop_link",
    "clear_cache",
    "delete_shop_link",
    "get_client",
    "get_distributor_loader_service",
    "get_effective_distributor_config",
    "list_provider_ids",
    "reset_shop_links",
    "save_distributor_settings",
    "search_all",
    "set_distributor_enabled",
    "set_transport_override",
    "toggle_shop_link",
    "update_shop_link",
]
