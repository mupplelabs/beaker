from __future__ import annotations

import html
import inspect
import json
import logging
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Item, ItemStock, StockTransaction, TransactionReason, User
from app.models.entities import utcnow

logger = logging.getLogger(__name__)

JsonFetcher = Callable[[str, dict[str, str]], Awaitable[Any]]
TextFetcher = Callable[[str, dict[str, str]], Awaitable[str]]
BytesFetcher = Callable[[str], Awaitable[bytes | None]]

_DNB_SRU_URL = "https://services.dnb.de/sru/dnb"
_DNB_USER_AGENT = "BEAKER-Inventory/1.0 (+https://github.com/mupplelabs/beaker)"
_SRW_NS = "http://www.loc.gov/zing/srw/"
_MARC_NS = "http://www.loc.gov/MARC21/slim"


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
    "pages",
    "language",
    "authors",
    "subjects",
    "categories",
    "toc_url",
)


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
        fetch_bytes: BytesFetcher | None = None,
        cache_dir: Path | None = None,
        covers_dir: Path | None = None,
        google_books_api_key: str | None = None,
        preferred_provider: str | None = None,
        merge_fallback: bool = True,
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
        self._fetch_bytes = fetch_bytes or _http_bytes
        self._cache_dir = cache_dir
        self._covers_dir = covers_dir
        self._google_books_api_key = google_books_api_key
        self._preferred_provider = preferred_provider
        self._merge_fallback = merge_fallback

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

        if meta is None:
            return None

        fallback_cover_urls: list[str] = []
        if do_merge and primary_idx is not None:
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

        meta["isbn"] = isbn
        cover_path = await self._cache_cover(isbn, meta.get("cover_url"))
        if cover_path is None:
            for sec_cover in fallback_cover_urls:
                if sec_cover != meta.get("cover_url"):
                    cover_path = await self._cache_cover(isbn, sec_cover)
                    if cover_path is not None:
                        meta["cover_url"] = sec_cover
                        break
                    if (meta.get("cover_url") or "").endswith("?default=false"):
                        meta["cover_url"] = sec_cover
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

    async def _cache_cover(self, isbn: str, url: str | None) -> str | None:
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

    @staticmethod
    def to_item_attributes(meta: dict[str, Any]) -> dict[str, Any]:
        return {
            "isbn": meta.get("isbn"),
            "author": ", ".join(meta.get("authors") or []) or None,
            "publisher": meta.get("publisher"),
            "year": meta.get("year"),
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
