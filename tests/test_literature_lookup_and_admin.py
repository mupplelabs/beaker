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

    # Capture a book with short_description, summary & toc_url and verify drawer renders them
    r_cap = await c.post(
        "/items/capture/literature",
        data={
            "title": "CMOS Circuit Design",
            "isbn": "9780470881323",
            "author": "R. Jacob Baker",
            "short_description": "Practical CMOS layout and design.",
            "summary": "Comprehensive textbook covering submicron CMOS circuits.",
            "toc_url": "https://d-nb.info/1234567890/04",
        },
    )
    assert r_cap.status_code == 303
    item_id = int(r_cap.headers["location"].split("/")[2].split("?")[0])
    async with factory() as s:
        it = (await s.execute(select(Item).where(Item.id == item_id))).scalar_one()
        assert it.description == "Practical CMOS layout and design."
        assert it.attributes["short_description"] == "Practical CMOS layout and design."
        assert it.attributes["summary"] == "Comprehensive textbook covering submicron CMOS circuits."
        assert it.attributes["toc_url"] == "https://d-nb.info/1234567890/04"

    drawer = await c.get(f"/items/{item_id}/drawer")
    assert drawer.status_code == 200
    assert 'data-testid="literature-summary-block"' in drawer.text
    assert "Inhaltsangabe / Klappentext" in drawer.text
    assert "Comprehensive textbook covering submicron CMOS circuits." in drawer.text
    assert 'data-testid="literature-toc-link"' in drawer.text
    assert 'href="https://d-nb.info/1234567890/04"' in drawer.text
    assert "Inhaltsverzeichnis (DNB)" in drawer.text

    # Save preferred_provider=dnb via /admin/settings/literature
    r3 = await c.post(
        "/admin/settings/literature",
        data={
            "preferred_provider": "dnb",
            "merge_fallback_present": "1",
            "merge_fallback": "true",
            "google_books_api_key": SECRET_MASK,
        },
        headers={"HX-Request": "true"},
    )
    assert r3.status_code == 200
    async with factory() as s:
        cfg = await SettingsService.get_effective_literature_config(s)
        assert cfg.preferred_provider == "dnb"
        assert cfg.merge_fallback is True


# --------------------------------------------------------------------------- Unit: DNB SRU (MARC21-XML)
_DNB_SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
  <version>1.1</version>
  <numberOfRecords>1</numberOfRecords>
  <records>
    <record>
      <recordSchema>MARC21-xml</recordSchema>
      <recordPacking>xml</recordPacking>
      <recordData>
        <record xmlns="http://www.loc.gov/MARC21/slim">
          <leader>00000nam a2200000 c 4500</leader>
          <datafield tag="041" ind1=" " ind2=" ">
            <subfield code="a">ger</subfield>
          </datafield>
          <datafield tag="100" ind1="1" ind2=" ">
            <subfield code="a">Tietze, Ulrich</subfield>
          </datafield>
          <datafield tag="245" ind1="1" ind2="0">
            <subfield code="a">Halbleiter-Schaltungstechnik :</subfield>
            <subfield code="b">mit 1648 Abbildungen /</subfield>
          </datafield>
          <datafield tag="264" ind1=" " ind2="1">
            <subfield code="a">Berlin :</subfield>
            <subfield code="b">Springer Vieweg,</subfield>
            <subfield code="c">[2019]</subfield>
          </datafield>
          <datafield tag="300" ind1=" " ind2=" ">
            <subfield code="a">XXII, 1732 Seiten : Illustrationen</subfield>
          </datafield>
          <datafield tag="520" ind1=" " ind2=" ">
            <subfield code="a">Standardwerk der analogen und digitalen Schaltungstechnik.</subfield>
          </datafield>
          <datafield tag="700" ind1="1" ind2=" ">
            <subfield code="a">Schenk, Christoph</subfield>
          </datafield>
          <datafield tag="700" ind1="1" ind2=" ">
            <subfield code="a">Gamm, Eberhard</subfield>
          </datafield>
          <datafield tag="856" ind1="4" ind2="2">
            <subfield code="3">Inhaltsverzeichnis</subfield>
            <subfield code="u">https://d-nb.info/1175123456/04</subfield>
          </datafield>
        </record>
      </recordData>
    </record>
  </records>
</searchRetrieveResponse>
"""

_DNB_EMPTY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
  <version>1.1</version>
  <numberOfRecords>0</numberOfRecords>
</searchRetrieveResponse>
"""


async def test_dnb_sru_marc21_extraction(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, str], dict[str, str]]] = []

    async def fetch_text(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> str:
        calls.append((url, dict(params), dict(headers or {})))
        return _DNB_SAMPLE_XML

    svc = LiteratureLookupService(
        fetch_text=fetch_text,
        cache_dir=tmp_path / "cache",
        covers_dir=tmp_path / "covers",
        preferred_provider="dnb",
        merge_fallback=False,
    )
    meta = await svc.lookup("978-3-662-48553-8")
    assert meta is not None
    assert meta["source"] == "dnb"
    assert meta["title"] == "Halbleiter-Schaltungstechnik: mit 1648 Abbildungen"
    assert meta["authors"] == ["Tietze, Ulrich", "Schenk, Christoph", "Gamm, Eberhard"]
    assert meta["publisher"] == "Springer Vieweg"
    assert meta["year"] == "2019"
    assert meta["pages"] == 1732
    assert meta["language"] == "ger"
    assert meta["summary"] == "Standardwerk der analogen und digitalen Schaltungstechnik."
    assert meta["short_description"] == "Standardwerk der analogen und digitalen Schaltungstechnik."
    assert meta["toc_url"] == "https://d-nb.info/1175123456/04"

    attrs = LiteratureLookupService.to_item_attributes(meta)
    assert attrs["toc_url"] == "https://d-nb.info/1175123456/04"

    assert len(calls) == 1
    url, params, headers = calls[0]
    assert url == "https://services.dnb.de/sru/dnb"
    assert params["operation"] == "searchRetrieve"
    assert params["recordSchema"] == "MARC21-xml"
    assert params["query"] == "isbn=9783662485538"
    assert "User-Agent" in headers and headers["User-Agent"]


async def test_dnb_empty_result_and_parse_error_return_none(tmp_path: Path) -> None:
    async def fetch_empty(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> str:
        return _DNB_EMPTY_XML

    async def fetch_bad_xml(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> str:
        return "<broken><xml"

    async def no_json(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
        return {}

    svc_empty = LiteratureLookupService(
        fetch_json=no_json,
        fetch_text=fetch_empty,
        cache_dir=tmp_path / "c1",
        covers_dir=tmp_path / "cv1",
        preferred_provider="dnb",
        merge_fallback=False,
    )
    assert await svc_empty.lookup("9783662485538") is None

    svc_bad = LiteratureLookupService(
        fetch_json=no_json,
        fetch_text=fetch_bad_xml,
        cache_dir=tmp_path / "c2",
        covers_dir=tmp_path / "cv2",
        preferred_provider="dnb",
        merge_fallback=False,
    )
    assert await svc_bad.lookup("9783662485538") is None


async def test_dnb_preferred_provider_and_field_level_merge(tmp_path: Path) -> None:
    dnb_minimal_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
      <numberOfRecords>1</numberOfRecords>
      <records><record><recordData>
        <record xmlns="http://www.loc.gov/MARC21/slim">
          <datafield tag="100"><subfield code="a">DNB Author</subfield></datafield>
          <datafield tag="245"><subfield code="a">DNB Title</subfield></datafield>
          <datafield tag="260">
            <subfield code="b">DNB Verlag</subfield>
            <subfield code="c">c2021</subfield>
          </datafield>
          <datafield tag="856">
            <subfield code="u">https://d-nb.info/999999999/04</subfield>
          </datafield>
        </record>
      </recordData></record></records>
    </searchRetrieveResponse>
    """

    order_called: list[str] = []

    async def fetch_text(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> str:
        order_called.append("dnb")
        return dnb_minimal_xml

    async def fetch_json(url: str, params: dict[str, str], headers: dict[str, str] | None = None) -> Any:
        if "openlibrary.org/api/books" in url:
            order_called.append("openlibrary")
            return {
                "ISBN:9783662485538": {
                    "title": "OL Title",
                    "authors": [{"name": "OL Author"}],
                    "publishers": [{"name": "OL Publisher"}],
                    "publish_date": "2018",
                    "number_of_pages": 420,
                }
            }
        if url == "https://www.googleapis.com/books/v1/volumes":
            order_called.append("google_books")
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "GB Title",
                            "publisher": "GB Publisher",
                            "description": "GB summary text.",
                            "imageLinks": {"thumbnail": "http://example.test/gb-cover.jpg"},
                        },
                        "searchInfo": {"textSnippet": "GB short teaser."},
                    }
                ]
            }
        return {}

    # 1. merge_fallback=True with preferred_provider="dnb": DNB runs first, fills missing pages from OL and summary/cover from GB
    svc_merge = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_text=fetch_text,
        cache_dir=tmp_path / "c1",
        covers_dir=tmp_path / "cv1",
        preferred_provider="dnb",
        merge_fallback=True,
    )
    merged = await svc_merge.lookup("9783662485538")
    assert merged is not None
    assert order_called[0] == "dnb"
    assert merged["source"] == "dnb"
    assert merged["title"] == "DNB Title"
    assert merged["authors"] == ["DNB Author"]
    assert merged["publisher"] == "DNB Verlag"
    assert merged["year"] == "2021"
    assert merged["toc_url"] == "https://d-nb.info/999999999/04"
    # Filled from OpenLibrary / Google Books without overwriting DNB fields
    assert merged["pages"] == 420
    assert merged["summary"] == "GB summary text."
    assert merged["short_description"] == "GB short teaser."
    assert merged["cover_url"] == "https://example.test/gb-cover.jpg"

    # 2. merge_fallback=False with preferred_provider="dnb": only DNB is queried
    order_called.clear()
    svc_nomerge = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_text=fetch_text,
        cache_dir=tmp_path / "c2",
        covers_dir=tmp_path / "cv2",
        preferred_provider="dnb",
        merge_fallback=False,
    )
    nomerge = await svc_nomerge.lookup("9783662485538")
    assert nomerge is not None
    assert order_called == ["dnb"]
    assert nomerge["pages"] is None
    assert nomerge["summary"] is None
    assert nomerge["toc_url"] == "https://d-nb.info/999999999/04"


# --------------------------------------------------------------------------- Tier 4: Web-Scraper-Enrichment
async def test_tier4_isbn_de_redirect_cover_and_download(tmp_path: Path) -> None:
    from app.services.literature_service import LiteratureLookupService

    downloaded_urls: list[str] = []

    async def fetch_json(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        return {}

    async def fetch_html(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        if "isbn.de" in url:
            redirected = "https://www.isbn.de/buch/Python-3-Das-umfassende-Handbuch_9783836287456"
            html_doc = """
            <html>
              <head>
                <meta property="og:description" content="Das Standardwerk zu Python 3." />
                <meta property="og:image" content="https://www.isbn.de/fallback-og.jpg" />
              </head>
              <body>
                <img id="ISBNcover" src="/small/9783836287456.jpg"
                     data-big="https://buch.isbn.de/cover/9783836287456.jpg" alt="Python 3" />
                <span itemprop="publisher">Rheinwerk Computing</span>
                <span itemprop="bookEdition">6. Auflage</span>
              </body>
            </html>
            """
            return redirected, html_doc
        return url, ""

    async def fetch_bytes(url: str) -> bytes | None:
        downloaded_urls.append(url)
        if url == "https://buch.isbn.de/cover/9783836287456.jpg":
            return b"\xff\xd8\xff\xe0" + b"0" * 800
        return None

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_html=fetch_html,
        fetch_bytes=fetch_bytes,
        cache_dir=tmp_path / "cache",
        covers_dir=tmp_path / "covers",
    )
    meta = await svc.lookup("9783836287456")
    assert meta is not None
    assert meta["source"] == "isbn.de"
    assert meta["title"] == "Python 3 Das umfassende Handbuch"
    assert meta["cover_url"] == "https://buch.isbn.de/cover/9783836287456.jpg"
    assert meta["cover_path"] == "covers/9783836287456.jpg"
    assert (tmp_path / "covers" / "9783836287456.jpg").exists()
    assert downloaded_urls == ["https://buch.isbn.de/cover/9783836287456.jpg"]
    assert meta["publisher"] == "Rheinwerk Computing"
    assert meta["edition"] == "6. Auflage"
    assert meta["summary"] == "Das Standardwerk zu Python 3."


async def test_tier4_isbnsearch_org_removed_and_uses_isbn_de_exclusively(tmp_path: Path) -> None:
    from app.services.literature_service import (
        ALLOWED_WEB_SCRAPER_HOSTS,
        WEB_FALLBACK_ALLOWLIST,
        WebScraperAllowlistError,
        _resolve_web_fallback_order,
    )

    assert "isbnsearch.org" not in WEB_FALLBACK_ALLOWLIST
    assert "isbnsearch.org" not in ALLOWED_WEB_SCRAPER_HOSTS
    assert "www.isbnsearch.org" not in ALLOWED_WEB_SCRAPER_HOSTS

    calls: list[str] = []

    async def fetch_json(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        return {}

    async def fetch_html(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        calls.append(url)
        if "isbn.de" in url:
            return (
                url,
                '<img id="ISBNcover" src="https://buch.isbn.de/cover/x.jpg" alt="Intl Book" />'
                '<meta property="og:description" content="Desc" />'
                '<span itemprop="publisher">Pub</span>'
                '<span itemprop="bookEdition">1st</span>',
            )
        return url, ""

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_html=fetch_html,
        fetch_bytes=lambda _u: __import__("asyncio").sleep(0, result=b"x" * 700),
        cache_dir=tmp_path / "c2",
        covers_dir=tmp_path / "cv2",
    )
    with pytest.raises(WebScraperAllowlistError):
        await svc.fetch_allowlisted_html("https://isbnsearch.org/isbn/9780134685991")

    assert _resolve_web_fallback_order("9780134685991") == ["isbn.de"]
    assert _resolve_web_fallback_order("9783836287456") == ["isbn.de"]

    meta = await svc.lookup("9780134685991")
    assert meta is not None
    assert len(calls) == 1
    assert "isbn.de" in calls[0]
    assert not any("isbnsearch.org" in c for c in calls)


async def test_tier4_allowlist_blocks_unlisted_domains(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from app.services.literature_service import WebScraperAllowlistError, _resolve_web_fallback_order

    fetched: list[str] = []

    async def fetch_html(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        fetched.append(url)
        if "isbn.de" in url:
            return "https://evil.example.org/phish", "<html></html>"
        return url, "<html></html>"

    svc = LiteratureLookupService(
        fetch_html=fetch_html,
        cache_dir=tmp_path / "c",
        covers_dir=tmp_path / "cv",
    )
    with pytest.raises(WebScraperAllowlistError):
        await svc.fetch_allowlisted_html("https://evil.example.org/book/123")
    assert fetched == []

    # Redirect to non-allowlisted domain is also blocked
    with pytest.raises(WebScraperAllowlistError):
        await svc.fetch_allowlisted_html("https://www.isbn.de/buch/9783836287456")

    # Configured order filters out unlisted domains (including removed isbnsearch.org)
    order = _resolve_web_fallback_order(
        "9783836287456",
        configured_order=["evil.example.org", "isbnsearch.org", "isbn.de"],
    )
    assert order == ["isbn.de"]
    assert any("Blocked non-allowlisted Tier-4 domain" in rec.message for rec in caplog.records)


async def test_tier4_merge_never_overwrites_dnb_ol_gb_and_uses_llm_only_when_needed(tmp_path: Path) -> None:
    from plugins.literature.schema import BookEnrichment

    dnb_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
      <numberOfRecords>1</numberOfRecords>
      <records><record><recordData>
        <record xmlns="http://www.loc.gov/MARC21/slim">
          <datafield tag="100"><subfield code="a">DNB Autor</subfield></datafield>
          <datafield tag="245"><subfield code="a">DNB Originaltitel</subfield></datafield>
          <datafield tag="264"><subfield code="b">DNB Verlag</subfield><subfield code="c">2022</subfield></datafield>
          <datafield tag="520"><subfield code="a">DNB Zusammenfassung bleibt erhalten.</subfield></datafield>
          <datafield tag="856"><subfield code="u">https://d-nb.info/12345/04</subfield></datafield>
        </record>
      </recordData></record></records>
    </searchRetrieveResponse>
    """

    llm_calls: list[str] = []

    async def fetch_text(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> str:
        return dnb_xml

    async def fetch_json(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        return {}

    async def fetch_html(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        if "isbn.de" in url:
            return (
                "https://www.isbn.de/buch/Anderer-Titel_9783836287456",
                '<html><body>'
                '<img id="ISBNcover" data-big="https://buch.isbn.de/cover/9783836287456.jpg" alt="Alt" />'
                '<span itemprop="publisher">Anderer Verlag</span>'
                '<p>Ausfuehrliche Beschreibung auf der Buchseite.</p>'
                "</body></html>",
            )
        return url, ""

    async def fetch_bytes(url: str) -> bytes | None:
        return b"\xff\xd8\xff\xe0" + b"2" * 700 if "buch.isbn.de" in url else None

    async def llm_enricher(isbn: str, raw_text: str, _meta: dict[str, Any]) -> BookEnrichment:
        llm_calls.append(isbn)
        return BookEnrichment(
            title="LLM Titel (darf nicht ueberschreiben)",
            publisher="LLM Verlag (darf nicht ueberschreiben)",
            edition="4. Auflage",
            summary="LLM Summary (darf nicht ueberschreiben)",
            short_description="LLM Kurzbeschreibung",
        )

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_text=fetch_text,
        fetch_html=fetch_html,
        fetch_bytes=fetch_bytes,
        llm_enricher=llm_enricher,
        cache_dir=tmp_path / "c",
        covers_dir=tmp_path / "cv",
        preferred_provider="dnb",
    )
    meta = await svc.lookup("9783836287456")
    assert meta is not None
    # DNB fields are preserved untouched
    assert meta["source"] == "dnb"
    assert meta["title"] == "DNB Originaltitel"
    assert meta["authors"] == ["DNB Autor"]
    assert meta["publisher"] == "DNB Verlag"
    assert meta["year"] == "2022"
    assert meta["summary"] == "DNB Zusammenfassung bleibt erhalten."
    assert meta["toc_url"] == "https://d-nb.info/12345/04"
    # Missing fields are filled by Tier 4 + LLM without overwriting DNB
    assert meta["cover_url"] == "https://buch.isbn.de/cover/9783836287456.jpg"
    assert meta["cover_path"] == "covers/9783836287456.jpg"
    assert meta["edition"] == "4. Auflage"
    assert len(llm_calls) == 1


async def test_admin_literature_web_fallback_settings_persistence(lit_env) -> None:
    c, factory, _tmp = lit_env
    r = await c.post(
        "/admin/settings/literature",
        data={
            "preferred_provider": "dnb",
            "merge_fallback_present": "1",
            "merge_fallback": "true",
            "web_fallback": "always",
            "web_fallback_order": "isbnsearch.org,isbn.de",
        },
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert 'data-testid="literature-web-fallback"' in r.text
    assert 'data-testid="literature-web-fallback-order"' in r.text

    async with factory() as s:
        cfg = await SettingsService.get_effective_literature_config(s)
        assert cfg.web_fallback == "always"
        assert cfg.web_fallback_order == ["isbn.de"]


async def test_literature_drawer_optional_isbnsearch_browser_link(lit_env) -> None:
    from app.models import Item, ItemStock, StorageLocation

    c, factory, _tmp = lit_env
    async with factory() as s:
        loc = StorageLocation(name="Shelf A", code="SH-A")
        s.add(loc)
        await s.flush()
        incomplete = Item(
            code="LIT-INC-1",
            name="Incomplete Book",
            plugin_type="literature",
            attributes={"isbn": "9780134685991"},
        )
        complete = Item(
            code="LIT-CMP-1",
            name="Complete Book",
            plugin_type="literature",
            image_path="/uploads/covers/9780134685991.jpg",
            attributes={
                "isbn": "9780134685991",
                "author": "Joshua Bloch",
                "publisher": "Addison-Wesley",
                "short_description": "Best practices for Java.",
                "summary": "Comprehensive guide to Java programming.",
            },
        )
        s.add_all([incomplete, complete])
        await s.flush()
        s.add_all([
            ItemStock(item_id=incomplete.id, storage_location_id=loc.id, quantity=1),
            ItemStock(item_id=complete.id, storage_location_id=loc.id, quantity=1),
        ])
        await s.commit()
        inc_id = incomplete.id
        cmp_id = complete.id

    r_inc = await c.get(f"/items/{inc_id}/drawer")
    assert r_inc.status_code == 200
    assert "Book / Document Detail" in r_inc.text or "Buch- / Dokumentdetails" in r_inc.text
    assert 'class="preview-mode-switcher"' not in r_inc.text
    assert 'class="drawer-stock-bar"' not in r_inc.text
    assert 'data-testid="literature-isbnsearch-link"' in r_inc.text
    assert 'href="https://isbnsearch.org/isbn/9780134685991"' in r_inc.text

    r_cmp = await c.get(f"/items/{cmp_id}/drawer")
    assert r_cmp.status_code == 200
    assert "Book / Document Detail" in r_cmp.text or "Buch- / Dokumentdetails" in r_cmp.text
    assert 'class="preview-mode-switcher"' not in r_cmp.text
    assert 'class="drawer-stock-bar"' not in r_cmp.text
    assert 'data-testid="literature-isbnsearch-link"' not in r_cmp.text
    assert 'href="https://isbnsearch.org/isbn/9780134685991"' not in r_cmp.text


async def test_literature_isbn_api_no_store_and_refresh_bypasses_cache(lit_env, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.routers import domain_plugins
    from app.services.literature_service import LiteratureLookupService

    c, _factory, tmp = lit_env
    api_calls = 0

    async def fake_fetch_json(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        nonlocal api_calls
        api_calls += 1
        return {
            "ISBN:9780134685991": {
                "title": f"Effective Java v{api_calls}",
                "authors": [{"name": "Joshua Bloch"}],
                "publishers": [{"name": "Addison-Wesley"}],
                "publish_date": "2018",
            }
        }

    svc = LiteratureLookupService(
        fetch_json=fake_fetch_json,
        cache_dir=tmp / "isbn_cache",
        covers_dir=tmp / "isbn_covers",
        preferred_provider="openlibrary",
        merge_fallback=False,
        web_fallback="disabled",
    )
    monkeypatch.setattr(domain_plugins, "get_literature_lookup_service", lambda: svc)

    r1 = await c.get("/api/v1/literature/isbn/9780134685991")
    assert r1.status_code == 200
    assert r1.headers.get("cache-control") == "no-store"
    assert r1.json()["cached"] is False
    calls_after_r1 = api_calls
    assert calls_after_r1 >= 1

    r2 = await c.get("/api/v1/literature/isbn/9780134685991")
    assert r2.status_code == 200
    assert r2.headers.get("cache-control") == "no-store"
    assert r2.json()["title"] == r1.json()["title"]
    assert r2.json()["cached"] is True
    assert api_calls == calls_after_r1

    r3 = await c.get("/api/v1/literature/isbn/9780134685991?refresh=true")
    assert r3.status_code == 200
    assert r3.headers.get("cache-control") == "no-store"
    assert r3.json()["title"] != r1.json()["title"]
    assert r3.json()["cached"] is False
    assert api_calls > calls_after_r1


@pytest.mark.asyncio
async def test_literature_category_mapping_specificity_and_domain_isolation(lit_env) -> None:
    """Resolve Google Books categories, OpenLibrary subjects, and DNB headings onto literature subcategories only."""
    from app.services import CategoryResolverService, InventoryService

    _c, session_maker, _tmp = lit_env
    async with session_maker() as session:
        await CategoryResolverService.seed_all_plugins(session)
        all_cats = await InventoryService.list_categories(session)

    cases = [
        (["Fiction", "Science fiction"], "literature.fiction.scifi"),
        (["Fiction / Science Fiction / Cyberpunk"], "literature.fiction.scifi"),
        (["Physics", "Science"], "literature.science.physics"),
        (["Mathematics", "Algebra"], "literature.science.math"),
        (["Chemistry", "Biology"], "literature.science.chemistry_bio"),
        (["Non-Fiction", "Science"], "literature.science"),
        (["Music", "Synthesizer", "Electronics"], "literature.music.synth_audio_tech"),
        (["Electronics", "Synthesizer", "Music"], "literature.music.synth_audio_tech"),
        (["Music", "Music Theory"], "literature.music"),
        (["Technology", "Arduino", "DIY"], "literature.technical.maker"),
        (["Computers", "Programming"], "literature.technical.cs"),
        (["Electrical engineering", "Electronics"], "literature.technical.electronics"),
        (["Resistors", "Capacitors"], "literature"),  # strict domain isolation: never electronics.*
        (["Unknown Obscure Topic"], "literature"),
    ]
    for terms, expected_slug in cases:
        cat = LiteratureLookupService.resolve_category(all_cats, {"categories": terms})
        assert cat is not None
        assert cat.plugin_type == "literature"
        assert cat.slug == expected_slug, f"Expected {expected_slug} for {terms}, got {cat.slug}"


@pytest.mark.asyncio
async def test_literature_isbn_lookup_returns_suggested_category_and_capture_dropdown(lit_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """ISBN lookup returns domain-resolved category_id/category_slug and /items/capture renders literature-only category select."""
    from app.routers import domain_plugins
    from app.services import CategoryResolverService

    c, session_maker, tmp = lit_env

    async with session_maker() as session:
        await CategoryResolverService.seed_all_plugins(session)

    async def fake_fetch_json(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        if "googleapis.com" in url:
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "Dune",
                            "authors": ["Frank Herbert"],
                            "categories": ["Fiction / Science Fiction / General"],
                            "description": "Desert planet Arrakis.",
                        },
                        "searchInfo": {"textSnippet": "Classic sci-fi epic."},
                    }
                ]
            }
        return {}

    svc = LiteratureLookupService(
        fetch_json=fake_fetch_json,
        cache_dir=tmp / "cat_cache",
        covers_dir=tmp / "cat_covers",
        preferred_provider="google_books",
        merge_fallback=False,
        web_fallback="disabled",
    )
    monkeypatch.setattr(domain_plugins, "get_literature_lookup_service", lambda: svc)

    resp = await c.get("/api/v1/literature/isbn/9780441172719")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["category_slug"] == "literature.fiction.scifi"
    assert isinstance(payload["category_id"], int)

    cap = await c.get("/items/capture?domain=literature")
    assert cap.status_code == 200
    assert 'id="literature-category"' in cap.text
    lit_select = cap.text.split('id="literature-category"', 1)[1].split("</select>", 1)[0]
    assert "Science Fiction" in lit_select or "Science-Fiction" in lit_select
    assert "Resistors" not in lit_select


@pytest.mark.asyncio
async def test_literature_short_description_and_summary_roundtrip_capture_and_edit(lit_env) -> None:
    """Capture and edit forms preserve short_description (Item.description) and summary (attributes.summary) independently."""
    from app.models import Item
    from app.services import CategoryResolverService, InventoryService

    c, session_maker, _tmp = lit_env
    async with session_maker() as session:
        await CategoryResolverService.seed_all_plugins(session)
        lit_cats = await InventoryService.list_categories(session, plugin_type="literature")
        cs_cat = next(cat for cat in lit_cats if cat.slug == "literature.technical.cs")

    short_txt = "Concise one-line teaser for Python."
    long_summary = "First paragraph of the full book blurb.\n\nSecond paragraph with detailed chapter overview."

    res = await c.post(
        "/items/capture/literature",
        data={
            "title": "Fluent Python",
            "isbn": "9781492056355",
            "author": "Luciano Ramalho",
            "category_id": str(cs_cat.id),
            "short_description": short_txt,
            "summary": long_summary,
        },
        follow_redirects=False,
    )
    assert res.status_code in (200, 303)
    loc = res.headers.get("location", "")
    item_id = int(loc.rsplit("/", 1)[-1].split("?")[0])

    async with session_maker() as session:
        it = await session.get(Item, item_id)
        assert it is not None
        assert it.category_id == cs_cat.id
        assert it.description == short_txt
        assert it.attributes["short_description"] == short_txt
        assert it.attributes["summary"] == long_summary

    edit_page = await c.get(f"/items/{item_id}?edit=1")
    assert edit_page.status_code == 200
    assert 'name="description"' in edit_page.text
    assert short_txt in edit_page.text
    assert 'name="attr_summary"' in edit_page.text
    assert "Second paragraph with detailed chapter overview." in edit_page.text

    new_short = "Updated concise teaser."
    new_summary = "Updated full blurb.\n\nWith multiple paragraphs preserved."
    upd = await c.post(
        f"/items/{item_id}/update",
        data={
            "name": "Fluent Python (2nd Ed.)",
            "description": new_short,
            "category_id": str(cs_cat.id),
            "attr_summary": new_summary,
            "attr_author": "Luciano Ramalho",
        },
        follow_redirects=False,
    )
    assert upd.status_code in (200, 303)

    async with session_maker() as session:
        it2 = await session.get(Item, item_id)
        assert it2 is not None
        assert it2.description == new_short
        assert it2.attributes["short_description"] == new_short
        assert it2.attributes["summary"] == new_summary


@pytest.mark.asyncio
async def test_literature_taxonomy_seed_idempotent(lit_env) -> None:
    """Seeding plugins/literature/categories.yaml is idempotent and loads all science/technical/music/fiction nodes."""
    from app.services import CategoryResolverService, InventoryService

    _c, session_maker, _tmp = lit_env
    async with session_maker() as session:
        await CategoryResolverService.seed_all_plugins(session)
        first_cats = await InventoryService.list_categories(session, plugin_type="literature")
        touched_second = await CategoryResolverService.seed_all_plugins(session)
        second_cats = await InventoryService.list_categories(session, plugin_type="literature")

    assert touched_second == 0
    assert len(first_cats) == len(second_cats)

    by_slug = {c.slug: c for c in second_cats}
    expected_parents = {
        "literature": None,
        "literature.science": "literature",
        "literature.science.physics": "literature.science",
        "literature.science.math": "literature.science",
        "literature.science.chemistry_bio": "literature.science",
        "literature.technical": "literature",
        "literature.technical.electronics": "literature.technical",
        "literature.technical.cs": "literature.technical",
        "literature.technical.mechanics": "literature.technical",
        "literature.technical.maker": "literature.technical",
        "literature.music": "literature",
        "literature.music.synth_audio_tech": "literature.music",
        "literature.manuals": "literature",
        "literature.education": "literature",
        "literature.non_fiction": "literature",
        "literature.travel": "literature",
        "literature.magazines": "literature",
        "literature.fiction": "literature",
        "literature.fiction.scifi": "literature.fiction",
        "literature.fiction.fantasy": "literature.fiction",
        "literature.fiction.crime": "literature.fiction",
        "literature.fiction.classics": "literature.fiction",
    }
    by_id = {c.id: c for c in second_cats}
    for slug, parent_slug in expected_parents.items():
        assert slug in by_slug, f"Missing seeded category {slug}"
        cat = by_slug[slug]
        assert cat.plugin_type == "literature"
        if parent_slug is None:
            assert cat.parent_id is None
        else:
            assert cat.parent_id is not None and by_id[cat.parent_id].slug == parent_slug


@pytest.mark.asyncio
async def test_literature_tags_auto_populate_save_edit_and_omni_search(
    lit_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISBN lookup normalizes/deduplicates tags; capture, edit, and omni-search all support attributes.tags."""
    from app.models import Item
    from app.routers import domain_plugins
    from app.services import CategoryResolverService, InventoryService

    c, session_maker, tmp = lit_env
    async with session_maker() as session:
        await CategoryResolverService.seed_all_plugins(session)
        lit_cats = await InventoryService.list_categories(session, plugin_type="literature")
        synth_cat = next(cat for cat in lit_cats if cat.slug == "literature.music.synth_audio_tech")

    async def fake_fetch_json(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        if "googleapis.com" in url:
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "Patch & Tweak",
                            "authors": ["Kim Bjørn"],
                            "categories": ["  Music ", "Synthesizer", "music", "Electronics"],
                            "description": "Exploring modular synthesis.",
                        }
                    }
                ]
            }
        return {}

    svc = LiteratureLookupService(
        fetch_json=fake_fetch_json,
        cache_dir=tmp / "tags_cache",
        covers_dir=tmp / "tags_covers",
        preferred_provider="google_books",
        merge_fallback=False,
        web_fallback="disabled",
    )
    monkeypatch.setattr(domain_plugins, "get_literature_lookup_service", lambda: svc)

    lookup_resp = await c.get("/api/v1/literature/isbn/9788799999507")
    assert lookup_resp.status_code == 200
    payload = lookup_resp.json()
    assert payload["category_slug"] == "literature.music.synth_audio_tech"
    assert payload["attributes"]["tags"] == ["music", "synthesizer", "electronics"]

    cap = await c.get("/items/capture?domain=literature")
    assert cap.status_code == 200
    assert 'id="literature-tags"' in cap.text

    res = await c.post(
        "/items/capture/literature",
        data={
            "title": "Patch & Tweak",
            "isbn": "9788799999507",
            "author": "Kim Bjørn",
            "category_id": str(synth_cat.id),
            "tags": " Music , Synthesizer, music, Eurorack ",
        },
        follow_redirects=False,
    )
    assert res.status_code in (200, 303)
    item_id = int(res.headers["location"].rsplit("/", 1)[-1].split("?")[0])

    async with session_maker() as session:
        it = await session.get(Item, item_id)
        assert it is not None
        assert it.attributes["tags"] == ["music", "synthesizer", "eurorack"]

    edit_page = await c.get(f"/items/{item_id}?edit=1")
    assert edit_page.status_code == 200
    assert 'name="attr_tags"' in edit_page.text
    assert "music, synthesizer, eurorack" in edit_page.text

    upd = await c.post(
        f"/items/{item_id}/update",
        data={
            "name": "Patch & Tweak",
            "category_id": str(synth_cat.id),
            "attr_tags": "Modular Synth, Eurorack, modular synth, Audio Electronics",
        },
        follow_redirects=False,
    )
    assert upd.status_code in (200, 303)

    async with session_maker() as session:
        it2 = await session.get(Item, item_id)
        assert it2 is not None
        assert it2.attributes["tags"] == ["modular synth", "eurorack", "audio electronics"]

    omni = await c.get("/omni-search?q=eurorack")
    assert omni.status_code == 200
    assert "Patch &amp; Tweak" in omni.text or "Patch & Tweak" in omni.text


@pytest.mark.asyncio
async def test_literature_full_page_layout_lending_move_and_electronics_unchanged(lit_env) -> None:
    """Full-page /items/{id} renders dedicated Literature layout, hides 0-qty bins & min-qty, supports move, and leaves electronics untouched."""
    from app.models import ItemStock, StorageLocation
    from app.services import CategoryResolverService, InventoryService

    c, session_maker, _tmp = lit_env
    async with session_maker() as session:
        await CategoryResolverService.seed_all_plugins(session)
        lit_cats = await InventoryService.list_categories(session, plugin_type="literature")
        synth_cat = next(cat for cat in lit_cats if cat.slug == "literature.music.synth_audio_tech")
        loc_a = StorageLocation(name="Shelf A1", code="BKR:LOC:901", hardware_config={"box": 1})
        loc_b = StorageLocation(name="Shelf B2", code="BKR:LOC:902")
        session.add_all([loc_a, loc_b])
        await session.commit()
        await session.refresh(loc_a)
        await session.refresh(loc_b)
        loc_a_id = loc_a.id
        loc_b_id = loc_b.id

        elec_item = await InventoryService.create_item(
            session,
            name="NE555P Timer",
            description="Precision timer IC",
            category_path=["ICs"],
            unit="pcs",
            min_quantity=5,
            attributes={"package": "DIP-8"},
            plugin_type="electronics",
            user_id=1,
        )
        elec_id = elec_item.id

    res = await c.post(
        "/items/capture/literature",
        data={
            "title": "The Synthesizer",
            "isbn": "9780195394894",
            "author": "Mark Vail",
            "publisher": "Oxford University Press",
            "year": "2014",
            "edition": "1st",
            "pages": "410",
            "language": "en",
            "category_id": str(synth_cat.id),
            "tags": "synthesizer, electronic music",
            "short_description": "Concise synthesizer history.",
            "summary": "Full blurb about electronic music instruments.",
            "storage_location_id": str(loc_a_id),
        },
        follow_redirects=False,
    )
    assert res.status_code in (200, 303)
    book_id = int(res.headers["location"].rsplit("/", 1)[-1].split("?")[0])

    # Move book from loc_a to loc_b using the dedicated endpoint
    mv = await c.post(
        f"/items/{book_id}/literature/location",
        data={"storage_location_id": str(loc_b_id)},
        follow_redirects=False,
    )
    assert mv.status_code in (200, 303)

    # Verify loc_a has 0.0 and loc_b has 1.0, and page hides loc_a (0 pcs)
    page = await c.get(f"/items/{book_id}")
    assert page.status_code == 200
    html = page.text
    specs_card = html.split('id="item-detail-specs-card"')[1].split("</aside>")[0]
    assert "Buch- / Dokumentdetails" in specs_card or "Book / Document Details" in specs_card
    assert "Technical Specifications" not in specs_card and "Technische Spezifikationen" not in specs_card
    assert "Global Min Quantity" not in specs_card and "Mindestbestand" not in specs_card
    assert "Stock Across Storage Locations" not in html and "Bestand nach Lagerorten" not in html
    assert "Verleih &amp; Standort" in html or "Lending &amp; Location" in html
    assert "Shelf B2" in html
    assert "BKR:LOC:902" in html
    loc_list_chunk = html.split('class="lit-location-list"')[1].split('id="lit-assign-move-btn"')[0]
    assert "Shelf B2" in loc_list_chunk
    assert "Shelf A1" not in loc_list_chunk  # 0-qty phantom row must not appear
    right_col = html.split('id="item-detail-right-col"')[1].split("</section>")[0]
    assert "0 pcs" not in right_col
    assert "−1" not in right_col
    assert "Full blurb about electronic music instruments." in html
    assert "Verleih- &amp; Standortverlauf" in html or "Lending &amp; Location History" in html
    assert '<details class="panel lit-history-details"' in html
    # Summary / Blurb must be first in the right column, followed by Lending & Location, then History
    pos_summary = right_col.index('data-testid="literature-summary-card"')
    pos_lending = right_col.index('data-testid="literature-lending-location-card"')
    pos_history = right_col.index('data-testid="literature-history-details"')
    assert pos_summary < pos_lending < pos_history
    assert "searchOmni($el.dataset.tag)" in html
    assert "Mark Vail · Oxford University Press · 2014 · 410 " in html

    # Edit mode still shows left column + Edit Book / Document form
    edit_page = await c.get(f"/items/{book_id}?edit=1")
    assert edit_page.status_code == 200
    assert "Buch- / Dokumentdetails" in edit_page.text or "Book / Document Details" in edit_page.text
    assert "Buch / Dokument bearbeiten" in edit_page.text or "Edit Book / Document" in edit_page.text

    # Electronics item uses unified Component Details left anchor and Technical Specifications on right
    elec_page = await c.get(f"/items/{elec_id}")
    assert elec_page.status_code == 200
    elec_specs = elec_page.text.split('id="item-detail-specs-card"')[1].split("</aside>")[0]
    elec_right = elec_page.text.split('id="item-detail-right-col"')[1].split("</section>")[0]
    assert "Buch- / Dokumentdetails" not in elec_specs and "Book / Document Details" not in elec_specs
    assert 'data-testid="literature-lending-location-card"' not in elec_page.text
    assert 'data-testid="item-specs-card"' in elec_right
    assert "Mindestbestand" in elec_right or "Global Min Quantity" in elec_right


async def test_literature_drawer_location_and_collapsed_shelf_map(lit_env) -> None:
    from app.models import Item, ItemStock, StorageLocation

    c, factory, _tmp = lit_env
    async with factory() as s:
        room = StorageLocation(name="Dadcave", code="BKR:LOC:910", hierarchy_type="room")
        s.add(room)
        await s.flush()

        shelf_unit = StorageLocation(
            name="Alex #1",
            code="BKR:LOC:911",
            parent_id=room.id,
            hierarchy_type="shelf",
            image_path="/uploads/locations/alex1.jpg",
        )
        old_loc = StorageLocation(
            name="Old Room Spot",
            code="BKR:LOC:912",
            parent_id=room.id,
            hierarchy_type="shelf",
        )
        s.add_all([shelf_unit, old_loc])
        await s.flush()

        active_shelf = StorageLocation(
            name="Shelf A1",
            code="BKR:LOC:913",
            parent_id=shelf_unit.id,
            hierarchy_type="shelf",
            visual_bbox={"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.25},
        )
        elec_bin1 = StorageLocation(
            name="Bin E1",
            code="BKR:LOC:914",
            parent_id=shelf_unit.id,
            hierarchy_type="bin",
            visual_bbox={"x": 0.1, "y": 0.4, "w": 0.4, "h": 0.2},
        )
        elec_bin2 = StorageLocation(
            name="Bin E2",
            code="BKR:LOC:915",
            parent_id=shelf_unit.id,
            hierarchy_type="bin",
        )
        s.add_all([active_shelf, elec_bin1, elec_bin2])
        await s.flush()

        book = Item(
            code="BKR:ITEM:910",
            name="The Art of Electronics",
            plugin_type="literature",
            attributes={"author": "Horowitz & Hill", "year": 2015},
        )
        resistor = Item(
            code="BKR:ITEM:911",
            name="10k 0805 Resistor",
            plugin_type="electronics",
            unit="pcs",
            min_quantity=10,
        )
        s.add_all([book, resistor])
        await s.flush()

        s.add_all([
            ItemStock(item_id=book.id, storage_location_id=old_loc.id, quantity=0),
            ItemStock(item_id=book.id, storage_location_id=active_shelf.id, quantity=1),
            ItemStock(item_id=resistor.id, storage_location_id=elec_bin1.id, quantity=25),
            ItemStock(item_id=resistor.id, storage_location_id=elec_bin2.id, quantity=0),
        ])
        await s.commit()
        book_id = book.id
        resistor_id = resistor.id
        active_shelf_id = active_shelf.id
        elec_bin1_id = elec_bin1.id

    book_drawer = await c.get(f"/items/{book_id}/drawer")
    assert book_drawer.status_code == 200
    b_html = book_drawer.text
    assert 'data-testid="literature-drawer-location-card"' in b_html
    assert 'action="/stocks/adjust"' not in b_html
    assert "btn-stepper" not in b_html
    assert "Old Room Spot" not in b_html
    assert "BKR:LOC:912" not in b_html
    assert "0 pcs" not in b_html
    assert "Dadcave › Alex #1 › Shelf A1" in b_html
    assert "BKR:LOC:913" in b_html
    assert '<details class="lit-shelf-map-details" data-testid="literature-shelf-map-details">' in b_html
    assert f'data-spotlight-location-id="{active_shelf_id}"' in b_html
    assert "(Alex #1)" in b_html
    # Unmapped PBL button is omitted on literature location row
    loc_card = b_html.split('data-testid="literature-drawer-location-card"')[1].split('class="drawer-spec-grid"')[0]
    assert 'class="pbl-trigger"' not in loc_card

    # Electronics drawer keeps stock bar, -1/+1 steppers, secondary 0-qty row, and open spotlight
    elec_drawer = await c.get(f"/items/{resistor_id}/drawer")
    assert elec_drawer.status_code == 200
    e_html = elec_drawer.text
    assert 'class="drawer-stock-bar"' in e_html
    assert 'action="/stocks/adjust"' in e_html
    assert "btn-stepper" in e_html
    assert "Bin E2" in e_html
    assert "lit-shelf-map-details" not in e_html
    assert f'data-spotlight-location-id="{elec_bin1_id}"' in e_html


# --------------------------------------------------------------------------- Parallel Tier 1-3 Fan-Out & Conditional Tier 4
async def test_parallel_tier1_to_3_fanout_handles_timeout_and_http_429(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio
    import httpx

    barrier = asyncio.Barrier(3)
    in_flight = 0
    max_in_flight = 0

    async def fetch_text(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> str:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.wait_for(barrier.wait(), timeout=1.0)
            raise httpx.ReadTimeout("DNB timed out")
        finally:
            in_flight -= 1

    async def fetch_json(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        nonlocal in_flight, max_in_flight
        if url == "https://www.googleapis.com/books/v1/volumes":
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.wait_for(barrier.wait(), timeout=1.0)
                req = httpx.Request("GET", url)
                resp = httpx.Response(429, request=req)
                raise httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp)
            finally:
                in_flight -= 1
        if "openlibrary.org/api/books" in url:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.wait_for(barrier.wait(), timeout=1.0)
                return {
                    "ISBN:9780134685991": {
                        "title": "Effective Java",
                        "authors": [{"name": "Joshua Bloch"}],
                        "publishers": [{"name": "Addison-Wesley"}],
                        "publish_date": "2018",
                        "number_of_pages": 412,
                        "description": "Best practices for the Java platform.",
                        "cover": {"large": "https://example.test/ej.jpg"},
                    }
                }
            finally:
                in_flight -= 1
        return {}

    async def fetch_bytes(url: str) -> bytes | None:
        return b"\xff\xd8\xff\xe0" + b"0" * 700 if "ej.jpg" in url else None

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_text=fetch_text,
        fetch_bytes=fetch_bytes,
        cache_dir=tmp_path / "c",
        covers_dir=tmp_path / "cv",
        preferred_provider="google_books",
        merge_fallback=True,
        web_fallback="disabled",
    )
    meta = await svc.lookup("9780134685991")
    assert max_in_flight == 3
    assert meta is not None
    assert meta["source"] == "openlibrary"
    assert meta["title"] == "Effective Java"
    assert meta["authors"] == ["Joshua Bloch"]
    assert meta["publisher"] == "Addison-Wesley"
    assert meta["cover_path"] == "covers/9780134685991.jpg"
    assert any("429" in rec.message for rec in caplog.records)


async def test_parallel_merge_priority_and_lossless_categories_subjects(tmp_path: Path) -> None:
    dnb_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
      <numberOfRecords>1</numberOfRecords>
      <records><record><recordData>
        <record xmlns="http://www.loc.gov/MARC21/slim">
          <datafield tag="100"><subfield code="a">DNB Author</subfield></datafield>
          <datafield tag="245"><subfield code="a">DNB Title</subfield></datafield>
          <datafield tag="264"><subfield code="b">DNB Verlag</subfield><subfield code="c">2023</subfield></datafield>
          <datafield tag="650"><subfield code="a">Python</subfield></datafield>
          <datafield tag="650"><subfield code="a">Softwarearchitektur</subfield></datafield>
        </record>
      </recordData></record></records>
    </searchRetrieveResponse>
    """

    async def fetch_text(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> str:
        return dnb_xml

    async def fetch_json(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        if "openlibrary.org/api/books" in url:
            return {
                "ISBN:9783836287456": {
                    "title": "OL Title",
                    "authors": [{"name": "OL Author"}],
                    "publishers": [{"name": "OL Verlag"}],
                    "number_of_pages": 512,
                    "subjects": [{"name": "Python"}, {"name": "Clean Code"}],
                }
            }
        if url == "https://www.googleapis.com/books/v1/volumes":
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "GB Title",
                            "authors": ["GB Author"],
                            "publisher": "GB Verlag",
                            "publishedDate": "2024",
                            "description": "GB Summary",
                            "categories": ["Computers / Programming"],
                            "imageLinks": {"thumbnail": "http://example.test/gb.jpg"},
                        }
                    }
                ]
            }
        return {}

    svc_dnb = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_text=fetch_text,
        cache_dir=tmp_path / "c1",
        covers_dir=tmp_path / "cv1",
        preferred_provider="dnb",
        merge_fallback=True,
        web_fallback="disabled",
    )
    meta_dnb = await svc_dnb.lookup("9783836287456")
    assert meta_dnb is not None
    assert meta_dnb["source"] == "dnb"
    assert meta_dnb["title"] == "DNB Title"
    assert meta_dnb["authors"] == ["DNB Author"]
    assert meta_dnb["publisher"] == "DNB Verlag"
    assert meta_dnb["year"] == "2023"
    assert meta_dnb["pages"] == 512
    assert meta_dnb["summary"] == "GB Summary"
    assert meta_dnb["cover_url"] == "https://example.test/gb.jpg"
    assert meta_dnb["categories"] == ["Computers / Programming"]
    assert meta_dnb["subjects"] == ["Python", "Softwarearchitektur", "Clean Code"]

    svc_gb = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_text=fetch_text,
        cache_dir=tmp_path / "c2",
        covers_dir=tmp_path / "cv2",
        preferred_provider="google_books",
        merge_fallback=True,
        web_fallback="disabled",
    )
    meta_gb = await svc_gb.lookup("9783836287456")
    assert meta_gb is not None
    assert meta_gb["source"] == "googlebooks"
    assert meta_gb["title"] == "GB Title"
    assert meta_gb["authors"] == ["GB Author"]
    assert meta_gb["publisher"] == "GB Verlag"
    assert meta_gb["year"] == "2024"
    assert meta_gb["pages"] == 512
    assert meta_gb["subjects"] == ["Python", "Clean Code", "Softwarearchitektur"]


async def test_tier4_isbn_de_skipped_when_complete_and_triggered_on_missing_cover_or_summary(
    tmp_path: Path,
) -> None:
    html_calls: list[str] = []

    async def fetch_html(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        html_calls.append(url)
        return (
            url,
            '<html><body>'
            '<img id="ISBNcover" data-big="https://buch.isbn.de/cover/9780134685991.jpg" alt="Book" />'
            '<meta property="og:description" content="Tier 4 scraped summary." />'
            '<span itemprop="publisher">Tier 4 Pub</span>'
            "</body></html>",
        )

    async def fetch_bytes(url: str) -> bytes | None:
        return b"\xff\xd8\xff\xe0" + b"0" * 700 if "cover" in url else None

    # 1. Complete Tier 1-3 result -> isbn.de is skipped
    async def fetch_json_complete(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        if url == "https://www.googleapis.com/books/v1/volumes":
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "Complete Book",
                            "authors": ["Author A"],
                            "publisher": "Pub A",
                            "publishedDate": "2022",
                            "pageCount": 300,
                            "description": "Complete summary.",
                            "imageLinks": {"thumbnail": "https://example.test/cover.jpg"},
                        }
                    }
                ]
            }
        return {}

    svc_complete = LiteratureLookupService(
        fetch_json=fetch_json_complete,
        fetch_html=fetch_html,
        fetch_bytes=fetch_bytes,
        cache_dir=tmp_path / "c1",
        covers_dir=tmp_path / "cv1",
        preferred_provider="google_books",
    )
    res_complete = await svc_complete.lookup("9780134685991")
    assert res_complete is not None
    assert res_complete["cover_path"] == "covers/9780134685991.jpg"
    assert html_calls == []

    # 2. Missing cover -> isbn.de is called
    async def fetch_json_no_cover(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        if url == "https://www.googleapis.com/books/v1/volumes":
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "No Cover Book",
                            "authors": ["Author B"],
                            "publisher": "Pub B",
                            "description": "Has summary.",
                        }
                    }
                ]
            }
        return {}

    svc_no_cover = LiteratureLookupService(
        fetch_json=fetch_json_no_cover,
        fetch_html=fetch_html,
        fetch_bytes=fetch_bytes,
        cache_dir=tmp_path / "c2",
        covers_dir=tmp_path / "cv2",
        preferred_provider="google_books",
    )
    res_no_cover = await svc_no_cover.lookup("9780134685991")
    assert res_no_cover is not None
    assert len(html_calls) == 1
    assert "isbn.de" in html_calls[0]
    assert res_no_cover["cover_url"] == "https://buch.isbn.de/cover/9780134685991.jpg"

    # 3. Missing summary -> isbn.de is called
    html_calls.clear()

    async def fetch_json_no_summary(url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        if url == "https://www.googleapis.com/books/v1/volumes":
            return {
                "items": [
                    {
                        "volumeInfo": {
                            "title": "No Summary Book",
                            "authors": ["Author C"],
                            "publisher": "Pub C",
                            "imageLinks": {"thumbnail": "https://example.test/cover.jpg"},
                        }
                    }
                ]
            }
        return {}

    svc_no_summary = LiteratureLookupService(
        fetch_json=fetch_json_no_summary,
        fetch_html=fetch_html,
        fetch_bytes=fetch_bytes,
        cache_dir=tmp_path / "c3",
        covers_dir=tmp_path / "cv3",
        preferred_provider="google_books",
    )
    res_no_summary = await svc_no_summary.lookup("9780134685991")
    assert res_no_summary is not None
    assert len(html_calls) == 1
    assert "isbn.de" in html_calls[0]
    assert res_no_summary["summary"] == "Tier 4 scraped summary."
