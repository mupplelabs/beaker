"""TME API (Token + HMAC-SHA1 signed requests)."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections import OrderedDict
from urllib.parse import quote

from app.services.distributors.base import (
    BaseDistributorClient,
    DistributorError,
    DistributorOffer,
    PriceBreak,
)

API_BASE = "https://api.tme.eu"


def _enc(value: str) -> str:
    return quote(str(value), safe="")


def sign_tme_request(url: str, params: dict[str, str], secret: str) -> str:
    """ApiSignature = base64(HMAC-SHA1(secret, 'POST&' + enc(url) + '&' + enc(sorted query)))."""
    ordered = OrderedDict(sorted(params.items()))
    query = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in ordered.items())
    base = f"POST&{_enc(url)}&{_enc(query)}"
    digest = hmac.new(secret.encode(), base.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


class TmeClient(BaseDistributorClient):
    name = "tme"
    label = "TME"

    async def _call(self, http, action: str, params: dict[str, str]) -> dict:
        url = f"{API_BASE}/{action}.json"
        payload = {
            **params,
            "Token": self.cfg.tme_api_token,
            "Country": self.cfg.shop_country,
            "Language": self.cfg.language.upper(),
        }
        payload["ApiSignature"] = sign_tme_request(url, payload, self.cfg.tme_api_secret)
        resp = await http.post(url, data=payload)
        resp.raise_for_status()
        data = resp.json()
        if str(data.get("Status") or "").upper() != "OK":
            raise DistributorError(f"TME: {data.get('Status') or 'error'}")
        return data.get("Data") or {}

    async def _search(self, query: str, limit: int) -> list[DistributorOffer]:
        async with self.client() as http:
            found = await self._call(http, "Products/Search", {"SearchPlain": query})
            products = (found.get("ProductList") or [])[:limit]
            if not products:
                return []
            price_params = {"Currency": self.cfg.shop_currency}
            for idx, p in enumerate(products):
                price_params[f"SymbolList[{idx}]"] = str(p.get("Symbol") or "")
            prices = await self._call(http, "Products/GetPricesAndStocks", price_params)

        currency = prices.get("Currency") or self.cfg.shop_currency
        by_symbol = {str(x.get("Symbol")): x for x in prices.get("ProductList") or []}
        offers: list[DistributorOffer] = []
        for p in products:
            sym = str(p.get("Symbol") or "")
            pr = by_symbol.get(sym, {})
            breaks = [
                PriceBreak(quantity=int(b.get("Amount") or 1), unit_price=float(b.get("PriceValue")))
                for b in pr.get("PriceList") or []
                if b.get("PriceValue") is not None
            ]
            page = p.get("ProductInformationPage") or ""
            offers.append(
                DistributorOffer(
                    distributor=self.label,
                    sku=sym or None,
                    mpn=p.get("OriginalSymbol") or sym or None,
                    manufacturer=p.get("Producer"),
                    description=p.get("Description"),
                    stock=int(pr.get("Amount")) if pr.get("Amount") is not None else None,
                    currency=currency,
                    product_url=("https:" + page) if page.startswith("//") else (page or None),
                    price_breaks=breaks,
                )
            )
        return offers
