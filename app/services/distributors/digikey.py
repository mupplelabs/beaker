"""DigiKey Product Information API v4 (OAuth2 client-credentials)."""

from __future__ import annotations

import time
from typing import Any

from app.services.distributors.base import (
    BaseDistributorClient,
    DistributorError,
    DistributorOffer,
    PriceBreak,
    parse_price,
)

TOKEN_URL = "https://api.digikey.com/v1/oauth2/token"
SEARCH_URL = "https://api.digikey.com/products/v4/search/keyword"

_TOKENS: dict[str, tuple[float, str]] = {}


class DigiKeyClient(BaseDistributorClient):
    name = "digikey"
    label = "DigiKey"

    async def _token(self, http: Any) -> str:
        cid = self.cfg.digikey_client_id
        hit = _TOKENS.get(cid)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        resp = await http.post(
            TOKEN_URL,
            data={
                "client_id": cid,
                "client_secret": self.cfg.digikey_client_secret,
                "grant_type": "client_credentials",
            },
        )
        resp.raise_for_status()
        data = resp.json()
        token = str(data.get("access_token") or "")
        if not token:
            raise DistributorError("DigiKey OAuth returned no access_token")
        ttl = max(60, int(data.get("expires_in") or 600) - 60)
        _TOKENS[cid] = (time.monotonic() + ttl, token)
        return token

    async def _search(self, query: str, limit: int) -> list[DistributorOffer]:
        async with self.client() as http:
            token = await self._token(http)
            resp = await http.post(
                SEARCH_URL,
                json={"Keywords": query, "Limit": max(1, min(limit, 50)), "Offset": 0},
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-DIGIKEY-Client-Id": self.cfg.digikey_client_id,
                    "X-DIGIKEY-Locale-Site": self.cfg.shop_country,
                    "X-DIGIKEY-Locale-Language": self.cfg.language,
                    "X-DIGIKEY-Locale-Currency": self.cfg.shop_currency,
                },
            )
            if resp.status_code == 401:
                _TOKENS.pop(self.cfg.digikey_client_id, None)
            resp.raise_for_status()
            data = resp.json()

        products = list(data.get("ExactMatches") or []) + list(data.get("Products") or [])
        seen: set[str] = set()
        offers: list[DistributorOffer] = []
        currency = (data.get("SearchLocaleUsed") or {}).get("Currency") or self.cfg.shop_currency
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
                    distributor=self.label,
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
                )
            )
            if len(offers) >= limit:
                break
        return offers
