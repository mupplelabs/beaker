from __future__ import annotations

import html
from html.parser import HTMLParser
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

WEB_FALLBACK_ALLOWLIST = frozenset({"isbn.de", "isbnsearch.org"})
ALLOWED_WEB_SCRAPER_HOSTS = frozenset({"isbn.de", "www.isbn.de", "isbnsearch.org", "www.isbnsearch.org"})
_TIER4_KEY_FIELDS = ("short_description", "summary", "publisher", "edition")
_TIER4_LLM_FIELDS = ("short_description", "summary", "publisher", "year", "edition")


class WebScraperAllowlistError(ValueError):
    """Raised when Tier-4 web scraping attempts to access a non-allowlisted domain."""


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
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in ALLOWED_WEB_SCRAPER_HOSTS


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
    if _is_german_book(isbn, lang):
        return ["isbn.de", "isbnsearch.org"]
    return ["isbnsearch.org", "isbn.de"]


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


class _BookPageHTMLParser(HTMLParser):
    """Lightweight deterministic HTML parser for isbn.de and isbnsearch.org."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})
    _BLOCK_TAGS = frozenset({"p", "div", "li", "br", "h1", "h2", "h3", "h4", "tr", "dd", "dt"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[tuple[str, str, set[str]]] = []
        self._skip_depth = 0
        self.meta: dict[str, str] = {}
        self.itemprop_meta: dict[str, str] = {}
        self.canonical_url: str | None = None
        self.isbn_cover_img: dict[str, str] | None = None
        self.itemprop_img: dict[str, str] | None = None
        self.book_image_img: dict[str, str] | None = None
        self.h1_texts: list[str] = []
        self.bookinfo_parts: list[str] = []
        self.body_parts: list[str] = []
        self._in_h1 = False
        self._h1_buf: list[str] = []
        self._itemprop_text_stack: list[tuple[int, str, list[str]]] = []

    def _in_book_image(self) -> bool:
        in_book = any(t == "div" and i == "book" for t, i, _ in self._stack)
        return in_book and any(t == "div" and "image" in c for t, _, c in self._stack)

    def _in_book_info(self) -> bool:
        in_book = any(t == "div" and i == "book" for t, i, _ in self._stack)
        return in_book and any(t == "div" and "bookinfo" in c for t, _, c in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        elem_id = attr_map.get("id", "")
        classes = {c for c in attr_map.get("class", "").split() if c}

        if tag_l in self._SKIP_TAGS:
            self._skip_depth += 1

        if tag_l == "meta":
            content = attr_map.get("content", "").strip()
            if content:
                for key_attr in ("property", "name", "itemprop"):
                    key_val = attr_map.get(key_attr, "").strip().lower()
                    if key_val:
                        if key_attr == "itemprop":
                            self.itemprop_meta.setdefault(key_val, content)
                        else:
                            self.meta.setdefault(key_val, content)

        if tag_l == "link" and "canonical" in attr_map.get("rel", "").lower():
            href = attr_map.get("href", "").strip()
            if href and not self.canonical_url:
                self.canonical_url = href

        if tag_l == "img":
            if elem_id == "ISBNcover" and self.isbn_cover_img is None:
                self.isbn_cover_img = attr_map
            if attr_map.get("itemprop", "").lower() == "image" and self.itemprop_img is None:
                self.itemprop_img = attr_map
            if self._in_book_image() and self.book_image_img is None:
                self.book_image_img = attr_map

        if tag_l == "h1":
            self._in_h1 = True
            self._h1_buf = []

        if tag_l not in ("br", "img", "meta", "link", "hr", "input"):
            self._stack.append((tag_l, elem_id, classes))
            ip = attr_map.get("itemprop", "").strip().lower()
            if ip and tag_l not in ("meta", "img"):
                self._itemprop_text_stack.append((len(self._stack), ip, []))

        if tag_l in self._BLOCK_TAGS and self._skip_depth == 0:
            if self._in_book_info():
                self.bookinfo_parts.append("\n")
            self.body_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "h1" and self._in_h1:
            txt = re.sub(r"\s+", " ", "".join(self._h1_buf)).strip()
            if txt:
                self.h1_texts.append(txt)
            self._in_h1 = False
            self._h1_buf = []

        if tag_l in self._BLOCK_TAGS and self._skip_depth == 0:
            if self._in_book_info():
                self.bookinfo_parts.append("\n")
            self.body_parts.append("\n")

        if self._itemprop_text_stack and self._stack:
            if self._itemprop_text_stack[-1][0] == len(self._stack) and self._stack[-1][0] == tag_l:
                _, ip, buf = self._itemprop_text_stack.pop()
                val = re.sub(r"\s+", " ", "".join(buf)).strip()
                if val:
                    self.itemprop_meta.setdefault(ip, val)

        if self._stack:
            for idx in range(len(self._stack) - 1, -1, -1):
                if self._stack[idx][0] == tag_l:
                    del self._stack[idx:]
                    break

        if tag_l in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_h1:
            self._h1_buf.append(data)
        for _, _, buf in self._itemprop_text_stack:
            buf.append(data)
        if self._in_book_info():
            self.bookinfo_parts.append(data)
        self.body_parts.append(data)

    def cleaned_bookinfo(self) -> str | None:
        return _normalize_multiline("".join(self.bookinfo_parts))

    def cleaned_body(self) -> str | None:
        return _normalize_multiline("".join(self.body_parts))


def _normalize_multiline(raw: str) -> str | None:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned.strip() or None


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
        primary_idx: int | None = None
        for idx, (source, fn) in enumerate(providers):
            try:
                candidate = await fn()
            except Exception as exc:  # network/offline: fall through to next provider
                if _is_rate_limit_error(exc):
                    logger.warning("ISBN lookup via %s hit HTTP 429 quota limit; falling back", source)
                else:
                    logger.info("ISBN lookup via %s failed: %s", source, exc)
                candidate = None
            if candidate and candidate.get("title"):
                meta = candidate
                meta["source"] = source
                primary_idx = idx
                break

        fallback_cover_urls: list[str] = []
        if meta is not None and do_merge and primary_idx is not None:
            for sec_source, sec_fn in providers[primary_idx + 1 :]:
                if not any(not meta.get(f) for f in _MERGE_FIELDS):
                    break
                try:
                    secondary = await sec_fn()
                except Exception as exc:
                    if _is_rate_limit_error(exc):
                        logger.warning("Secondary ISBN lookup via %s hit HTTP 429 quota limit", sec_source)
                    else:
                        logger.info("Secondary ISBN lookup via %s failed: %s", sec_source, exc)
                    secondary = None
                if secondary:
                    sec_cover = secondary.get("cover_url")
                    if sec_cover and sec_cover not in fallback_cover_urls:
                        fallback_cover_urls.append(sec_cover)
                    for field in _MERGE_FIELDS:
                        if not meta.get(field) and secondary.get(field):
                            meta[field] = secondary[field]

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
                                result["subjects"] = subjects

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
        return any(not meta.get(f) for f in ("publisher", "edition"))

    async def fetch_allowlisted_html(self, url: str) -> tuple[str, str]:
        """Fetch HTML only from allowlisted Tier-4 domains and verify redirect targets."""
        if not is_allowed_web_url(url):
            raise WebScraperAllowlistError(f"Blocked non-allowlisted Tier-4 URL: {url}")
        raw = await self._fetch_html(url, {"User-Agent": _DNB_USER_AGENT})
        if isinstance(raw, tuple):
            final_url, html_text = str(raw[0] or url), str(raw[1] or "")
        else:
            final_url, html_text = url, str(raw or "")
        if not is_allowed_web_url(final_url):
            raise WebScraperAllowlistError(f"Blocked non-allowlisted Tier-4 redirect target: {final_url}")
        return final_url, html_text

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
            "isbnsearch.org": self._scrape_isbnsearch_org,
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

        parser = _BookPageHTMLParser()
        if html_text.strip():
            parser.feed(html_text)
            parser.close()

        slug_url = final_url if final_url != url else (parser.meta.get("og:url") or parser.canonical_url or final_url)
        title = _title_from_isbn_de_url(slug_url, isbn)
        if not title:
            title = (
                (parser.h1_texts[0] if parser.h1_texts else None)
                or parser.itemprop_meta.get("name")
                or parser.meta.get("og:title")
                or ((parser.isbn_cover_img or {}).get("alt") or "").strip()
                or None
            )

        raw_cover: str | None = None
        if parser.isbn_cover_img:
            raw_cover = (parser.isbn_cover_img.get("data-big") or parser.isbn_cover_img.get("src") or "").strip() or None
        if not raw_cover and parser.itemprop_img:
            raw_cover = (parser.itemprop_img.get("src") or "").strip() or None
        if not raw_cover:
            raw_cover = (parser.itemprop_meta.get("image") or parser.meta.get("og:image") or "").strip() or None
        cover_url = urljoin(final_url, raw_cover) if raw_cover else None

        body_text = parser.cleaned_body()
        kv = _parse_bookinfo_fields(body_text)
        desc = _clean_html(parser.meta.get("og:description") or parser.meta.get("description") or kv.get("summary"))
        author_raw = parser.itemprop_meta.get("author")
        authors = [a.strip() for a in re.split(r"[;,]", author_raw) if a.strip()] if author_raw else kv.get("authors", [])
        pages_val = kv.get("pages")
        if pages_val is None and parser.itemprop_meta.get("numberofpages"):
            m = re.search(r"(\d+)", parser.itemprop_meta["numberofpages"])
            if m:
                pages_val = int(m.group(1))

        return {
            "title": title,
            "authors": authors,
            "publisher": parser.itemprop_meta.get("publisher") or kv.get("publisher"),
            "year": _year(parser.itemprop_meta.get("datepublished")) or kv.get("year"),
            "edition": parser.itemprop_meta.get("bookedition") or kv.get("edition"),
            "pages": pages_val,
            "language": parser.itemprop_meta.get("inlanguage") or kv.get("language"),
            "cover_url": cover_url,
            "short_description": desc,
            "summary": desc,
            "_raw_text": body_text[:6000] if body_text else None,
        }

    async def _scrape_isbnsearch_org(self, isbn: str) -> dict[str, Any] | None:
        url = f"https://isbnsearch.org/isbn/{isbn}"
        final_url, html_text = await self.fetch_allowlisted_html(url)
        if not html_text.strip():
            return None

        parser = _BookPageHTMLParser()
        parser.feed(html_text)
        parser.close()

        raw_cover: str | None = None
        img_alt: str | None = None
        if parser.book_image_img:
            raw_cover = (parser.book_image_img.get("src") or "").strip() or None
            img_alt = (parser.book_image_img.get("alt") or "").strip() or None
        if not raw_cover:
            raw_cover = (parser.meta.get("og:image") or "").strip() or None
        cover_url = urljoin(final_url, raw_cover) if raw_cover else None

        bookinfo_text = parser.cleaned_bookinfo()
        kv = _parse_bookinfo_fields(bookinfo_text)
        title = (
            kv.get("title")
            or (parser.h1_texts[0] if parser.h1_texts else None)
            or parser.meta.get("og:title")
            or img_alt
            or None
        )
        desc = _clean_html(kv.get("summary") or parser.meta.get("og:description") or parser.meta.get("description"))
        raw_text = bookinfo_text or parser.cleaned_body()

        return {
            "title": title,
            "authors": kv.get("authors", []),
            "publisher": kv.get("publisher"),
            "year": kv.get("year"),
            "edition": kv.get("edition"),
            "pages": kv.get("pages"),
            "language": kv.get("language"),
            "cover_url": cover_url,
            "short_description": desc,
            "summary": desc,
            "_raw_text": raw_text[:6000] if raw_text else None,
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
    def to_item_attributes(meta: dict[str, Any]) -> dict[str, Any]:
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
        "toc_url": toc_url,
    }


# --------------------------------------------------------------------------- Lending
class LendingError(ValueError):
    pass


class LiteratureLendingService:
    @staticmethod
    async def _log(session: AsyncSession, item: Item, user_id: int, reason: TransactionReason, note: str) -> None:
        stock = (
            await session.execute(
                select(ItemStock).where(ItemStock.item_id == item.id).order_by(ItemStock.id)
            )
        ).scalars().first()
        if stock is None:  # StockTransaction requires a location; items without a shelf have no audit row
            return
        session.add(
            StockTransaction(
                item_id=item.id,
                storage_location_id=stock.storage_location_id,
                user_id=user_id,
                delta=0.0,
                reason=reason,
                note=note[:255],
            )
        )

    @classmethod
    async def lend(cls, session: AsyncSession, *, item_id: int, borrower_id: int, actor_id: int) -> Item:
        item = await session.get(Item, item_id)
        if item is None or item.plugin_type != "literature":
            raise LendingError("Literature item not found")
        borrower = await session.get(User, borrower_id)
        if borrower is None or not borrower.is_active:
            raise LendingError("Borrower not found")
        if item.lent_to_user_id is not None:
            raise LendingError("Item is already lent out")
        item.lent_to_user_id = borrower_id
        item.updated_at = utcnow()
        await cls._log(session, item, actor_id, TransactionReason.USAGE, f"[lend] -> {borrower.display_name}")
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def give_back(cls, session: AsyncSession, *, item_id: int, actor_id: int) -> Item:
        item = await session.get(Item, item_id)
        if item is None or item.plugin_type != "literature":
            raise LendingError("Literature item not found")
        if item.lent_to_user_id is None:
            raise LendingError("Item is not lent out")
        borrower = await session.get(User, item.lent_to_user_id)
        name = borrower.display_name if borrower else str(item.lent_to_user_id)
        item.lent_to_user_id = None
        item.updated_at = utcnow()
        await cls._log(session, item, actor_id, TransactionReason.INVENTORY, f"[return] <- {name}")
        await session.commit()
        await session.refresh(item)
        return item
