from __future__ import annotations

import pytest

from app.services.web_scraper_service import (
    WebScraperAllowlistError,
    WebScraperService,
    is_allowed_web_url,
)


def test_is_allowed_web_url_checks_scheme_allowlist_and_private_ips() -> None:
    allowed = ("example.org", "www.example.org")
    assert is_allowed_web_url("https://www.example.org/item/1", allowed) is True
    assert is_allowed_web_url("http://example.org/item/1", allowed) is True
    assert is_allowed_web_url("ftp://example.org/item/1", allowed) is False
    assert is_allowed_web_url("https://other.org/item/1", allowed) is False
    assert is_allowed_web_url("http://127.0.0.1:8000/", ("127.0.0.1",)) is False
    assert is_allowed_web_url("http://192.168.1.10/", ("192.168.1.10",)) is False


async def test_web_scraper_service_scrape_and_helpers() -> None:
    html_doc = """
    <html>
      <head>
        <link rel="canonical" href="https://www.example.org/canon" />
        <meta property="og:title" content="Widget Pro" />
        <meta name="description" content="Compact widget" />
        <script type="application/ld+json">{"@type": "Product", "name": "Widget Pro"}</script>
      </head>
      <body>
        <script>ignored_js();</script>
        <style>.ignored { color: red; }</style>
        <h1>Widget Pro</h1>
        <span itemprop="manufacturer">Acme</span>
        <p class="spec">Voltage: 5V</p>
      </body>
    </html>
    """

    async def fake_fetch(url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        return url, html_doc

    scraper = WebScraperService(allowed_hosts=("www.example.org",), fetch_html=fake_fetch)
    doc = await scraper.scrape("https://www.example.org/p/1")

    assert doc.canonical_url() == "https://www.example.org/canon"
    assert doc.meta("og:title") == "Widget Pro"
    assert doc.meta("description") == "Compact widget"
    assert doc.select_one("p.spec").get_text(strip=True) == "Voltage: 5V"
    assert doc.itemprop_all() == {"manufacturer": "Acme"}
    assert doc.json_ld() == [{"@type": "Product", "name": "Widget Pro"}]
    clean = doc.clean_text()
    assert "ignored_js" not in clean
    assert "Widget Pro" in clean
    assert "Voltage: 5V" in clean


async def test_web_scraper_service_blocks_disallowed_and_redirects() -> None:
    async def redirect_fetch(_url: str, _headers: dict[str, str] | None = None) -> tuple[str, str]:
        return "https://evil.example.net/phish", "<html></html>"

    scraper = WebScraperService(allowed_hosts=("www.example.org",), fetch_html=redirect_fetch)
    with pytest.raises(WebScraperAllowlistError):
        await scraper.scrape("https://other.example.com/item")

    with pytest.raises(WebScraperAllowlistError):
        await scraper.scrape("https://www.example.org/redirect")
