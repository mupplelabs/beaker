"""Multi-tier DatasheetProvider with local PDF caching (Sprint 3C, #31).

Tier 1: official distributor APIs in fixed priority DigiKey > Mouser > LCSC/jlcsearch.
Tier 2: Alldatasheet.com lookup link for legacy / obsolete parts (or when only non-English PDFs exist).
Tier 3: optional validated download into ``DATA_DIR/attachments/datasheets/`` for offline bench access.

Language policy (``DATASHEET_LANGUAGE_POLICY``):
* ``prefer_en`` (default): English candidates first; a Chinese PDF is only kept as last resort and
  marked ``datasheet_lang="zh"`` so the UI can show a language badge.
* ``en_only``: Chinese PDFs (URL markers or CJK-heavy first pages) are discarded and the next
  provider / the Alldatasheet fallback is used instead.
"""

from __future__ import annotations

import asyncio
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
from app.services.distributors.loader import DistributorLoaderService, get_distributor_loader_service
from app.services.pdf_language import detect_pdf_language, url_language_hint

PDF_MAGIC = b"%PDF-"
LOCAL_URL_PREFIX = "/attachments/datasheets/"
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.pdf$")
# DigiKey and Mouser are always ranked before custom plugins and LCSC/jlcsearch.
PROVIDER_PRIORITY = {"existing": -1, "digikey": 0, "mouser": 1, "lcsc": 3}


class DatasheetCacheError(ValueError):
    """Raised when a datasheet URL cannot be downloaded or is not a valid PDF."""


@dataclass
class DatasheetCandidate:
    url: str
    source: str
    url_lang: str | None = None

    def sort_key(self) -> tuple[int, int, int]:
        return (
            1 if self.url_lang == "zh" else 0,
            PROVIDER_PRIORITY.get(self.source, 2),
            0 if self.url_lang == "en" else 1,
        )


@dataclass
class DatasheetLookup:
    mpn: str
    url: str | None = None
    source: str | None = None
    fallback_url: str | None = None
    tried: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    candidates: list[DatasheetCandidate] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    lang: str | None = None

    @property
    def found(self) -> bool:
        return bool(self.url)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mpn": self.mpn,
            "url": self.url,
            "source": self.source,
            "lang": self.lang,
            "fallback_url": self.fallback_url,
            "tried": self.tried,
            "errors": self.errors,
            "candidates": [{"url": c.url, "source": c.source, "url_lang": c.url_lang} for c in self.candidates],
            "rejected": self.rejected,
        }


@dataclass
class CachedDatasheet:
    path: Path
    url_path: str
    size: int
    lang: str | None = None


@dataclass
class DatasheetOutcome:
    ok: bool
    message: str
    lookup: DatasheetLookup | None = None
    cached: CachedDatasheet | None = None
    cache_error: str | None = None

    @property
    def lang(self) -> str | None:
        if self.cached is not None and self.cached.lang:
            return self.cached.lang
        return self.lookup.lang if self.lookup else None

    def to_dict(self, item: Item | None = None) -> dict[str, Any]:
        attrs = (item.attributes or {}) if item is not None else {}
        return {
            "ok": self.ok,
            "message": self.message,
            "lookup": self.lookup.to_dict() if self.lookup else None,
            "cache_error": self.cache_error,
            "datasheet_url": attrs.get("datasheet_url") or (self.lookup.url if self.lookup else None),
            "datasheet_local": attrs.get("datasheet_local") or (self.cached.url_path if self.cached else None),
            "datasheet_lang": attrs.get("datasheet_lang") or self.lang,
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



@dataclass
class _Selection:
    candidate: DatasheetCandidate
    data: bytes | None
    lang: str | None


class DatasheetProvider:
    def __init__(
        self,
        cfg: EffectiveDistributorConfig,
        datasheets_dir: Path | None = None,
        *,
        loader: DistributorLoaderService | None = None,
    ) -> None:
        self.cfg = cfg
        self.datasheets_dir = datasheets_dir or get_settings().datasheets_dir
        self._loader = loader

    @property
    def loader(self) -> DistributorLoaderService:
        return self._loader if self._loader is not None else get_distributor_loader_service()

    @property
    def max_bytes(self) -> int:
        return max(1, int(self.cfg.datasheet_max_mb)) * 1024 * 1024

    @property
    def en_only(self) -> bool:
        return self.cfg.datasheet_language_policy == "en_only"

    # ------------------------------------------------------------------ discovery
    async def _provider_candidates(
        self, name: str, wanted: str, manufacturer: str | None, lookup: DatasheetLookup
    ) -> list[DatasheetCandidate]:
        client = get_client(name, self.cfg, loader=self.loader)
        res = await client.search(wanted, limit=5)
        if not res.ok:
            lookup.errors[name] = res.error or "error"
            return []
        matches = [o for o in res.offers if _mpn_matches(o.mpn, wanted)]
        if manufacturer:
            mfr = manufacturer.strip().lower()
            matches.sort(key=lambda o: mfr not in str(o.manufacturer or "").lower())
        out: list[DatasheetCandidate] = []
        secondary_lookups = 0
        for offer in matches:
            url = (offer.datasheet_url or "").strip()
            if not url and offer.sku and secondary_lookups < 2:
                resolved = await client.resolve_datasheet_url(offer)
                if resolved is not None:
                    secondary_lookups += 1
                    url = resolved
            if url:
                url = "https:" + url if url.startswith("//") else url
                out.append(DatasheetCandidate(url=url, source=name, url_lang=url_language_hint(url)))
        return out

    async def find(
        self, mpn: str, manufacturer: str | None = None, *, exclude: set[str] | None = None
    ) -> DatasheetLookup:
        """Collect ranked candidates from all enabled & configured datasheet-capable plugins."""
        wanted = (mpn or "").strip()
        lookup = DatasheetLookup(mpn=wanted)
        if not wanted:
            return lookup
        names = [
            p.id
            for p in self.loader.list_plugins()
            if p.supports_datasheet
            and self.cfg.is_provider_enabled(p.id, default=p.enabled_by_default)
            and self.cfg.is_provider_configured(p)
        ]
        lookup.tried.extend(names)
        per_provider = await asyncio.gather(
            *(self._provider_candidates(n, wanted, manufacturer, lookup) for n in names)
        )
        seen = set(exclude or ())
        for cand in (c for group in per_provider for c in group):
            if cand.url in seen:
                continue
            seen.add(cand.url)
            if self.en_only and cand.url_lang == "zh":
                lookup.rejected.append(
                    {"url": cand.url, "source": cand.source, "reason": "url_marked_non_english", "lang": "zh"}
                )
                continue
            lookup.candidates.append(cand)
        lookup.candidates.sort(key=lambda c: c.sort_key())
        if lookup.candidates:
            lookup.url, lookup.source = lookup.candidates[0].url, lookup.candidates[0].source
            lookup.lang = lookup.candidates[0].url_lang
        else:
            # Tier 2: legacy / obsolete parts (or only non-English PDFs) -> Alldatasheet lookup.
            lookup.tried.append("alldatasheet")
            lookup.fallback_url = alldatasheet_url(wanted)
        return lookup

    # ------------------------------------------------------------------ download & storage
    async def fetch_pdf(self, url: str) -> bytes:
        """Download and validate (PDF magic bytes, size limit, public host) without storing."""
        safe_url = validate_remote_url(url)
        limit = self.max_bytes
        buf = bytearray()
        ctype = ""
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
        return data

    def store_pdf(self, data: bytes, *, item_id: int | None, mpn: str, lang: str | None) -> CachedDatasheet:
        digest = hashlib.sha1(data).hexdigest()[:10]
        prefix = f"{item_id}_" if item_id else ""
        name = f"{prefix}{_slug(mpn)}_{digest}.pdf"
        self.datasheets_dir.mkdir(parents=True, exist_ok=True)
        target = self.datasheets_dir / name
        tmp = target.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(target)
        return CachedDatasheet(path=target, url_path=f"{LOCAL_URL_PREFIX}{name}", size=len(data), lang=lang)

    async def download_pdf(self, url: str, *, item_id: int | None, mpn: str = "") -> CachedDatasheet:
        data = await self.fetch_pdf(url)
        return self.store_pdf(data, item_id=item_id, mpn=mpn, lang=detect_pdf_language(data, url))

    # ------------------------------------------------------------------ language-aware selection
    async def _verify(
        self, candidates: list[DatasheetCandidate], lookup: DatasheetLookup
    ) -> tuple[_Selection | None, _Selection | None]:
        """Download candidates in rank order. Returns (english_or_unknown, chinese_last_resort)."""
        last_resort: _Selection | None = None
        for cand in candidates:
            try:
                data = await self.fetch_pdf(cand.url)
            except DatasheetCacheError as exc:
                lookup.rejected.append({"url": cand.url, "source": cand.source, "reason": str(exc)})
                continue
            lang = detect_pdf_language(data, cand.url)
            if lang == "zh":
                if self.en_only:
                    lookup.rejected.append(
                        {"url": cand.url, "source": cand.source, "reason": "non_english_pdf", "lang": "zh"}
                    )
                    continue
                if last_resort is None:
                    last_resort = _Selection(cand, data, "zh")
                continue
            return _Selection(cand, data, lang), last_resort
        return None, last_resort

    async def _select(
        self, item: Item, *, verify: bool
    ) -> tuple[DatasheetLookup, _Selection | None]:
        attrs = item.attributes or {}
        mpn = str(attrs.get("mpn") or "").strip() or item.name
        mfr = str(attrs.get("manufacturer") or "").strip() or None
        existing = str(attrs.get("datasheet_url") or "").strip()

        if existing:
            lookup = DatasheetLookup(mpn=mpn, url=existing, source="existing")
            first = [DatasheetCandidate(existing, "existing", url_language_hint(existing))]
        else:
            lookup = await self.find(mpn, manufacturer=mfr)
            first = list(lookup.candidates)

        if not verify:
            if not first:
                return lookup, None
            cand = first[0]
            return lookup, _Selection(cand, None, cand.url_lang)

        chosen, last_resort = await self._verify(first, lookup)
        if chosen is None and existing:
            # Existing URL was Chinese / unusable -> ask the providers for an English alternative.
            alt = await self.find(mpn, manufacturer=mfr, exclude={existing})
            lookup.tried, lookup.errors = alt.tried, alt.errors
            lookup.rejected.extend(alt.rejected)
            lookup.candidates = alt.candidates
            chosen, alt_last = await self._verify(alt.candidates, lookup)
            last_resort = last_resort or alt_last
        if chosen is None and last_resort is not None:
            chosen = last_resort  # prefer_en: Chinese PDF only as last resort
        if chosen is None:
            lookup.url, lookup.source, lookup.lang = None, None, None
            lookup.fallback_url = alldatasheet_url(mpn)
            if "alldatasheet" not in lookup.tried:
                lookup.tried.append("alldatasheet")
            return lookup, None
        lookup.url, lookup.source, lookup.lang = chosen.candidate.url, chosen.candidate.source, chosen.lang
        return lookup, chosen

    @staticmethod
    def _attach(
        item: Item,
        *,
        url: str | None,
        source: str | None,
        cached: CachedDatasheet | None,
        lang: str | None,
        replace_url: bool = False,
    ) -> None:
        attrs = dict(item.attributes or {})
        if url and (replace_url or not str(attrs.get("datasheet_url") or "").strip()):
            attrs["datasheet_url"] = url
        if source:
            attrs["datasheet_source"] = source
        if lang:
            attrs["datasheet_lang"] = lang
        elif replace_url or cached is not None:
            attrs.pop("datasheet_lang", None)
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
        store = bool(self.cfg.auto_cache_datasheets if cache is None else cache) and persist
        # en_only must inspect the PDF content to be enforceable; prefer_en only when caching.
        verify = store or self.en_only

        lookup, sel = await self._select(item, verify=verify)
        if sel is None:
            non_en = any(r.get("lang") == "zh" for r in lookup.rejected)
            msg = "only_non_english" if non_en else ("cache_failed" if existing else "not_found")
            reasons = "; ".join(str(r.get("reason")) for r in lookup.rejected) or None
            return DatasheetOutcome(ok=False, message=msg, lookup=lookup, cache_error=reasons if store else None)

        outcome = DatasheetOutcome(ok=True, message="found", lookup=lookup)
        if store and sel.data is not None:
            outcome.cached = self.store_pdf(sel.data, item_id=item.id, mpn=mpn, lang=sel.lang)
            outcome.message = "cached"
        if persist:
            replace = bool(existing) and sel.candidate.url != existing
            self._attach(
                item,
                url=sel.candidate.url,
                source=sel.candidate.source if sel.candidate.source != "existing" else None,
                cached=outcome.cached,
                lang=sel.lang if (sel.lang == "zh" or outcome.cached is not None or replace) else None,
                replace_url=replace,
            )
            session.add(item)
            await session.commit()
            await session.refresh(item)
            if outcome.cached is not None:
                try:
                    from app.services.wiki_service import WikiIndexService

                    await WikiIndexService.sync_datasheets(session)
                except Exception:
                    pass
        return outcome

    async def cache_for_item(self, session: AsyncSession, item: Item) -> DatasheetOutcome:
        return await self.find_for_item(session, item, cache=True)
