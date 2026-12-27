"""In-App Documentation & Help routes (`/help`, decoupled from user Wiki)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.routers.views import _base_context, _resolve_view_locale, templates
from app.services import CurrentUserContext, get_current_user, get_i18n_service
from app.services.help_service import HelpService
from app.services.wiki_service import STATIC_GUIDE_SLUGS, WikiIndexService

router = APIRouter(tags=["help"])


def _strip_duplicate_leading_h1(body: str, title: str) -> str:
    """Strip a leading `# Heading` line when it duplicates the frontmatter document title."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx < len(lines):
        first = lines[idx].strip()
        if first.startswith("# ") and not first.startswith("## "):
            h1_text = first[2:].strip()
            if h1_text.casefold() == (title or "").strip().casefold():
                rest = lines[idx + 1 :]
                while rest and not rest[0].strip():
                    rest.pop(0)
                return "\n".join(rest)
    return body


async def _render_help_page(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    guide_slug: str,
    q: str = "",
) -> HTMLResponse:
    await HelpService.sync_static_guides_incremental(session, force=False)
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)

    doc = HelpService.read_static_guide(guide_slug)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"Help guide '{guide_slug}' not found.")

    clean_body = _strip_duplicate_leading_h1(doc.body, doc.title)
    rendered_html, _ = await WikiIndexService.render_markdown_with_entities(
        session,
        clean_body,
        locale=locale,
        t=t_fn,
        current_user=current_user,
    )

    user_guide_slug = HelpService.default_guide_slug(locale)
    plugin_dev_slug = HelpService.default_plugin_dev_slug(locale)
    user_guide_sections = HelpService.extract_guide_sections(user_guide_slug)
    plugin_dev_sections = HelpService.extract_guide_sections(plugin_dev_slug)
    active_sections = HelpService.extract_guide_sections(doc.slug)

    clean_q = (q or "").strip()
    search_hits = (
        await HelpService.search_guides(session, clean_q, locale=locale, limit=12)
        if clean_q
        else []
    )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="help",
        active_doc=doc,
        rendered_html=rendered_html,
        help_q=clean_q,
        help_search_hits=search_hits,
        help_user_guide_slug=user_guide_slug,
        help_plugin_dev_slug=plugin_dev_slug,
        help_user_guide_sections=user_guide_sections,
        help_plugin_dev_sections=plugin_dev_sections,
        help_active_sections=active_sections,
    )
    return templates.TemplateResponse(request, "help.html", ctx)


@router.get("/help", response_class=HTMLResponse)
async def help_index_view(
    request: Request,
    q: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    locale = await _resolve_view_locale(request, session, current_user)
    default_slug = HelpService.default_guide_slug(locale)
    if HelpService.read_static_guide(default_slug) is None:
        default_slug = "user_guide_en"
    return await _render_help_page(
        request,
        session,
        current_user,
        guide_slug=default_slug,
        q=q,
    )


@router.get("/help/{guide_slug}", response_class=HTMLResponse)
async def help_guide_view(
    guide_slug: str,
    request: Request,
    q: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if guide_slug not in STATIC_GUIDE_SLUGS:
        raise HTTPException(status_code=404, detail=f"Help guide '{guide_slug}' not found.")
    return await _render_help_page(
        request,
        session,
        current_user,
        guide_slug=guide_slug,
        q=q,
    )
