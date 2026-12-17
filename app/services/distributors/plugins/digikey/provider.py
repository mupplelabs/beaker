"""DigiKey Product Information API v4 plugin (OAuth2 client-credentials)."""

from __future__ import annotations

import time
from typing import Any

from app.services.distributors.base import (
    DistributorError,
    DistributorOffer,
    PriceBreak,
    ProviderTestOutcome,
    make_http_client,
    parse_price,
)

TOKEN_URL = "https://api.digikey.com/v1/oauth2/token"
SEARCH_URL = "https://api.digikey.com/products/v4/search/keyword"

_TOKENS: dict[str, tuple[float, str]] = {}


async def _token(http: Any, client_id: str, client_secret: str) -> str:
    hit = _TOKENS.get(client_id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    resp = await http.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        },
    )
    resp.raise_for_status()
    data = resp.json()
    token = str(data.get("access_token") or "")
    if not token:
        raise DistributorError("DigiKey OAuth returned no access_token")
    ttl = max(60, int(data.get("expires_in") or 600) - 60)
    _TOKENS[client_id] = (time.monotonic() + ttl, token)
    return token


async def search(
    query: str, settings: Any, *, limit: int = 5
) -> list[DistributorOffer]:
    client_id = settings.get_credential("DIGIKEY_CLIENT_ID")
    client_secret = settings.get_credential("DIGIKEY_CLIENT_SECRET")
    async with make_http_client(settings.timeout_seconds) as http:
        token = await _token(http, client_id, client_secret)
        resp = await http.post(
            SEARCH_URL,
            json={"Keywords": query, "Limit": max(1, min(limit, 50)), "Offset": 0},
            headers={
                "Authorization": f"Bearer {token}",
                "X-DIGIKEY-Client-Id": client_id,
                "X-DIGIKEY-Locale-Site": settings.shop_country,
                "X-DIGIKEY-Locale-Language": settings.language,
                "X-DIGIKEY-Locale-Currency": settings.shop_currency,
            },
        )
        if resp.status_code == 401:
            _TOKENS.pop(client_id, None)
        resp.raise_for_status()
        data = resp.json()

    products = list(data.get("ExactMatches") or []) + list(data.get("Products") or [])
    seen: set[str] = set()
    offers: list[DistributorOffer] = []
    currency = (data.get("SearchLocaleUsed") or {}).get("Currency") or settings.shop_currency
    for p in products:
        mpn = str(p.get("ManufacturerProductNumber") or "")
        if mpn in seen:
            continue
        seen.add(mpn)
        variations = p.get("ProductVariations") or []
        var = variations[0] if variations else {}
        breaks = [
            PriceBreak(quantity=int(b.get("BreakQuantity") or 1), unit_price=float(b.get("UnitPrice")))
            for b in (var.get("StandardPricing") or [])
            if b.get("UnitPrice") is not None
        ]
        desc = p.get("Description") or {}
        offers.append(
            DistributorOffer(
                distributor="DigiKey",
                sku=var.get("DigiKeyProductNumber"),
                mpn=mpn or None,
                manufacturer=(p.get("Manufacturer") or {}).get("Name"),
                description=desc.get("ProductDescription") if isinstance(desc, dict) else str(desc),
                datasheet_url=p.get("DatasheetUrl") or None,
                stock=int(p.get("QuantityAvailable") or 0),
                unit_price=parse_price(p.get("UnitPrice")),
                currency=currency,
                product_url=p.get("ProductUrl"),
                price_breaks=breaks,
            ).finalize()
        )
        if len(offers) >= limit:
            break
    return offers


async def test_connection(settings: Any) -> ProviderTestOutcome:
    offers = await search("NE555", settings, limit=1)
    return ProviderTestOutcome(
        provider="digikey",
        ok=True,
        configured=True,
        message=f"{len(offers)} result(s) for NE555",
    )
