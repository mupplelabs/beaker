"""Shared async HTTP plumbing, result schema and cache for distributor clients."""

from __future__ import annotations

import re
import time
from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.services.distributors.config import EffectiveDistributorConfig

USER_AGENT = "BEAKER-Inventory/0.1 (+https://github.com/mupplelabs/beaker)"
CACHE_TTL_SECONDS = 15 * 60

# Test hook: inject an httpx.MockTransport so no real network is touched.
_TRANSPORT_OVERRIDE: httpx.AsyncBaseTransport | None = None
_CACHE: dict[tuple[Any, ...], tuple[float, Any]] = {}


def set_transport_override(transport: httpx.AsyncBaseTransport | None) -> None:
    global _TRANSPORT_OVERRIDE
    _TRANSPORT_OVERRIDE = transport
    clear_cache()


def clear_cache() -> None:
    _CACHE.clear()


def cache_get(key: tuple[Any, ...]) -> Any | None:
    hit = _CACHE.get(key)
    if hit is None:
        return None
    expires, value = hit
    if expires < time.monotonic():
        _CACHE.pop(key, None)
        return None
    return value


def cache_set(key: tuple[Any, ...], value: Any, ttl: float = CACHE_TTL_SECONDS) -> None:
    if len(_CACHE) > 512:
        _CACHE.clear()
    _CACHE[key] = (time.monotonic() + ttl, value)


def make_http_client(timeout: float = 10.0, **kwargs: Any) -> httpx.AsyncClient:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    headers.update(kwargs.pop("headers", {}) or {})
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=min(timeout, 5.0)),
        transport=_TRANSPORT_OVERRIDE,
        follow_redirects=True,
        headers=headers,
        **kwargs,
    )


def parse_price(raw: Any) -> float | None:
    """Parse '0,12 €', '$1.234,50', '1,234.50 USD' or numbers into a float."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    txt = re.sub(r"[^\d,.\-]", "", str(raw))
    if not txt:
        return None
    if "," in txt and "." in txt:
        if txt.rfind(",") > txt.rfind("."):
            txt = txt.replace(".", "").replace(",", ".")
        else:
            txt = txt.replace(",", "")
    elif "," in txt:
        txt = txt.replace(",", ".")
    try:
        return float(txt)
    except ValueError:
        return None


def parse_int(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    digits = re.sub(r"[^\d]", "", str(raw).split(" ")[0] if str(raw).strip() else "")
    return int(digits) if digits else None


def normalize_mpn(raw: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(raw or "").upper())


class PriceBreak(BaseModel):
    quantity: int
    unit_price: float


class DistributorOffer(BaseModel):
    """Unified distributor result row (shared by price comparison and datasheet lookup)."""

    distributor: str
    sku: str | None = None
    mpn: str | None = None
    manufacturer: str | None = None
    description: str | None = None
    datasheet_url: str | None = None
    stock: int | None = None
    unit_price: float | None = None
    currency: str | None = None
    product_url: str | None = None
    price_breaks: list[PriceBreak] = Field(default_factory=list)

    def finalize(self) -> "DistributorOffer":
        self.price_breaks = sorted(self.price_breaks, key=lambda b: b.quantity)
        if self.unit_price is None and self.price_breaks:
            self.unit_price = self.price_breaks[0].unit_price
        if self.datasheet_url and self.datasheet_url.startswith("//"):
            self.datasheet_url = "https:" + self.datasheet_url
        return self


class ProviderResult(BaseModel):
    provider: str
    label: str
    configured: bool = True
    ok: bool = True
    error: str | None = None
    offers: list[DistributorOffer] = Field(default_factory=list)


class ProviderTestOutcome(BaseModel):
    provider: str
    ok: bool
    configured: bool
    message: str


class DistributorError(RuntimeError):
    pass


class BaseDistributorClient:
    name: str = "base"
    label: str = "Base"
    requires_key: bool = True

    def __init__(self, cfg: EffectiveDistributorConfig) -> None:
        self.cfg = cfg

    @property
    def configured(self) -> bool:
        return self.cfg.provider_configured(self.name)

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        return make_http_client(self.cfg.timeout_seconds, **kwargs)

    async def _search(self, query: str, limit: int) -> list[DistributorOffer]:  # pragma: no cover
        raise NotImplementedError

    async def search(self, query: str, limit: int = 5) -> ProviderResult:
        result = ProviderResult(provider=self.name, label=self.label, configured=self.configured)
        q = (query or "").strip()
        if not self.configured:
            result.ok = False
            result.error = "not_configured"
            return result
        if not q:
            return result
        key = (self.name, q.lower(), limit, self.cfg.shop_country, self.cfg.shop_currency)
        cached = cache_get(key)
        if cached is not None:
            result.offers = [o.model_copy(deep=True) for o in cached]
            return result
        try:
            offers = [o.finalize() for o in await self._search(q, limit)]
        except (httpx.HTTPError, DistributorError, ValueError, KeyError, TypeError) as exc:
            result.ok = False
            result.error = _describe_error(exc)
            return result
        cache_set(key, offers)
        result.offers = offers
        return result

    async def test_connection(self) -> ProviderTestOutcome:
        if not self.configured:
            return ProviderTestOutcome(
                provider=self.name, ok=False, configured=False, message="not_configured"
            )
        res = await self.search("NE555", limit=1)
        if not res.ok:
            return ProviderTestOutcome(
                provider=self.name, ok=False, configured=True, message=res.error or "error"
            )
        return ProviderTestOutcome(
            provider=self.name,
            ok=True,
            configured=True,
            message=f"{len(res.offers)} result(s) for NE555",
        )


def describe_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return f"HTTP {code}: credentials rejected"
        if code == 429:
            return "HTTP 429: rate limit reached"
        return f"HTTP {code}"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPError):
        return f"network error ({exc.__class__.__name__})"
    return str(exc) or exc.__class__.__name__


_describe_error = describe_error
