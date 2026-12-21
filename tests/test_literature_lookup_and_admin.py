"""Tests for enhanced LiteratureLookupService, /admin literature settings, and UI fields."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import dispose_engine, get_session_factory
from app.main import app
from app.models import Item, SystemSetting
from app.services.literature_service import LiteratureLookupService
from app.services.settings_service import SECRET_MASK, SettingsService


# --------------------------------------------------------------------------- Unit: Google Books 2-Step & HTTP 429
async def test_google_books_two_step_selflink_html_strip_and_header(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, str], dict[str, str]]] = []

    async def fetch_json(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
        calls.append((url, dict(params), dict(headers or {})))
        if url == "https://www.googleapis.com/books/v1/volumes":
            return {
                "kind": "books#volumes",
                "items": [
                    {
                        "id": "vol123",
                        "selfLink": "https://www.googleapis.com/books/v1/volumes/vol123",
                        "volumeInfo": {
                            "title": "The Art of Electronics",
                            "authors": ["Paul Horowitz", "Winfield Hill"],
                            "publishedDate": "2015-04-09",
                            "pageCount": 1220,
                            "language": "en",
                            "categories": ["Technology & Engineering"],
                            "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9780521809269"}],
                            "imageLinks": {"thumbnail": "http://books.google.com/cover.jpg"},
                        },
                        "searchInfo": {
                            "textSnippet": "<b>The</b> classic <i>electronics</i> reference &amp; guide."
                        },
                    }
                ],
            }
        if url == "https://www.googleapis.com/books/v1/volumes/vol123":
            return {
                "kind": "books#volume",
                "volumeInfo": {
                    "publisher": "Cambridge University Press",
                    "description": "<p>Thoroughly revised <b>3rd edition</b>.<br/>Covers analog &amp; digital design.</p>",
                },
            }
        return {}

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        cache_dir=tmp_path / "cache",
        covers_dir=tmp_path / "covers",
        google_books_api_key="secret-gb-key",
        preferred_provider="google_books",
        merge_fallback=False,
    )
    meta = await svc.lookup("9780521809269")
    assert meta is not None
    assert meta["source"] == "googlebooks"
    assert meta["title"] == "The Art of Electronics"
    assert meta["publisher"] == "Cambridge University Press"
    assert meta["short_description"] == "The classic electronics reference & guide."
    assert meta["summary"] == "Thoroughly revised 3rd edition.\nCovers analog & digital design."
    assert meta["cover_url"] == "https://books.google.com/cover.jpg"

    # API key sent in header, never in query params
    assert len(calls) == 2
    for _url, params, headers in calls:
        assert "key" not in params
        assert headers.get("X-Goog-Api-Key") == "secret-gb-key"


async def test_google_books_429_falls_back_to_openlibrary(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def fetch_json(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
        if "googleapis.com" in url:
            req = httpx.Request("GET", url)
            resp = httpx.Response(429, request=req)
            raise httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp)
        if "openlibrary.org/api/books" in url:
            return {
                "ISBN:9780521809269": {
                    "title": "Art of Electronics (OL)",
                    "authors": [{"name": "Paul Horowitz"}],
                    "publishers": [{"name": "Cambridge"}],
                    "publish_date": "2015",
                }
            }
        return {}

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        cache_dir=tmp_path / "cache",
        covers_dir=tmp_path / "covers",
        google_books_api_key="key",
        preferred_provider="google_books",
        merge_fallback=False,
    )
    meta = await svc.lookup("9780521809269")
    assert meta is not None
    assert meta["source"] == "openlibrary"
    assert meta["title"] == "Art of Electronics (OL)"
    assert any("429" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------------- Unit: OpenLibrary Edition -> Works
@pytest.mark.parametrize(
    "work_desc,expected_summary",
    [
        ("Plain string work summary.", "Plain string work summary."),
        ({"type": "/type/text", "value": "Dict <b>value</b> summary."}, "Dict value summary."),
    ],
)
async def test_openlibrary_edition_to_works_lookup(
    tmp_path: Path, work_desc: Any, expected_summary: str
) -> None:
    async def fetch_json(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
        if url == "https://openlibrary.org/api/books":
            return {}
        if url == "https://openlibrary.org/isbn/9780306406157.json":
            return {
                "title": "Practical Electronics for Inventors",
                "publishers": ["McGraw-Hill"],
                "publish_date": "2016",
                "number_of_pages": 1056,
                "works": [{"key": "/works/OL12345W"}],
            }
        if url == "https://openlibrary.org/works/OL12345W.json":
            return {
                "description": work_desc,
                "subjects": ["Electronics", "Circuits"],
            }
        return {}

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        cache_dir=tmp_path / "cache",
        covers_dir=tmp_path / "covers",
        preferred_provider="openlibrary",
        merge_fallback=False,
    )
    meta = await svc.lookup("9780306406157")
    assert meta is not None
    assert meta["source"] == "openlibrary"
    assert meta["title"] == "Practical Electronics for Inventors"
    assert meta["publisher"] == "McGraw-Hill"
    assert meta["summary"] == expected_summary
    assert meta["subjects"] == ["Electronics", "Circuits"]


# --------------------------------------------------------------------------- Unit: Provider Priority & Field-Level Merge
async def test_preferred_provider_and_field_level_merge(tmp_path: Path) -> None:
    async def fetch_json(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
        if "openlibrary.org/api/books" in url:
            return {
                "ISBN:9783161484100": {
                    "title": "OL Title",
                    "authors": [{"name": "OL Author"}],
                    "publish_date": "2020",
                    # publisher & summary missing on OL
                }
            }
        if url == "https://www.googleapis.com/books/v1/volumes":
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "GB Title",
                            "authors": ["GB Author"],
                            "publisher": "GB Publisher",
                            "description": "GB full summary.",
                            "imageLinks": {"thumbnail": "http://example.test/gb.jpg"},
                        },
                        "searchInfo": {"textSnippet": "GB short teaser."},
                    }
                ]
            }
        return {}

    # 1. merge_fallback=True: OL primary keeps its title/author, fills empty fields from GB
    svc_merge = LiteratureLookupService(
        fetch_json=fetch_json,
        cache_dir=tmp_path / "c1",
        covers_dir=tmp_path / "cv1",
        preferred_provider="openlibrary",
        merge_fallback=True,
    )
    merged = await svc_merge.lookup("9783161484100")
    assert merged is not None
    assert merged["source"] == "openlibrary"
    assert merged["title"] == "OL Title"
    assert merged["authors"] == ["OL Author"]
    assert merged["publisher"] == "GB Publisher"
    assert merged["short_description"] == "GB short teaser."
    assert merged["summary"] == "GB full summary."
    assert merged["cover_url"] == "https://example.test/gb.jpg"

    # 2. merge_fallback=False: GB is NOT merged into OL
    svc_nomerge = LiteratureLookupService(
        fetch_json=fetch_json,
        cache_dir=tmp_path / "c2",
        covers_dir=tmp_path / "cv2",
        preferred_provider="openlibrary",
        merge_fallback=False,
    )
    nomerge = await svc_nomerge.lookup("9783161484100")
    assert nomerge is not None
    assert nomerge["source"] == "openlibrary"
    assert nomerge["publisher"] is None
    assert nomerge["summary"] is None

    # 3. preferred_provider=google_books: GB is primary
    svc_gb = LiteratureLookupService(
        fetch_json=fetch_json,
        cache_dir=tmp_path / "c3",
        covers_dir=tmp_path / "cv3",
        preferred_provider="google_books",
        merge_fallback=True,
    )
    gb_first = await svc_gb.lookup("9783161484100")
    assert gb_first is not None
    assert gb_first["source"] == "googlebooks"
    assert gb_first["title"] == "GB Title"


# --------------------------------------------------------------------------- Integration: /admin & Capture/Drawer
@pytest.fixture
async def lit_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'lit_test.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    monkeypatch.delenv("GOOGLE_BOOKS_API_KEY", raising=False)
    get_settings.cache_clear()
    await dispose_engine()

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, get_session_factory(), tmp_path

    await dispose_engine()
    get_settings.cache_clear()


async def test_admin_literature_settings_and_drawer_summary(lit_env) -> None:
    c, factory, _tmp = lit_env

    # Default config without key -> preferred_provider == openlibrary, merge_fallback == True
    async with factory() as s:
        cfg = await SettingsService.get_effective_literature_config(s)
        assert cfg.preferred_provider == "openlibrary"
        assert cfg.merge_fallback is True
        assert cfg.has_google_books_api_key is False

    # Save API key via /admin/settings/literature
    r = await c.post(
        "/admin/settings/literature",
        data={
            "preferred_provider": "google_books",
            "merge_fallback_present": "1",
            "merge_fallback": "true",
            "google_books_api_key": "my-secret-gb-key",
        },
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "admin-literature-saved" in r.text

    async with factory() as s:
        row = await s.get(SystemSetting, "literature.google_books_api_key")
        assert row is not None and row.is_secret is True
        cfg = await SettingsService.get_effective_literature_config(s)
        assert cfg.has_google_books_api_key is True
        assert cfg.google_books_api_key == "my-secret-gb-key"
        assert cfg.preferred_provider == "google_books"

    # Submitting masked placeholder preserves key
    r2 = await c.post(
        "/admin/settings/literature",
        data={
            "preferred_provider": "openlibrary",
            "merge_fallback_present": "1",
            "google_books_api_key": SECRET_MASK,
        },
    )
    assert r2.status_code == 303
    async with factory() as s:
        cfg = await SettingsService.get_effective_literature_config(s)
        assert cfg.google_books_api_key == "my-secret-gb-key"
        assert cfg.preferred_provider == "openlibrary"
        assert cfg.merge_fallback is False

    # Capture a book with short_description & summary and verify drawer renders summary block
    r_cap = await c.post(
        "/items/capture/literature",
        data={
            "title": "CMOS Circuit Design",
            "isbn": "9780470881323",
            "author": "R. Jacob Baker",
            "short_description": "Practical CMOS layout and design.",
            "summary": "Comprehensive textbook covering submicron CMOS circuits.",
        },
    )
    assert r_cap.status_code == 303
    item_id = int(r_cap.headers["location"].split("/")[2].split("?")[0])
    async with factory() as s:
        it = (await s.execute(select(Item).where(Item.id == item_id))).scalar_one()
        assert it.description == "Practical CMOS layout and design."
        assert it.attributes["short_description"] == "Practical CMOS layout and design."
        assert it.attributes["summary"] == "Comprehensive textbook covering submicron CMOS circuits."

    drawer = await c.get(f"/items/{item_id}/drawer")
    assert drawer.status_code == 200
    assert 'data-testid="literature-summary-block"' in drawer.text
    assert "Inhaltsangabe / Klappentext" in drawer.text
    assert "Comprehensive textbook covering submicron CMOS circuits." in drawer.text
