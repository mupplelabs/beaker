"""Modular async distributor provider layer (Sprint 3C, #18)."""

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
    EffectiveDistributorConfig,
    get_effective_distributor_config,
    save_distributor_settings,
)
from app.services.distributors.digikey import DigiKeyClient
from app.services.distributors.lcsc import LcscClient
from app.services.distributors.mouser import MouserClient
from app.services.distributors.tme import TmeClient

PROVIDER_CLASSES: dict[str, type[BaseDistributorClient]] = {
    "digikey": DigiKeyClient,
    "mouser": MouserClient,
    "tme": TmeClient,
    "lcsc": LcscClient,
}
PROVIDERS: tuple[str, ...] = tuple(PROVIDER_CLASSES)


def get_client(name: str, cfg: EffectiveDistributorConfig) -> BaseDistributorClient:
    cls = PROVIDER_CLASSES.get(name)
    if cls is None:
        raise ValueError(f"Unknown distributor '{name}'.")
    return cls(cfg)


async def search_all(
    query: str,
    cfg: EffectiveDistributorConfig,
    *,
    providers: tuple[str, ...] | None = None,
    limit: int = 5,
) -> list[ProviderResult]:
    """Query all (configured) providers concurrently; unconfigured ones report `not_configured`."""
    names = providers or PROVIDERS
    clients = [get_client(n, cfg) for n in names]
    return list(await asyncio.gather(*(c.search(query, limit=limit) for c in clients)))


__all__ = [
    "BaseDistributorClient",
    "DigiKeyClient",
    "DistributorOffer",
    "EffectiveDistributorConfig",
    "LcscClient",
    "MouserClient",
    "PROVIDERS",
    "PriceBreak",
    "ProviderResult",
    "ProviderTestOutcome",
    "TmeClient",
    "clear_cache",
    "get_client",
    "get_effective_distributor_config",
    "save_distributor_settings",
    "search_all",
    "set_transport_override",
]
