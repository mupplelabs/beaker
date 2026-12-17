"""LCSC plugin via public jlcsearch index + LCSC product detail for datasheet PDFs."""

from __future__ import annotations

from typing import Any

from app.services.distributors.base import (
    DistributorOffer,
    PriceBreak,
    ProviderTestOutcome,
    cache_get,
    cache_set,
    make_http_client,
)

JLCSEARCH_URL = "https://jlcsearch.tscircuit.com/components/list.json"
LCSC_DETAIL_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail"


def lcsc_code(raw: Any) -> str:
    txt = str(raw or "").strip().upper()
    if not txt:
        return ""
    return txt if txt.startswith("C") else f"C{txt}"


async def search(
    query: str, settings: Any, *, limit: int = 5
) -> list[DistributorOffer]:
    async with make_http_client(settings.timeout_seconds) as http:
        resp = await http.get(
            JLCSEARCH_URL,
            params={"search": query, "limit": max(1, min(limit, 50))},
        )
        resp.raise_for_status()
        data = resp.json()
    offers: list[DistributorOffer] = []
    for comp in (data.get("components") or [])[:limit]:
        code = lcsc_code(comp.get("lcsc"))
        price = comp.get("price")
        breaks = []
        if isinstance(price, (int, float)):
            breaks.append(PriceBreak(quantity=1, unit_price=float(price)))
        offers.append(
            DistributorOffer(
                distributor="LCSC",
                sku=code or None,
                mpn=comp.get("mfr") or None,
                manufacturer=comp.get("manufacturer") or None,
                description=comp.get("description") or comp.get("package") or None,
                datasheet_url=comp.get("datasheet") or comp.get("datasheet_url") or None,
                stock=int(comp["stock"]) if comp.get("stock") is not None else None,
                currency="USD",
                product_url=f"https://www.lcsc.com/product-detail/{code}.html" if code else None,
                price_breaks=breaks,
            ).finalize()
        )
    return offers


async def resolve_datasheet_url(offer: DistributorOffer, settings: Any) -> str | None:
    """Best-effort lookup of the manufacturer PDF via LCSC's product detail endpoint."""
    c = lcsc_code(offer.sku)
    if not c:
        return None
    key = ("lcsc-ds", c)
    hit = cache_get(key)
    if hit is not None:
        return hit or None
    try:
        async with make_http_client(settings.timeout_seconds) as http:
            resp = await http.get(LCSC_DETAIL_URL, params={"productCode": c})
            resp.raise_for_status()
            result = (resp.json() or {}).get("result") or {}
    except Exception:  # noqa: BLE001 - best effort only
        return None
    url = str(result.get("pdfUrl") or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    cache_set(key, url)
    return url or None


async def test_connection(settings: Any) -> ProviderTestOutcome:
    offers = await search("NE555", settings, limit=1)
    return ProviderTestOutcome(
        provider="lcsc",
        ok=True,
        configured=True,
        message=f"{len(offers)} result(s) for NE555",
    )
