from __future__ import annotations

import json
import logging
import re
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
BytesFetcher = Callable[[str], Awaitable[bytes | None]]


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
async def _http_json(url: str, params: dict[str, str]) -> Any:
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()


async def _http_bytes(url: str) -> bytes | None:
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        resp = await client.get(url)
        return resp.content if resp.status_code == 200 and len(resp.content) > 500 else None


def _year(raw: Any) -> str | None:
    m = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", str(raw or ""))
    return m.group(1) if m else None


class LiteratureLookupService:
    """ISBN -> metadata via OpenLibrary (primary) and Google Books (fallback); no LLM involved.

    Results are cached on disk (`<data_dir>/cache/isbn/<isbn13>.json`). Fetchers are injectable
    so tests run fully offline.
    """

    def __init__(
        self,
        *,
        fetch_json: JsonFetcher | None = None,
        fetch_bytes: BytesFetcher | None = None,
        cache_dir: Path | None = None,
        covers_dir: Path | None = None,
    ) -> None:
        self._fetch_json = fetch_json or _http_json
        self._fetch_bytes = fetch_bytes or _http_bytes
        self._cache_dir = cache_dir
        self._covers_dir = covers_dir

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir or (get_settings().data_dir / "cache" / "isbn")

    @property
    def covers_dir(self) -> Path:
        return self._covers_dir or (get_settings().data_dir / "uploads" / "covers")

    async def lookup(self, raw_isbn: str, *, use_cache: bool = True) -> dict[str, Any] | None:
        isbn = normalize_isbn(raw_isbn)
        if isbn is None:
            return None
        cache_file = self.cache_dir / f"{isbn}.json"
        if use_cache and cache_file.exists():
            try:
                return {**json.loads(cache_file.read_text(encoding="utf-8")), "cached": True}
            except ValueError:
                pass
        meta: dict[str, Any] | None = None
        for source, fn in (("openlibrary", self._openlibrary), ("googlebooks", self._googlebooks)):
            try:
                meta = await fn(isbn)
            except Exception as exc:  # network/offline: fall through to next provider
                logger.info("ISBN lookup via %s failed: %s", source, exc)
                meta = None
            if meta and meta.get("title"):
                meta["source"] = source
                break
            meta = None
        if meta is None:
            return None
        meta["isbn"] = isbn
        meta["cover_path"] = await self._cache_cover(isbn, meta.get("cover_url"))
        meta["cached"] = False
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not write ISBN cache: %s", exc)
        return meta

    async def _openlibrary(self, isbn: str) -> dict[str, Any] | None:
        data = await self._fetch_json(
            "https://openlibrary.org/api/books",
            {"bibkeys": f"ISBN:{isbn}", "format": "json", "jscmd": "data"},
        )
        book = (data or {}).get(f"ISBN:{isbn}")
        if not book:
            return None
        cover = (book.get("cover") or {}).get("large") or (book.get("cover") or {}).get("medium")
        langs = [str(x.get("key", "")).rsplit("/", 1)[-1] for x in book.get("languages", []) if isinstance(x, dict)]
        return {
            "title": book.get("title"),
            "authors": [a.get("name") for a in book.get("authors", []) if a.get("name")],
            "publisher": ", ".join(p.get("name") for p in book.get("publishers", []) if p.get("name")) or None,
            "year": _year(book.get("publish_date")),
            "pages": book.get("number_of_pages"),
            "language": langs[0] if langs else None,
            "cover_url": cover or f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false",
        }

    async def _googlebooks(self, isbn: str) -> dict[str, Any] | None:
        data = await self._fetch_json("https://www.googleapis.com/books/v1/volumes", {"q": f"isbn:{isbn}"})
        items = (data or {}).get("items") or []
        if not items:
            return None
        vi = items[0].get("volumeInfo") or {}
        cover = (vi.get("imageLinks") or {}).get("thumbnail")
        return {
            "title": vi.get("title"),
            "authors": list(vi.get("authors") or []),
            "publisher": vi.get("publisher"),
            "year": _year(vi.get("publishedDate")),
            "pages": vi.get("pageCount"),
            "language": vi.get("language"),
            "cover_url": cover.replace("http://", "https://") if cover else None,
        }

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
