"""Country/shop-filtered price search for the Restock List and Item Detail (#18).

Combines three tiers:
1. Official distributor APIs (DigiKey, Mouser, TME when configured; LCSC/jlcsearch always).
2. Optional SearXNG JSON backend restricted to the preferred shop domains (`PRICE_SEARCH_BACKEND=searxng`).
3. Zero-config direct links into each regional shop's own search (no scraping, no rate-limit risk).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus, urlsplit

import httpx

from app.services.distributors import ProviderResult, search_all
from app.services.distributors.base import DistributorOffer, cache_get, cache_set, make_http_client
from app.services.distributors.config import DEFAULT_PREFERRED_SHOPS, EffectiveDistributorConfig

# Regional storefront domains per shop family.
_REGIONAL_DOMAINS: dict[str, dict[str, str]] = {
    "mouser": {"DE": "mouser.de", "AT": "mouser.at", "CH": "mouser.ch", "GB": "mouser.co.uk",
               "UK": "mouser.co.uk", "FR": "mouser.fr", "NL": "mouser.nl", "IT": "mouser.it",
               "ES": "mouser.es", "PL": "mouser.pl", "US": "mouser.com"},
    "digikey": {"DE": "digikey.de", "AT": "digikey.at", "CH": "digikey.ch", "GB": "digikey.co.uk",
                "UK": "digikey.co.uk", "FR": "digikey.fr", "NL": "digikey.nl", "IT": "digikey.it",
                "ES": "digikey.es", "PL": "digikey.pl", "US": "digikey.com"},
    "reichelt": {"DE": "reichelt.de", "AT": "reichelt.at", "CH": "reichelt.com", "NL": "reichelt.nl",
                 "FR": "reichelt.com", "PL": "reichelt.com"},
    "conrad": {"DE": "conrad.de", "AT": "conrad.at", "CH": "conrad.ch", "NL": "conrad.nl",
               "FR": "conrad.fr", "IT": "conrad.it", "PL": "conrad.pl"},
    "farnell": {"DE": "de.farnell.com", "AT": "at.farnell.com", "CH": "ch.farnell.com",
                "GB": "uk.farnell.com", "UK": "uk.farnell.com", "FR": "fr.farnell.com",
                "US": "newark.com"},
    "tme": {"*": "tme.eu"},
    "lcsc": {"*": "lcsc.com"},
    "octopart": {"*": "octopart.com"},
}

_SHOP_LABELS = {
    "mouser": "Mouser", "digikey": "DigiKey", "reichelt": "reichelt", "conrad": "Conrad",
    "farnell": "Farnell", "tme": "TME", "lcsc": "LCSC", "octopart": "Octopart",
}


def _shop_family(domain: str) -> str | None:
    d = domain.lower()
    for fam in _REGIONAL_DOMAINS:
        if fam in d or (fam == "farnell" and "newark" in d):
            return fam
    return None


def _search_url(family: str | None, domain: str, q: str, cfg: EffectiveDistributorConfig) -> str:
    enc = quote_plus(q)
    lang = cfg.language
    if family == "mouser":
        return f"https://www.{domain}/c/?q={enc}"
    if family == "digikey":
        return f"https://www.{domain}/{lang}/products/result?keywords={enc}"
    if family == "reichelt":
        return f"https://www.{domain}/index.html?ACTION=446&SEARCH={enc}"
    if family == "conrad":
        return f"https://www.{domain}/{lang}/search.html?search={enc}"
    if family == "farnell":
        host = domain if domain.count(".") >= 2 else f"www.{domain}"
        return f"https://{host}/search?st={enc}"
    if family == "tme":
        return f"https://www.tme.eu/{lang}/katalog/?search={enc}"
    if family == "lcsc":
        return f"https://www.lcsc.com/search?q={enc}"
    if family == "octopart":
        return f"https://octopart.com/search?q={enc}&currency={cfg.shop_currency}"
    # Unknown preferred domain: a site-restricted web search link (opened by the user, not scraped).
    return f"https://duckduckgo.com/?q={quote_plus(f'site:{domain} {q}')}"


def resolve_shop_domains(cfg: EffectiveDistributorConfig) -> list[str]:
    """Preferred domains if configured, otherwise the regional default storefronts for SHOP_COUNTRY."""
    if cfg.preferred_shops:
        return list(cfg.preferred_shops)
    out: list[str] = []
    for fam in DEFAULT_PREFERRED_SHOPS:
        regional = _REGIONAL_DOMAINS.get(fam, {})
        dom = regional.get(cfg.shop_country) or regional.get("*")
        if dom and dom not in out:
            out.append(dom)
    return out


@dataclass
class ShopLink:
    shop: str
    domain: str
    url: str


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
        links: list[ShopLink] = []
        for dom in resolve_shop_domains(cfg):
            fam = _shop_family(dom)
            links.append(
                ShopLink(shop=_SHOP_LABELS.get(fam or "", dom), domain=dom, url=_search_url(fam, dom, q, cfg))
            )
        return links

    @staticmethod
    async def searxng_search(query: str, cfg: EffectiveDistributorConfig, limit: int = 8) -> list[WebPriceHit]:
        domains = resolve_shop_domains(cfg)
        if not cfg.searxng_url or not domains:
            return []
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
            fam = _shop_family(dom)
            hits.append(
                WebPriceHit(
                    shop=_SHOP_LABELS.get(fam or "", dom), domain=dom, title=title[:160],
                    url=url, price=price, currency=cur, snippet=snippet[:200],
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
    ) -> PriceComparison:
        q = (query or "").strip()
        cmp = PriceComparison(query=q, country=cfg.shop_country, currency=cfg.shop_currency,
                              web_backend=cfg.price_search_backend)
        if not q:
            return cmp
        if include_distributors:
            cmp.providers = await search_all(q, cfg, limit=limit)
            offers = [o for r in cmp.providers for o in r.offers]
            # In-stock + preferred currency first, then cheapest.
            offers.sort(key=lambda o: (
                not (o.stock or 0) > 0,
                o.currency != cfg.shop_currency,
                o.unit_price is None,
                o.unit_price or 0.0,
            ))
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
