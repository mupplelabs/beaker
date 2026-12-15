"""LMWiki & Unified Knowledge Base routes (HTML workspace, Semi-WYSIWYG editor, .md import/export & JSON API)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import Item, Project, StorageLocation, WikiCategory, WikiPage, WikiPageType
from app.routers.views import (
    _base_context,
    _render_forbidden_view,
    _resolve_view_locale,
    templates,
)
from app.services import (
    CurrentUserContext,
    InventoryService,
    ProjectService,
    get_current_user,
    get_i18n_service,
)
from app.services.wiki_service import (
    VALID_WIKI_PAGE_TYPES,
    WikiIndexService,
    normalize_page_type,
    slugify_wiki_category,
    slugify_wiki_id,
    validate_internal_wiki_slug,
)

router = APIRouter(tags=["wiki"])


class WikiPageUpsertPayload(BaseModel):
    slug: str | None = None
    original_slug: str | None = None
    title: str
    page_type: str = WikiPageType.GENERAL.value
    category: str | None = None
    tags: list[str] = Field(default_factory=list)
    linked_item_ids: list[int] = Field(default_factory=list)
    linked_project_ids: list[int] = Field(default_factory=list)
    linked_location_ids: list[int] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    body: str = ""


class WikiCategoryCreatePayload(BaseModel):
    name_de: str = ""
    name_en: str = ""
    name: str = ""
    slug: str | None = None


def _can_write_wiki(user: CurrentUserContext) -> bool:
    if user.role.name == "guest":
        return False
    return user.has_any_permission(
        "wiki:write",
        "wiki:manage_categories",
        "item:create",
        "item:update",
        "system:admin",
    )


def _can_manage_wiki_categories(user: CurrentUserContext) -> bool:
    if user.role.name == "guest":
        return False
    return user.has_any_permission(
        "wiki:manage_categories",
        "wiki:write",
        "system:admin",
    )


def _serialize_wiki_category_json(cat: WikiCategory, locale: str = "en") -> dict[str, Any]:
    return {
        "slug": cat.slug,
        "name_de": cat.name_de,
        "name_en": cat.name_en,
        "display_name": cat.display_name(locale),
        "is_system": bool(cat.is_system),
        "sort_order": int(cat.sort_order),
    }


def _serialize_wiki_page_json(page: WikiPage, body: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "slug": page.slug,
        "title": page.title,
        "page_type": page.page_type,
        "category": page.page_type,
        "tags": list(page.tags or []),
        "linked_item_ids": list(page.linked_item_ids or []),
        "linked_project_ids": list(page.linked_project_ids or []),
        "linked_location_ids": list(page.linked_location_ids or []),
        "sources": list(page.sources or []),
        "updated_at": page.updated_at.isoformat() if page.updated_at else None,
    }
    if body is not None:
        out["body"] = body
    return out


class WikiTaskTogglePayload(BaseModel):
    task_index: int
    checked: bool


async def _resolve_linked_items_map(
    session: AsyncSession,
    pages: list[WikiPage],
) -> dict[int, Item]:
    all_ids: list[int] = []
    seen: set[int] = set()
    for pg in pages:
        for iid in pg.linked_item_ids or []:
            if isinstance(iid, int) and iid > 0 and iid not in seen:
                seen.add(iid)
                all_ids.append(iid)
    if not all_ids:
        return {}
    rows = (await session.execute(select(Item).where(Item.id.in_(all_ids)))).scalars().all()
    return {int(it.id): it for it in rows if it.id is not None}


async def _build_wiki_sidebar_state(
    session: AsyncSession,
    *,
    q: str = "",
    page_type: str = "",
    tag: str = "",
    source: str = "",
    locale: str = "en",
) -> dict[str, Any]:
    clean_q = q.strip()
    wiki_categories = await WikiIndexService.list_categories(session)
    valid_slugs = {c.slug for c in wiki_categories}
    norm_type = page_type.strip().lower()
    if norm_type and norm_type not in valid_slugs:
        alt_norm = slugify_wiki_category(norm_type, fallback="")
        norm_type = alt_norm if alt_norm in valid_slugs else ""
    norm_source = source.strip().lower()
    if norm_source not in ("wiki", "user_guide"):
        norm_source = ""
    clean_tag = tag.strip()

    all_tags = await WikiIndexService.list_all_tags(session)
    search_hits = []
    pages: list[WikiPage] = []
    guide_slug = "user_guide_de" if locale == "de" else "user_guide_en"
    guide_sections = WikiIndexService.extract_guide_sections(guide_slug)
    guide_fallback = []

    if clean_q:
        search_hits = await WikiIndexService.search_knowledge(
            session,
            clean_q,
            source_type=norm_source or None,
            page_type=norm_type or None,
            tag=clean_tag or None,
            limit=40,
        )
        if not search_hits:
            guide_fallback = await WikiIndexService.get_guide_fallback_suggestions(
                session,
                query=clean_q,
                locale=locale,
                limit=3,
            )
    else:
        if norm_source != "user_guide":
            pages = await WikiIndexService.list_pages(
                session,
                page_type=norm_type or None,
                tag=clean_tag or None,
            )
        if (norm_type or clean_tag) and not pages:
            guide_fallback = await WikiIndexService.get_guide_fallback_suggestions(
                session,
                query="",
                locale=locale,
                limit=3,
            )

    return {
        "wiki_q": clean_q,
        "selected_type": norm_type,
        "selected_tag": clean_tag,
        "selected_source": norm_source,
        "wiki_pages": pages,
        "wiki_search_hits": search_hits,
        "wiki_all_tags": all_tags,
        "wiki_categories": wiki_categories,
        "wiki_page_types": tuple(c.slug for c in wiki_categories),
        "wiki_guide_slug": guide_slug,
        "wiki_guide_sections": guide_sections,
        "wiki_guide_fallback": guide_fallback,
    }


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


@router.get("/wiki", response_class=HTMLResponse)
async def wiki_index_view(
    request: Request,
    q: str = Query(default=""),
    type: str = Query(default=""),
    category: str = Query(default=""),
    tag: str = Query(default=""),
    source: str = Query(default=""),
    saved: int = Query(default=0),
    imported: int = Query(default=0),
    deleted: int = Query(default=0),
    synced: int = Query(default=0),
    overview: int = Query(default=0),
    error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_permission("item:read"):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="item:read",
            detail="Missing required permission: item:read",
            active_nav="wiki",
        )

    await WikiIndexService.sync_all(session)
    locale = await _resolve_view_locale(request, session, current_user)
    eff_type = (category or type).strip()
    sidebar_state = await _build_wiki_sidebar_state(
        session,
        q=q,
        page_type=eff_type,
        tag=tag,
        source=source,
        locale=locale,
    )

    if (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") == "wiki-index-results"
    ):
        ctx = await _base_context(
            request,
            session,
            current_user,
            active_nav="wiki",
            can_write_wiki=_can_write_wiki(current_user),
            active_page=None,
            active_doc=None,
            is_static_guide=False,
            **sidebar_state,
        )
        return templates.TemplateResponse(request, "partials/wiki_index_list.html", ctx)

    # Knowledge Hub Start View when opening /wiki without a note slug:
    # Show compact "Zuletzt bearbeitet" (when custom notes exist) and render the BEAKER User Guide directly.
    all_pages_unfiltered = await WikiIndexService.list_pages(session)
    recent_pages = all_pages_unfiltered[:4]
    linked_items_by_id = await _resolve_linked_items_map(session, recent_pages)

    t_fn = get_i18n_service().make_translator(locale)
    guide_doc = WikiIndexService.read_static_guide(sidebar_state["wiki_guide_slug"])
    if guide_doc is None and sidebar_state["wiki_guide_slug"] != "user_guide_en":
        guide_doc = WikiIndexService.read_static_guide("user_guide_en")

    home_guide_html = None
    if guide_doc is not None:
        clean_guide_body = _strip_duplicate_leading_h1(guide_doc.body, guide_doc.title)
        home_guide_html, _ = await WikiIndexService.render_markdown_with_entities(
            session,
            clean_guide_body,
            locale=locale,
            t=t_fn,
        )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="wiki",
        can_write_wiki=_can_write_wiki(current_user),
        active_page=None,
        active_doc=None,
        is_static_guide=False,
        rendered_html=None,
        entity_cards=None,
        backlinks=[],
        recent_wiki_pages=recent_pages,
        all_wiki_pages_count=len(all_pages_unfiltered),
        wiki_linked_items_by_id=linked_items_by_id,
        home_guide_doc=guide_doc,
        home_guide_html=home_guide_html,
        wiki_saved=bool(saved),
        wiki_imported=imported,
        wiki_deleted=bool(deleted),
        wiki_synced=bool(synced),
        wiki_overview_reset=bool(overview or deleted),
        wiki_error=error.strip(),
        **sidebar_state,
    )
    return templates.TemplateResponse(request, "wiki.html", ctx)


@router.get("/wiki/new", response_class=HTMLResponse)
async def wiki_new_editor_view(
    request: Request,
    slug: str = Query(default=""),
    title: str = Query(default=""),
    type: str = Query(default="general"),
    category: str = Query(default=""),
    item_id: int | None = Query(default=None),
    project_id: int | None = Query(default=None),
    location_id: int | None = Query(default=None),
    return_to: str = Query(default=""),
    error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not _can_write_wiki(current_user):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="item:create",
            detail="Missing required permission to create wiki notes",
            active_nav="wiki",
        )

    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)

    init_title = title.strip()
    if not init_title and slug.strip():
        init_title = slug.strip().replace("-", " ").replace("_", " ").title()

    linked_items: list[int] = []
    linked_projects: list[int] = []
    linked_locations: list[int] = []
    starter_lines: list[str] = []

    if item_id is not None:
        item = await session.get(Item, item_id)
        if item is not None:
            linked_items.append(item_id)
            if not init_title:
                init_title = f"{item.name} — Notes"
            starter_lines.append(f"Referenced part: [[item:{item_id}|{item.name}]]")

    if project_id is not None:
        proj = await session.get(Project, project_id)
        if proj is not None:
            linked_projects.append(project_id)
            if not init_title:
                init_title = f"{proj.name} — Log"
            starter_lines.append(f"Referenced project: [[project:{project_id}|{proj.name}]]")

    if location_id is not None:
        loc = await session.get(StorageLocation, location_id)
        if loc is not None:
            linked_locations.append(location_id)
            if not init_title:
                init_title = f"{loc.name} — Guide"
            starter_lines.append(f"Referenced storage bin: [[loc:{location_id}|{loc.name}]]")

    init_body = "\n\n".join(starter_lines)
    if init_body:
        init_body += "\n\n## Overview\n\n"

    rendered_html, entity_cards = await WikiIndexService.render_markdown_with_entities(
        session,
        init_body,
        extra_item_ids=linked_items,
        extra_project_ids=linked_projects,
        extra_location_ids=linked_locations,
        locale=locale,
        t=t_fn,
    )

    wiki_categories = await WikiIndexService.list_categories(session)
    valid_slugs = {c.slug for c in wiki_categories}
    requested_cat = (category or type).strip() or WikiPageType.GENERAL.value
    safe_return_to = validate_internal_wiki_slug(return_to)
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="wiki",
        is_new_page=True,
        original_slug="",
        return_to=safe_return_to,
        form_slug=slugify_wiki_id(slug, fallback="") if slug.strip() else "",
        form_title=init_title,
        form_type=normalize_page_type(requested_cat, valid_categories=valid_slugs),
        form_tags="",
        form_sources="",
        form_item_ids=",".join(str(x) for x in linked_items),
        form_project_ids=",".join(str(x) for x in linked_projects),
        form_location_ids=",".join(str(x) for x in linked_locations),
        form_body=init_body,
        rendered_html=rendered_html,
        entity_cards=entity_cards,
        wiki_categories=wiki_categories,
        wiki_page_types=tuple(c.slug for c in wiki_categories),
        can_manage_wiki_categories=_can_manage_wiki_categories(current_user),
        wiki_error=error.strip(),
    )
    return templates.TemplateResponse(request, "wiki_editor.html", ctx)


@router.post("/wiki/categories")
async def wiki_create_category_endpoint(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not _can_manage_wiki_categories(current_user):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission to manage wiki categories",
        )

    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            raw_data = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Invalid JSON payload") from exc
        payload = WikiCategoryCreatePayload.model_validate(raw_data or {})
        name_de = payload.name_de or payload.name
        name_en = payload.name_en or payload.name
        raw_slug = payload.slug
    else:
        form = await request.form()
        fallback_name = str(form.get("name") or "").strip()
        name_de = str(form.get("name_de") or "").strip() or fallback_name
        name_en = str(form.get("name_en") or "").strip() or fallback_name
        raw_slug = str(form.get("slug") or "").strip() or None

    try:
        cat, created = await WikiIndexService.create_category(
            session,
            name_de=name_de,
            name_en=name_en,
            slug=raw_slug,
            created_by_user_id=current_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    locale = await _resolve_view_locale(request, session, current_user)
    return JSONResponse(
        {
            "ok": True,
            "created": created,
            "category": _serialize_wiki_category_json(cat, locale=locale),
        },
        status_code=201 if created else 200,
    )


@router.get("/wiki/guide/{guide_slug}", response_class=HTMLResponse)
async def wiki_static_guide_view(
    guide_slug: str,
    request: Request,
    q: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_permission("item:read"):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="item:read",
            detail="Missing required permission: item:read",
            active_nav="wiki",
        )

    doc = WikiIndexService.read_static_guide(guide_slug)
    if doc is None:
        raise HTTPException(status_code=404, detail="User guide not found")

    await WikiIndexService.sync_all(session)
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    clean_guide_body = _strip_duplicate_leading_h1(doc.body, doc.title)
    rendered_html, entity_cards = await WikiIndexService.render_markdown_with_entities(
        session,
        clean_guide_body,
        locale=locale,
        t=t_fn,
    )
    sidebar_state = await _build_wiki_sidebar_state(session, q=q, locale=locale)

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="wiki",
        can_write_wiki=_can_write_wiki(current_user),
        active_page=None,
        active_doc=doc,
        is_static_guide=True,
        rendered_html=rendered_html,
        entity_cards=entity_cards,
        backlinks=[],
        wiki_saved=False,
        wiki_imported=0,
        wiki_deleted=False,
        wiki_synced=False,
        wiki_error="",
        **sidebar_state,
    )
    return templates.TemplateResponse(request, "wiki.html", ctx)


@router.post("/wiki/preview", response_class=HTMLResponse)
async def wiki_live_preview_htmx(
    request: Request,
    body: str = Form(default=""),
    linked_item_ids: str = Form(default=""),
    linked_project_ids: str = Form(default=""),
    linked_location_ids: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")

    await WikiIndexService.sync_all(session)
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    item_ids = [int(x.strip()) for x in linked_item_ids.split(",") if x.strip().isdigit()]
    proj_ids = [int(x.strip()) for x in linked_project_ids.split(",") if x.strip().isdigit()]
    loc_ids = [int(x.strip()) for x in linked_location_ids.split(",") if x.strip().isdigit()]

    rendered_html, entity_cards = await WikiIndexService.render_markdown_with_entities(
        session,
        body,
        extra_item_ids=item_ids,
        extra_project_ids=proj_ids,
        extra_location_ids=loc_ids,
        locale=locale,
        t=t_fn,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="wiki",
        rendered_html=rendered_html,
        entity_cards=entity_cards,
    )
    return templates.TemplateResponse(
        request,
        "partials/wiki_rendered_content.html",
        ctx,
        headers={"Cache-Control": "no-store"},
    )


async def _handle_wiki_form_save(
    request: Request,
    *,
    title: str,
    slug: str,
    original_slug: str,
    page_type: str,
    category: str,
    tags: str,
    sources: str,
    linked_item_ids: str,
    linked_project_ids: str,
    linked_location_ids: str,
    body: str,
    return_to: str,
    session: AsyncSession,
    current_user: CurrentUserContext,
) -> Response:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to save wiki notes")

    raw_return_to = return_to.strip() or request.query_params.get("return_to", "").strip()
    safe_return_to = validate_internal_wiki_slug(raw_return_to)
    wants_json = "application/json" in (request.headers.get("accept") or "").lower()

    if not title.strip():
        if wants_json:
            return JSONResponse({"ok": False, "error": "empty_title"}, status_code=422)
        target = f"/wiki/{quote(original_slug.strip())}/edit" if original_slug.strip() else "/wiki/new"
        err_qs = "error=empty_title"
        if safe_return_to:
            err_qs += f"&return_to={quote(safe_return_to)}"
        return RedirectResponse(url=f"{target}?{err_qs}", status_code=303)

    eff_category = (category or page_type).strip() or WikiPageType.GENERAL.value
    page = await WikiIndexService.save_page(
        session,
        title=title,
        body=body,
        slug=slug.strip() or None,
        original_slug=original_slug.strip() or None,
        page_type=eff_category,
        tags=tags,
        sources=sources,
        linked_item_ids=linked_item_ids,
        linked_project_ids=linked_project_ids,
        linked_location_ids=linked_location_ids,
    )
    dest_slug = safe_return_to if safe_return_to else page.slug
    redirect_url = f"/wiki/{quote(dest_slug)}?saved=1"
    if wants_json:
        return JSONResponse(
            {
                "ok": True,
                "slug": page.slug,
                "return_to": safe_return_to,
                "redirect_url": redirect_url,
            }
        )
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/wiki/new")
async def wiki_create_new_form(
    request: Request,
    title: str = Form(default=""),
    slug: str = Form(default=""),
    original_slug: str = Form(default=""),
    page_type: str = Form(default=""),
    category: str = Form(default=""),
    tags: str = Form(default=""),
    sources: str = Form(default=""),
    linked_item_ids: str = Form(default=""),
    linked_project_ids: str = Form(default=""),
    linked_location_ids: str = Form(default=""),
    body: str = Form(default=""),
    return_to: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    return await _handle_wiki_form_save(
        request,
        title=title,
        slug=slug,
        original_slug=original_slug,
        page_type=page_type,
        category=category,
        tags=tags,
        sources=sources,
        linked_item_ids=linked_item_ids,
        linked_project_ids=linked_project_ids,
        linked_location_ids=linked_location_ids,
        body=body,
        return_to=return_to,
        session=session,
        current_user=current_user,
    )


@router.post("/wiki/save")
async def wiki_save_form(
    request: Request,
    title: str = Form(default=""),
    slug: str = Form(default=""),
    original_slug: str = Form(default=""),
    page_type: str = Form(default=""),
    category: str = Form(default=""),
    tags: str = Form(default=""),
    sources: str = Form(default=""),
    linked_item_ids: str = Form(default=""),
    linked_project_ids: str = Form(default=""),
    linked_location_ids: str = Form(default=""),
    body: str = Form(default=""),
    return_to: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    return await _handle_wiki_form_save(
        request,
        title=title,
        slug=slug,
        original_slug=original_slug,
        page_type=page_type,
        category=category,
        tags=tags,
        sources=sources,
        linked_item_ids=linked_item_ids,
        linked_project_ids=linked_project_ids,
        linked_location_ids=linked_location_ids,
        body=body,
        return_to=return_to,
        session=session,
        current_user=current_user,
    )


@router.post("/wiki/import")
async def wiki_import_markdown_form(
    files: list[UploadFile] = File(...),
    overwrite: str = Form(default="1"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to import wiki notes")

    allow_overwrite = overwrite.strip().lower() not in ("0", "false", "no", "off")
    imported_pages: list[WikiPage] = []
    for upload in files:
        if not upload or not upload.filename:
            continue
        raw_bytes = await upload.read()
        try:
            text_content = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text_content = raw_bytes.decode("latin-1", errors="replace")
        try:
            page = await WikiIndexService.import_markdown_file(
                session,
                filename=upload.filename,
                content_text=text_content,
                overwrite=allow_overwrite,
            )
            imported_pages.append(page)
        except ValueError:
            return RedirectResponse(url="/wiki?error=invalid_markdown_file", status_code=303)

    if not imported_pages:
        return RedirectResponse(url="/wiki?error=no_file_selected", status_code=303)
    if len(imported_pages) == 1:
        return RedirectResponse(
            url=f"/wiki/{quote(imported_pages[0].slug)}?imported=1",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/wiki?{urlencode({'imported': len(imported_pages)})}",
        status_code=303,
    )


@router.post("/wiki/sync")
async def wiki_sync_disk_form(
    next_url: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")
    await WikiIndexService.sync_all(session, force=True)
    clean_next = next_url.strip()
    if clean_next.startswith("/wiki") and not clean_next.startswith("//"):
        sep = "&" if "?" in clean_next else "?"
        return RedirectResponse(url=f"{clean_next}{sep}synced=1", status_code=303)
    return RedirectResponse(url="/wiki?synced=1", status_code=303)


@router.get("/wiki/{slug}/export")
async def wiki_export_markdown(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")
    exported = WikiIndexService.export_markdown_file(slug)
    if exported is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    filename, content = exported
    return Response(
        content=content.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@router.get("/wiki/{slug}/edit", response_class=HTMLResponse)
async def wiki_edit_view(
    slug: str,
    request: Request,
    error: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not _can_write_wiki(current_user):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="item:update",
            detail="Missing required permission to edit wiki notes",
            active_nav="wiki",
        )

    await WikiIndexService.sync_all(session)
    doc = WikiIndexService.read_page_document(slug)
    if doc is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")

    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    rendered_html, entity_cards = await WikiIndexService.render_markdown_with_entities(
        session,
        doc.body,
        extra_item_ids=doc.linked_item_ids,
        extra_project_ids=doc.linked_project_ids,
        extra_location_ids=doc.linked_location_ids,
        locale=locale,
        t=t_fn,
    )

    wiki_categories = await WikiIndexService.list_categories(session)
    valid_slugs = {c.slug for c in wiki_categories}
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="wiki",
        is_new_page=False,
        original_slug=doc.slug,
        return_to="",
        form_slug=doc.slug,
        form_title=doc.title,
        form_type=normalize_page_type(doc.page_type, valid_categories=valid_slugs),
        form_tags=", ".join(doc.tags),
        form_sources=", ".join(doc.sources),
        form_item_ids=",".join(str(x) for x in doc.linked_item_ids),
        form_project_ids=",".join(str(x) for x in doc.linked_project_ids),
        form_location_ids=",".join(str(x) for x in doc.linked_location_ids),
        form_body=doc.body,
        rendered_html=rendered_html,
        entity_cards=entity_cards,
        wiki_categories=wiki_categories,
        wiki_page_types=tuple(c.slug for c in wiki_categories),
        can_manage_wiki_categories=_can_manage_wiki_categories(current_user),
        wiki_error=error.strip(),
    )
    return templates.TemplateResponse(request, "wiki_editor.html", ctx)


@router.post("/wiki/{slug}/toggle-task")
async def wiki_toggle_checklist_task(
    slug: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to edit wiki notes")

    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        data = await request.json()
        payload = WikiTaskTogglePayload.model_validate(data)
        task_idx = payload.task_index
        is_checked = payload.checked
    else:
        form = await request.form()
        task_idx = int(str(form.get("task_index", "0")))
        raw_chk = str(form.get("checked", "false")).strip().lower()
        is_checked = raw_chk in ("1", "true", "yes", "on")

    page = await WikiIndexService.toggle_checklist_item(
        session,
        slug=slug,
        task_index=task_idx,
        checked=is_checked,
    )
    if page is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    return JSONResponse(
        {
            "ok": True,
            "slug": page.slug,
            "task_index": task_idx,
            "checked": is_checked,
        }
    )


@router.post("/wiki/{slug}/delete")
async def wiki_delete_form(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to delete wiki notes")
    existed = await WikiIndexService.delete_page(session, slug)
    if not existed:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    return RedirectResponse(url="/wiki?deleted=1", status_code=303)


@router.get("/wiki/{slug}", response_class=HTMLResponse)
async def wiki_page_detail_view(
    slug: str,
    request: Request,
    q: str = Query(default=""),
    type: str = Query(default=""),
    category: str = Query(default=""),
    tag: str = Query(default=""),
    saved: int = Query(default=0),
    imported: int = Query(default=0),
    synced: int = Query(default=0),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_permission("item:read"):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="item:read",
            detail="Missing required permission: item:read",
            active_nav="wiki",
        )

    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    doc = WikiIndexService.read_page_document(safe_slug) if safe_slug else None
    if page is None or doc is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")

    can_write = _can_write_wiki(current_user)
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    rendered_html, entity_cards = await WikiIndexService.render_markdown_with_entities(
        session,
        doc.body,
        extra_item_ids=doc.linked_item_ids,
        extra_project_ids=doc.linked_project_ids,
        extra_location_ids=doc.linked_location_ids,
        locale=locale,
        t=t_fn,
        page_slug=page.slug,
        interactive_tasks=can_write,
    )
    backlinks = await WikiIndexService.get_backlinks_for_page(session, page.slug)
    sidebar_state = await _build_wiki_sidebar_state(
        session,
        q=q,
        page_type=(category or type).strip(),
        tag=tag,
        locale=locale,
    )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="wiki",
        can_write_wiki=can_write,
        active_page=page,
        active_doc=doc,
        is_static_guide=False,
        rendered_html=rendered_html,
        entity_cards=entity_cards,
        backlinks=backlinks,
        wiki_saved=bool(saved),
        wiki_imported=imported,
        wiki_deleted=False,
        wiki_synced=bool(synced),
        wiki_error="",
        **sidebar_state,
    )
    return templates.TemplateResponse(request, "wiki.html", ctx)


# =============================================================================
# JSON API Endpoints (FTS5 Knowledge Search, Entity Autocomplete & Portability)
# =============================================================================


@router.get("/api/wiki/entities")
async def api_wiki_entity_autocomplete(
    kind: str = Query(default="wiki"),
    q: str = Query(default=""),
    limit: int = Query(default=15, ge=1, le=50),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    """Fast entity lookup powering the Semi-WYSIWYG editor `[[...]]` quick-inserter."""
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")

    norm_kind = kind.strip().lower()
    needle = q.strip().lower()
    results: list[dict[str, Any]] = []

    if norm_kind == "item":
        rows = (
            await session.execute(select(Item).order_by(Item.updated_at.desc(), Item.name.asc()))
        ).scalars().all()
        for it in rows:
            if it.id is None:
                continue
            mpn = str((it.attributes or {}).get("mpn") or "")
            hay = f"{it.name} {it.code or ''} {mpn}".lower()
            if needle and needle not in hay:
                continue
            results.append(
                {
                    "id": it.id,
                    "label": it.name,
                    "meta": f"{it.code or ''} · {mpn}".strip(" ·"),
                    "token": f"[[item:{it.id}|{it.name}]]",
                }
            )
            if len(results) >= limit:
                break

    elif norm_kind == "project":
        visible = await ProjectService.list_visible_projects(session, current_user)
        for proj in visible:
            if proj.id is None:
                continue
            hay = f"{proj.name} {proj.description or ''}".lower()
            if needle and needle not in hay:
                continue
            results.append(
                {
                    "id": proj.id,
                    "label": proj.name,
                    "meta": proj.status.value,
                    "token": f"[[project:{proj.id}|{proj.name}]]",
                }
            )
            if len(results) >= limit:
                break

    elif norm_kind in ("loc", "location"):
        locs = await InventoryService.list_locations(session)
        crumbs = await InventoryService.build_location_breadcrumbs(session)
        for loc in locs:
            if loc.id is None:
                continue
            crumb = crumbs.get(loc.id, loc.name)
            hay = f"{crumb} {loc.code or ''}".lower()
            if needle and needle not in hay:
                continue
            results.append(
                {
                    "id": loc.id,
                    "label": crumb,
                    "meta": loc.code or f"#{loc.id}",
                    "token": f"[[loc:{loc.id}|{loc.name}]]",
                }
            )
            if len(results) >= limit:
                break

    else:
        await WikiIndexService.sync_all(session)
        pages = await WikiIndexService.list_pages(session)
        for p in pages:
            hay = f"{p.title} {p.slug} {' '.join(p.tags or [])}".lower()
            if needle and needle not in hay:
                continue
            results.append(
                {
                    "id": p.slug,
                    "label": p.title,
                    "meta": p.slug,
                    "token": f"[[{p.slug}|{p.title}]]",
                }
            )
            if len(results) >= limit:
                break

    return JSONResponse({"kind": norm_kind, "results": results})


@router.get("/api/wiki/pages")
async def api_list_or_search_wiki_pages(
    q: str = Query(default=""),
    source_type: str = Query(default=""),
    page_type: str = Query(default=""),
    tag: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")

    await WikiIndexService.sync_all(session)
    if q.strip():
        hits = await WikiIndexService.search_knowledge(
            session,
            q.strip(),
            source_type=source_type.strip() or None,
            page_type=page_type.strip() or None,
            tag=tag.strip() or None,
        )
        return JSONResponse(
            {
                "query": q.strip(),
                "hits": [
                    {
                        "doc_id": h.doc_id,
                        "source_type": h.source_type,
                        "slug": h.slug,
                        "title": h.title,
                        "snippet": str(h.snippet_html),
                        "tags": h.tags,
                        "page_type": h.page_type,
                    }
                    for h in hits
                ],
            }
        )

    pages = await WikiIndexService.list_pages(
        session,
        page_type=page_type.strip() or None,
        tag=tag.strip() or None,
    )
    return JSONResponse({"pages": [_serialize_wiki_page_json(p) for p in pages]})


@router.get("/api/wiki/pages/{slug}")
async def api_get_wiki_page(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    doc = WikiIndexService.read_page_document(safe_slug) if safe_slug else None
    if page is None or doc is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    backlinks = await WikiIndexService.get_backlinks_for_page(session, page.slug)
    payload = _serialize_wiki_page_json(page, body=doc.body)
    payload["backlinks"] = [{"slug": b.slug, "title": b.title} for b in backlinks]
    return JSONResponse(payload)


@router.post("/api/wiki/pages", status_code=201)
async def api_upsert_wiki_page(
    payload: WikiPageUpsertPayload,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to save wiki notes")
    try:
        eff_cat = (payload.category or payload.page_type or WikiPageType.GENERAL.value).strip()
        page = await WikiIndexService.save_page(
            session,
            title=payload.title,
            body=payload.body,
            slug=payload.slug,
            original_slug=payload.original_slug,
            page_type=eff_cat,
            tags=payload.tags,
            linked_item_ids=payload.linked_item_ids,
            linked_project_ids=payload.linked_project_ids,
            linked_location_ids=payload.linked_location_ids,
            sources=payload.sources,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    doc = WikiIndexService.read_page_document(page.slug)
    return JSONResponse(
        _serialize_wiki_page_json(page, body=doc.body if doc else payload.body),
        status_code=201,
    )


@router.delete("/api/wiki/pages/{slug}")
async def api_delete_wiki_page(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to delete wiki notes")
    deleted = await WikiIndexService.delete_page(session, slug)
    if not deleted:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    return JSONResponse({"deleted": True, "slug": slugify_wiki_id(slug)})


@router.post("/api/wiki/import", status_code=201)
async def api_import_wiki_markdown(
    file: UploadFile = File(...),
    overwrite: bool = Form(default=True),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to import wiki notes")
    raw_bytes = await file.read()
    try:
        content_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        content_text = raw_bytes.decode("latin-1", errors="replace")
    try:
        page = await WikiIndexService.import_markdown_file(
            session,
            filename=file.filename or "imported.md",
            content_text=content_text,
            overwrite=overwrite,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    doc = WikiIndexService.read_page_document(page.slug)
    return JSONResponse(
        _serialize_wiki_page_json(page, body=doc.body if doc else ""),
        status_code=201,
    )


@router.get("/api/wiki/pages/{slug}/export")
async def api_export_wiki_markdown(
    slug: str,
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")
    exported = WikiIndexService.export_markdown_file(slug)
    if exported is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    filename, content = exported
    return Response(
        content=content.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )
