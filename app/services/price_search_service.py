"""Configurable shop-link and distributor API price search for Restock & Item Detail (#18).

Combines three tiers:
1. Enabled & configured distributor API plugins (`DistributorLoaderService`).
2. Optional SearXNG JSON backend restricted to the enabled shop-link domains (`PRICE_SEARCH_BACKEND=searxng`).
3. Zero-config direct search links from `CUSTOM_SHOP_LINKS_JSON` (only `enabled: true` entries).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from app.services.distributors import ProviderResult, search_all
from app.services.distributors.base import DistributorOffer, cache_get, cache_set, make_http_client
from app.services.distributors.config import EffectiveDistributorConfig

if TYPE_CHECKING:
    from app.services.distributors.loader import DistributorLoaderService


def resolve_shop_domains(cfg: EffectiveDistributorConfig) -> list[str]:
    """Unique domains of all currently enabled shop links."""
    out: list[str] = []
    for entry in cfg.enabled_shop_links:
        if entry.domain and entry.domain not in out:
            out.append(entry.domain)
    return out


@dataclass
class ShopLink:
    shop: str
    domain: str
    url: str
    id: str = ""
    country: str = "DE"


@dataclass
class WebPriceHit:
    shop: str
    domain: str
    title: str
    url: str
    price: float | None = None
    currency: str | None = None
    snippet: str = ""


@dataclass
class PriceComparison:
    query: str
    country: str
    currency: str
    providers: list[ProviderResult] = field(default_factory=list)
    offers: list[DistributorOffer] = field(default_factory=list)
    web_hits: list[WebPriceHit] = field(default_factory=list)
    shop_links: list[ShopLink] = field(default_factory=list)
    web_backend: str = "links"
    web_error: str | None = None

    @property
    def best_offer(self) -> DistributorOffer | None:
        priced = [o for o in self.offers if o.unit_price is not None and (o.stock or 0) > 0]
        return priced[0] if priced else None


_PRICE_RE = re.compile(
    r"(?:(?P<cur1>€|EUR|\$|USD|£|GBP|CHF)\s?(?P<v1>\d{1,5}(?:[.,]\d{1,4})?))|"
    r"(?:(?P<v2>\d{1,5}(?:[.,]\d{1,4})?)\s?(?P<cur2>€|EUR|\$|USD|£|GBP|CHF))"
)
_CUR_MAP = {"€": "EUR", "$": "USD", "£": "GBP"}


def extract_price(text: str) -> tuple[float | None, str | None]:
    m = _PRICE_RE.search(text or "")
    if not m:
        return None, None
    raw = m.group("v1") or m.group("v2") or ""
    cur = m.group("cur1") or m.group("cur2") or ""
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        return None, None
    return value, _CUR_MAP.get(cur, cur or None)


class PriceSearchService:
    @staticmethod
    def build_shop_links(query: str, cfg: EffectiveDistributorConfig) -> list[ShopLink]:
        q = (query or "").strip()
        if not q:
            return []
        return [
            ShopLink(
                id=entry.id,
                shop=entry.name,
                domain=entry.domain,
                country=entry.country,
                url=entry.build_url(q),
            )
            for entry in cfg.enabled_shop_links
        ]

    @staticmethod
    async def searxng_search(
        query: str, cfg: EffectiveDistributorConfig, limit: int = 8
    ) -> list[WebPriceHit]:
        enabled = cfg.enabled_shop_links
        domains = resolve_shop_domains(cfg)
        if not cfg.searxng_url or not domains:
            return []
        label_by_domain = {entry.domain: entry.name for entry in enabled}
        key = ("searxng", query.lower(), cfg.shop_country, tuple(domains))
        hit = cache_get(key)
        if hit is not None:
            return hit
        site_filter = " OR ".join(f"site:{d}" for d in domains)
        lang = f"{cfg.language}-{cfg.shop_country}"
        async with make_http_client(cfg.timeout_seconds) as http:
            resp = await http.get(
                f"{cfg.searxng_url}/search",
                params={"q": f"{query} ({site_filter})", "format": "json", "language": lang},
            )
            resp.raise_for_status()
            data = resp.json()
        hits: list[WebPriceHit] = []
        for r in data.get("results") or []:
            url = str(r.get("url") or "")
            host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
            dom = next((d for d in domains if host == d or host.endswith("." + d)), None)
            if not dom:
                continue
            title = str(r.get("title") or "")
            snippet = str(r.get("content") or "")
            price, cur = extract_price(f"{title} {snippet}")
            hits.append(
                WebPriceHit(
                    shop=label_by_domain.get(dom, dom),
                    domain=dom,
                    title=title[:160],
                    url=url,
                    price=price,
                    currency=cur,
                    snippet=snippet[:200],
                )
            )
            if len(hits) >= limit:
                break
        hits.sort(key=lambda h: (h.price is None, h.price or 0))
        cache_set(key, hits)
        return hits

    @classmethod
    async def check_prices(
        cls,
        query: str,
        cfg: EffectiveDistributorConfig,
        *,
        include_distributors: bool = True,
        include_web: bool = True,
        limit: int = 5,
        loader: "DistributorLoaderService | None" = None,
    ) -> PriceComparison:
        q = (query or "").strip()
        cmp = PriceComparison(
            query=q,
            country=cfg.shop_country,
            currency=cfg.shop_currency,
            web_backend=cfg.price_search_backend,
        )
        if not q:
            return cmp
        if include_distributors:
            cmp.providers = await search_all(q, cfg, limit=limit, loader=loader)
            offers = [o for r in cmp.providers for o in r.offers]
            # In-stock + preferred currency first, then cheapest.
            offers.sort(
                key=lambda o: (
                    not (o.stock or 0) > 0,
                    o.currency != cfg.shop_currency,
                    o.unit_price is None,
                    o.unit_price or 0.0,
                )
            )
            cmp.offers = offers
        if include_web:
            cmp.shop_links = cls.build_shop_links(q, cfg)
            if cfg.price_search_backend == "searxng" and cfg.searxng_url:
                try:
                    cmp.web_hits = await cls.searxng_search(q, cfg)
                except (httpx.HTTPError, ValueError) as exc:
                    cmp.web_error = exc.__class__.__name__
        return cmp


def item_search_query(item: Any) -> str:
    attrs = getattr(item, "attributes", None) or {}
    return str(attrs.get("mpn") or "").strip() or str(getattr(item, "name", "") or "").strip()
