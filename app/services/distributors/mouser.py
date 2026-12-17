"""Mouser Search API v1 (keyword search, API key)."""

from __future__ import annotations

from app.services.distributors.base import (
    BaseDistributorClient,
    DistributorError,
    DistributorOffer,
    PriceBreak,
    parse_int,
    parse_price,
)

SEARCH_URL = "https://api.mouser.com/api/v1/search/keyword"


class MouserClient(BaseDistributorClient):
    name = "mouser"
    label = "Mouser"

    async def _search(self, query: str, limit: int) -> list[DistributorOffer]:
        async with self.client() as http:
            resp = await http.post(
                SEARCH_URL,
                params={"apiKey": self.cfg.mouser_api_key},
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
                    distributor=self.label,
                    sku=p.get("MouserPartNumber"),
                    mpn=p.get("ManufacturerPartNumber"),
                    manufacturer=p.get("Manufacturer"),
                    description=p.get("Description"),
                    datasheet_url=p.get("DataSheetUrl") or None,
                    stock=stock,
                    currency=currency or self.cfg.shop_currency,
                    product_url=p.get("ProductDetailUrl"),
                    price_breaks=breaks,
                )
            )
        return offers
