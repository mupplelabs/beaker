"""Mouser Search API v1 plugin (keyword search, API key)."""

from __future__ import annotations

from typing import Any

from app.services.distributors.base import (
    DistributorError,
    DistributorOffer,
    PriceBreak,
    ProviderTestOutcome,
    make_http_client,
    parse_int,
    parse_price,
)

SEARCH_URL = "https://api.mouser.com/api/v1/search/keyword"


async def search(
    query: str, settings: Any, *, limit: int = 5
) -> list[DistributorOffer]:
    api_key = settings.get_credential("MOUSER_API_KEY")
    async with make_http_client(settings.timeout_seconds) as http:
        resp = await http.post(
            SEARCH_URL,
            params={"apiKey": api_key},
            json={
                "SearchByKeywordRequest": {
                    "keyword": query,
                    "records": max(1, min(limit, 50)),
                    "startingRecord": 0,
                    "searchOptions": "",
                    "searchWithYourSignUpLanguage": "",
                }
            },
        )
        resp.raise_for_status()
        data = resp.json()

    errors = data.get("Errors") or []
    if errors:
        first = errors[0] if isinstance(errors[0], dict) else {"Message": str(errors[0])}
        raise DistributorError(f"Mouser: {first.get('Message') or first.get('Code') or 'error'}")
    parts = (data.get("SearchResults") or {}).get("Parts") or []
    offers: list[DistributorOffer] = []
    for p in parts[:limit]:
        breaks: list[PriceBreak] = []
        currency = None
        for b in p.get("PriceBreaks") or []:
            price = parse_price(b.get("Price"))
            if price is None:
                continue
            currency = currency or b.get("Currency")
            breaks.append(PriceBreak(quantity=int(b.get("Quantity") or 1), unit_price=price))
        stock = parse_int(p.get("AvailabilityInStock"))
        if stock is None:
            stock = parse_int(p.get("Availability"))
        offers.append(
            DistributorOffer(
                distributor="Mouser",
                sku=p.get("MouserPartNumber"),
                mpn=p.get("ManufacturerPartNumber"),
                manufacturer=p.get("Manufacturer"),
                description=p.get("Description"),
                datasheet_url=p.get("DataSheetUrl") or None,
                stock=stock,
                currency=currency or settings.shop_currency,
                product_url=p.get("ProductDetailUrl"),
                price_breaks=breaks,
            ).finalize()
        )
    return offers


async def test_connection(settings: Any) -> ProviderTestOutcome:
    offers = await search("NE555", settings, limit=1)
    return ProviderTestOutcome(
        provider="mouser",
        ok=True,
        configured=True,
        message=f"{len(offers)} result(s) for NE555",
    )
