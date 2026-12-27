"""App Help & Documentation service for static `docs/*.md` guides (decoupled from user Wiki)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.wiki_service import (
    GuideSectionSummary,
    ParsedWikiDocument,
    STATIC_GUIDE_SLUGS,
    WikiIndexService,
    WikiSearchHit,
    slugify_wiki_id,
)

if TYPE_CHECKING:
    pass


class HelpService:
    """Service for reading, indexing, and searching static BEAKER app documentation (`docs/*.md`)."""

    _guide_file_signatures: dict[str, tuple[int, int]] = {}

    @classmethod
    def clear_cache(cls) -> None:
        cls._guide_file_signatures.clear()

    @classmethod
    def get_docs_dir(cls) -> Path:
        return WikiIndexService.get_docs_dir()

    @classmethod
    def default_guide_slug(cls, locale: str = "en") -> str:
        return "user_guide_de" if str(locale).lower().startswith("de") else "user_guide_en"

    @classmethod
    def default_plugin_dev_slug(cls, locale: str = "en") -> str:
        return "plugin_dev_de" if str(locale).lower().startswith("de") else "plugin_dev_en"

    @classmethod
    def read_static_guide(cls, guide_slug: str) -> ParsedWikiDocument | None:
        if guide_slug not in STATIC_GUIDE_SLUGS:
            return None
        guide_path = cls.get_docs_dir() / f"{guide_slug}.md"
        if not guide_path.exists():
            return None
        doc = WikiIndexService.parse_markdown_document(
            guide_path.read_text(encoding="utf-8"),
            fallback_slug=guide_slug,
        )
        doc.slug = guide_slug
        return doc

    @classmethod
    def extract_guide_sections(cls, guide_slug: str) -> list[GuideSectionSummary]:
        """Parse `##` sections of a static user guide for quick jumps and 0-hit fallbacks."""
        doc = cls.read_static_guide(guide_slug)
        if doc is None:
            return []
        lines = (doc.body or "").replace("\r\n", "\n").split("\n")
        sections: list[GuideSectionSummary] = []
        curr_title: str | None = None
        curr_anchor: str = ""
        curr_excerpt_lines: list[str] = []

        def _flush() -> None:
            if not curr_title:
                return
            excerpt = " ".join(curr_excerpt_lines).strip()
            if len(excerpt) > 130:
                excerpt = excerpt[:127].rstrip() + "…"
            sections.append(
                GuideSectionSummary(
                    guide_slug=guide_slug,
                    guide_title=doc.title,
                    title=curr_title,
                    anchor=curr_anchor,
                    excerpt=excerpt,
                )
            )

        for idx, ln in enumerate(lines):
            s = ln.strip()
            hm = re.match(r"^##\s+(.+?)\s*$", s)
            if hm:
                _flush()
                curr_title = hm.group(1).strip()
                curr_anchor = slugify_wiki_id(curr_title, fallback=f"sec-{idx}")
                curr_excerpt_lines = []
                continue
            if curr_title and s and not s.startswith(("#", "```")):
                clean_s = re.sub(r"^[-*+]\s+|^\d+\.\s+", "", s)
                clean_s = clean_s.replace("**", "").replace("`", "")
                if len(" ".join(curr_excerpt_lines)) < 140:
                    curr_excerpt_lines.append(clean_s)

        _flush()
        return sections

    @classmethod
    async def sync_static_guides_incremental(
        cls,
        session: AsyncSession,
        *,
        force: bool = False,
    ) -> tuple[int, int]:
        """Incrementally index `docs/{user_guide,plugin_dev}_{en,de}.md` into SQLite FTS5 using `(mtime_ns, st_size)`."""
        await WikiIndexService._ensure_fts_table(session)
        docs_dir = cls.get_docs_dir()
        existing_guide_ids = {
            str(r[0])
            for r in (
                await session.execute(
                    text("SELECT doc_id FROM document_index WHERE source_type = 'user_guide'")
                )
            ).all()
        }
        present = 0
        synced = 0
        for guide_slug in STATIC_GUIDE_SLUGS:
            guide_path = docs_dir / f"{guide_slug}.md"
            path_key = str(guide_path.resolve())
            doc_id = f"guide:{guide_slug}"
            if not guide_path.exists():
                cls._guide_file_signatures.pop(path_key, None)
                if doc_id in existing_guide_ids:
                    await session.execute(
                        text("DELETE FROM document_index WHERE doc_id = :doc_id"),
                        {"doc_id": doc_id},
                    )
                    synced += 1
                continue

            present += 1
            stat = guide_path.stat()
            sig = (int(stat.st_mtime_ns), int(stat.st_size))
            if (
                not force
                and doc_id in existing_guide_ids
                and cls._guide_file_signatures.get(path_key) == sig
            ):
                continue

            raw_md = guide_path.read_text(encoding="utf-8")
            parsed = WikiIndexService.parse_markdown_document(raw_md, fallback_slug=guide_slug)
            await WikiIndexService._upsert_fts_entry(
                session,
                doc_id=doc_id,
                source_type="user_guide",
                slug=guide_slug,
                title=parsed.title,
                body=parsed.body,
                tags=parsed.tags,
            )
            cls._guide_file_signatures[path_key] = sig
            synced += 1
        return present, synced

    @classmethod
    async def sync_static_guides(cls, session: AsyncSession, *, force: bool = True) -> int:
        """Index static app help guides (`docs/{user_guide,plugin_dev}_{en,de}.md`) into SQLite FTS5."""
        present, _synced = await cls.sync_static_guides_incremental(session, force=force)
        return present

    @classmethod
    async def search_guides(
        cls,
        session: AsyncSession,
        query: str,
        *,
        locale: str = "en",
        limit: int = 10,
    ) -> list[WikiSearchHit]:
        """Search static app documentation in SQLite FTS5 without requiring wiki:read."""
        clean_q = (query or "").strip()
        if not clean_q:
            return []
        await cls.sync_static_guides_incremental(session, force=False)
        preferred_slug = cls.default_guide_slug(locale)
        target_limit = max(1, min(limit, 50))
        for op in ("AND", "OR"):
            fts_expr = WikiIndexService.build_fts5_match_query(clean_q, operator=op)
            if not fts_expr:
                break
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT
                            doc_id,
                            slug,
                            title,
                            snippet(document_index, 4, '[[MARK_OPEN]]', '[[MARK_CLOSE]]', ' … ', 24) AS snip,
                            tags,
                            bm25(document_index, 0.0, 0.0, 0.0, 5.0, 1.0, 2.5) AS score,
                            body
                        FROM document_index
                        WHERE source_type = 'user_guide' AND document_index MATCH :fts_query
                        ORDER BY CASE WHEN slug = :pref THEN 0 ELSE 1 END, score ASC
                        LIMIT :lim
                        """
                    ),
                    {"fts_query": fts_expr, "pref": preferred_slug, "lim": target_limit},
                )
            ).all()
            if not rows:
                continue
            hits: list[WikiSearchHit] = []
            for doc_id, slug, title, raw_snip, raw_tags, score, raw_body in rows:
                sec_title, sec_anchor, ctx_snippets = WikiIndexService._extract_context_for_query(
                    str(raw_body or ""), clean_q, max_snippets=2
                )
                snippet_html = (
                    ctx_snippets[0]
                    if ctx_snippets
                    else WikiIndexService.render_fts_snippet(str(raw_snip or ""))
                )
                hits.append(
                    WikiSearchHit(
                        doc_id=str(doc_id),
                        source_type="user_guide",
                        slug=str(slug),
                        title=str(title),
                        snippet_html=snippet_html,
                        tags=[t for t in str(raw_tags or "").split() if t],
                        page_type="guide",
                        rank=float(score or 0.0),
                        title_html=WikiIndexService.highlight_query_terms(str(title), clean_q),
                        section_title=sec_title,
                        section_anchor=sec_anchor,
                        context_snippets=ctx_snippets,
                        url=f"/help/{slug}",
                    )
                )
            return hits
        return []

    @classmethod
    async def get_guide_fallback_suggestions(
        cls,
        session: AsyncSession,
        *,
        query: str = "",
        locale: str = "en",
        limit: int = 3,
    ) -> list[GuideSectionSummary]:
        """Return direct User Guide hits / sections for Help & Ask Beaker."""
        preferred_slug = cls.default_guide_slug(locale)
        clean_q = (query or "").strip()

        if clean_q:
            await WikiIndexService._ensure_fts_table(session)
            for op in ("AND", "OR"):
                fts_expr = WikiIndexService.build_fts5_match_query(clean_q, operator=op)
                if not fts_expr:
                    break
                rows = (
                    await session.execute(
                        text(
                            """
                            SELECT slug, title, body
                            FROM document_index
                            WHERE source_type = 'user_guide' AND document_index MATCH :fts_query
                            ORDER BY CASE WHEN slug = :pref THEN 0 ELSE 1 END, bm25(document_index) ASC
                            LIMIT :lim
                            """
                        ),
                        {"fts_query": fts_expr, "pref": preferred_slug, "lim": limit},
                    )
                ).all()
                if rows:
                    matched_suggestions: list[GuideSectionSummary] = []
                    for g_slug, g_title, g_body in rows:
                        sec_title, sec_anchor, ctx_snips = WikiIndexService._extract_context_for_query(
                            str(g_body or ""),
                            clean_q,
                            max_snippets=2,
                        )
                        snip = (
                            ctx_snips[0]
                            if ctx_snips
                            else WikiIndexService.highlight_query_terms(str(g_title), clean_q)
                        )
                        matched_suggestions.append(
                            GuideSectionSummary(
                                guide_slug=str(g_slug),
                                guide_title=str(g_title),
                                title=sec_title or str(g_title),
                                anchor=sec_anchor or "",
                                excerpt="",
                                snippet_html=snip,
                            )
                        )
                        if len(matched_suggestions) >= limit:
                            break
                    if matched_suggestions:
                        return matched_suggestions

        sections = cls.extract_guide_sections(preferred_slug)
        if not sections and preferred_slug != "user_guide_en":
            sections = cls.extract_guide_sections("user_guide_en")
        return sections[:limit]
