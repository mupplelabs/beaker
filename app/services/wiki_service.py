from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
import logging
from pathlib import Path
import re
import unicodedata
from typing import Any, Callable

from markupsafe import Markup
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.config import get_settings
from app.models import (
    Item,
    Project,
    StorageLocation,
    WikiLink,
    WikiPage,
    WikiPageType,
    WikiTargetType,
    utcnow,
)
from app.services.hardware_service import LocationHardwareService
from app.services.inventory_service import InventoryService, ItemSummaryView

logger = logging.getLogger(__name__)

VALID_WIKI_PAGE_TYPES: tuple[str, ...] = tuple(pt.value for pt in WikiPageType)

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([^\[\]\r\n]+?)\]\]")
_FENCED_CODE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\r\n]+?)`")
_HEADING_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9_-]+")
_SLUG_DASH_RUN_RE = re.compile(r"-{2,}")


def slugify_wiki_id(raw: str, fallback: str = "note") -> str:
    """Normalize an arbitrary title or file stem into a safe, portable OKF wiki slug."""
    val = unicodedata.normalize("NFKD", (raw or "").strip())
    val = (
        val.replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("Ä", "ae")
        .replace("Ö", "oe")
        .replace("Ü", "ue")
        .replace("ß", "ss")
    )
    val = val.encode("ascii", "ignore").decode("ascii").lower()
    val = val.replace("/", "-").replace("\\", "-").replace(" ", "-")
    val = _SLUG_INVALID_RE.sub("-", val)
    val = _SLUG_DASH_RUN_RE.sub("-", val).strip("-_")
    if not val:
        return fallback
    return val[:140]


def normalize_page_type(raw: str | None) -> str:
    cand = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "note": WikiPageType.CIRCUIT_NOTE.value,
        "circuit": WikiPageType.CIRCUIT_NOTE.value,
        "repair": WikiPageType.REPAIR_LOG.value,
        "log": WikiPageType.REPAIR_LOG.value,
        "doc": WikiPageType.GUIDE.value,
        "manual": WikiPageType.GUIDE.value,
        "ref": WikiPageType.REFERENCE.value,
    }
    if cand in VALID_WIKI_PAGE_TYPES:
        return cand
    return aliases.get(cand, WikiPageType.CIRCUIT_NOTE.value)


def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
        items.extend(p for p in parts if p)
    elif isinstance(raw, (list, tuple, set)):
        for entry in raw:
            s = str(entry or "").strip()
            if s:
                items.append(s)
    deduped: list[str] = []
    seen: set[str] = set()
    for it in items:
        low = it.lower()
        if low not in seen:
            seen.add(low)
            deduped.append(it)
    return deduped


def _normalize_int_list(raw: Any) -> list[int]:
    if raw is None:
        return []
    raw_items: list[Any] = []
    if isinstance(raw, str):
        raw_items = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        raw_items = list(raw)
    elif isinstance(raw, int):
        raw_items = [raw]
    out: list[int] = []
    seen: set[int] = set()
    for val in raw_items:
        s = str(val).strip()
        if s.startswith(("item:", "project:", "loc:", "location:")):
            s = s.split(":", 1)[1].strip()
        if s.isdigit():
            num = int(s)
            if num > 0 and num not in seen:
                seen.add(num)
                out.append(num)
    return out


def _parse_iso_datetime(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return utcnow()


@dataclass(frozen=True)
class ParsedWikiLinkRef:
    target_type: str  # wiki | item | project | location
    target_id: str
    label: str | None = None


@dataclass
class ParsedWikiDocument:
    slug: str
    title: str
    page_type: str
    tags: list[str] = field(default_factory=list)
    linked_item_ids: list[int] = field(default_factory=list)
    linked_project_ids: list[int] = field(default_factory=list)
    linked_location_ids: list[int] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    updated_at: datetime = field(default_factory=utcnow)
    body: str = ""
    links: list[ParsedWikiLinkRef] = field(default_factory=list)


@dataclass
class WikiSearchHit:
    doc_id: str
    source_type: str  # wiki | user_guide
    slug: str
    title: str
    snippet_html: Markup
    tags: list[str]
    page_type: str
    updated_at: datetime | None = None
    rank: float = 0.0


@dataclass
class RenderedEntityCards:
    items: list[ItemSummaryView] = field(default_factory=list)
    projects: list[Project] = field(default_factory=list)
    locations: list[tuple[StorageLocation, str, bool]] = field(default_factory=list)


def parse_wikilink_token(token: str) -> ParsedWikiLinkRef | None:
    """Parse inner text of `[[...]]` into a typed wiki or entity link."""
    raw = (token or "").strip()
    if not raw:
        return None
    if "|" in raw:
        target_part, label_part = raw.split("|", 1)
        label = label_part.strip() or None
    else:
        target_part = raw
        label = None

    target_clean = target_part.strip()
    if not target_clean:
        return None

    if ":" in target_clean:
        prefix, rest = target_clean.split(":", 1)
        p_low = prefix.strip().lower()
        r_clean = rest.strip()
        if p_low == "item" and r_clean.isdigit():
            return ParsedWikiLinkRef(WikiTargetType.ITEM.value, str(int(r_clean)), label)
        if p_low in ("project", "proj") and r_clean.isdigit():
            return ParsedWikiLinkRef(WikiTargetType.PROJECT.value, str(int(r_clean)), label)
        if p_low in ("loc", "location", "bin") and r_clean.isdigit():
            return ParsedWikiLinkRef(WikiTargetType.LOCATION.value, str(int(r_clean)), label)
        if p_low == "wiki" and r_clean:
            slug = slugify_wiki_id(r_clean, fallback="")
            if slug:
                return ParsedWikiLinkRef(WikiTargetType.WIKI.value, slug, label or r_clean)

    slug = slugify_wiki_id(target_clean, fallback="")
    if not slug:
        return None
    return ParsedWikiLinkRef(WikiTargetType.WIKI.value, slug, label or target_clean)


def extract_wikilinks_from_body(body: str) -> list[ParsedWikiLinkRef]:
    """Extract all `[[...]]` wikilinks outside fenced and inline code blocks."""
    stripped = _FENCED_CODE_RE.sub("", body or "")
    stripped = _INLINE_CODE_RE.sub("", stripped)
    found: list[ParsedWikiLinkRef] = []
    seen: set[tuple[str, str]] = set()
    for match in _WIKILINK_RE.finditer(stripped):
        parsed = parse_wikilink_token(match.group(1))
        if parsed is None:
            continue
        key = (parsed.target_type, parsed.target_id)
        if key not in seen:
            seen.add(key)
            found.append(parsed)
    return found


class WikiIndexService:
    """
    OKF-aligned file-backed LMWiki & SQLite FTS5 knowledge base service (SPEC.md 5.4 & Module I).
    Plain Markdown files with YAML frontmatter under `./data/wiki/*.md` remain the single source of truth.
    """

    @staticmethod
    def get_wiki_dir() -> Path:
        wiki_dir = get_settings().wiki_dir
        wiki_dir.mkdir(parents=True, exist_ok=True)
        return wiki_dir

    @staticmethod
    def get_docs_dir() -> Path:
        return get_settings().docs_dir

    @classmethod
    def resolve_page_path(cls, slug: str) -> Path:
        safe_slug = slugify_wiki_id(slug, fallback="")
        if not safe_slug:
            raise ValueError("Invalid wiki page slug.")
        wiki_dir = cls.get_wiki_dir().resolve()
        candidate = (wiki_dir / f"{safe_slug}.md").resolve()
        if candidate.parent != wiki_dir:
            raise ValueError("Path traversal outside wiki directory is not allowed.")
        return candidate

    @staticmethod
    def parse_markdown_document(
        raw_text: str,
        *,
        fallback_slug: str = "note",
        fallback_mtime: datetime | None = None,
    ) -> ParsedWikiDocument:
        text_norm = (raw_text or "").replace("\r\n", "\n")
        meta: dict[str, Any] = {}
        body = text_norm

        fm_match = _FRONTMATTER_RE.match(text_norm)
        if fm_match:
            fm_raw, body_part = fm_match.group(1), fm_match.group(2)
            try:
                loaded = yaml.safe_load(fm_raw)
                if isinstance(loaded, dict):
                    meta = loaded
                    body = body_part
            except Exception as exc:
                logger.warning("Ignoring malformed YAML frontmatter for %s: %s", fallback_slug, exc)

        raw_id = str(meta.get("id") or meta.get("slug") or fallback_slug).strip()
        slug = slugify_wiki_id(raw_id, fallback=slugify_wiki_id(fallback_slug, fallback="note"))

        raw_title = str(meta.get("title") or "").strip()
        if not raw_title:
            h1 = _HEADING_H1_RE.search(body)
            if h1:
                raw_title = h1.group(1).strip()
            else:
                raw_title = slug.replace("-", " ").replace("_", " ").title()

        page_type = normalize_page_type(str(meta.get("type") or meta.get("page_type") or ""))
        tags = _normalize_str_list(meta.get("tags"))
        sources = _normalize_str_list(meta.get("sources"))

        entities_raw = meta.get("entities") if isinstance(meta.get("entities"), dict) else {}
        item_ids = _normalize_int_list(
            entities_raw.get("items", meta.get("linked_item_ids"))
        )
        project_ids = _normalize_int_list(
            entities_raw.get("projects", meta.get("linked_project_ids"))
        )
        location_ids = _normalize_int_list(
            entities_raw.get("locations", meta.get("linked_location_ids"))
        )

        inline_links = extract_wikilinks_from_body(body)
        link_map: dict[tuple[str, str], ParsedWikiLinkRef] = {
            (lnk.target_type, lnk.target_id): lnk for lnk in inline_links
        }

        for iid in item_ids:
            link_map.setdefault(
                (WikiTargetType.ITEM.value, str(iid)),
                ParsedWikiLinkRef(WikiTargetType.ITEM.value, str(iid)),
            )
        for pid in project_ids:
            link_map.setdefault(
                (WikiTargetType.PROJECT.value, str(pid)),
                ParsedWikiLinkRef(WikiTargetType.PROJECT.value, str(pid)),
            )
        for lid in location_ids:
            link_map.setdefault(
                (WikiTargetType.LOCATION.value, str(lid)),
                ParsedWikiLinkRef(WikiTargetType.LOCATION.value, str(lid)),
            )

        for (t_type, t_id) in link_map:
            if t_type == WikiTargetType.ITEM.value and t_id.isdigit():
                val = int(t_id)
                if val not in item_ids:
                    item_ids.append(val)
            elif t_type == WikiTargetType.PROJECT.value and t_id.isdigit():
                val = int(t_id)
                if val not in project_ids:
                    project_ids.append(val)
            elif t_type == WikiTargetType.LOCATION.value and t_id.isdigit():
                val = int(t_id)
                if val not in location_ids:
                    location_ids.append(val)

        updated_at = (
            _parse_iso_datetime(meta.get("updated_at"))
            if meta.get("updated_at")
            else (fallback_mtime or utcnow())
        )

        return ParsedWikiDocument(
            slug=slug,
            title=raw_title[:240],
            page_type=page_type,
            tags=tags,
            linked_item_ids=item_ids,
            linked_project_ids=project_ids,
            linked_location_ids=location_ids,
            sources=sources,
            updated_at=updated_at,
            body=body.strip("\n"),
            links=list(link_map.values()),
        )

    @staticmethod
    def serialize_markdown_document(doc: ParsedWikiDocument) -> str:
        """Serialize a `ParsedWikiDocument` with canonical OKF YAML frontmatter + Markdown body."""
        frontmatter: dict[str, Any] = {
            "id": doc.slug,
            "title": doc.title,
            "type": normalize_page_type(doc.page_type),
            "tags": list(doc.tags),
            "entities": {
                "items": list(doc.linked_item_ids),
                "projects": list(doc.linked_project_ids),
                "locations": list(doc.linked_location_ids),
            },
            "sources": list(doc.sources),
            "updated_at": doc.updated_at.astimezone(timezone.utc).isoformat(),
        }
        yaml_block = yaml.safe_dump(
            frontmatter,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        ).strip()
        clean_body = (doc.body or "").replace("\r\n", "\n").strip("\n")
        if clean_body:
            return f"---\n{yaml_block}\n---\n\n{clean_body}\n"
        return f"---\n{yaml_block}\n---\n"

    @classmethod
    async def _ensure_fts_table(cls, session: AsyncSession) -> None:
        await session.execute(
            text(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS document_index USING fts5(
                    doc_id UNINDEXED,
                    source_type UNINDEXED,
                    slug UNINDEXED,
                    title,
                    body,
                    tags,
                    tokenize='unicode61'
                )
                """
            )
        )

    @classmethod
    async def _upsert_fts_entry(
        cls,
        session: AsyncSession,
        *,
        doc_id: str,
        source_type: str,
        slug: str,
        title: str,
        body: str,
        tags: list[str],
    ) -> None:
        await cls._ensure_fts_table(session)
        await session.execute(
            text("DELETE FROM document_index WHERE doc_id = :doc_id"),
            {"doc_id": doc_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO document_index (doc_id, source_type, slug, title, body, tags)
                VALUES (:doc_id, :source_type, :slug, :title, :body, :tags)
                """
            ),
            {
                "doc_id": doc_id,
                "source_type": source_type,
                "slug": slug,
                "title": title,
                "body": body,
                "tags": " ".join(tags),
            },
        )

    @classmethod
    async def _upsert_parsed_page_in_db(
        cls,
        session: AsyncSession,
        doc: ParsedWikiDocument,
        *,
        file_mtime_ns: int = 0,
    ) -> WikiPage:
        page = await session.get(WikiPage, doc.slug)
        if page is None:
            page = WikiPage(
                slug=doc.slug,
                title=doc.title,
                page_type=doc.page_type,
                tags=list(doc.tags),
                linked_item_ids=list(doc.linked_item_ids),
                linked_project_ids=list(doc.linked_project_ids),
                linked_location_ids=list(doc.linked_location_ids),
                sources=list(doc.sources),
                file_mtime_ns=file_mtime_ns,
                updated_at=doc.updated_at,
            )
            session.add(page)
        else:
            page.title = doc.title
            page.page_type = doc.page_type
            page.tags = list(doc.tags)
            page.linked_item_ids = list(doc.linked_item_ids)
            page.linked_project_ids = list(doc.linked_project_ids)
            page.linked_location_ids = list(doc.linked_location_ids)
            page.sources = list(doc.sources)
            page.file_mtime_ns = file_mtime_ns
            page.updated_at = doc.updated_at

        await session.flush()

        await session.execute(
            delete(WikiLink).where(WikiLink.source_slug == doc.slug)
        )
        for lnk in doc.links:
            if lnk.target_type == WikiTargetType.WIKI.value and lnk.target_id == doc.slug:
                continue
            session.add(
                WikiLink(
                    source_slug=doc.slug,
                    target_type=lnk.target_type,
                    target_id=lnk.target_id,
                )
            )

        await cls._upsert_fts_entry(
            session,
            doc_id=f"wiki:{doc.slug}",
            source_type="wiki",
            slug=doc.slug,
            title=doc.title,
            body=doc.body,
            tags=doc.tags,
        )
        return page

    @classmethod
    async def sync_static_guides(cls, session: AsyncSession) -> int:
        """Index static app help guides (`docs/user_guide_{en,de}.md`) into SQLite FTS5."""
        await cls._ensure_fts_table(session)
        docs_dir = cls.get_docs_dir()
        indexed = 0
        for guide_slug in ("user_guide_en", "user_guide_de"):
            guide_path = docs_dir / f"{guide_slug}.md"
            doc_id = f"guide:{guide_slug}"
            if not guide_path.exists():
                await session.execute(
                    text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                    {"doc_id": doc_id},
                )
                continue
            raw_md = guide_path.read_text(encoding="utf-8")
            parsed = cls.parse_markdown_document(raw_md, fallback_slug=guide_slug)
            await cls._upsert_fts_entry(
                session,
                doc_id=doc_id,
                source_type="user_guide",
                slug=guide_slug,
                title=parsed.title,
                body=parsed.body,
                tags=parsed.tags,
            )
            indexed += 1
        return indexed

    @classmethod
    async def sync_all(cls, session: AsyncSession, *, force: bool = False) -> dict[str, int]:
        """
        Synchronize `./data/wiki/*.md` files and static user guides (`docs/user_guide_{en,de}.md`)
        into `WikiPage`, `WikiLink`, and SQLite FTS5 `document_index`.
        """
        await cls._ensure_fts_table(session)
        wiki_dir = cls.get_wiki_dir()
        existing_pages = {
            p.slug: p
            for p in (await session.execute(select(WikiPage))).scalars().all()
        }

        disk_slugs: set[str] = set()
        synced_pages = 0

        for md_file in sorted(wiki_dir.glob("*.md")):
            if md_file.name.startswith((".", "_")):
                continue
            try:
                stat = md_file.stat()
                mtime_ns = int(stat.st_mtime_ns)
                mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                raw_text = md_file.read_text(encoding="utf-8")
                parsed = cls.parse_markdown_document(
                    raw_text,
                    fallback_slug=md_file.stem,
                    fallback_mtime=mtime_dt,
                )
                file_slug = slugify_wiki_id(md_file.stem, fallback=parsed.slug)
                parsed.slug = file_slug
                disk_slugs.add(file_slug)

                prev = existing_pages.get(file_slug)
                if not force and prev is not None and prev.file_mtime_ns == mtime_ns and mtime_ns > 0:
                    continue

                await cls._upsert_parsed_page_in_db(
                    session,
                    parsed,
                    file_mtime_ns=mtime_ns,
                )
                synced_pages += 1
            except Exception as exc:
                logger.warning("Failed to sync wiki file %s: %s", md_file, exc)

        # Prune DB rows whose `.md` file was deleted from disk
        removed = 0
        for stale_slug in set(existing_pages.keys()) - disk_slugs:
            await session.execute(
                delete(WikiLink).where(WikiLink.source_slug == stale_slug)
            )
            await session.execute(
                delete(WikiPage).where(WikiPage.slug == stale_slug)
            )
            await session.execute(
                text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                {"doc_id": f"wiki:{stale_slug}"},
            )
            removed += 1

        guides_count = await cls.sync_static_guides(session)
        await session.commit()
        return {
            "synced_pages": synced_pages,
            "total_pages": len(disk_slugs),
            "removed_pages": removed,
            "guides_indexed": guides_count,
        }

    @classmethod
    def read_page_document(cls, slug: str) -> ParsedWikiDocument | None:
        try:
            md_path = cls.resolve_page_path(slug)
        except ValueError:
            return None
        if not md_path.exists():
            return None
        stat = md_path.stat()
        mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        doc = cls.parse_markdown_document(
            md_path.read_text(encoding="utf-8"),
            fallback_slug=md_path.stem,
            fallback_mtime=mtime_dt,
        )
        doc.slug = slugify_wiki_id(md_path.stem, fallback=doc.slug)
        return doc

    @classmethod
    def read_static_guide(cls, guide_slug: str) -> ParsedWikiDocument | None:
        if guide_slug not in ("user_guide_en", "user_guide_de"):
            return None
        guide_path = cls.get_docs_dir() / f"{guide_slug}.md"
        if not guide_path.exists():
            return None
        doc = cls.parse_markdown_document(
            guide_path.read_text(encoding="utf-8"),
            fallback_slug=guide_slug,
        )
        doc.slug = guide_slug
        return doc

    @classmethod
    async def save_page(
        cls,
        session: AsyncSession,
        *,
        title: str,
        body: str,
        slug: str | None = None,
        original_slug: str | None = None,
        page_type: str = WikiPageType.CIRCUIT_NOTE.value,
        tags: list[str] | str | None = None,
        linked_item_ids: list[int] | str | None = None,
        linked_project_ids: list[int] | str | None = None,
        linked_location_ids: list[int] | str | None = None,
        sources: list[str] | str | None = None,
    ) -> WikiPage:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Title must not be empty.")

        resolved_slug = slugify_wiki_id(slug or clean_title, fallback="note")
        md_path = cls.resolve_page_path(resolved_slug)

        # Build merged document (frontmatter metadata + inline wikilinks from body)
        draft_doc = ParsedWikiDocument(
            slug=resolved_slug,
            title=clean_title[:240],
            page_type=normalize_page_type(page_type),
            tags=_normalize_str_list(tags),
            linked_item_ids=_normalize_int_list(linked_item_ids),
            linked_project_ids=_normalize_int_list(linked_project_ids),
            linked_location_ids=_normalize_int_list(linked_location_ids),
            sources=_normalize_str_list(sources),
            updated_at=utcnow(),
            body=(body or "").replace("\r\n", "\n").strip("\n"),
        )
        serialized = cls.serialize_markdown_document(draft_doc)
        final_doc = cls.parse_markdown_document(serialized, fallback_slug=resolved_slug)
        final_doc.slug = resolved_slug
        serialized = cls.serialize_markdown_document(final_doc)

        # Handle slug rename cleanly on disk & in SQLite
        orig_clean = slugify_wiki_id(original_slug, fallback="") if original_slug else ""
        if orig_clean and orig_clean != resolved_slug:
            old_path = cls.resolve_page_path(orig_clean)
            if old_path.exists():
                old_path.unlink()
            await session.execute(delete(WikiLink).where(WikiLink.source_slug == orig_clean))
            await session.execute(delete(WikiPage).where(WikiPage.slug == orig_clean))
            await session.execute(
                text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                {"doc_id": f"wiki:{orig_clean}"},
            )

        tmp_path = md_path.with_suffix(".md.tmp")
        tmp_path.write_text(serialized, encoding="utf-8")
        tmp_path.replace(md_path)
        mtime_ns = int(md_path.stat().st_mtime_ns)

        page = await cls._upsert_parsed_page_in_db(
            session,
            final_doc,
            file_mtime_ns=mtime_ns,
        )
        await session.commit()
        await session.refresh(page)
        return page

    @classmethod
    async def delete_page(cls, session: AsyncSession, slug: str) -> bool:
        safe_slug = slugify_wiki_id(slug, fallback="")
        if not safe_slug:
            return False
        md_path = cls.resolve_page_path(safe_slug)
        existed = md_path.exists()
        if existed:
            md_path.unlink()

        page = await session.get(WikiPage, safe_slug)
        await session.execute(delete(WikiLink).where(WikiLink.source_slug == safe_slug))
        if page is not None:
            existed = True
            await session.delete(page)
        await cls._ensure_fts_table(session)
        await session.execute(
            text("DELETE FROM document_index WHERE doc_id = :doc_id"),
            {"doc_id": f"wiki:{safe_slug}"},
        )
        await session.commit()
        return existed

    @classmethod
    async def import_markdown_file(
        cls,
        session: AsyncSession,
        *,
        filename: str,
        content_text: str,
        overwrite: bool = True,
    ) -> WikiPage:
        """Import an uploaded `.md` / `.markdown` file, parsing OKF YAML frontmatter if present."""
        clean_name = Path(filename or "imported-note.md").name
        ext = Path(clean_name).suffix.lower()
        if ext and ext not in (".md", ".markdown", ".txt"):
            raise ValueError("Unsupported file extension. Please upload a .md or .markdown file.")

        stem = Path(clean_name).stem or "imported-note"
        parsed = cls.parse_markdown_document(content_text, fallback_slug=stem)
        target_slug = parsed.slug

        if not overwrite:
            base_slug = target_slug
            suffix = 2
            while cls.resolve_page_path(target_slug).exists():
                target_slug = f"{base_slug}-{suffix}"
                suffix += 1

        return await cls.save_page(
            session,
            slug=target_slug,
            title=parsed.title,
            body=parsed.body,
            page_type=parsed.page_type,
            tags=parsed.tags,
            linked_item_ids=parsed.linked_item_ids,
            linked_project_ids=parsed.linked_project_ids,
            linked_location_ids=parsed.linked_location_ids,
            sources=parsed.sources,
        )

    @classmethod
    def export_markdown_file(cls, slug: str) -> tuple[str, str] | None:
        """Return `(download_filename, canonical_okf_markdown)` for 1-click `.md` export."""
        doc = cls.read_page_document(slug)
        if doc is None:
            return None
        return (f"{doc.slug}.md", cls.serialize_markdown_document(doc))

    @classmethod
    async def propose_wiki_page(
        cls,
        session: AsyncSession,
        *,
        title: str,
        body: str,
        page_type: str = WikiPageType.CIRCUIT_NOTE.value,
        tags: list[str] | None = None,
        linked_item_ids: list[int] | None = None,
        linked_project_ids: list[int] | None = None,
        linked_location_ids: list[int] | None = None,
        sources: list[str] | None = None,
        commit_immediately: bool = False,
    ) -> ParsedWikiDocument | WikiPage:
        """Prepare or persist a structured wiki draft (used by Beaker Assistant & quick templates)."""
        slug = slugify_wiki_id(title, fallback="draft-note")
        if commit_immediately:
            return await cls.save_page(
                session,
                slug=slug,
                title=title,
                body=body,
                page_type=page_type,
                tags=tags,
                linked_item_ids=linked_item_ids,
                linked_project_ids=linked_project_ids,
                linked_location_ids=linked_location_ids,
                sources=sources,
            )
        return ParsedWikiDocument(
            slug=slug,
            title=title,
            page_type=normalize_page_type(page_type),
            tags=_normalize_str_list(tags),
            linked_item_ids=_normalize_int_list(linked_item_ids),
            linked_project_ids=_normalize_int_list(linked_project_ids),
            linked_location_ids=_normalize_int_list(linked_location_ids),
            sources=_normalize_str_list(sources),
            updated_at=utcnow(),
            body=body,
        )

    @staticmethod
    def build_fts5_match_query(raw_query: str) -> str:
        """Convert arbitrary user search input into a syntax-error-proof SQLite FTS5 prefix query."""
        tokens = re.findall(r"[\w]+", (raw_query or "").strip(), flags=re.UNICODE)
        clean_tokens = [tok.replace('"', "") for tok in tokens if tok.replace('"', "")]
        if not clean_tokens:
            return ""
        return " AND ".join(f'"{tok}"*' for tok in clean_tokens[:12])

    @classmethod
    async def list_pages(
        cls,
        session: AsyncSession,
        *,
        page_type: str | None = None,
        tag: str | None = None,
    ) -> list[WikiPage]:
        stmt = select(WikiPage).order_by(WikiPage.updated_at.desc(), WikiPage.title.asc())
        if page_type and page_type in VALID_WIKI_PAGE_TYPES:
            stmt = stmt.where(WikiPage.page_type == page_type)
        pages = list((await session.execute(stmt)).scalars().all())
        if tag and tag.strip():
            needle = tag.strip().lower()
            pages = [p for p in pages if any(str(t).lower() == needle for t in (p.tags or []))]
        return pages

    @classmethod
    async def list_all_tags(cls, session: AsyncSession) -> list[tuple[str, int]]:
        pages = (await session.execute(select(WikiPage))).scalars().all()
        counts: dict[str, int] = {}
        display: dict[str, str] = {}
        for p in pages:
            for t_val in p.tags or []:
                s = str(t_val).strip()
                if not s:
                    continue
                low = s.lower()
                counts[low] = counts.get(low, 0) + 1
                display.setdefault(low, s)
        return [
            (display[k], counts[k])
            for k in sorted(counts.keys(), key=lambda x: (-counts[x], x))
        ]

    @classmethod
    async def search_knowledge(
        cls,
        session: AsyncSession,
        query: str,
        *,
        source_type: str | None = None,
        page_type: str | None = None,
        tag: str | None = None,
        limit: int = 30,
    ) -> list[WikiSearchHit]:
        """Full-text search across LMWiki pages and static app user guides via SQLite FTS5."""
        await cls._ensure_fts_table(session)
        fts_expr = cls.build_fts5_match_query(query)
        if not fts_expr:
            return []

        params: dict[str, Any] = {"fts_query": fts_expr, "lim": max(1, min(limit, 100))}
        where_clauses = ["document_index MATCH :fts_query"]
        if source_type in ("wiki", "user_guide"):
            where_clauses.append("source_type = :source_type")
            params["source_type"] = source_type

        sql = f"""
            SELECT
                doc_id,
                source_type,
                slug,
                title,
                snippet(document_index, 4, '[[MARK_OPEN]]', '[[MARK_CLOSE]]', ' … ', 24) AS snip,
                tags,
                bm25(document_index, 0.0, 0.0, 0.0, 5.0, 1.0, 2.5) AS score
            FROM document_index
            WHERE {' AND '.join(where_clauses)}
            ORDER BY score ASC
            LIMIT :lim
        """
        rows = (await session.execute(text(sql), params)).all()
        wiki_slugs = [str(r[2]) for r in rows if r[1] == "wiki"]
        pages_by_slug: dict[str, WikiPage] = {}
        if wiki_slugs:
            page_rows = (
                await session.execute(select(WikiPage).where(WikiPage.slug.in_(wiki_slugs)))
            ).scalars().all()
            pages_by_slug = {p.slug: p for p in page_rows}

        tag_needle = tag.strip().lower() if (tag and tag.strip()) else ""
        hits: list[WikiSearchHit] = []
        for doc_id, s_type, slug, title, raw_snip, raw_tags, score in rows:
            page_obj = pages_by_slug.get(slug) if s_type == "wiki" else None
            eff_type = page_obj.page_type if page_obj is not None else "guide"
            if page_type and page_type in VALID_WIKI_PAGE_TYPES:
                if s_type != "wiki" or eff_type != page_type:
                    continue
            eff_tags = (
                list(page_obj.tags or [])
                if page_obj is not None
                else [t for t in str(raw_tags or "").split() if t]
            )
            if tag_needle and not any(t.lower() == tag_needle for t in eff_tags):
                continue

            escaped_snip = escape(str(raw_snip or ""))
            safe_snip = Markup(
                escaped_snip.replace("[[MARK_OPEN]]", "<mark>").replace("[[MARK_CLOSE]]", "</mark>")
            )
            hits.append(
                WikiSearchHit(
                    doc_id=str(doc_id),
                    source_type=str(s_type),
                    slug=str(slug),
                    title=str(title),
                    snippet_html=safe_snip,
                    tags=eff_tags,
                    page_type=eff_type,
                    updated_at=page_obj.updated_at if page_obj is not None else None,
                    rank=float(score or 0.0),
                )
            )
        return hits

    @classmethod
    async def get_backlinks_for_page(cls, session: AsyncSession, target_slug: str) -> list[WikiPage]:
        clean = slugify_wiki_id(target_slug, fallback="")
        if not clean:
            return []
        stmt = (
            select(WikiPage)
            .join(WikiLink, WikiLink.source_slug == WikiPage.slug)
            .where(
                WikiLink.target_type == WikiTargetType.WIKI.value,
                WikiLink.target_id == clean,
                WikiPage.slug != clean,
            )
            .order_by(WikiPage.updated_at.desc(), WikiPage.title.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        deduped: list[WikiPage] = []
        seen: set[str] = set()
        for p in rows:
            if p.slug not in seen:
                seen.add(p.slug)
                deduped.append(p)
        return deduped

    @classmethod
    async def get_pages_for_entity(
        cls,
        session: AsyncSession,
        target_type: str,
        entity_id: int,
    ) -> list[WikiPage]:
        if target_type not in (
            WikiTargetType.ITEM.value,
            WikiTargetType.PROJECT.value,
            WikiTargetType.LOCATION.value,
        ):
            return []
        stmt = (
            select(WikiPage)
            .join(WikiLink, WikiLink.source_slug == WikiPage.slug)
            .where(
                WikiLink.target_type == target_type,
                WikiLink.target_id == str(int(entity_id)),
            )
            .order_by(WikiPage.updated_at.desc(), WikiPage.title.asc())
        )
        rows = (await session.execute(stmt)).scalars().all()
        deduped: list[WikiPage] = []
        seen: set[str] = set()
        for p in rows:
            if p.slug not in seen:
                seen.add(p.slug)
                deduped.append(p)
        return deduped

    @classmethod
    async def render_markdown_with_entities(
        cls,
        session: AsyncSession,
        body: str,
        *,
        extra_item_ids: list[int] | None = None,
        extra_project_ids: list[int] | None = None,
        extra_location_ids: list[int] | None = None,
        locale: str = "en",
        t: Callable[..., str] | None = None,
    ) -> tuple[Markup, RenderedEntityCards]:
        """
        Render Markdown body into safe HTML while resolving `[[slug]]`, `[[item:<id>]]`,
        `[[project:<id>]]`, and `[[loc:<id>]]` references against live SQLite entities.
        """
        inline_links = extract_wikilinks_from_body(body or "")
        item_ids = list(dict.fromkeys([*(extra_item_ids or [])]))
        project_ids = list(dict.fromkeys([*(extra_project_ids or [])]))
        location_ids = list(dict.fromkeys([*(extra_location_ids or [])]))
        wiki_slugs: list[str] = []

        for lnk in inline_links:
            if lnk.target_type == WikiTargetType.ITEM.value and lnk.target_id.isdigit():
                iid = int(lnk.target_id)
                if iid not in item_ids:
                    item_ids.append(iid)
            elif lnk.target_type == WikiTargetType.PROJECT.value and lnk.target_id.isdigit():
                pid = int(lnk.target_id)
                if pid not in project_ids:
                    project_ids.append(pid)
            elif lnk.target_type == WikiTargetType.LOCATION.value and lnk.target_id.isdigit():
                lid = int(lnk.target_id)
                if lid not in location_ids:
                    location_ids.append(lid)
            elif lnk.target_type == WikiTargetType.WIKI.value:
                if lnk.target_id not in wiki_slugs:
                    wiki_slugs.append(lnk.target_id)

        existing_wiki: dict[str, WikiPage] = {}
        if wiki_slugs:
            w_rows = (
                await session.execute(select(WikiPage).where(WikiPage.slug.in_(wiki_slugs)))
            ).scalars().all()
            existing_wiki = {p.slug: p for p in w_rows}

        item_summaries: dict[int, ItemSummaryView] = {}
        for iid in item_ids:
            summ = await InventoryService.get_item_summary(session, iid, locale=locale)
            if summ is not None:
                item_summaries[iid] = summ

        projects_by_id: dict[int, Project] = {}
        if project_ids:
            p_rows = (
                await session.execute(select(Project).where(Project.id.in_(project_ids)))
            ).scalars().all()
            projects_by_id = {p.id: p for p in p_rows if p.id is not None}

        locations_by_id: dict[int, StorageLocation] = {}
        loc_crumbs: dict[int, str] = {}
        hw_capable_locs: set[int] = set()
        if location_ids:
            loc_crumbs = await InventoryService.build_location_breadcrumbs(session)
            hw_cfg = await LocationHardwareService.get_effective_config(session)
            l_rows = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.id.in_(location_ids))
                )
            ).scalars().all()
            for loc in l_rows:
                if loc.id is not None:
                    locations_by_id[loc.id] = loc
                    if LocationHardwareService.resolve_target(loc, hw_cfg) is not None:
                        hw_capable_locs.add(loc.id)

        def _render_wikilink_chip(raw_inner: str) -> str:
            parsed = parse_wikilink_token(raw_inner)
            if parsed is None:
                return escape(f"[[{raw_inner}]]")

            if parsed.target_type == WikiTargetType.ITEM.value:
                iid = int(parsed.target_id)
                summ = item_summaries.get(iid)
                if summ is not None:
                    lbl = escape(parsed.label or summ.item.name)
                    qty_txt = (
                        str(int(summ.total_quantity))
                        if float(summ.total_quantity).is_integer()
                        else f"{summ.total_quantity:.2f}".rstrip("0").rstrip(".")
                    )
                    stock_cls = "wiki-entity-chip-warn" if summ.is_low_stock else "wiki-entity-chip-ok"
                    return (
                        f'<a href="/items/{iid}" '
                        f'hx-get="/items/{iid}/drawer" hx-target="#item-detail-drawer-body" hx-swap="innerHTML" '
                        f'onclick="window.dispatchEvent(new CustomEvent(\'open-item-drawer\'))" '
                        f'class="wiki-entity-chip wiki-entity-item {stock_cls}" '
                        f'data-entity-type="item" data-entity-id="{iid}">'
                        f'<span class="wiki-chip-prefix mono">ITEM</span>'
                        f'<span>{lbl}</span>'
                        f'<span class="wiki-chip-meta mono">{escape(qty_txt)} {escape(summ.item.unit)}</span>'
                        f"</a>"
                    )
                missing_lbl = escape(parsed.label or f"item:{iid}")
                return (
                    f'<span class="wiki-entity-chip wiki-entity-missing mono" '
                    f'data-entity-type="item" data-entity-id="{iid}">[[{missing_lbl}]]</span>'
                )

            if parsed.target_type == WikiTargetType.PROJECT.value:
                pid = int(parsed.target_id)
                proj = projects_by_id.get(pid)
                if proj is not None:
                    lbl = escape(parsed.label or proj.name)
                    return (
                        f'<a href="/projects/{pid}" class="wiki-entity-chip wiki-entity-project" '
                        f'data-entity-type="project" data-entity-id="{pid}">'
                        f'<span class="wiki-chip-prefix mono">PROJ</span>'
                        f"<span>{lbl}</span>"
                        f'<span class="wiki-chip-meta mono">{escape(proj.status.value)}</span>'
                        f"</a>"
                    )
                missing_lbl = escape(parsed.label or f"project:{pid}")
                return (
                    f'<span class="wiki-entity-chip wiki-entity-missing mono" '
                    f'data-entity-type="project" data-entity-id="{pid}">[[{missing_lbl}]]</span>'
                )

            if parsed.target_type == WikiTargetType.LOCATION.value:
                lid = int(parsed.target_id)
                loc = locations_by_id.get(lid)
                if loc is not None:
                    crumb = loc_crumbs.get(lid) or loc.name
                    lbl = escape(parsed.label or crumb)
                    code_txt = escape(loc.code or f"#{lid}")
                    return (
                        f'<a href="/locations/{lid}" class="wiki-entity-chip wiki-entity-location" '
                        f'data-entity-type="location" data-entity-id="{lid}">'
                        f'<span class="wiki-chip-prefix mono">BIN</span>'
                        f"<span>{lbl}</span>"
                        f'<span class="wiki-chip-meta mono">{code_txt}</span>'
                        f"</a>"
                    )
                missing_lbl = escape(parsed.label or f"loc:{lid}")
                return (
                    f'<span class="wiki-entity-chip wiki-entity-missing mono" '
                    f'data-entity-type="location" data-entity-id="{lid}">[[{missing_lbl}]]</span>'
                )

            # Standard [[slug]] wiki page link
            w_page = existing_wiki.get(parsed.target_id)
            if w_page is not None:
                lbl = escape(parsed.label or w_page.title)
                return (
                    f'<a href="/wiki/{escape(w_page.slug)}" class="wiki-link-pill" '
                    f'data-wiki-slug="{escape(w_page.slug)}">{lbl}</a>'
                )
            if parsed.target_id in ("user_guide_en", "user_guide_de"):
                lbl = escape(parsed.label or parsed.target_id)
                return f'<a href="/wiki/guide/{escape(parsed.target_id)}" class="wiki-link-pill">{lbl}</a>'

            lbl_raw = parsed.label or parsed.target_id.replace("-", " ").title()
            lbl = escape(lbl_raw)
            return (
                f'<a href="/wiki/new?slug={escape(parsed.target_id)}" '
                f'class="wiki-link-pill wiki-link-missing" '
                f'data-wiki-slug="{escape(parsed.target_id)}">{lbl} +</a>'
            )

        html_out = _render_markdown_blocks(body or "", _render_wikilink_chip)
        entity_cards = RenderedEntityCards(
            items=[item_summaries[iid] for iid in item_ids if iid in item_summaries],
            projects=[projects_by_id[pid] for pid in project_ids if pid in projects_by_id],
            locations=[
                (
                    locations_by_id[lid],
                    loc_crumbs.get(lid) or locations_by_id[lid].name,
                    lid in hw_capable_locs,
                )
                for lid in location_ids
                if lid in locations_by_id
            ],
        )
        return Markup(html_out), entity_cards


def _is_safe_href(raw_url: str) -> bool:
    url = (raw_url or "").strip()
    if not url:
        return False
    low = url.lower()
    if low.startswith(("http://", "https://", "mailto:", "/", "#", "./")):
        return True
    if ":" not in url:
        return True
    return False


def _render_inline_markdown(text_line: str, wikilink_renderer: Callable[[str], str]) -> str:
    """Escape HTML and render inline code, wikilinks, links, bold, italic, and strikethrough."""
    placeholders: dict[str, str] = {}
    seq = 0

    def _stash(fragment_html: str) -> str:
        nonlocal seq
        seq += 1
        token = f"\x00PH{seq}\x00"
        placeholders[token] = fragment_html
        return token

    # 1. Stash inline code spans first so inner brackets/asterisks stay untouched
    def _repl_code(m: re.Match[str]) -> str:
        return _stash(f'<code class="mono">{escape(m.group(1))}</code>')

    work = _INLINE_CODE_RE.sub(_repl_code, text_line)

    # 2. Stash [[...]] wikilinks & entity chips
    def _repl_wiki(m: re.Match[str]) -> str:
        return _stash(wikilink_renderer(m.group(1)))

    work = _WIKILINK_RE.sub(_repl_wiki, work)

    # 3. Stash standard Markdown links [label](url)
    def _repl_md_link(m: re.Match[str]) -> str:
        lbl = escape(m.group(1))
        href_raw = m.group(2).strip()
        if not _is_safe_href(href_raw):
            return escape(m.group(0))
        href = escape(href_raw, quote=True)
        ext_attrs = (
            ' target="_blank" rel="noopener noreferrer"'
            if href_raw.lower().startswith(("http://", "https://"))
            else ""
        )
        return _stash(f'<a href="{href}"{ext_attrs}>{lbl}</a>')

    work = re.sub(r"\[([^\[\]\n]+?)\]\(([^\(\)\s]+?)\)", _repl_md_link, work)

    # 4. Escape remaining prose
    work = escape(work)

    # 5. Bold, italic, strikethrough
    work = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", work)
    work = re.sub(r"__(.+?)__", r"<strong>\1</strong>", work)
    work = re.sub(r"~~(.+?)~~", r"<del>\1</del>", work)
    work = re.sub(r"(?<!\*)\*([^\*\n]+?)\*(?!\*)", r"<em>\1</em>", work)

    # 6. Restore stashed HTML tokens
    for tok, html_frag in placeholders.items():
        work = work.replace(tok, html_frag)
    return work


def _is_table_divider(line: str) -> bool:
    s = line.strip()
    if "|" not in s:
        return False
    cells = [c.strip() for c in s.strip("|").split("|")]
    return bool(cells) and all(bool(re.fullmatch(r":?-{3,}:?", c)) for c in cells)


def _split_table_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _render_markdown_blocks(body: str, wikilink_renderer: Callable[[str], str]) -> str:
    lines = (body or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = escape(stripped[3:].strip())
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            lang_badge = f'<div class="wiki-code-lang mono">{lang}</div>' if lang else ""
            code_escaped = escape("\n".join(code_lines))
            out.append(
                f'<div class="wiki-code-block">{lang_badge}<pre class="mono"><code>{code_escaped}</code></pre></div>'
            )
            continue

        # Heading (# .. ######)
        h_match = re.match(r"^(#{1,6})\s+(.+?)\s*$", stripped)
        if h_match:
            level = len(h_match.group(1))
            h_text = h_match.group(2)
            h_id = slugify_wiki_id(h_text, fallback=f"sec-{i}")
            inner = _render_inline_markdown(h_text, wikilink_renderer)
            out.append(f'<h{level} id="{escape(h_id)}">{inner}</h{level}>')
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            out.append("<hr>")
            i += 1
            continue

        # GFM Table
        if "|" in stripped and (i + 1) < n and _is_table_divider(lines[i + 1]):
            headers = _split_table_row(stripped)
            i += 2
            t_rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip() and lines[i].strip():
                t_rows.append(_split_table_row(lines[i]))
                i += 1
            th_html = "".join(
                f"<th>{_render_inline_markdown(h, wikilink_renderer)}</th>" for h in headers
            )
            tbody_parts: list[str] = []
            for row in t_rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                tds = "".join(
                    f"<td>{_render_inline_markdown(cell, wikilink_renderer)}</td>"
                    for cell in padded[: len(headers)]
                )
                tbody_parts.append(f"<tr>{tds}</tr>")
            out.append(
                f'<div class="wiki-table-wrap"><table class="wiki-table">'
                f"<thead><tr>{th_html}</tr></thead>"
                f'<tbody>{"".join(tbody_parts)}</tbody></table></div>'
            )
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            q_html = "<br>".join(_render_inline_markdown(ql, wikilink_renderer) for ql in q_lines)
            out.append(f'<blockquote class="wiki-quote">{q_html}</blockquote>')
            continue

        # Unordered list & task checklist (- / * / +)
        if re.match(r"^[-*+]\s+", stripped):
            items_html: list[str] = []
            has_checks = False
            while i < n and re.match(r"^\s*[-*+]\s+", lines[i]):
                item_raw = re.sub(r"^\s*[-*+]\s+", "", lines[i]).strip()
                chk = re.match(r"^\[([ xX])\]\s+(.*)$", item_raw)
                if chk:
                    has_checks = True
                    checked = chk.group(1).lower() == "x"
                    chk_attr = ' checked disabled' if checked else ' disabled'
                    cls = "wiki-task-item is-checked" if checked else "wiki-task-item"
                    lbl = _render_inline_markdown(chk.group(2), wikilink_renderer)
                    items_html.append(
                        f'<li class="{cls}"><label><input type="checkbox"{chk_attr}> <span>{lbl}</span></label></li>'
                    )
                else:
                    items_html.append(f"<li>{_render_inline_markdown(item_raw, wikilink_renderer)}</li>")
                i += 1
            ul_cls = ' class="wiki-checklist"' if has_checks else ""
            out.append(f"<ul{ul_cls}>{''.join(items_html)}</ul>")
            continue

        # Ordered list (1. ...)
        if re.match(r"^\d+\.\s+", stripped):
            ol_items: list[str] = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_raw = re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip()
                ol_items.append(f"<li>{_render_inline_markdown(item_raw, wikilink_renderer)}</li>")
                i += 1
            out.append(f"<ol>{''.join(ol_items)}</ol>")
            continue

        # Standard paragraph
        p_lines: list[str] = []
        while (
            i < n
            and lines[i].strip()
            and not lines[i].strip().startswith(("```", "#", ">"))
            and not re.match(r"^([-*+]|\d+\.)\s+", lines[i].strip())
            and not re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", lines[i].strip())
            and not ("|" in lines[i] and (i + 1) < n and _is_table_divider(lines[i + 1]))
        ):
            p_lines.append(_render_inline_markdown(lines[i].strip(), wikilink_renderer))
            i += 1
        if p_lines:
            out.append(f"<p>{'<br>'.join(p_lines)}</p>")

    return "\n".join(out)
