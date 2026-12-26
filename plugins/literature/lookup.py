from __future__ import annotations

import asyncio
import html
import inspect
import json
import logging
import re
from urllib.parse import unquote, urljoin, urlparse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Item, ItemStock, StockTransaction, TransactionReason, User
from app.models.entities import utcnow
from app.services.web_scraper_service import (
    ScrapedDocument,
    WebScraperAllowlistError,
    WebScraperService,
    is_allowed_web_url as _is_allowed_web_url,
)
from plugins.literature.schema import BookEnrichment

logger = logging.getLogger(__name__)

JsonFetcher = Callable[[str, dict[str, str]], Awaitable[Any]]
TextFetcher = Callable[[str, dict[str, str]], Awaitable[str]]
HtmlFetcher = Callable[[str, dict[str, str] | None], Awaitable[tuple[str, str] | str]]
BytesFetcher = Callable[[str], Awaitable[bytes | None]]
LlmEnricher = Callable[[str, str, dict[str, Any]], Awaitable[BookEnrichment | dict[str, Any] | None]]

_DNB_SRU_URL = "https://services.dnb.de/sru/dnb"
_DNB_USER_AGENT = "BEAKER-Inventory/1.0 (+https://github.com/mupplelabs/beaker)"
_SRW_NS = "http://www.loc.gov/zing/srw/"
_MARC_NS = "http://www.loc.gov/MARC21/slim"

WEB_FALLBACK_ALLOWLIST = frozenset({"isbn.de"})
ALLOWED_WEB_SCRAPER_HOSTS = frozenset({"isbn.de", "www.isbn.de"})
_TIER4_KEY_FIELDS = ("short_description", "summary", "publisher", "edition")
_TIER4_LLM_FIELDS = ("short_description", "summary", "publisher", "year", "edition")


# --------------------------------------------------------------------------- ISBN helpers
def normalize_isbn(raw: str | None) -> str | None:
    """Return a validated ISBN-13 (converting ISBN-10) or None."""
    s = re.sub(r"[\s\-]", "", (raw or "")).upper()
    if re.fullmatch(r"\d{9}[\dX]", s):
        if sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s)) % 11 != 0:
            return None
        body = "978" + s[:9]
        return body + str((10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(body)) % 10) % 10)
    if re.fullmatch(r"\d{13}", s):
        if sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(s)) % 10 != 0:
            return None
        return s
    return None


# --------------------------------------------------------------------------- Lookup
async def _http_json(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        resp = await client.get(url, params=params, headers=headers or {})
        resp.raise_for_status()
        return resp.json()


async def _http_text(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> str:
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        resp = await client.get(url, params=params, headers=headers or {})
        resp.raise_for_status()
        return resp.text


async def _http_html(url: str, headers: dict[str, str] | None = None) -> tuple[str, str]:
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        resp = await client.get(url, headers=headers or {})
        resp.raise_for_status()
        return str(resp.url), resp.text


async def _http_bytes(url: str) -> bytes | None:
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        resp = await client.get(url)
        return resp.content if resp.status_code == 200 and len(resp.content) > 500 else None


def _year(raw: Any) -> str | None:
    m = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", str(raw or ""))
    return m.group(1) if m else None


def _clean_html(raw: Any) -> str | None:
    """Strip HTML tags, unescape entities, and normalize whitespace."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned.strip() or None


def _extract_ol_text(raw: Any) -> str | None:
    """Extract OpenLibrary description which may be a str or {'type': ..., 'value': ...}."""
    if isinstance(raw, dict):
        raw = raw.get("value")
    if isinstance(raw, str):
        return _clean_html(raw)
    return None


def normalize_literature_tags(raw: Any) -> list[str]:
    """Normalize, lowercase, trim, and deduplicate literature tags/subjects."""
    if raw is None:
        return []
    if isinstance(raw, str):
        candidates = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        candidates = []
        for item in raw:
            if item is None:
                continue
            if isinstance(item, str):
                candidates.append(item)
            else:
                candidates.append(str(item))
    else:
        candidates = [str(raw)]

    seen: dict[str, None] = {}
    for entry in candidates:
        cleaned = re.sub(r"\s+", " ", entry.strip().lower())
        if cleaned:
            seen.setdefault(cleaned, None)
    return list(seen.keys())


def _is_rate_limit_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        return True
    msg = str(exc)
    return "429" in msg or "RESOURCE_EXHAUSTED" in msg


_MERGE_FIELDS = (
    "short_description",
    "summary",
    "publisher",
    "cover_url",
    "year",
    "edition",
    "pages",
    "language",
    "authors",
    "subjects",
    "categories",
    "toc_url",
)


def is_allowed_web_url(url: str) -> bool:
    """Return True iff `url` uses HTTP(S) and targets an allowlisted Tier-4 domain."""
    return _is_allowed_web_url(url, ALLOWED_WEB_SCRAPER_HOSTS)


def _is_german_book(isbn: str, lang: str | None = None) -> bool:
    norm_lang = (lang or "").strip().lower()
    if norm_lang in ("de", "ger", "deu", "german", "deutsch"):
        return True
    return isbn.startswith(("9783", "9793"))


def _resolve_web_fallback_order(
    isbn: str,
    lang: str | None = None,
    configured_order: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return validated Tier-4 provider order, blocking any non-allowlisted domains."""
    if configured_order:
        resolved: list[str] = []
        for raw in configured_order:
            domain = str(raw or "").strip().lower()
            if not domain:
                continue
            if domain not in WEB_FALLBACK_ALLOWLIST:
                logger.warning("Blocked non-allowlisted Tier-4 domain: %s", domain)
                continue
            if domain not in resolved:
                resolved.append(domain)
        return resolved
    return ["isbn.de"]


def _title_from_isbn_de_url(url: str, isbn: str) -> str | None:
    """Extract book title from an isbn.de redirect Location slug."""
    try:
        path = urlparse(url).path or ""
    except ValueError:
        return None
    parts = [p for p in path.split("/") if p]
    if not parts:
        return None
    slug = parts[-1]
    if slug == isbn or re.fullmatch(r"\d{10,13}X?", slug.upper()):
        if len(parts) >= 2 and parts[-2] != "buch":
            slug = parts[-2]
        else:
            return None
    slug = re.sub(rf"[-_]{re.escape(isbn)}$", "", slug)
    slug = re.sub(r"[-_]\d{10,13}[Xx]?$", "", slug)
    slug = unquote(slug)
    title = re.sub(r"[-_]+", " ", slug).strip()
    title = re.sub(r"\s+", " ", title)
    if not title or title.lower() == "buch" or title == isbn:
        return None
    return title


def _parse_bookinfo_fields(bookinfo_text: str | None) -> dict[str, Any]:
    """Extract deterministic Key: Value fields from cleaned bookinfo text."""
    if not bookinfo_text:
        return {}
    out: dict[str, Any] = {}
    lines = [ln.strip() for ln in bookinfo_text.splitlines() if ln.strip()]
    if lines and ":" not in lines[0] and len(lines[0]) <= 220:
        out["title"] = lines[0]

    for ln in lines:
        if ":" not in ln:
            continue
        label, val = ln.split(":", 1)
        key = label.strip().lower()
        val = val.strip()
        if not val:
            continue
        if key in ("author", "authors", "autor", "autoren"):
            authors = [a.strip() for a in re.split(r"[;,]", val) if a.strip()]
            if authors:
                out.setdefault("authors", authors)
        elif key in ("publisher", "verlag"):
            out.setdefault("publisher", val)
        elif key in ("edition", "auflage", "ausgabe"):
            out.setdefault("edition", val)
        elif key in ("published", "publication date", "year", "erscheinungsjahr", "jahr"):
            yr = _year(val)
            if yr:
                out.setdefault("year", yr)
        elif key in ("pages", "seiten", "seitenzahl"):
            m = re.search(r"(\d+)", val)
            if m:
                out.setdefault("pages", int(m.group(1)))
        elif key in ("language", "sprache"):
            out.setdefault("language", val)
        elif key in ("description", "summary", "beschreibung", "inhaltsangabe"):
            out.setdefault("summary", val)
    return out


class LiteratureLookupService:
    """ISBN -> metadata via OpenLibrary, Google Books, and DNB with configurable priority and field-level merge.

    Results are cached on disk (`<data_dir>/cache/isbn/<isbn13>.json`). Fetchers are injectable
    so tests run fully offline.
    """

    def __init__(
        self,
        *,
        fetch_json: JsonFetcher | None = None,
        fetch_text: TextFetcher | None = None,
        fetch_html: HtmlFetcher | None = None,
        fetch_bytes: BytesFetcher | None = None,
        cache_dir: Path | None = None,
        covers_dir: Path | None = None,
        google_books_api_key: str | None = None,
        preferred_provider: str | None = None,
        merge_fallback: bool = True,
        web_fallback: str | None = None,
        web_fallback_order: list[str] | None = None,
        llm_enricher: LlmEnricher | None = None,
    ) -> None:
        self._fetch_json = fetch_json or _http_json
        if fetch_text is not None:
            self._fetch_text = fetch_text
        elif fetch_json is not None:
            async def _offline_empty_text(
                _url: str, _params: dict[str, str], _headers: dict[str, str] | None = None
            ) -> str:
                return ""

            self._fetch_text = _offline_empty_text
        else:
            self._fetch_text = _http_text

        if fetch_html is not None:
            self._fetch_html = fetch_html
        elif fetch_text is not None or fetch_json is not None:
            async def _offline_empty_html(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
                return url, ""

            self._fetch_html = _offline_empty_html
        else:
            self._fetch_html = _http_html

        self._fetch_bytes = fetch_bytes or _http_bytes
        self._cache_dir = cache_dir
        self._covers_dir = covers_dir
        self._google_books_api_key = google_books_api_key
        self._preferred_provider = preferred_provider
        self._merge_fallback = merge_fallback
        self._web_fallback = web_fallback
        self._web_fallback_order = list(web_fallback_order) if web_fallback_order is not None else None
        self._llm_enricher = llm_enricher
        self._scraper = WebScraperService(
            allowed_hosts=ALLOWED_WEB_SCRAPER_HOSTS,
            fetch_html=self._fetch_html,
            fetch_bytes=self._fetch_bytes,
            user_agent=_DNB_USER_AGENT,
        )

    async def _call_fetcher(
        self,
        fetcher: Callable[..., Awaitable[Any]],
        url: str,
        params: dict[str, str],
        headers: dict[str, str] | None = None,
    ) -> Any:
        try:
            sig = inspect.signature(fetcher)
            params_spec = list(sig.parameters.values())
            accepts_headers = (
                "headers" in sig.parameters
                or len(params_spec) >= 3
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params_spec)
            )
        except (TypeError, ValueError):
            accepts_headers = False

        if accepts_headers:
            return await fetcher(url, params, headers or {})
        return await fetcher(url, params)

    async def _get_json(
        self,
        url: str,
        params: dict[str, str],
        headers: dict[str, str] | None = None,
    ) -> Any:
        return await self._call_fetcher(self._fetch_json, url, params, headers)

    async def _get_text(
        self,
        url: str,
        params: dict[str, str],
        headers: dict[str, str] | None = None,
    ) -> str:
        return str(await self._call_fetcher(self._fetch_text, url, params, headers))

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir or (get_settings().data_dir / "cache" / "isbn")

    @property
    def covers_dir(self) -> Path:
        return self._covers_dir or (get_settings().data_dir / "uploads" / "covers")

    async def lookup(
        self,
        raw_isbn: str,
        *,
        use_cache: bool = True,
        google_books_api_key: str | None = None,
        preferred_provider: str | None = None,
        merge_fallback: bool | None = None,
        web_fallback: str | None = None,
        web_fallback_order: list[str] | None = None,
        session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        isbn = normalize_isbn(raw_isbn)
        if isbn is None:
            return None
        cache_file = self.cache_dir / f"{isbn}.json"
        if use_cache and cache_file.exists():
            try:
                return {**json.loads(cache_file.read_text(encoding="utf-8")), "cached": True}
            except ValueError:
                pass

        api_key = (
            google_books_api_key
            if google_books_api_key is not None
            else (self._google_books_api_key if self._google_books_api_key is not None else get_settings().google_books_api_key)
        ) or ""
        pref = (preferred_provider if preferred_provider is not None else self._preferred_provider) or ""
        pref = pref.strip().lower()
        if pref not in ("openlibrary", "google_books", "dnb"):
            pref = "google_books" if api_key else "openlibrary"
        do_merge = self._merge_fallback if merge_fallback is None else bool(merge_fallback)
        eff_web_fb = (web_fallback if web_fallback is not None else self._web_fallback) or "auto"
        eff_web_fb = eff_web_fb.strip().lower()
        if eff_web_fb not in ("auto", "always", "disabled"):
            eff_web_fb = "auto"
        eff_web_order = web_fallback_order if web_fallback_order is not None else self._web_fallback_order

        provider_map: dict[str, tuple[str, Callable[[], Awaitable[dict[str, Any] | None]]]] = {
            "openlibrary": ("openlibrary", lambda: self._openlibrary(isbn)),
            "google_books": ("googlebooks", lambda: self._googlebooks(isbn, api_key=api_key)),
            "dnb": ("dnb", lambda: self._dnb(isbn)),
        }
        order_map = {
            "dnb": ("dnb", "openlibrary", "google_books"),
            "google_books": ("google_books", "openlibrary", "dnb"),
            "openlibrary": ("openlibrary", "google_books", "dnb"),
        }
        providers = [provider_map[key] for key in order_map[pref]]

        meta: dict[str, Any] | None = None
        fallback_cover_urls: list[str] = []

        if do_merge:
            raw_results = await asyncio.gather(
                *(fn() for _source, fn in providers),
                return_exceptions=True,
            )
            successful: list[tuple[str, dict[str, Any]]] = []
            for (source, _fn), res in zip(providers, raw_results):
                if isinstance(res, BaseException):
                    if isinstance(res, asyncio.CancelledError):
                        raise res
                    if isinstance(res, Exception):
                        if _is_rate_limit_error(res):
                            logger.warning("ISBN lookup via %s hit HTTP 429 quota limit; skipping", source)
                        elif isinstance(res, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
                            logger.warning("ISBN lookup via %s timed out; skipping", source)
                        else:
                            logger.info("ISBN lookup via %s failed: %s", source, res)
                    continue
                if isinstance(res, dict) and res:
                    successful.append((source, res))

            primary_entry = next(((src, cand) for src, cand in successful if cand.get("title")), None)
            if primary_entry is not None:
                primary_source, primary_data = primary_entry
                meta = dict(primary_data)
                meta["source"] = primary_source
                for sec_source, secondary in successful:
                    if sec_source == primary_source and secondary is primary_data:
                        continue
                    sec_cover = secondary.get("cover_url")
                    if sec_cover and sec_cover != meta.get("cover_url") and sec_cover not in fallback_cover_urls:
                        fallback_cover_urls.append(sec_cover)
                    for field in _MERGE_FIELDS:
                        sec_val = secondary.get(field)
                        if not sec_val:
                            continue
                        if field in ("categories", "subjects"):
                            existing = list(meta.get(field) or [])
                            merged_list = list(existing)
                            seen_lower = {str(x).strip().lower() for x in existing if x}
                            for item in (sec_val if isinstance(sec_val, (list, tuple)) else [sec_val]):
                                s_item = str(item).strip()
                                if s_item and s_item.lower() not in seen_lower:
                                    seen_lower.add(s_item.lower())
                                    merged_list.append(s_item)
                            meta[field] = merged_list
                        elif field == "cover_url":
                            cur_cover = meta.get("cover_url")
                            if (not cur_cover or str(cur_cover).endswith("?default=false")) and not str(sec_val).endswith("?default=false"):
                                if cur_cover and cur_cover not in fallback_cover_urls:
                                    fallback_cover_urls.append(cur_cover)
                                meta["cover_url"] = sec_val
                        elif not meta.get(field):
                            meta[field] = sec_val
        else:
            for source, fn in providers:
                try:
                    candidate = await fn()
                except Exception as exc:  # network/offline: fall through to next provider
                    if _is_rate_limit_error(exc):
                        logger.warning("ISBN lookup via %s hit HTTP 429 quota limit; falling back", source)
                    elif isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
                        logger.warning("ISBN lookup via %s timed out; falling back", source)
                    else:
                        logger.info("ISBN lookup via %s failed: %s", source, exc)
                    candidate = None
                if candidate and candidate.get("title"):
                    meta = dict(candidate)
                    meta["source"] = source
                    break

        cover_path: str | None = None
        if meta is not None:
            cover_path = await self.download_image(isbn, meta.get("cover_url"))
            if cover_path is None:
                for sec_cover in fallback_cover_urls:
                    if sec_cover != meta.get("cover_url"):
                        cover_path = await self.download_image(isbn, sec_cover)
                        if cover_path is not None:
                            meta["cover_url"] = sec_cover
                            break
                        if (meta.get("cover_url") or "").endswith("?default=false"):
                            meta["cover_url"] = sec_cover

        if self._should_run_tier4(meta, cover_path=cover_path, web_fallback=eff_web_fb):
            meta, tier4_cover_urls, raw_texts = await self._run_tier4_enrichment(
                isbn,
                meta=meta,
                configured_order=eff_web_order,
            )
            if meta is not None and cover_path is None:
                if meta.get("cover_url") and not str(meta.get("cover_url")).endswith("?default=false"):
                    cover_path = await self.download_image(isbn, meta.get("cover_url"))
                if cover_path is None:
                    for t4_cover in tier4_cover_urls:
                        cover_path = await self.download_image(isbn, t4_cover)
                        if cover_path is not None:
                            meta["cover_url"] = t4_cover
                            break
                        if not meta.get("cover_url") or str(meta.get("cover_url")).endswith("?default=false"):
                            meta["cover_url"] = t4_cover

            if meta is not None and raw_texts and any(not meta.get(f) for f in _TIER4_LLM_FIELDS):
                enriched = await self._llm_enrich_from_text(
                    isbn,
                    "\n\n---\n\n".join(raw_texts),
                    meta=meta,
                    session=session,
                )
                if enriched:
                    for field in ("title", *_MERGE_FIELDS):
                        if not meta.get(field) and enriched.get(field):
                            meta[field] = enriched[field]

        if meta is None:
            return None

        meta["isbn"] = isbn
        meta["cover_path"] = cover_path
        meta["cached"] = False
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not write ISBN cache: %s", exc)
        return meta

    async def _openlibrary(self, isbn: str) -> dict[str, Any] | None:
        result: dict[str, Any] | None = None
        try:
            data = await self._get_json(
                "https://openlibrary.org/api/books",
                {"bibkeys": f"ISBN:{isbn}", "format": "json", "jscmd": "data"},
            )
            book = (data or {}).get(f"ISBN:{isbn}")
            if book:
                cover = (book.get("cover") or {}).get("large") or (book.get("cover") or {}).get("medium")
                langs = [str(x.get("key", "")).rsplit("/", 1)[-1] for x in book.get("languages", []) if isinstance(x, dict)]
                result = {
                    "title": book.get("title"),
                    "authors": [a.get("name") for a in book.get("authors", []) if a.get("name")],
                    "publisher": ", ".join(p.get("name") for p in book.get("publishers", []) if p.get("name")) or None,
                    "year": _year(book.get("publish_date")),
                    "pages": book.get("number_of_pages"),
                    "language": langs[0] if langs else None,
                    "cover_url": cover or f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false",
                    "summary": _extract_ol_text(book.get("description")),
                    "subjects": [
                        str(s.get("name")).strip()
                        for s in (book.get("subjects") or [])
                        if isinstance(s, dict) and s.get("name")
                    ],
                }
        except Exception as exc:
            logger.info("OpenLibrary /api/books failed for %s: %s", isbn, exc)

        # Step 2: Edition -> /works/<id>.json when base lookup is missing or lacks summary
        if result is None or not result.get("summary"):
            try:
                edition = await self._get_json(f"https://openlibrary.org/isbn/{isbn}.json", {})
            except Exception:
                edition = None

            if isinstance(edition, dict) and (edition.get("title") or edition.get("works") or edition.get("description")):
                if result is None and edition.get("title"):
                    pubs = [str(p) for p in (edition.get("publishers") or []) if p]
                    result = {
                        "title": edition.get("title"),
                        "authors": [],
                        "publisher": ", ".join(pubs) or None,
                        "year": _year(edition.get("publish_date")),
                        "pages": edition.get("number_of_pages"),
                        "language": None,
                        "cover_url": f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false",
                        "summary": _extract_ol_text(edition.get("description")),
                    }
                elif result is not None and not result.get("summary"):
                    ed_desc = _extract_ol_text(edition.get("description"))
                    if ed_desc:
                        result["summary"] = ed_desc

                if result is not None and not result.get("summary"):
                    works = edition.get("works") or []
                    work_key = works[0].get("key") if works and isinstance(works[0], dict) else None
                    if isinstance(work_key, str) and work_key.startswith("/"):
                        try:
                            work = await self._get_json(f"https://openlibrary.org{work_key}.json", {})
                        except Exception:
                            work = None
                        if isinstance(work, dict):
                            w_desc = _extract_ol_text(work.get("description"))
                            if w_desc:
                                result["summary"] = w_desc
                            subjects = [str(s) for s in (work.get("subjects") or []) if s]
                            if subjects:
                                existing_subj = list(result.get("subjects") or [])
                                result["subjects"] = list(dict.fromkeys([*existing_subj, *subjects]))

        return result if (result and result.get("title")) else None

    async def _googlebooks(self, isbn: str, *, api_key: str = "") -> dict[str, Any] | None:
        headers = {"X-Goog-Api-Key": api_key} if api_key else None
        try:
            data = await self._get_json(
                "https://www.googleapis.com/books/v1/volumes",
                {"q": f"isbn:{isbn}"},
                headers=headers,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                logger.warning("Google Books API quota exceeded (HTTP 429 / RESOURCE_EXHAUSTED); falling back")
                return None
            raise

        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            err = data["error"]
            if err.get("code") == 429 or err.get("status") == "RESOURCE_EXHAUSTED":
                logger.warning("Google Books API returned RESOURCE_EXHAUSTED (429); falling back")
                return None

        items = (data or {}).get("items") or []
        if not items:
            return None

        item0 = items[0] or {}
        vi = item0.get("volumeInfo") or {}
        si = item0.get("searchInfo") or {}
        self_link = item0.get("selfLink")

        title = vi.get("title")
        authors = list(vi.get("authors") or [])
        publisher = vi.get("publisher")
        year = _year(vi.get("publishedDate"))
        pages = vi.get("pageCount")
        language = vi.get("language")
        categories = list(vi.get("categories") or [])
        industry_identifiers = list(vi.get("industryIdentifiers") or [])
        image_links = vi.get("imageLinks") or {}
        cover = image_links.get("thumbnail") or image_links.get("smallThumbnail")
        short_description = _clean_html(si.get("textSnippet"))
        summary = _clean_html(vi.get("description"))

        # Step 2: Fetch full volume details via selfLink when description or publisher is missing
        if self_link and (not summary or not publisher):
            try:
                detail = await self._get_json(str(self_link), {}, headers=headers)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429:
                    logger.warning("Google Books selfLink hit HTTP 429 quota limit; keeping Step 1 metadata")
                else:
                    logger.info("Google Books selfLink failed (%s); keeping Step 1 metadata", exc)
                detail = None
            except Exception as exc:
                logger.info("Google Books selfLink failed (%s); keeping Step 1 metadata", exc)
                detail = None

            if isinstance(detail, dict):
                d_vi = detail.get("volumeInfo") or {}
                if not title and d_vi.get("title"):
                    title = d_vi.get("title")
                if not authors and d_vi.get("authors"):
                    authors = list(d_vi.get("authors") or [])
                if not publisher and d_vi.get("publisher"):
                    publisher = d_vi.get("publisher")
                if not year and d_vi.get("publishedDate"):
                    year = _year(d_vi.get("publishedDate"))
                if not pages and d_vi.get("pageCount"):
                    pages = d_vi.get("pageCount")
                if not language and d_vi.get("language"):
                    language = d_vi.get("language")
                if not categories and d_vi.get("categories"):
                    categories = list(d_vi.get("categories") or [])
                if not cover:
                    d_imgs = d_vi.get("imageLinks") or {}
                    cover = d_imgs.get("thumbnail") or d_imgs.get("smallThumbnail")
                d_summary = _clean_html(d_vi.get("description"))
                if d_summary:
                    summary = d_summary

        return {
            "title": title,
            "authors": authors,
            "publisher": publisher,
            "year": year,
            "pages": pages,
            "language": language,
            "cover_url": cover.replace("http://", "https://") if cover else None,
            "short_description": short_description,
            "summary": summary,
            "categories": categories,
            "industry_identifiers": industry_identifiers,
        }

    async def _dnb(self, isbn: str) -> dict[str, Any] | None:
        """Query the German National Library (DNB) SRU API (MARC21-xml)."""
        try:
            xml_text = await self._get_text(
                _DNB_SRU_URL,
                {
                    "version": "1.1",
                    "operation": "searchRetrieve",
                    "query": f"isbn={isbn}",
                    "recordSchema": "MARC21-xml",
                },
                headers={"User-Agent": _DNB_USER_AGENT},
            )
        except Exception as exc:
            logger.info("DNB SRU lookup failed for %s: %s", isbn, exc)
            return None

        if not xml_text or not xml_text.strip():
            return None
        return _parse_dnb_marc21_xml(xml_text)

    @staticmethod
    def _should_run_tier4(
        meta: dict[str, Any] | None,
        *,
        cover_path: str | None,
        web_fallback: str,
    ) -> bool:
        if web_fallback == "disabled":
            return False
        if web_fallback == "always" or meta is None:
            return True
        if cover_path is None and (not meta.get("cover_url") or str(meta.get("cover_url")).endswith("?default=false")):
            return True
        if not meta.get("summary") and not meta.get("short_description"):
            return True
        return not meta.get("publisher")

    async def fetch_allowlisted_html(self, url: str) -> tuple[str, str]:
        """Fetch HTML only from allowlisted Tier-4 domains and verify redirect targets."""
        return await self._scraper.fetch_html(url)

    async def _run_tier4_enrichment(
        self,
        isbn: str,
        *,
        meta: dict[str, Any] | None,
        configured_order: list[str] | None,
    ) -> tuple[dict[str, Any] | None, list[str], list[str]]:
        lang = (meta or {}).get("language")
        order = _resolve_web_fallback_order(isbn, lang=lang, configured_order=configured_order)
        scraper_map: dict[str, Callable[[str], Awaitable[dict[str, Any] | None]]] = {
            "isbn.de": self._scrape_isbn_de,
        }
        cover_urls: list[str] = []
        raw_texts: list[str] = []

        for provider in order:
            if meta is not None and not any(not meta.get(f) for f in _TIER4_KEY_FIELDS) and meta.get("cover_url") and not str(meta.get("cover_url")).endswith("?default=false"):
                break
            fn = scraper_map.get(provider)
            if fn is None:
                continue
            try:
                scraped = await fn(isbn)
            except WebScraperAllowlistError as exc:
                logger.warning("%s", exc)
                scraped = None
            except Exception as exc:
                logger.info("Tier-4 scrape via %s failed for %s: %s", provider, isbn, exc)
                scraped = None
            if not scraped:
                continue

            raw_txt = scraped.pop("_raw_text", None)
            if raw_txt:
                raw_texts.append(raw_txt)
            scraped_cover = scraped.get("cover_url")
            if scraped_cover and scraped_cover not in cover_urls:
                cover_urls.append(scraped_cover)

            if meta is None:
                if scraped.get("title"):
                    meta = {k: v for k, v in scraped.items()}
                    meta["source"] = provider
            else:
                if not meta.get("title") and scraped.get("title"):
                    meta["title"] = scraped["title"]
                for field in _MERGE_FIELDS:
                    val = scraped.get(field)
                    if not val:
                        continue
                    if field == "cover_url":
                        if not meta.get("cover_url") or str(meta.get("cover_url")).endswith("?default=false"):
                            meta["cover_url"] = val
                    elif not meta.get(field):
                        meta[field] = val

        return meta, cover_urls, raw_texts

    async def _scrape_isbn_de(self, isbn: str) -> dict[str, Any] | None:
        url = f"https://www.isbn.de/buch/{isbn}"
        final_url, html_text = await self.fetch_allowlisted_html(url)
        if not html_text.strip() and final_url == url:
            return None

        doc = ScrapedDocument.from_html(final_url, html_text)
        itemprop = doc.itemprop_all()

        slug_url = final_url if final_url != url else (doc.meta("og:url") or doc.canonical_url() or final_url)
        title = _title_from_isbn_de_url(slug_url, isbn)
        isbn_cover_img = doc.select_one("img#ISBNcover")
        itemprop_img = doc.select_one("img[itemprop='image']")
        h1_tag = doc.select_one("h1")

        if not title:
            title = (
                (re.sub(r"\s+", " ", h1_tag.get_text(" ", strip=True)).strip() if h1_tag else None)
                or itemprop.get("name")
                or doc.meta("og:title")
                or ((str(isbn_cover_img.get("alt") or "")).strip() if isbn_cover_img else "")
                or None
            )

        raw_cover: str | None = None
        if isbn_cover_img:
            raw_cover = (
                str(isbn_cover_img.get("data-big") or isbn_cover_img.get("src") or "").strip() or None
            )
        if not raw_cover and itemprop_img:
            raw_cover = str(itemprop_img.get("src") or "").strip() or None
        if not raw_cover:
            raw_cover = (itemprop.get("image") or doc.meta("og:image") or "").strip() or None
        cover_url = urljoin(final_url, raw_cover) if raw_cover else None

        body_text = doc.clean_text()
        kv = _parse_bookinfo_fields(body_text)
        desc = _clean_html(doc.meta("og:description", "description") or kv.get("summary"))
        author_raw = itemprop.get("author")
        authors = [a.strip() for a in re.split(r"[;,]", author_raw) if a.strip()] if author_raw else kv.get("authors", [])
        pages_val = kv.get("pages")
        if pages_val is None and itemprop.get("numberofpages"):
            m = re.search(r"(\d+)", itemprop["numberofpages"])
            if m:
                pages_val = int(m.group(1))

        return {
            "title": title,
            "authors": authors,
            "publisher": itemprop.get("publisher") or kv.get("publisher"),
            "year": _year(itemprop.get("datepublished")) or kv.get("year"),
            "edition": itemprop.get("bookedition") or kv.get("edition"),
            "pages": pages_val,
            "language": itemprop.get("inlanguage") or kv.get("language"),
            "cover_url": cover_url,
            "short_description": desc,
            "summary": desc,
            "_raw_text": body_text[:6000] if body_text else None,
        }

    async def _llm_enrich_from_text(
        self,
        isbn: str,
        raw_text: str,
        *,
        meta: dict[str, Any],
        session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        if self._llm_enricher is not None:
            try:
                res = await self._llm_enricher(isbn, raw_text, meta)
            except Exception as exc:
                logger.info("Tier-4 custom LLM enricher failed for %s: %s", isbn, exc)
                return None
            if isinstance(res, BookEnrichment):
                return res.model_dump()
            if isinstance(res, dict):
                return BookEnrichment.model_validate(res).model_dump()
            return None

        if session is None:
            return None

        try:
            from app.services.llm_service import LLMService
            from app.services.settings_service import SettingsService

            llm_cfg = await SettingsService.get_effective_llm_config(session)
            if llm_cfg.provider == "disabled":
                return None

            schema = BookEnrichment.model_json_schema()
            gemini_schema = {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "authors": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "publisher": {"type": "STRING"},
                    "year": {"type": "STRING"},
                    "edition": {"type": "STRING"},
                    "pages": {"type": "INTEGER"},
                    "language": {"type": "STRING"},
                    "short_description": {"type": "STRING"},
                    "summary": {"type": "STRING"},
                },
            }
            raw_json = await LLMService.call_structured_json(
                session,
                system_prompt=(
                    "Extract bibliographic metadata for the given ISBN from the cleaned book page text. "
                    "Only return facts explicitly present in the text; leave unknown fields null."
                ),
                user_text=f"ISBN: {isbn}\nKnown title: {meta.get('title') or ''}\n\nPage text:\n{raw_text[:6000]}",
                openai_schema=schema,
                gemini_schema=gemini_schema,
                schema_name="BookEnrichment",
            )
            return BookEnrichment.model_validate(raw_json).model_dump()
        except Exception as exc:
            logger.info("Tier-4 LLM enrichment skipped/failed for %s: %s", isbn, exc)
            return None

    async def download_image(self, isbn: str, url: str | None) -> str | None:
        if not url:
            return None
        try:
            blob = await self._fetch_bytes(url)
            if not blob:
                return None
            self.covers_dir.mkdir(parents=True, exist_ok=True)
            (self.covers_dir / f"{isbn}.jpg").write_bytes(blob)
            return f"covers/{isbn}.jpg"
        except Exception as exc:
            logger.info("Cover download failed: %s", exc)
            return None

    async def _cache_cover(self, isbn: str, url: str | None) -> str | None:
        return await self.download_image(isbn, url)

    @staticmethod
    def resolve_category(
        categories: list[Any],
        meta: dict[str, Any] | None,
    ) -> Any | None:
        """Map Google Books categories, OpenLibrary subjects, and DNB GND headings onto `plugin_type='literature'`, preferring the deepest match."""
        from app.services.category_resolver_service import CategoryResolverService

        lit_cats = [
            c
            for c in categories
            if getattr(c, "id", None) is not None
            and (getattr(c, "plugin_type", None) or "").strip().lower() == "literature"
        ]
        if not lit_cats:
            return None

        by_id = {c.id: c for c in lit_cats if c.id is not None}
        root_cat = next((c for c in lit_cats if (c.slug or "").strip().lower() == "literature"), None)

        raw_values: list[str] = []
        if meta:
            for key in ("categories", "subjects"):
                val = meta.get(key)
                if isinstance(val, (list, tuple)):
                    raw_values.extend(str(x).strip() for x in val if x and str(x).strip())
                elif isinstance(val, str) and val.strip():
                    raw_values.append(val.strip())

        if not raw_values:
            return root_cat

        candidate_paths: list[list[str]] = []
        seen_paths: set[tuple[str, ...]] = set()
        for raw in raw_values:
            parts = [p.strip() for p in re.split(r"[/>,;]|--", raw) if p.strip()]
            if len(parts) > 1:
                t_parts = tuple(parts)
                if t_parts not in seen_paths:
                    seen_paths.add(t_parts)
                    candidate_paths.append(parts)
            for seg in parts or [raw]:
                t_seg = (seg,)
                if t_seg not in seen_paths:
                    seen_paths.add(t_seg)
                    candidate_paths.append([seg])

        def _depth(cat: Any) -> int:
            return len(CategoryResolverService.build_localized_chain(cat, by_id, locale="en"))

        def _ancestor_ids(cat: Any) -> set[int]:
            ids: set[int] = set()
            curr = cat
            while curr is not None and getattr(curr, "id", None) is not None and curr.id not in ids:
                ids.add(curr.id)
                pid = getattr(curr, "parent_id", None)
                curr = by_id.get(pid) if pid else None
            return ids

        best_cat: Any | None = None
        best_score: tuple[int, int, int, int] = (-1, -1, -1, -1)
        matched_cat_ids: set[int] = set()
        candidates_found: list[tuple[Any, str]] = []

        for path in candidate_paths:
            leaf = path[-1]
            res = CategoryResolverService.resolve_llm_category(
                lit_cats,
                category_path=path,
                suggested_category_en=leaf,
                suggested_category_de=leaf,
                plugin_type="literature",
            )
            matched = res.matched_category
            if res.is_new_category or matched is None:
                continue
            if (matched.plugin_type or "").strip().lower() != "literature":
                continue
            if matched.id is not None:
                matched_cat_ids.add(matched.id)
            candidates_found.append((matched, leaf))

        for matched, leaf in candidates_found:
            slug_low = (matched.slug or "").strip().lower()
            depth = _depth(matched)
            # Prefer specific topical categories over generic non_fiction / root at equal depth
            topical_rank = 0 if slug_low in ("literature", "literature.non_fiction") else 1
            chain_hits = len(_ancestor_ids(matched) & matched_cat_ids)
            prim_vars = (
                CategoryResolverService.expand_norm_variants(matched.name_en)
                | CategoryResolverService.expand_norm_variants(matched.name_de)
            )
            leaf_vars = CategoryResolverService.expand_norm_variants(leaf)
            primary_rank = 1 if (prim_vars & leaf_vars) else 0
            score = (depth, topical_rank, chain_hits, primary_rank)
            if score > best_score:
                best_score = score
                best_cat = matched

        return best_cat or root_cat

    @staticmethod
    def normalize_tags(raw: Any) -> list[str]:
        return normalize_literature_tags(raw)

    @staticmethod
    def to_item_attributes(meta: dict[str, Any]) -> dict[str, Any]:
        raw_tags: list[str] = []
        for key in ("tags", "categories", "subjects"):
            val = meta.get(key)
            if isinstance(val, (list, tuple, set)):
                raw_tags.extend(str(x) for x in val if x is not None)
            elif isinstance(val, str) and val.strip():
                raw_tags.extend(val.split(","))
        return {
            "isbn": meta.get("isbn"),
            "author": ", ".join(meta.get("authors") or []) or None,
            "publisher": meta.get("publisher"),
            "year": meta.get("year"),
            "edition": meta.get("edition"),
            "pages": meta.get("pages"),
            "language": meta.get("language"),
            "cover_url": meta.get("cover_url"),
            "short_description": meta.get("short_description"),
            "summary": meta.get("summary"),
            "toc_url": meta.get("toc_url"),
            "tags": normalize_literature_tags(raw_tags),
        }


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _marc_subfields(record: ET.Element, target_tag: str) -> list[list[tuple[str, str]]]:
    """Return lists of (code, text) pairs for all MARC21 datafields matching `target_tag`."""
    results: list[list[tuple[str, str]]] = []
    for elem in record.iter():
        if _local_name(elem.tag) == "datafield" and elem.attrib.get("tag") == target_tag:
            subs: list[tuple[str, str]] = []
            for child in elem:
                if _local_name(child.tag) == "subfield":
                    code = child.attrib.get("code", "")
                    val = (child.text or "").strip()
                    if code and val:
                        subs.append((code, val))
            if subs:
                results.append(subs)
    return results


def _first_subfield(datafields: list[list[tuple[str, str]]], code: str) -> str | None:
    for subs in datafields:
        for c, val in subs:
            if c == code and val:
                return val
    return None


def _parse_dnb_marc21_xml(xml_text: str) -> dict[str, Any] | None:
    """Parse a DNB SRU MARC21-xml response into normalized book metadata."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.warning("DNB SRU XML parse error: %s", exc)
        return None

    for elem in root.iter():
        if _local_name(elem.tag) == "numberOfRecords":
            raw_count = (elem.text or "").strip()
            if raw_count == "0":
                return None
            break

    marc_record: ET.Element | None = None
    for elem in root.iter():
        if _local_name(elem.tag) == "record":
            if any(_local_name(child.tag) == "datafield" for child in elem):
                marc_record = elem
                break
    if marc_record is None:
        return None

    # Title & subtitle: 245$a (+ 245$b)
    f245 = _marc_subfields(marc_record, "245")
    raw_a = (_first_subfield(f245, "a") or "").rstrip(" /:").strip()
    raw_b = (_first_subfield(f245, "b") or "").rstrip(" /").strip()
    title = f"{raw_a}: {raw_b}" if (raw_a and raw_b) else (raw_a or raw_b or None)
    if not title:
        return None

    # Authors: 100$a and 700$a (deduplicated, preserving order)
    authors: list[str] = []
    for tag in ("100", "700"):
        for subs in _marc_subfields(marc_record, tag):
            for c, val in subs:
                if c == "a":
                    cleaned = val.strip(" ,;/")
                    if cleaned and cleaned not in authors:
                        authors.append(cleaned)

    # Publisher & year: 264$b/$c with fallback to 260$b/$c
    f264 = _marc_subfields(marc_record, "264")
    f260 = _marc_subfields(marc_record, "260")
    raw_pub = _first_subfield(f264, "b") or _first_subfield(f260, "b")
    publisher = raw_pub.strip(" ,;:/") if raw_pub else None

    raw_year = _first_subfield(f264, "c") or _first_subfield(f260, "c") or ""
    year_match = re.search(r"(\d{4})", raw_year)
    year = year_match.group(1) if year_match else None

    # Pages: first integer in 300$a
    f300 = _marc_subfields(marc_record, "300")
    raw_pages = _first_subfield(f300, "a") or ""
    pages_match = re.search(r"(\d+)", raw_pages)
    pages = int(pages_match.group(1)) if pages_match else None

    # Summary: 520$a
    summary_parts: list[str] = []
    for subs in _marc_subfields(marc_record, "520"):
        for c, val in subs:
            if c == "a":
                cleaned_520 = _clean_html(val)
                if cleaned_520:
                    summary_parts.append(cleaned_520)
    summary = "\n\n".join(summary_parts) or None
    short_description = summary

    # Language: 041$a
    f041 = _marc_subfields(marc_record, "041")
    language = _first_subfield(f041, "a")

    # GND / Subject headings: 650$a, 653$a, 655$a
    subjects: list[str] = []
    for tag in ("650", "653", "655"):
        for subs in _marc_subfields(marc_record, tag):
            for c, val in subs:
                if c == "a":
                    cleaned_subj = val.strip(" ,;/")
                    if cleaned_subj and cleaned_subj not in subjects:
                        subjects.append(cleaned_subj)

    # Table of Contents URL: 856$u (d-nb.info/.../04 or Inhaltsverzeichnis in 856$3 / 856$z)
    toc_url: str | None = None
    for subs in _marc_subfields(marc_record, "856"):
        urls = [val for c, val in subs if c == "u" and val.startswith(("http://", "https://"))]
        if not urls:
            continue
        desc = " ".join(val for c, val in subs if c in ("3", "z")).lower()
        for u in urls:
            if ("d-nb.info/" in u and "/04" in u) or "inhaltsverzeichnis" in desc or "table of contents" in desc:
                toc_url = u
                break
        if toc_url:
            break

    return {
        "title": title,
        "authors": authors,
        "publisher": publisher,
        "year": year,
        "pages": pages,
        "language": language,
        "cover_url": None,
        "short_description": short_description,
        "summary": summary,
        "subjects": subjects,
        "toc_url": toc_url,
    }


# --------------------------------------------------------------------------- Lending
from app.services.lending_service import LendingError, LendingService


class LiteratureLendingService(LendingService):
    """Backwards-compatible alias for literature lending."""


# --------------------------------------------------------------------------- LookupProvider
class IsbnLookupProvider:
    """Plugin LookupProvider for ISBN -> book metadata + cover (OpenLibrary, Google Books, DNB, web fallback)."""

    name: str = "isbn"
    domains: tuple[str, ...] = ("literature",)
    description: str = "ISBN lookup via OpenLibrary, Google Books, DNB, and local cache."

    def __init__(self, service: Any | None = None) -> None:
        self._service = service

    def _get_service(self) -> LiteratureLookupService:
        if self._service is not None:
            return self._service
        self._service = LiteratureLookupService()
        return self._service

    async def lookup(
        self,
        session: AsyncSession,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> Any:
        from app.services.inventory_service import InventoryService
        from app.services.lookup_service import LookupResult
        from app.services.settings_service import SettingsService

        raw_query = (query or "").strip()
        norm = normalize_isbn(raw_query)
        if norm is None:
            return LookupResult(
                found=False,
                provider=self.name,
                query=raw_query,
                error="Invalid ISBN",
            )

        opts = options or {}
        ps = opts.get("plugin_settings") if isinstance(opts.get("plugin_settings"), dict) else {}
        lit_cfg = await SettingsService.get_effective_literature_config(session)
        preferred_provider = str(ps.get("preferred_provider") or lit_cfg.preferred_provider).strip().lower()
        if preferred_provider not in ("openlibrary", "google_books", "dnb"):
            preferred_provider = lit_cfg.preferred_provider
        merge_fallback = (
            bool(ps["merge_fallback"]) if "merge_fallback" in ps and ps["merge_fallback"] is not None else lit_cfg.merge_fallback
        )
        web_fallback = str(ps.get("web_fallback") or lit_cfg.web_fallback).strip().lower()
        if web_fallback not in ("auto", "always", "disabled"):
            web_fallback = lit_cfg.web_fallback
        raw_order = ps.get("web_fallback_order")
        web_fallback_order = (
            SettingsService._normalize_web_fallback_order(raw_order)
            if raw_order not in (None, "")
            else lit_cfg.web_fallback_order
        )
        google_books_api_key = str(ps.get("google_books_api_key") or "").strip() or lit_cfg.google_books_api_key

        refresh = bool(opts.get("refresh", False))
        svc = self._get_service()
        meta = await svc.lookup(
            norm,
            use_cache=not refresh,
            google_books_api_key=google_books_api_key,
            preferred_provider=preferred_provider,
            merge_fallback=merge_fallback,
            web_fallback=web_fallback,
            web_fallback_order=web_fallback_order,
            session=session,
        )
        if not meta:
            return LookupResult(
                found=False,
                provider=self.name,
                query=norm,
                error="ISBN not found",
            )

        lit_categories = await InventoryService.list_categories(session, plugin_type="literature")
        suggested_cat = LiteratureLookupService.resolve_category(lit_categories, meta)
        attrs = LiteratureLookupService.to_item_attributes(meta)
        title = str(meta.get("title") or norm).strip()
        summary = str(meta.get("summary") or meta.get("subtitle") or "").strip()
        cover_path = str(meta.get("cover_path") or "").strip() or None
        cover_url = str(meta.get("cover_url") or "").strip() or None

        return LookupResult(
            found=True,
            provider=self.name,
            query=norm,
            name=title,
            description=summary,
            category_slug=suggested_cat.slug if suggested_cat is not None else "literature",
            category_path=[suggested_cat.name] if suggested_cat is not None else ["Literature"],
            suggested_unit="pcs",
            detected_quantity=1.0,
            attributes=attrs,
            image_url=cover_url,
            local_image_path=cover_path,
            source_url=str(meta.get("info_url") or "").strip() or None,
            confidence=1.0,
            raw=dict(meta),
        )


def get_provider() -> IsbnLookupProvider:
    return IsbnLookupProvider()

