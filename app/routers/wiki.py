"""LMWiki & Unified Knowledge Base routes (HTML workspace, Semi-WYSIWYG editor, .md import/export & JSON API)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import (
    Item,
    Project,
    Role,
    StorageLocation,
    User,
    WikiCategory,
    WikiPage,
    WikiPageType,
)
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
    ParsedWikiDocument,
    VALID_WIKI_PAGE_TYPES,
    VALID_WIKI_VISIBILITIES,
    WikiAccessService,
    WikiIndexService,
    normalize_page_type,
    normalize_wiki_access_level,
    normalize_wiki_visibility,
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
    visibility: str | None = None
    collaborators: list[dict[str, Any]] | None = None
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


def _serialize_wiki_page_json(
    page: WikiPage,
    body: str | None = None,
    collaborators: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "slug": page.slug,
        "title": page.title,
        "page_type": page.page_type,
        "category": page.page_type,
        "visibility": normalize_wiki_visibility(page.visibility),
        "owner_user_id": page.owner_user_id,
        "tags": list(page.tags or []),
        "linked_item_ids": list(page.linked_item_ids or []),
        "linked_project_ids": list(page.linked_project_ids or []),
        "linked_location_ids": list(page.linked_location_ids or []),
        "sources": list(page.sources or []),
        "updated_at": page.updated_at.isoformat() if page.updated_at else None,
    }
    if collaborators is not None:
        out["collaborators"] = collaborators
    if body is not None:
        out["body"] = body
    return out


async def _load_wiki_editor_access_context(
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    page: WikiPage | None = None,
    requested_visibility: str = "",
) -> dict[str, Any]:
    if page is not None:
        form_vis = normalize_wiki_visibility(page.visibility)
        can_manage_access = await WikiAccessService.can_manage_access(
            session, page, current_user
        )
        owner_uid = page.owner_user_id
        owner_user = await session.get(User, owner_uid) if owner_uid else None
        collab_views = await WikiIndexService.list_collaborators(session, page.slug)
    else:
        form_vis = normalize_wiki_visibility(requested_visibility or "public")
        can_manage_access = True
        owner_uid = current_user.id if (current_user.is_authenticated and current_user.id > 0) else None
        owner_user = current_user.user if owner_uid else None
        collab_views = []

    collaborators_list = [
        {
            "user_id": int(cv.user.id),
            "username": cv.user.username,
            "display_name": cv.user.display_name or cv.user.username,
            "access_level": cv.collaborator.normalized_access_level,
        }
        for cv in collab_views
        if cv.user.id is not None and cv.user.username != "guest"
    ]

    all_active_users = (
        await session.execute(
            select(User)
            .outerjoin(Role, User.role_id == Role.id)
            .where(
                User.is_active.is_(True),
                User.username != "guest",
                (Role.name.is_(None)) | (Role.name != "guest"),
            )
            .order_by(User.username, User.display_name)
        )
    ).scalars().all()
    candidates = [
        {
            "user_id": int(u.id),
            "username": u.username,
            "display_name": u.display_name or u.username,
        }
        for u in all_active_users
        if u.id is not None and u.id > 0 and u.id != owner_uid
    ]

    visible_projects = await ProjectService.list_visible_projects(session, current_user)
    projects_by_id: dict[int, Project] = {
        int(p.id): p for p in visible_projects if p.id is not None
    }
    if page is not None and page.linked_project_ids:
        for pid in page.linked_project_ids:
            if isinstance(pid, int) and pid not in projects_by_id:
                p_obj = await session.get(Project, pid)
                if p_obj is not None and await ProjectService.can_view_project(
                    session, p_obj, current_user
                ):
                    projects_by_id[pid] = p_obj

    projects_access_map: dict[str, dict[str, Any]] = {}
    for pid, proj in projects_by_id.items():
        p_owner = await session.get(User, proj.owner_user_id) if proj.owner_user_id else None
        p_collabs = await ProjectService.list_collaborators(session, pid)
        members: list[dict[str, str]] = []
        if p_owner is not None and p_owner.username != "guest":
            members.append(
                {
                    "username": p_owner.username,
                    "display_name": p_owner.display_name or p_owner.username,
                    "role": "owner",
                }
            )
        for pcv in p_collabs:
            if pcv.user.username == "guest":
                continue
            if p_owner is not None and pcv.user.id == p_owner.id:
                continue
            members.append(
                {
                    "username": pcv.user.username,
                    "display_name": pcv.user.display_name or pcv.user.username,
                    "role": pcv.collaborator.access_level,
                }
            )
        projects_access_map[str(pid)] = {
            "id": pid,
            "name": proj.name,
            "members": members,
        }

    return {
        "form_visibility": form_vis,
        "wiki_visibilities": VALID_WIKI_VISIBILITIES,
        "can_manage_wiki_access": can_manage_access,
        "wiki_owner_user": owner_user,
        "wiki_collaborators_list": collaborators_list,
        "wiki_collaborator_candidates": candidates,
        "wiki_projects_access_map": projects_access_map,
    }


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
    current_user: CurrentUserContext | None = None,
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
    norm_source = WikiIndexService.normalize_knowledge_source_type(source) or ""
    clean_tag = tag.strip()

    all_tags = await WikiIndexService.list_all_tags(session, current_user=current_user)
    search_hits = []
    pages: list[WikiPage] = []
    guide_slug = "user_guide_de" if locale == "de" else "user_guide_en"
    plugin_dev_slug = "plugin_dev_de" if locale == "de" else "plugin_dev_en"
    can_read_guides = (
        await WikiAccessService.can_read_guides(session, current_user)
        if current_user is not None
        else True
    )
    guide_sections = WikiIndexService.extract_guide_sections(guide_slug) if can_read_guides else []
    plugin_dev_sections = (
        WikiIndexService.extract_guide_sections(plugin_dev_slug) if can_read_guides else []
    )
    guide_fallback = []

    if clean_q:
        search_hits = await WikiIndexService.search_knowledge(
            session,
            clean_q,
            source_type=norm_source or None,
            page_type=norm_type or None,
            tag=clean_tag or None,
            limit=40,
            current_user=current_user,
        )
        if not search_hits and can_read_guides:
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
                current_user=current_user,
            )
        if (norm_type or clean_tag) and not pages and can_read_guides:
            guide_fallback = await WikiIndexService.get_guide_fallback_suggestions(
                session,
                query="",
                locale=locale,
                limit=3,
            )

    stale_count_row = (
        await session.execute(
            select(func.count()).select_from(WikiPage).where(WikiPage.is_stale.is_(True))
        )
    ).scalar_one()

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
        "wiki_plugin_dev_slug": plugin_dev_slug,
        "wiki_plugin_dev_sections": plugin_dev_sections,
        "wiki_guide_fallback": guide_fallback,
        "wiki_stale_count": int(stale_count_row or 0),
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
    await WikiIndexService.sync_all(session)
    can_read_guides = await WikiAccessService.can_read_guides(session, current_user)
    all_pages_unfiltered = await WikiIndexService.list_pages(session, current_user=current_user)
    if not can_read_guides and not all_pages_unfiltered and not _can_write_wiki(current_user):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="wiki:read",
            detail="Missing required permission: wiki:read",
            active_nav="wiki",
        )

    locale = await _resolve_view_locale(request, session, current_user)
    eff_type = (category or type).strip()
    sidebar_state = await _build_wiki_sidebar_state(
        session,
        current_user=current_user,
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
    recent_pages = all_pages_unfiltered[:4]
    linked_items_by_id = await _resolve_linked_items_map(session, recent_pages)
    recent_owner_ids = {int(pg.owner_user_id) for pg in recent_pages if pg.owner_user_id}
    wiki_owners_by_id: dict[int, User] = {}
    if recent_owner_ids:
        owner_rows = (
            await session.execute(select(User).where(User.id.in_(recent_owner_ids)))
        ).scalars().all()
        wiki_owners_by_id = {int(u.id): u for u in owner_rows if u.id is not None}

    t_fn = get_i18n_service().make_translator(locale)
    guide_doc = (
        WikiIndexService.read_static_guide(sidebar_state["wiki_guide_slug"])
        if can_read_guides
        else None
    )
    if can_read_guides and guide_doc is None and sidebar_state["wiki_guide_slug"] != "user_guide_en":
        guide_doc = WikiIndexService.read_static_guide("user_guide_en")

    home_guide_html = None
    if guide_doc is not None:
        clean_guide_body = _strip_duplicate_leading_h1(guide_doc.body, guide_doc.title)
        home_guide_html, _ = await WikiIndexService.render_markdown_with_entities(
            session,
            clean_guide_body,
            locale=locale,
            t=t_fn,
            current_user=current_user,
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
        wiki_owners_by_id=wiki_owners_by_id,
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
    visibility: str = Query(default="public"),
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
            required_permission="wiki:write",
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
        current_user=current_user,
    )

    wiki_categories = await WikiIndexService.list_categories(session)
    valid_slugs = {c.slug for c in wiki_categories}
    requested_cat = (category or type).strip() or WikiPageType.GENERAL.value
    safe_return_to = validate_internal_wiki_slug(return_to)
    access_ctx = await _load_wiki_editor_access_context(
        session,
        current_user,
        page=None,
        requested_visibility=visibility,
    )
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
        **access_ctx,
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
    if not await WikiAccessService.can_read_guides(session, current_user):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="wiki:read",
            detail="Missing required permission: wiki:read",
            active_nav="wiki",
        )

    await WikiIndexService.sync_all(session)
    doc = WikiIndexService.read_static_guide(guide_slug)
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    stale_page: WikiPage | None = None
    is_stale_missing = doc is None
    if doc is None:
        safe_guide_slug = slugify_wiki_id(guide_slug, fallback="")
        if safe_guide_slug:
            stale_page = await session.get(WikiPage, safe_guide_slug)
            if stale_page is not None and not stale_page.is_stale:
                stale_page.is_stale = True
                await session.commit()
        doc = ParsedWikiDocument(
            slug=guide_slug,
            title=stale_page.title if stale_page is not None else guide_slug,
            page_type="guide",
            body="",
        )
        rendered_html, entity_cards = "", []
    else:
        clean_guide_body = _strip_duplicate_leading_h1(doc.body, doc.title)
        rendered_html, entity_cards = await WikiIndexService.render_markdown_with_entities(
            session,
            clean_guide_body,
            locale=locale,
            t=t_fn,
            current_user=current_user,
        )
    sidebar_state = await _build_wiki_sidebar_state(
        session, current_user=current_user, q=q, locale=locale
    )
    active_guide_sections = (
        [] if is_stale_missing else WikiIndexService.extract_guide_sections(doc.slug)
    )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="wiki",
        can_write_wiki=_can_write_wiki(current_user),
        can_delete_wiki_page=(
            await WikiAccessService.can_delete(session, stale_page, current_user)
            if stale_page is not None
            else False
        ),
        active_page=stale_page,
        active_doc=doc,
        is_static_guide=True,
        is_stale_missing=is_stale_missing,
        active_guide_sections=active_guide_sections,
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
    if (
        not current_user.is_authenticated
        and not await WikiAccessService.can_read_guides(session, current_user)
    ):
        raise HTTPException(status_code=403, detail="Missing required permission: wiki:read")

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
        current_user=current_user,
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
    visibility: str,
    collaborators_json: str,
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
    await WikiIndexService.sync_all(session)
    raw_return_to = return_to.strip() or request.query_params.get("return_to", "").strip()
    safe_return_to = validate_internal_wiki_slug(raw_return_to)
    wants_json = "application/json" in (request.headers.get("accept") or "").lower()

    orig_clean = slugify_wiki_id(original_slug.strip(), fallback="") if original_slug.strip() else ""
    existing_orig = await session.get(WikiPage, orig_clean) if orig_clean else None

    if existing_orig is not None:
        if not await WikiAccessService.can_edit(session, existing_orig, current_user):
            raise HTTPException(status_code=403, detail="Access denied to edit this wiki note")
    else:
        if not _can_write_wiki(current_user):
            raise HTTPException(status_code=403, detail="Missing required permission to save wiki notes")

    if not title.strip():
        if wants_json:
            return JSONResponse({"ok": False, "error": "empty_title"}, status_code=422)
        target = f"/wiki/{quote(original_slug.strip())}/edit" if original_slug.strip() else "/wiki/new"
        err_qs = "error=empty_title"
        if safe_return_to:
            err_qs += f"&return_to={quote(safe_return_to)}"
        return RedirectResponse(url=f"{target}?{err_qs}", status_code=303)

    resolved_slug = slugify_wiki_id(slug.strip() or title.strip(), fallback="note")
    existing_target = await session.get(WikiPage, resolved_slug)
    if existing_target is not None and (existing_orig is None or existing_target.slug != existing_orig.slug):
        if not await WikiAccessService.can_edit(session, existing_target, current_user):
            raise HTTPException(status_code=403, detail="Access denied to overwrite target wiki note")

    ref_page = existing_orig or existing_target
    vis_to_save: str | None = None
    collabs_to_save: Any = None
    owner_uid_to_save: int | None = None

    if ref_page is None:
        if current_user.is_authenticated and current_user.id > 0:
            owner_uid_to_save = current_user.id
        vis_to_save = normalize_wiki_visibility(visibility or "public")
        collabs_to_save = collaborators_json if collaborators_json.strip() else []
    else:
        if await WikiAccessService.can_manage_access(session, ref_page, current_user):
            if visibility.strip():
                vis_to_save = normalize_wiki_visibility(visibility)
            if collaborators_json.strip():
                collabs_to_save = collaborators_json
            if (
                ref_page.owner_user_id is None
                and vis_to_save in ("shared", "private")
                and current_user.is_authenticated
                and current_user.id > 0
            ):
                owner_uid_to_save = current_user.id

    eff_category = (category or page_type).strip() or WikiPageType.GENERAL.value
    page = await WikiIndexService.save_page(
        session,
        title=title,
        body=body,
        slug=slug.strip() or None,
        original_slug=original_slug.strip() or None,
        page_type=eff_category,
        visibility=vis_to_save,
        owner_user_id=owner_uid_to_save,
        collaborators=collabs_to_save,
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
    visibility: str = Form(default=""),
    collaborators_json: str = Form(default=""),
    collaborators: str = Form(default=""),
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
    eff_collabs = collaborators_json if collaborators_json.strip() else collaborators
    return await _handle_wiki_form_save(
        request,
        title=title,
        slug=slug,
        original_slug=original_slug,
        page_type=page_type,
        category=category,
        visibility=visibility,
        collaborators_json=eff_collabs,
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
    visibility: str = Form(default=""),
    collaborators_json: str = Form(default=""),
    collaborators: str = Form(default=""),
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
    eff_collabs = collaborators_json if collaborators_json.strip() else collaborators
    return await _handle_wiki_form_save(
        request,
        title=title,
        slug=slug,
        original_slug=original_slug,
        page_type=page_type,
        category=category,
        visibility=visibility,
        collaborators_json=eff_collabs,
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
                fallback_owner_user_id=(
                    current_user.id if (current_user.is_authenticated and current_user.id > 0) else None
                ),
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


@router.post("/wiki/cleanup-stale")
async def wiki_cleanup_stale_form(
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if not _can_write_wiki(current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to clean up wiki index")
    await WikiIndexService.cleanup_stale_pages(session)
    return RedirectResponse(url="/wiki?deleted=1", status_code=303)


@router.get("/wiki/{slug}/export")
async def wiki_export_markdown(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    exported = WikiIndexService.export_markdown_file(safe_slug) if safe_slug else None
    if page is None or exported is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if not await WikiAccessService.can_read(session, page, current_user):
        raise HTTPException(status_code=403, detail="Access denied for this wiki note")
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
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    doc = WikiIndexService.read_page_document(safe_slug) if safe_slug else None
    if page is None or doc is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")

    if not await WikiAccessService.can_edit(session, page, current_user):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="wiki:write",
            detail="Missing required permission to edit this wiki note",
            active_nav="wiki",
        )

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
        current_user=current_user,
    )

    wiki_categories = await WikiIndexService.list_categories(session)
    valid_slugs = {c.slug for c in wiki_categories}
    access_ctx = await _load_wiki_editor_access_context(
        session,
        current_user,
        page=page,
    )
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
        **access_ctx,
    )
    return templates.TemplateResponse(request, "wiki_editor.html", ctx)


@router.post("/wiki/{slug}/toggle-task")
async def wiki_toggle_checklist_task(
    slug: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    existing_page = await session.get(WikiPage, safe_slug) if safe_slug else None
    if existing_page is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if not await WikiAccessService.can_edit(session, existing_page, current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to edit this wiki note")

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
        slug=safe_slug,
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
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    if page is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if not await WikiAccessService.can_delete(session, page, current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to delete this wiki note")
    existed = await WikiIndexService.delete_page(session, safe_slug)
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
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    if page is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")

    if not await WikiAccessService.can_read(session, page, current_user):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="wiki:read",
            detail="Access denied for this wiki note",
            active_nav="wiki",
        )

    doc = WikiIndexService.read_page_document(safe_slug) if safe_slug else None
    is_stale_missing = doc is None
    if doc is None:
        if not page.is_stale:
            page.is_stale = True
            await session.commit()
        doc = ParsedWikiDocument(
            slug=page.slug,
            title=page.title,
            page_type=page.page_type,
            tags=list(page.tags or []),
            linked_item_ids=list(page.linked_item_ids or []),
            linked_project_ids=list(page.linked_project_ids or []),
            linked_location_ids=list(page.linked_location_ids or []),
            sources=list(page.sources or []),
            visibility=page.visibility,
            body="",
            updated_at=page.updated_at,
        )

    can_write_global = _can_write_wiki(current_user)
    can_edit_page = await WikiAccessService.can_edit(session, page, current_user)
    can_delete_page = await WikiAccessService.can_delete(session, page, current_user)
    if can_edit_page:
        access_ctx = await _load_wiki_editor_access_context(
            session,
            current_user,
            page=page,
        )
    else:
        readonly_owner: User | None = None
        if page.owner_user_id:
            readonly_owner = await session.get(User, page.owner_user_id)
        elif doc.owner:
            readonly_owner = await WikiIndexService._resolve_user_ref(session, doc.owner)
        access_ctx = {
            "can_manage_wiki_access": False,
            "wiki_owner_user": readonly_owner,
        }
    if access_ctx.get("wiki_owner_user") is None and doc.owner:
        access_ctx["wiki_owner_user"] = await WikiIndexService._resolve_user_ref(
            session, doc.owner
        )
    locale = await _resolve_view_locale(request, session, current_user)
    t_fn = get_i18n_service().make_translator(locale)
    if is_stale_missing:
        rendered_html, entity_cards = "", []
    else:
        rendered_html, entity_cards = await WikiIndexService.render_markdown_with_entities(
            session,
            doc.body,
            extra_item_ids=doc.linked_item_ids,
            extra_project_ids=doc.linked_project_ids,
            extra_location_ids=doc.linked_location_ids,
            locale=locale,
            t=t_fn,
            page_slug=page.slug,
            interactive_tasks=can_edit_page,
            current_user=current_user,
        )
    backlinks = await WikiIndexService.get_backlinks_for_page(
        session, page.slug, current_user=current_user
    )
    sidebar_state = await _build_wiki_sidebar_state(
        session,
        current_user=current_user,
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
        can_write_wiki=can_write_global,
        can_edit_wiki_page=can_edit_page,
        can_delete_wiki_page=can_delete_page,
        can_manage_wiki_categories=_can_manage_wiki_categories(current_user),
        active_page=page,
        active_doc=doc,
        is_static_guide=False,
        is_stale_missing=is_stale_missing,
        rendered_html=rendered_html,
        entity_cards=entity_cards,
        backlinks=backlinks,
        wiki_saved=bool(saved),
        wiki_imported=imported,
        wiki_deleted=False,
        wiki_synced=bool(synced),
        wiki_error="",
        **sidebar_state,
        **access_ctx,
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
        pages = await WikiIndexService.list_pages(session, current_user=current_user)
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
    if (
        not current_user.is_authenticated
        and not await WikiAccessService.can_read_guides(session, current_user)
    ):
        raise HTTPException(status_code=403, detail="Missing required permission: wiki:read")

    await WikiIndexService.sync_all(session)
    if q.strip():
        hits = await WikiIndexService.search_knowledge(
            session,
            q.strip(),
            source_type=source_type.strip() or None,
            page_type=page_type.strip() or None,
            tag=tag.strip() or None,
            current_user=current_user,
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
                        "visibility": h.visibility,
                    }
                    for h in hits
                ],
            }
        )

    pages = await WikiIndexService.list_pages(
        session,
        page_type=page_type.strip() or None,
        tag=tag.strip() or None,
        current_user=current_user,
    )
    return JSONResponse({"pages": [_serialize_wiki_page_json(p) for p in pages]})


@router.get("/api/wiki/pages/{slug}")
async def api_get_wiki_page(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    doc = WikiIndexService.read_page_document(safe_slug) if safe_slug else None
    if page is None or doc is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if not await WikiAccessService.can_read(session, page, current_user):
        raise HTTPException(status_code=403, detail="Access denied for this wiki note")
    backlinks = await WikiIndexService.get_backlinks_for_page(
        session, page.slug, current_user=current_user
    )
    collab_views = await WikiIndexService.list_collaborators(session, page.slug)
    collabs_json = [
        {"user_id": cv.user.id, "username": cv.user.username, "access_level": cv.collaborator.normalized_access_level}
        for cv in collab_views
    ]
    payload = _serialize_wiki_page_json(page, body=doc.body, collaborators=collabs_json)
    payload["backlinks"] = [{"slug": b.slug, "title": b.title} for b in backlinks]
    return JSONResponse(payload)


@router.post("/api/wiki/pages", status_code=201)
async def api_upsert_wiki_page(
    payload: WikiPageUpsertPayload,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await WikiIndexService.sync_all(session)
    orig_clean = slugify_wiki_id(payload.original_slug or "", fallback="") if payload.original_slug else ""
    resolved_slug = slugify_wiki_id(payload.slug or payload.title, fallback="note")
    existing_orig = await session.get(WikiPage, orig_clean) if orig_clean else None
    existing_target = await session.get(WikiPage, resolved_slug)
    ref_page = existing_orig or existing_target

    if ref_page is not None:
        if not await WikiAccessService.can_edit(session, ref_page, current_user):
            raise HTTPException(status_code=403, detail="Access denied to edit this wiki note")
        if existing_orig is not None and existing_target is not None and existing_orig.slug != existing_target.slug:
            if not await WikiAccessService.can_edit(session, existing_target, current_user):
                raise HTTPException(status_code=403, detail="Access denied to overwrite target wiki note")
    else:
        if not _can_write_wiki(current_user):
            raise HTTPException(status_code=403, detail="Missing required permission to save wiki notes")

    vis_to_save: str | None = None
    collabs_to_save: Any = None
    owner_uid_to_save: int | None = None

    if ref_page is None:
        if current_user.is_authenticated and current_user.id > 0:
            owner_uid_to_save = current_user.id
        vis_to_save = payload.visibility or "public"
        collabs_to_save = payload.collaborators if payload.collaborators is not None else []
    elif await WikiAccessService.can_manage_access(session, ref_page, current_user):
        vis_to_save = payload.visibility
        collabs_to_save = payload.collaborators
        if (
            ref_page.owner_user_id is None
            and vis_to_save in ("shared", "private")
            and current_user.is_authenticated
            and current_user.id > 0
        ):
            owner_uid_to_save = current_user.id

    try:
        eff_cat = (payload.category or payload.page_type or WikiPageType.GENERAL.value).strip()
        page = await WikiIndexService.save_page(
            session,
            title=payload.title,
            body=payload.body,
            slug=payload.slug,
            original_slug=payload.original_slug,
            page_type=eff_cat,
            visibility=vis_to_save,
            owner_user_id=owner_uid_to_save,
            collaborators=collabs_to_save,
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
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    if page is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if not await WikiAccessService.can_delete(session, page, current_user):
        raise HTTPException(status_code=403, detail="Missing required permission to delete this wiki note")
    deleted = await WikiIndexService.delete_page(session, safe_slug)
    if not deleted:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    return JSONResponse({"deleted": True, "slug": safe_slug})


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
            fallback_owner_user_id=(
                current_user.id if (current_user.is_authenticated and current_user.id > 0) else None
            ),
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
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    await WikiIndexService.sync_all(session)
    safe_slug = slugify_wiki_id(slug, fallback="")
    page = await session.get(WikiPage, safe_slug) if safe_slug else None
    exported = WikiIndexService.export_markdown_file(safe_slug) if safe_slug else None
    if page is None or exported is None:
        raise HTTPException(status_code=404, detail="Wiki page not found")
    if not await WikiAccessService.can_read(session, page, current_user):
        raise HTTPException(status_code=403, detail="Access denied for this wiki note")
    filename, content = exported
    return Response(
        content=content.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )
