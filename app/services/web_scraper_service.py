from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup, Tag

HtmlFetcher = Callable[[str, dict[str, str] | None], Awaitable[tuple[str, str] | str]]
BytesFetcher = Callable[[str], Awaitable[bytes | None]]

DEFAULT_SCRAPER_USER_AGENT = "BEAKER-Inventory/1.0 (+https://github.com/mupplelabs/beaker)"
_SKIP_TEXT_TAGS = ("script", "style", "noscript", "svg")


class WebScraperAllowlistError(ValueError):
    """Raised when web scraping attempts to access a non-allowlisted domain."""


def _is_private_or_reserved_ip(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def is_allowed_web_url(url: str, allowed_hosts: Iterable[str]) -> bool:
    """Return True iff `url` uses HTTP(S) and targets a host in `allowed_hosts`."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or _is_private_or_reserved_ip(host):
        return False
    normalized = {h.strip().lower().rstrip(".") for h in allowed_hosts if h and h.strip()}
    return host in normalized


@dataclass(slots=True)
class ScrapedDocument:
    """Parsed HTML document with convenience helpers for metadata and text extraction."""

    url: str
    html: str
    soup: BeautifulSoup = field(repr=False)

    @classmethod
    def from_html(cls, url: str, html_text: str, *, parser: str = "html.parser") -> "ScrapedDocument":
        """Parse raw HTML into a ScrapedDocument using BeautifulSoup."""
        return cls(url=url, html=html_text, soup=BeautifulSoup(html_text or "", parser))

    def select_one(self, selector: str) -> Tag | None:
        return self.soup.select_one(selector)

    def select(self, selector: str) -> list[Tag]:
        return self.soup.select(selector)

    def meta(self, *names: str) -> str | None:
        """Return the first non-empty <meta> content matching any property/name/itemprop."""
        targets = {n.strip().lower() for n in names if n and n.strip()}
        if not targets:
            return None
        for tag in self.soup.find_all("meta"):
            content = str(tag.get("content") or "").strip()
            if not content:
                continue
            for attr in ("property", "name", "itemprop"):
                val = str(tag.get(attr) or "").strip().lower()
                if val in targets:
                    return content
        return None

    def canonical_url(self) -> str | None:
        """Return the href of <link rel="canonical"> if present."""
        for link in self.soup.find_all("link"):
            rel = link.get("rel")
            rels = [str(r).lower() for r in rel] if isinstance(rel, list) else [str(rel or "").lower()]
            if "canonical" in " ".join(rels):
                href = str(link.get("href") or "").strip()
                if href:
                    return href
        return None

    def itemprop_all(self) -> dict[str, str]:
        """Extract first-seen schema.org `itemprop` values from meta tags and elements."""
        result: dict[str, str] = {}
        for tag in self.soup.find_all(attrs={"itemprop": True}):
            key = str(tag.get("itemprop") or "").strip().lower()
            if not key or key in result:
                continue
            if tag.name == "meta":
                val = str(tag.get("content") or "").strip()
            elif tag.name == "img":
                val = str(tag.get("src") or "").strip()
            else:
                val = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()
            if val:
                result[key] = val
        return result

    def json_ld(self) -> list[dict[str, Any]]:
        """Parse all valid JSON-LD script blocks into a list of dicts."""
        items: list[dict[str, Any]] = []
        for script in self.soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
            raw = script.string or script.get_text()
            if not raw or not raw.strip():
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                items.append(parsed)
            elif isinstance(parsed, list):
                items.extend(entry for entry in parsed if isinstance(entry, dict))
        return items

    def clean_text(self, *, max_chars: int = 12000) -> str:
        """Return normalized visible text with script/style/svg tags stripped."""
        clone = BeautifulSoup(self.html or "", "html.parser")
        for tag in clone.find_all(_SKIP_TEXT_TAGS):
            tag.decompose()
        raw = clone.get_text("\n")
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        text = "\n".join(line for line in lines if line)
        return text[:max_chars] if max_chars > 0 else text


class WebScraperService:
    """Central allowlist-enforced HTTP + BeautifulSoup HTML scraper for BEAKER services."""

    def __init__(
        self,
        *,
        allowed_hosts: Iterable[str],
        fetch_html: HtmlFetcher | None = None,
        fetch_bytes: BytesFetcher | None = None,
        user_agent: str = DEFAULT_SCRAPER_USER_AGENT,
        timeout_seconds: float = 10.0,
        max_bytes: int = 2_000_000,
    ) -> None:
        self.allowed_hosts = frozenset(h.strip().lower().rstrip(".") for h in allowed_hosts if h and h.strip())
        self._fetch_html = fetch_html
        self._fetch_bytes = fetch_bytes
        self._user_agent = user_agent
        self._timeout_seconds = timeout_seconds
        self._max_bytes = max_bytes

    def is_allowed_url(self, url: str) -> bool:
        """Return True iff `url` targets an allowlisted public HTTP(S) host."""
        return is_allowed_web_url(url, self.allowed_hosts)

    async def _default_fetch_html(self, url: str, headers: dict[str, str]) -> tuple[str, str]:
        async with httpx.AsyncClient(timeout=self._timeout_seconds, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            if len(resp.content) > self._max_bytes:
                raise ValueError(f"Response exceeded max_bytes ({self._max_bytes}) for {url}")
            return str(resp.url), resp.text

    async def fetch_html(self, url: str, *, headers: dict[str, str] | None = None) -> tuple[str, str]:
        """Fetch HTML only from allowlisted domains and verify redirect targets."""
        if not self.is_allowed_url(url):
            raise WebScraperAllowlistError(f"Blocked non-allowlisted URL: {url}")

        merged_headers = {"User-Agent": self._user_agent, **(headers or {})}
        if self._fetch_html is not None:
            raw = await self._fetch_html(url, merged_headers)
        else:
            raw = await self._default_fetch_html(url, merged_headers)

        if isinstance(raw, tuple):
            final_url, html_text = str(raw[0] or url), str(raw[1] or "")
        else:
            final_url, html_text = url, str(raw or "")

        if not self.is_allowed_url(final_url):
            raise WebScraperAllowlistError(f"Blocked non-allowlisted redirect target: {final_url}")
        return final_url, html_text

    async def scrape(self, url: str, *, headers: dict[str, str] | None = None) -> ScrapedDocument:
        """Fetch an allowlisted URL and return a parsed ScrapedDocument."""
        final_url, html_text = await self.fetch_html(url, headers=headers)
        return ScrapedDocument.from_html(final_url, html_text)

    async def fetch_bytes(self, url: str, *, enforce_allowlist: bool = False) -> bytes | None:
        """Download binary content (e.g. cover image) with optional allowlist check."""
        if enforce_allowlist and not self.is_allowed_url(url):
            raise WebScraperAllowlistError(f"Blocked non-allowlisted URL: {url}")
        if self._fetch_bytes is not None:
            return await self._fetch_bytes(url)
        async with httpx.AsyncClient(timeout=min(self._timeout_seconds, 8.0), follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": self._user_agent})
            if resp.status_code != 200 or len(resp.content) > self._max_bytes:
                return None
            return resp.content
