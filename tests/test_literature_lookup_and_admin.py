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


async def test_tier4_isbnsearch_org_parsing_and_alt_fallback(tmp_path: Path) -> None:
    async def fetch_json(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        return {}

    async def fetch_html(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        if "isbnsearch.org" in url:
            return (
                url,
                """
                <html><body>
                  <div id="book">
                    <div class="image">
                      <img src="https://images.isbndb.com/covers/12/9780134685991.jpg" alt="Effective Java" />
                    </div>
                    <div class="bookinfo">
                      <p><strong>Author:</strong> Joshua Bloch</p>
                      <p><strong>Publisher:</strong> Addison-Wesley</p>
                      <p><strong>Edition:</strong> 3rd Edition</p>
                      <p><strong>Published:</strong> 2018</p>
                      <p><strong>Pages:</strong> 416</p>
                    </div>
                  </div>
                </body></html>
                """,
            )
        return url, ""

    async def fetch_bytes(url: str) -> bytes | None:
        if "images.isbndb.com" in url:
            return b"\xff\xd8\xff\xe0" + b"1" * 700
        return None

    svc = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_html=fetch_html,
        fetch_bytes=fetch_bytes,
        cache_dir=tmp_path / "cache",
        covers_dir=tmp_path / "covers",
    )
    meta = await svc.lookup("9780134685991")
    assert meta is not None
    assert meta["source"] == "isbnsearch.org"
    assert meta["title"] == "Effective Java"
    assert meta["authors"] == ["Joshua Bloch"]
    assert meta["publisher"] == "Addison-Wesley"
    assert meta["edition"] == "3rd Edition"
    assert meta["year"] == "2018"
    assert meta["pages"] == 416
    assert meta["cover_url"] == "https://images.isbndb.com/covers/12/9780134685991.jpg"
    assert meta["cover_path"] == "covers/9780134685991.jpg"


async def test_tier4_automatic_order_by_isbn_region(tmp_path: Path) -> None:
    calls_de: list[str] = []
    calls_intl: list[str] = []

    async def fetch_json(_url: str, _params: dict[str, str], _headers: dict[str, str] | None = None) -> Any:
        return {}

    async def make_html_fetcher(log: list[str]):
        async def _fetch(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
            log.append(url)
            if "isbn.de" in url:
                return (
                    url,
                    '<img id="ISBNcover" src="https://buch.isbn.de/cover/x.jpg" alt="DE Book" />'
                    '<meta property="og:description" content="Desc" />'
                    '<span itemprop="publisher">Pub</span>'
                    '<span itemprop="bookEdition">1. Aufl.</span>',
                )
            return (
                url,
                '<div id="book"><div class="image"><img src="https://images.isbndb.com/covers/x.jpg" alt="Intl Book" /></div>'
                '<div class="bookinfo"><h1>Intl Book</h1><p>Publisher: OReilly</p><p>Edition: 2nd</p><p>Description: Great book</p></div></div>',
            )

        return _fetch

    # German ISBN (9783...) -> isbn.de first (and stops because all key fields are filled)
    svc_de = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_html=await make_html_fetcher(calls_de),
        fetch_bytes=lambda _u: __import__("asyncio").sleep(0, result=b"x" * 700),
        cache_dir=tmp_path / "c1",
        covers_dir=tmp_path / "cv1",
    )
    await svc_de.lookup("9783836287456")
    assert len(calls_de) == 1
    assert "isbn.de" in calls_de[0]

    # International ISBN (9780...) -> isbnsearch.org first
    svc_intl = LiteratureLookupService(
        fetch_json=fetch_json,
        fetch_html=await make_html_fetcher(calls_intl),
        fetch_bytes=lambda _u: __import__("asyncio").sleep(0, result=b"x" * 700),
        cache_dir=tmp_path / "c2",
        covers_dir=tmp_path / "cv2",
    )
    await svc_intl.lookup("9780134685991")
    assert len(calls_intl) == 1
    assert "isbnsearch.org" in calls_intl[0]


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

    # Configured order filters out unlisted domains
    order = _resolve_web_fallback_order(
        "9783836287456",
        configured_order=["evil.example.org", "amazon.de", "isbn.de"],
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
        assert cfg.web_fallback_order == ["isbnsearch.org", "isbn.de"]
