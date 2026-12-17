"""Multi-tier DatasheetProvider with local PDF caching (Sprint 3C, #31).

Tier 1: official distributor APIs (DigiKey, Mouser when configured; LCSC/jlcsearch always).
Tier 2: Alldatasheet.com lookup link for legacy / obsolete parts not listed by active distributors.
Tier 3: optional validated download into ``DATA_DIR/attachments/datasheets/`` for offline bench access.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Item, utcnow
from app.services.distributors import get_client
from app.services.distributors.base import make_http_client, normalize_mpn
from app.services.distributors.config import EffectiveDistributorConfig
from app.services.distributors.lcsc import LcscClient

PDF_MAGIC = b"%PDF-"
LOCAL_URL_PREFIX = "/attachments/datasheets/"
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.pdf$")
TIER1_PROVIDERS = ("digikey", "mouser", "lcsc")


class DatasheetCacheError(ValueError):
    """Raised when a datasheet URL cannot be downloaded or is not a valid PDF."""


@dataclass
class DatasheetLookup:
    mpn: str
    url: str | None = None
    source: str | None = None
    fallback_url: str | None = None
    tried: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def found(self) -> bool:
        return bool(self.url)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mpn": self.mpn,
            "url": self.url,
            "source": self.source,
            "fallback_url": self.fallback_url,
            "tried": self.tried,
            "errors": self.errors,
        }


@dataclass
class CachedDatasheet:
    path: Path
    url_path: str
    size: int


@dataclass
class DatasheetOutcome:
    ok: bool
    message: str
    lookup: DatasheetLookup | None = None
    cached: CachedDatasheet | None = None
    cache_error: str | None = None

    def to_dict(self, item: Item | None = None) -> dict[str, Any]:
        attrs = (item.attributes or {}) if item is not None else {}
        return {
            "ok": self.ok,
            "message": self.message,
            "lookup": self.lookup.to_dict() if self.lookup else None,
            "cache_error": self.cache_error,
            "datasheet_url": attrs.get("datasheet_url") or (self.lookup.url if self.lookup else None),
            "datasheet_local": attrs.get("datasheet_local") or (self.cached.url_path if self.cached else None),
            "fallback_url": self.lookup.fallback_url if self.lookup else None,
        }


def alldatasheet_url(mpn: str) -> str:
    return f"https://www.alldatasheet.com/view.jsp?Searchword={quote_plus(mpn.strip())}"


def _mpn_matches(candidate: str | None, wanted: str) -> bool:
    a, b = normalize_mpn(candidate), normalize_mpn(wanted)
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def validate_remote_url(url: str) -> str:
    """Only allow public http(s) URLs (no file://, localhost or private IP literals)."""
    clean = (url or "").strip()
    if clean.startswith("//"):
        clean = "https:" + clean
    parts = urlsplit(clean)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise DatasheetCacheError("Only http(s) datasheet URLs can be cached.")
    host = parts.hostname.lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        raise DatasheetCacheError("Local/private hosts are not allowed.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return clean
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        raise DatasheetCacheError("Local/private hosts are not allowed.")
    return clean


def _slug(raw: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", raw or "").strip("-.")
    return (s or "datasheet")[:60]


def local_datasheet_path(url_path: str | None) -> Path | None:
    """Map a stored ``/attachments/datasheets/<file>.pdf`` reference to the on-disk path."""
    if not url_path or not str(url_path).startswith(LOCAL_URL_PREFIX):
        return None
    name = str(url_path)[len(LOCAL_URL_PREFIX):]
    if not SAFE_FILENAME_RE.match(name):
        return None
    return get_settings().datasheets_dir / name


def local_datasheet_available(attrs: dict[str, Any] | None) -> bool:
    path = local_datasheet_path((attrs or {}).get("datasheet_local"))
    return bool(path and path.is_file())


class DatasheetProvider:
    def __init__(self, cfg: EffectiveDistributorConfig, datasheets_dir: Path | None = None) -> None:
        self.cfg = cfg
        self.datasheets_dir = datasheets_dir or get_settings().datasheets_dir

    @property
    def max_bytes(self) -> int:
        return max(1, int(self.cfg.datasheet_max_mb)) * 1024 * 1024

    async def find(self, mpn: str, manufacturer: str | None = None) -> DatasheetLookup:
        wanted = (mpn or "").strip()
        lookup = DatasheetLookup(mpn=wanted)
        if not wanted:
            return lookup
        query = wanted
        for name in TIER1_PROVIDERS:
            client = get_client(name, self.cfg)
            if not client.configured:
                continue
            lookup.tried.append(name)
            res = await client.search(query, limit=5)
            if not res.ok:
                lookup.errors[name] = res.error or "error"
                continue
            matches = [o for o in res.offers if _mpn_matches(o.mpn, wanted)]
            if manufacturer:
                mfr = manufacturer.strip().lower()
                matches.sort(key=lambda o: mfr not in str(o.manufacturer or "").lower())
            for offer in matches:
                url = (offer.datasheet_url or "").strip()
                if not url and isinstance(client, LcscClient) and offer.sku:
                    url = (await client.fetch_datasheet_url(offer.sku)) or ""
                if url:
                    lookup.url = "https:" + url if url.startswith("//") else url
                    lookup.source = name
                    return lookup
        # Tier 2: legacy / obsolete parts -> Alldatasheet lookup.
        lookup.tried.append("alldatasheet")
        lookup.fallback_url = alldatasheet_url(wanted)
        return lookup

    async def download_pdf(self, url: str, *, item_id: int | None, mpn: str = "") -> CachedDatasheet:
        safe_url = validate_remote_url(url)
        limit = self.max_bytes
        buf = bytearray()
        try:
            async with make_http_client(
                max(self.cfg.timeout_seconds, 20.0),
                headers={"Accept": "application/pdf,*/*;q=0.5"},
            ) as http:
                async with http.stream("GET", safe_url) as resp:
                    if resp.status_code >= 400:
                        raise DatasheetCacheError(f"Download failed (HTTP {resp.status_code}).")
                    declared = resp.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > limit:
                        raise DatasheetCacheError(
                            f"PDF exceeds size limit ({self.cfg.datasheet_max_mb} MB)."
                        )
                    ctype = resp.headers.get("content-type", "").lower()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > limit:
                            raise DatasheetCacheError(
                                f"PDF exceeds size limit ({self.cfg.datasheet_max_mb} MB)."
                            )
        except httpx.HTTPError as exc:
            raise DatasheetCacheError(f"Download failed ({exc.__class__.__name__}).") from exc

        data = bytes(buf)
        # PDF header may be preceded by a few junk bytes (spec allows within first 1024 bytes).
        if PDF_MAGIC not in data[:1024]:
            hint = " (HTML landing page)" if "html" in ctype else ""
            raise DatasheetCacheError(f"Downloaded file is not a valid PDF{hint}.")

        digest = hashlib.sha1(data).hexdigest()[:10]
        prefix = f"{item_id}_" if item_id else ""
        name = f"{prefix}{_slug(mpn)}_{digest}.pdf"
        self.datasheets_dir.mkdir(parents=True, exist_ok=True)
        target = self.datasheets_dir / name
        tmp = target.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(target)
        return CachedDatasheet(path=target, url_path=f"{LOCAL_URL_PREFIX}{name}", size=len(data))

    @staticmethod
    def _attach(item: Item, *, url: str | None, source: str | None, cached: CachedDatasheet | None) -> None:
        attrs = dict(item.attributes or {})
        if url and not str(attrs.get("datasheet_url") or "").strip():
            attrs["datasheet_url"] = url
        if source:
            attrs["datasheet_source"] = source
        attachments = [a for a in (item.attachments or []) if a]
        if cached is not None:
            old = attrs.get("datasheet_local")
            if old and old != cached.url_path:
                attachments = [a for a in attachments if a != old]
            attrs["datasheet_local"] = cached.url_path
            if cached.url_path not in attachments:
                attachments.append(cached.url_path)
        item.attributes = attrs
        item.attachments = attachments
        item.updated_at = utcnow()

    async def find_for_item(
        self,
        session: AsyncSession,
        item: Item,
        *,
        persist: bool = True,
        cache: bool | None = None,
    ) -> DatasheetOutcome:
        attrs = item.attributes or {}
        mpn = str(attrs.get("mpn") or "").strip() or item.name
        existing = str(attrs.get("datasheet_url") or "").strip()
        if existing:
            lookup = DatasheetLookup(mpn=mpn, url=existing, source="existing")
        else:
            lookup = await self.find(mpn, manufacturer=str(attrs.get("manufacturer") or "") or None)
        if not lookup.url:
            return DatasheetOutcome(ok=False, message="not_found", lookup=lookup)

        should_cache = self.cfg.auto_cache_datasheets if cache is None else cache
        outcome = DatasheetOutcome(ok=True, message="found", lookup=lookup)
        if should_cache and persist:
            try:
                outcome.cached = await self.download_pdf(lookup.url, item_id=item.id, mpn=mpn)
                outcome.message = "cached"
            except DatasheetCacheError as exc:
                outcome.cache_error = str(exc)
        if persist:
            self._attach(
                item,
                url=lookup.url,
                source=lookup.source if lookup.source != "existing" else None,
                cached=outcome.cached,
            )
            session.add(item)
            await session.commit()
            await session.refresh(item)
        return outcome

    async def cache_for_item(self, session: AsyncSession, item: Item) -> DatasheetOutcome:
        attrs = item.attributes or {}
        url = str(attrs.get("datasheet_url") or "").strip()
        if not url:
            return await self.find_for_item(session, item, cache=True)
        mpn = str(attrs.get("mpn") or "").strip() or item.name
        lookup = DatasheetLookup(mpn=mpn, url=url, source="existing")
        try:
            cached = await self.download_pdf(url, item_id=item.id, mpn=mpn)
        except DatasheetCacheError as exc:
            return DatasheetOutcome(
                ok=False, message="cache_failed", lookup=lookup, cache_error=str(exc)
            )
        self._attach(item, url=None, source=None, cached=cached)
        session.add(item)
        await session.commit()
        await session.refresh(item)
        return DatasheetOutcome(ok=True, message="cached", lookup=lookup, cached=cached)
