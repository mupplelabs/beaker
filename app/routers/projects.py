"""Projects & BOM management views (availability check, restock hand-off, checkout, collaborators)."""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import (
    Item,
    Project,
    ProjectAsset,
    ProjectCollaborator,
    ProjectStatus,
    ProjectTaskPriority,
    ProjectTaskStatus,
    Role,
    User,
)
from app.routers.hardware import _render_trigger_result
from app.routers.views import (
    _base_context,
    _render_forbidden_view,
    _resolve_view_locale,
    templates,
)
from app.services import (
    CurrentUserContext,
    LocationHardwareService,
    ProjectService,
    get_current_user,
    get_i18n_service,
    require_permission,
)
from app.services.bom_import_service import BOM_IMPORTABLE_FIELDS, BomImportService
from app.services.pcb_inspector_service import PcbInspectorService
from app.services.wiki_service import WikiIndexService
from app.models import WikiTargetType

router = APIRouter(tags=["projects"])

_KNOWN_PROJECT_SAVED_CODES: frozenset[str] = frozenset(
    {
        "created",
        "updated",
        "bom_added",
        "bom_updated",
        "bom_removed",
        "collaborator_added",
        "collaborator_role_updated",
        "collaborator_removed",
        "visibility_updated",
        "asset_uploaded",
        "asset_updated",
        "asset_deleted",
        "link_added",
        "link_moved",
        "link_deleted",
        "snapshot_created",
        "snapshot_deleted",
        "item_pinned",
        "note_added",
        "note_deleted",
        "bom_imported",
        "task_created",
        "task_updated",
        "task_deleted",
    }
)

_KNOWN_PROJECT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "empty_name",
        "empty_task_title",
        "task_not_found",
        "bom_item_not_found",
        "item_not_found",
        "invalid_quantity",
        "user_not_found",
        "owner_is_already_member",
        "collaborator_not_found",
        "invalid_collaborator_role",
        "invalid_visibility",
        "empty_upload",
        "upload_too_large",
        "unsupported_file_type",
        "gallery_requires_image",
        "asset_not_found",
        "invalid_link_title",
        "invalid_link_url",
        "link_not_found",
        "pcb_analysis_not_found",
        "empty_version_tag",
        "snapshot_not_found",
        "invalid_note_content",
        "note_not_found",
        "empty_bom_file",
        "unsupported_bom_format",
        "invalid_xlsx_file",
        "invalid_kicad_xml",
        "invalid_kicad_netlist",
        "bom_stage_expired",
    }
)


def _normalize_project_error_code(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    if clean == "Project name must not be empty":
        return "empty_name"
    return clean


def _resolve_project_saved_message(saved: str, locale: str) -> str:
    code = (saved or "").strip()
    if not code:
        return ""
    if code in _KNOWN_PROJECT_SAVED_CODES:
        return get_i18n_service().translate(f"projects.saved_{code}", locale=locale)
    return code


def _resolve_project_error_message(error: str, locale: str) -> str:
    code = _normalize_project_error_code(error)
    if not code:
        return ""
    if code in _KNOWN_PROJECT_ERROR_CODES:
        return get_i18n_service().translate(f"projects.error_{code}", locale=locale)
    return code


def _parse_qty(raw: str) -> float | None:
    text = (raw or "").strip().replace(",", ".")
    try:
        val = float(text)
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_status(raw: str) -> ProjectStatus | None:
    norm = (raw or "").strip().lower()
    for st in ProjectStatus:
        if st.value == norm:
            return st
    return None


def _parse_due_date(raw: str | None) -> datetime | None:
    clean = (raw or "").strip()
    if not clean:
        return None
    try:
        dt = datetime.fromisoformat(clean[:10])
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def _build_task_panel_context(
    session: AsyncSession,
    project: Project,
    availability: object,
    collaborators: list[object],
    project_owner: User | None,
) -> dict[str, object]:
    pid = int(project.id or 0)
    tasks = await ProjectService.list_tasks(session, pid)
    assignee_options: list[dict[str, object]] = []
    seen_uids: set[int] = set()
    if project_owner is not None and project_owner.id is not None and project_owner.username != "guest":
        assignee_options.append(
            {
                "id": int(project_owner.id),
                "label": project_owner.display_name or project_owner.username,
            }
        )
        seen_uids.add(int(project_owner.id))
    for cv in collaborators:
        u_obj = getattr(cv, "user", None)
        if u_obj is not None and u_obj.id is not None and int(u_obj.id) not in seen_uids and u_obj.username != "guest":
            assignee_options.append(
                {
                    "id": int(u_obj.id),
                    "label": u_obj.display_name or u_obj.username,
                }
            )
            seen_uids.add(int(u_obj.id))

    assignee_names = {int(opt["id"]): str(opt["label"]) for opt in assignee_options}
    bom_lines = getattr(availability, "lines", []) or []
    bom_items_by_id: dict[int, object] = {}
    bom_options: list[dict[str, object]] = []
    for ln in bom_lines:
        bom_obj = getattr(ln, "bom", None)
        item_obj = getattr(ln, "item", None)
        if bom_obj is not None and bom_obj.id is not None and item_obj is not None:
            bom_items_by_id[int(bom_obj.id)] = ln
            bom_options.append(
                {
                    "id": int(bom_obj.id),
                    "code": item_obj.code or f"#{item_obj.id}",
                    "name": item_obj.name,
                    "status": getattr(ln, "status", "ok"),
                }
            )

    milestones = sorted({t.milestone.strip() for t in tasks if t.milestone and t.milestone.strip()})
    done_count = sum(1 for t in tasks if t.status == ProjectTaskStatus.DONE)
    tasks_by_bom_id: dict[int, list[object]] = {}
    for t in tasks:
        if t.bom_item_id is not None:
            tasks_by_bom_id.setdefault(int(t.bom_item_id), []).append(t)

    return {
        "project_tasks": tasks,
        "task_done_count": done_count,
        "task_total_count": len(tasks),
        "task_assignee_options": assignee_options,
        "task_assignee_names": assignee_names,
        "task_bom_options": bom_options,
        "bom_items_by_id": bom_items_by_id,
        "tasks_by_bom_id": tasks_by_bom_id,
        "task_milestones": milestones,
        "task_statuses": [s.value for s in ProjectTaskStatus],
        "task_priorities": [p.value for p in ProjectTaskPriority],
        "today_iso": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }


def _redirect(project_id: int | None = None, **params: object) -> RedirectResponse:
    base = f"/projects/{project_id}" if project_id else "/projects"
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    url = f"{base}?{urlencode(clean)}" if clean else base
    return RedirectResponse(url=url, status_code=303)


async def _require_editable_project(
    session: AsyncSession,
    project_id: int,
    current_user: CurrentUserContext,
) -> Project:
    project = await ProjectService.get_project(session, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    if not await ProjectService.can_edit_project(session, project, current_user):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission: project:collaborator",
        )
    return project


async def _require_owner_or_admin_project(
    session: AsyncSession,
    project_id: int,
    current_user: CurrentUserContext,
) -> Project:
    project = await ProjectService.get_project(session, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    if not ProjectService.can_manage_collaborators(project, current_user):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission: project:owner",
        )
    return project


@router.get("/projects", response_class=HTMLResponse)
async def projects_index(
    request: Request,
    error: str = Query(default=""),
    deleted: str = Query(default=""),
    new: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_any_permission("project:read", "project:use", "project:read_public"):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="project:use",
            detail="Missing required permission (one of: project:read, project:use, project:read_public)",
            active_nav="projects",
        )
    locale = await _resolve_view_locale(request, session, current_user)
    projects = await ProjectService.list_visible_projects(session, current_user)
    owner_ids = {p.owner_user_id for p in projects}
    owners_by_id: dict[int, User] = {}
    if owner_ids:
        owner_rows = (
            await session.execute(select(User).where(User.id.in_(owner_ids)))
        ).scalars().all()
        owners_by_id = {u.id: u for u in owner_rows if u.id is not None}

    proj_ids = [int(p.id) for p in projects if p.id is not None]
    collabs_by_project: dict[int, list[tuple[ProjectCollaborator, User]]] = {}
    if proj_ids:
        collab_rows = (
            await session.execute(
                select(ProjectCollaborator, User)
                .join(User, ProjectCollaborator.user_id == User.id)
                .where(
                    ProjectCollaborator.project_id.in_(proj_ids),
                    User.is_active.is_(True),
                    User.username != "guest",
                )
                .order_by(ProjectCollaborator.id)
            )
        ).all()
        for pc, u_obj in collab_rows:
            collabs_by_project.setdefault(int(pc.project_id), []).append((pc, u_obj))

    project_member_stacks: dict[int, list[dict[str, object]]] = {}
    for p in projects:
        if p.id is None:
            continue
        pid = int(p.id)
        stack: list[dict[str, object]] = []
        seen_uids: set[int] = set()
        owner_u = owners_by_id.get(p.owner_user_id)
        if owner_u is not None and owner_u.id is not None and owner_u.username != "guest":
            stack.append({"user": owner_u, "role": "owner"})
            seen_uids.add(int(owner_u.id))
        for pc, u_obj in collabs_by_project.get(pid, []):
            if u_obj.id is not None and int(u_obj.id) not in seen_uids:
                stack.append({"user": u_obj, "role": pc.access_level})
                seen_uids.add(int(u_obj.id))
        project_member_stacks[pid] = stack

    overviews = []
    project_roles: dict[int, str] = {}
    for p in projects:
        assert p.id is not None
        avail = await ProjectService.compute_availability(session, p.id, locale=locale)
        overviews.append(avail)
        project_roles[p.id] = await ProjectService.get_effective_project_role(
            session, p, current_user
        )
    can_create_project = (
        current_user.role.name != "guest"
        and current_user.has_any_permission("project:use", "project:create")
    )
    wants_new_modal = new.strip().lower() in ("1", "true", "yes", "on")
    open_new_project_modal = bool(
        can_create_project and (wants_new_modal or bool(error))
    )
    norm_error = _normalize_project_error_code(error)
    i18n = get_i18n_service()
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="projects",
        project_overviews=overviews,
        project_owners=owners_by_id,
        project_member_stacks=project_member_stacks,
        project_roles=project_roles,
        project_statuses=[s.value for s in ProjectStatus],
        proj_error=norm_error,
        proj_error_msg=_resolve_project_error_message(norm_error, locale),
        proj_deleted=bool(deleted),
        proj_deleted_msg=i18n.translate("projects.deleted_msg", locale=locale) if deleted else "",
        can_create_project=can_create_project,
        open_new_project_modal=open_new_project_modal,
    )
    return templates.TemplateResponse(request, "projects.html", ctx)


@router.post("/projects/create")
@router.post("/projects", include_in_schema=False)
async def create_project(
    name: str = Form(default=""),
    description: str = Form(default=""),
    visibility: str = Form(default="private"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> RedirectResponse:
    if current_user.role.name == "guest" or not current_user.has_any_permission(
        "project:use", "project:create"
    ):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission: project:use",
        )
    try:
        project = await ProjectService.create_project(
            session,
            name=name,
            description=description,
            visibility=visibility,
            owner_user_id=current_user.id,
        )
    except ValueError as exc:
        return _redirect(None, error=_normalize_project_error_code(str(exc)))
    return _redirect(project.id, saved="created")


@router.get("/projects/{project_id}", response_class=HTMLResponse)
async def project_detail(
    project_id: int,
    request: Request,
    saved: str = Query(default=""),
    error: str = Query(default=""),
    flagged: int | None = Query(default=None),
    checked_out: float | None = Query(default=None),
    short: int | None = Query(default=None),
    lit: int | None = Query(default=None),
    lit_failed: int | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_any_permission("project:read", "project:use", "project:read_public"):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="project:use",
            detail="Missing required permission (one of: project:read, project:use, project:read_public)",
            active_nav="projects",
        )
    project = await ProjectService.get_project(session, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    effective_role = await ProjectService.get_effective_project_role(session, project, current_user)
    if effective_role == "none":
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="project:collaborator",
            detail="Missing required permission: project:collaborator",
            active_nav="projects",
        )

    locale = await _resolve_view_locale(request, session, current_user)
    availability = await ProjectService.compute_availability(session, project_id, locale=locale)
    can_edit_this_project = (
        effective_role in ("owner", "editor") and current_user.has_permission("project:use")
    )
    can_manage_collabs = (
        effective_role == "owner"
        and current_user.has_any_permission("project:use", "system:admin")
    )
    collaborators = await ProjectService.list_collaborators(session, project_id)
    project_owner = await session.get(User, project.owner_user_id)

    candidate_users: list[User] = []
    if can_manage_collabs:
        existing_ids = {project.owner_user_id, *(cv.user.id for cv in collaborators if cv.user.id)}
        all_active = (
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
        candidate_users = [
            u for u in all_active if u.id is not None and u.id > 0 and u.id not in existing_ids
        ]

    item_rows = (await session.execute(select(Item.id, Item.code, Item.name).order_by(Item.name))).all()
    picker_items = [
        {"id": int(r[0]), "code": r[1] or f"#{r[0]}", "name": r[2]} for r in item_rows if r[0] is not None
    ]
    hw_cfg = await LocationHardwareService.get_effective_config(session)
    lit_capable_ids: list[int] = []
    for ln in availability.lines:
        for st, loc, _ in ln.summary.stocks:
            if loc.id is not None and st.quantity > 0 and loc.id not in lit_capable_ids:
                if LocationHardwareService.resolve_target(loc, hw_cfg) is not None:
                    lit_capable_ids.append(loc.id)
    norm_error = _normalize_project_error_code(error)
    await WikiIndexService.sync_all(session)
    linked_wiki_pages = await WikiIndexService.get_pages_for_entity(
        session,
        WikiTargetType.PROJECT.value,
        project_id,
        current_user=current_user,
    )
    can_write_wiki = (
        current_user.role.name != "guest"
        and current_user.has_any_permission("wiki:write", "item:create", "item:update", "system:admin")
    )
    all_assets = await ProjectService.list_assets(session, project_id)
    project_files = [a for a in all_assets if a.asset_kind != "gallery"]
    project_gallery = [a for a in all_assets if a.asset_kind == "gallery"]
    bom_datasheets = ProjectService.aggregate_bom_datasheets(availability)
    project_links = await ProjectService.list_links(session, project_id)
    project_moodboard_notes = await ProjectService.list_moodboard_notes(session, project_id)
    uploader_ids = {a.uploaded_by_user_id for a in all_assets if a.uploaded_by_user_id}
    asset_uploader_names: dict[int, str] = {}
    if uploader_ids:
        u_rows = (await session.execute(select(User).where(User.id.in_(uploader_ids)))).scalars().all()
        asset_uploader_names = {int(u.id): (u.display_name or u.username) for u in u_rows if u.id is not None}
    project_pcb_analyses = await PcbInspectorService.list_visible_analyses(
        session,
        current_user,
        project_id=project_id,
        limit=20,
    )
    attachable_pcb_analyses = (
        await PcbInspectorService.list_visible_analyses(session, current_user, limit=30)
        if can_edit_this_project
        else []
    )
    project_snapshots = await ProjectService.list_snapshots(session, project_id)
    task_ctx = await _build_task_panel_context(
        session,
        project,
        availability,
        collaborators,
        project_owner,
    )

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="projects",
        availability=availability,
        project=availability.project,
        project_owner=project_owner,
        project_collaborators=collaborators,
        collaborator_candidates=candidate_users,
        effective_project_role=effective_role,
        can_edit_project=can_edit_this_project,
        can_manage_project_collaborators=can_manage_collabs,
        picker_items=picker_items,
        project_statuses=[s.value for s in ProjectStatus],
        hw_capable_bin_count=len(lit_capable_ids),
        linked_wiki_pages=linked_wiki_pages,
        can_write_wiki=can_write_wiki,
        project_files=project_files,
        project_gallery=project_gallery,
        bom_datasheets=bom_datasheets,
        project_links=project_links,
        project_moodboard_notes=project_moodboard_notes,
        asset_uploader_names=asset_uploader_names,
        project_pcb_analyses=project_pcb_analyses,
        attachable_pcb_analyses=attachable_pcb_analyses,
        project_snapshots=project_snapshots,
        **task_ctx,
        proj_saved=saved,
        proj_saved_msg=_resolve_project_saved_message(saved, locale),
        proj_error=norm_error,
        proj_error_msg=_resolve_project_error_message(norm_error, locale),
        flagged_count=flagged,
        checked_out_qty=checked_out,
        short_count=short,
        lit_count=lit,
        lit_failed_count=lit_failed,
    )
    return templates.TemplateResponse(request, "project_detail.html", ctx)


@router.post("/projects/{project_id}/collaborators")
@router.post("/projects/{project_id}/collaborators/add", include_in_schema=False)
async def add_project_collaborator(
    project_id: int,
    user_id: str = Form(default=""),
    username: str = Form(default=""),
    access_level: str = Form(default=""),
    role: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_owner_or_admin_project(session, project_id, current_user)
    target_uid: int | None = None
    if user_id.strip().isdigit():
        target_uid = int(user_id.strip())
    elif username.strip():
        clean_uname = username.strip().lstrip("@")
        found = (
            await session.execute(select(User).where(User.username == clean_uname))
        ).scalar_one_or_none()
        if found is not None and found.id is not None:
            target_uid = found.id
    if target_uid is None:
        return _redirect(project_id, error="user_not_found")
    chosen_role = (access_level or role or "editor").strip().lower()
    try:
        await ProjectService.add_collaborator(
            session, project_id, user_id=target_uid, role=chosen_role
        )
    except ValueError as exc:
        return _redirect(project_id, error=str(exc))
    return _redirect(project_id, saved="collaborator_added")


@router.post("/projects/{project_id}/collaborators/{collab_user_id}/role")
async def update_project_collaborator_role(
    project_id: int,
    collab_user_id: int,
    access_level: str = Form(default=""),
    role: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_owner_or_admin_project(session, project_id, current_user)
    chosen_role = (access_level or role).strip().lower()
    try:
        await ProjectService.update_collaborator_role(
            session, project_id, user_id=collab_user_id, access_level=chosen_role
        )
    except ValueError as exc:
        return _redirect(project_id, error=str(exc))
    return _redirect(project_id, saved="collaborator_role_updated")


@router.post("/projects/{project_id}/collaborators/{collab_user_id}/remove")
@router.post("/projects/{project_id}/collaborators/{collab_user_id}/delete", include_in_schema=False)
async def remove_project_collaborator(
    project_id: int,
    collab_user_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_owner_or_admin_project(session, project_id, current_user)
    try:
        await ProjectService.remove_collaborator(session, project_id, user_id=collab_user_id)
    except ValueError as exc:
        return _redirect(project_id, error=str(exc))
    return _redirect(project_id, saved="collaborator_removed")


@router.post("/projects/{project_id}/update")
async def update_project(
    project_id: int,
    name: str = Form(default=""),
    description: str = Form(default=""),
    status: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.update_project(
            session,
            project_id,
            name=name,
            description=description,
            status=_parse_status(status),
        )
    except ValueError as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _redirect(project_id, error=_normalize_project_error_code(str(exc)))
    return _redirect(project_id, saved="updated")


@router.post("/projects/{project_id}/visibility")
async def change_project_visibility(
    project_id: int,
    visibility: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    project = await _require_owner_or_admin_project(session, project_id, current_user)
    raw = visibility.strip().lower()
    if not raw:
        current_vis = (project.visibility or "private").strip().lower()
        target_vis = "public" if current_vis == "private" else "private"
    else:
        target_vis = raw
    try:
        await ProjectService.update_project(session, project_id, visibility=target_vis)
    except ValueError as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _redirect(project_id, error=str(exc))
    return _redirect(project_id, saved="visibility_updated")


@router.post("/projects/{project_id}/delete")
async def delete_project(
    project_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_owner_or_admin_project(session, project_id, current_user)
    try:
        await ProjectService.delete_project(session, project_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _redirect(None, deleted="1")


@router.post("/projects/{project_id}/bom/add")
async def add_bom_line(
    project_id: int,
    item_ref: str = Form(default=""),
    required_quantity: str = Form(default="1"),
    notes: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    item = await ProjectService.resolve_item_reference(session, item_ref)
    if item is None or item.id is None:
        return _redirect(project_id, error="item_not_found")
    qty = _parse_qty(required_quantity)
    if qty is None:
        return _redirect(project_id, error="invalid_quantity")
    await ProjectService.add_bom_item(
        session, project_id, item_id=item.id, required_quantity=qty, notes=notes
    )
    return _redirect(project_id, saved="bom_added")


@router.post("/projects/{project_id}/bom/{bom_id}/update")
async def update_bom_line(
    project_id: int,
    bom_id: int,
    required_quantity: str = Form(default=""),
    notes: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    qty = _parse_qty(required_quantity)
    if qty is None:
        return _redirect(project_id, error="invalid_quantity")
    try:
        await ProjectService.update_bom_item(
            session, project_id, bom_id, required_quantity=qty, notes=notes
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _redirect(project_id, saved="bom_updated")


@router.post("/projects/{project_id}/bom/{bom_id}/delete")
async def delete_bom_line(
    project_id: int,
    bom_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.remove_bom_item(session, project_id, bom_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _redirect(project_id, saved="bom_removed")


@router.post("/projects/{project_id}/restock-shortages")
async def restock_shortages(
    project_id: int,
    bom_id: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        count = await ProjectService.add_shortages_to_restock(
            session,
            project_id,
            bom_id=int(bom_id) if bom_id.strip().isdigit() else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _redirect(project_id, flagged=count)


@router.post("/projects/{project_id}/checkout")
async def checkout_project(
    project_id: int,
    illuminate: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        result = await ProjectService.checkout(session, project_id, user_id=current_user.id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    lit_ok: int | None = None
    lit_failed: int | None = None
    wants_light = illuminate.strip().lower() in ("1", "true", "on", "yes")
    if wants_light and current_user.has_permission("hardware:trigger") and result.touched_location_ids:
        hw_results = await LocationHardwareService.illuminate_locations(
            session, result.touched_location_ids
        )
        lit_ok = sum(1 for r in hw_results if r.ok)
        lit_failed = sum(1 for r in hw_results if not r.ok and r.message != "not_configured")
    return _redirect(
        project_id,
        checked_out=f"{result.total_deducted:g}",
        short=len(result.short_lines),
        lit=lit_ok,
        lit_failed=lit_failed or None,
    )


@router.post("/projects/{project_id}/illuminate")
async def illuminate_project_bins(
    project_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("hardware:trigger")),
) -> Response:
    project = await ProjectService.get_project(session, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    if not await ProjectService.can_view_project(session, project, current_user):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission: project:collaborator",
        )
    availability = await ProjectService.compute_availability(session, project_id)
    results = await LocationHardwareService.illuminate_locations(session, availability.location_ids)
    return await _render_trigger_result(request, session, current_user, results)


# ---------------------------------------------------------------------------
# Project Moodboard & Workspace Routes (Issue #46)
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/files/{asset_id}")
async def serve_project_asset(
    project_id: int,
    asset_id: int,
    download: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    if not current_user.has_any_permission("project:read", "project:use", "project:read_public"):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission (one of: project:read, project:use, project:read_public)",
        )
    project = await ProjectService.get_project(session, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    if not await ProjectService.can_view_project(session, project, current_user):
        raise HTTPException(
            status_code=403,
            detail="Missing required permission: project:collaborator",
        )
    asset = await session.get(ProjectAsset, asset_id)
    if asset is None or asset.project_id != project_id:
        raise HTTPException(status_code=404, detail="Project asset not found")

    disk_path = ProjectService.resolve_asset_file_path(asset)
    if disk_path is None:
        raise HTTPException(status_code=404, detail="Project asset file missing on disk")

    wants_download = download.strip().lower() in ("1", "true", "yes")
    is_inline_safe = (
        asset.mime_type.startswith(("image/", "application/pdf", "text/"))
        and asset.mime_type != "image/svg+xml"
    )
    if asset.mime_type == "image/svg+xml" and not wants_download:
        # Serve SVG inline only under a strict sandbox CSP preventing embedded script execution
        headers = {
            "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline';",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="{asset.filename}"',
        }
        return FileResponse(path=disk_path, media_type=asset.mime_type, headers=headers)

    disp = "attachment" if (wants_download or not is_inline_safe) else "inline"
    headers = {
        "Content-Security-Policy": "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline';",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'{disp}; filename="{asset.filename}"',
    }
    return FileResponse(path=disk_path, media_type=asset.mime_type, headers=headers)


@router.post("/projects/{project_id}/assets/upload")
async def upload_project_asset(
    project_id: int,
    file: UploadFile = File(...),
    asset_kind: str = Form(default="file"),
    title: str = Form(default=""),
    caption: str = Form(default=""),
    tags: str = Form(default=""),
    is_pinned: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    raw = await file.read() if file else b""
    pinned_flag = is_pinned.strip().lower() in ("1", "true", "yes", "on")
    try:
        await ProjectService.upload_asset(
            session,
            project_id,
            raw_bytes=raw,
            original_filename=file.filename or "upload",
            asset_kind=asset_kind,
            title=title,
            caption=caption,
            tags=tags,
            is_pinned=pinned_flag,
            uploaded_by_user_id=current_user.id,
        )
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="asset_uploaded")


@router.post("/projects/{project_id}/assets/{asset_id}/caption")
async def update_project_asset_caption(
    project_id: int,
    asset_id: int,
    title: str = Form(default=""),
    caption: str = Form(default=""),
    tags: str | None = Form(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.update_asset_caption(
            session,
            project_id,
            asset_id,
            title=title if title.strip() else None,
            caption=caption,
            tags=tags,
        )
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="asset_updated")


@router.post("/projects/{project_id}/assets/{asset_id}/pin")
async def toggle_project_asset_pin(
    project_id: int,
    asset_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.toggle_asset_pin(session, project_id, asset_id)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="item_pinned")


@router.post("/projects/{project_id}/assets/{asset_id}/delete")
async def delete_project_asset(
    project_id: int,
    asset_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.delete_asset(session, project_id, asset_id)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="asset_deleted")


@router.post("/projects/{project_id}/links/add")
async def add_project_link(
    project_id: int,
    title: str = Form(default=""),
    url: str = Form(default=""),
    category: str = Form(default="reference"),
    description: str = Form(default=""),
    pcb_analysis_id: str = Form(default=""),
    tags: str = Form(default=""),
    is_pinned: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    pcb_id = int(pcb_analysis_id.strip()) if pcb_analysis_id.strip().isdigit() else None
    if pcb_id is not None:
        from app.models import PcbAnalysis as _PcbModel

        pcb_rec = await session.get(_PcbModel, pcb_id)
        if pcb_rec is None or not await PcbInspectorService.can_view_analysis(session, pcb_rec, current_user):
            return _redirect(project_id, tab="workspace", error="pcb_analysis_not_found")
    pinned_flag = is_pinned.strip().lower() in ("1", "true", "yes", "on")
    try:
        await ProjectService.add_link(
            session,
            project_id,
            title=title,
            url=url,
            category=category,
            description=description,
            pcb_analysis_id=pcb_id,
            tags=tags,
            is_pinned=pinned_flag,
            created_by_user_id=current_user.id,
        )
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="link_added")


@router.post("/projects/{project_id}/links/{link_id}/pin")
async def toggle_project_link_pin(
    project_id: int,
    link_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.toggle_link_pin(session, project_id, link_id)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="item_pinned")


@router.post("/projects/{project_id}/moodboard/notes")
async def add_project_moodboard_note(
    project_id: int,
    note_kind: str = Form(default="sticky_note"),
    title: str = Form(default=""),
    body: str = Form(default=""),
    swatch_name: list[str] = Form(default=[]),
    swatch_hex: list[str] = Form(default=[]),
    swatch_lines: str = Form(default=""),
    tags: str = Form(default=""),
    is_pinned: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    pinned_flag = is_pinned.strip().lower() in ("1", "true", "yes", "on")
    try:
        await ProjectService.add_moodboard_note(
            session,
            project_id,
            note_kind=note_kind,
            title=title,
            body=body,
            swatch_names=swatch_name,
            swatch_hexes=swatch_hex,
            swatch_lines=swatch_lines,
            tags=tags,
            is_pinned=pinned_flag,
            created_by_user_id=current_user.id,
        )
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="note_added")


@router.post("/projects/{project_id}/moodboard/notes/{note_id}/pin")
async def toggle_project_moodboard_note_pin(
    project_id: int,
    note_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.toggle_moodboard_note_pin(session, project_id, note_id)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="item_pinned")


@router.post("/projects/{project_id}/moodboard/notes/{note_id}/delete")
async def delete_project_moodboard_note(
    project_id: int,
    note_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.delete_moodboard_note(session, project_id, note_id)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="note_deleted")


@router.post("/projects/{project_id}/links/{link_id}/move")
async def move_project_link(
    project_id: int,
    link_id: int,
    direction: str = Form(default="up"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    norm_dir = "down" if direction.strip().lower() == "down" else "up"
    try:
        await ProjectService.move_link(session, project_id, link_id, direction=norm_dir)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="link_moved")


@router.post("/projects/{project_id}/links/{link_id}/delete")
async def delete_project_link(
    project_id: int,
    link_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.delete_link(session, project_id, link_id)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="link_deleted")


@router.post("/projects/{project_id}/snapshots")
async def create_project_snapshot(
    project_id: int,
    version_tag: str = Form(default=""),
    notes: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.create_snapshot(
            session,
            project_id,
            version_tag=version_tag,
            notes=notes,
            created_by_user_id=current_user.id,
        )
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="snapshot_created")


@router.post("/projects/{project_id}/snapshots/{snapshot_id}/delete")
async def delete_project_snapshot(
    project_id: int,
    snapshot_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> RedirectResponse:
    await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.delete_snapshot(session, project_id, snapshot_id)
    except ValueError as exc:
        return _redirect(project_id, tab="workspace", error=str(exc))
    return _redirect(project_id, tab="workspace", saved="snapshot_deleted")


# ---------------------------------------------------------------------------
# Multi-Format BOM Import & Inventory Availability Preview (Sprint 3D, #16)
# ---------------------------------------------------------------------------


async def _render_bom_preview_partial(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    *,
    project: Project,
    preview: object | None = None,
    import_error: str = "",
) -> HTMLResponse:
    locale = await _resolve_view_locale(request, session, current_user)
    item_rows = (await session.execute(select(Item.id, Item.code, Item.name).order_by(Item.name))).all()
    picker_items = [
        {"id": int(r[0]), "code": r[1] or f"#{r[0]}", "name": r[2]} for r in item_rows if r[0] is not None
    ]
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="projects",
        project=project,
        bom_preview=preview,
        bom_importable_fields=BOM_IMPORTABLE_FIELDS,
        picker_items=picker_items,
        bom_import_error=_resolve_project_error_message(import_error, locale) if import_error else "",
    )
    return templates.TemplateResponse(request, "partials/project_bom_import_preview.html", ctx)


@router.post("/projects/{project_id}/bom/import/preview", response_class=HTMLResponse)
async def preview_project_bom_import(
    project_id: int,
    request: Request,
    file: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> Response:
    project = await _require_editable_project(session, project_id, current_user)
    is_htmx = request.headers.get("HX-Request") == "true"

    if file is None or not (file.filename or "").strip():
        if is_htmx:
            return await _render_bom_preview_partial(
                request, session, current_user, project=project, import_error="empty_bom_file"
            )
        return _redirect(project_id, error="empty_bom_file")

    raw_bytes = await file.read()
    try:
        staged = BomImportService.stage_upload(
            project_id=project_id,
            filename=file.filename or "bom.csv",
            raw_bytes=raw_bytes,
        )
        locale = await _resolve_view_locale(request, session, current_user)
        preview = await BomImportService.evaluate_preview(session, staged, locale=locale)
    except ValueError as exc:
        err_code = str(exc)
        if is_htmx:
            return await _render_bom_preview_partial(
                request, session, current_user, project=project, import_error=err_code
            )
        return _redirect(project_id, error=err_code)

    return await _render_bom_preview_partial(
        request, session, current_user, project=project, preview=preview
    )


@router.post("/projects/{project_id}/bom/import/remap", response_class=HTMLResponse)
async def remap_project_bom_import(
    project_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> Response:
    project = await _require_editable_project(session, project_id, current_user)
    form_data = await request.form()
    token = str(form_data.get("token") or "").strip()
    staged = BomImportService.get_staged(token, project_id=project_id)
    if staged is None:
        return await _render_bom_preview_partial(
            request, session, current_user, project=project, import_error="bom_stage_expired"
        )

    mapping_override: dict[str, str] = {}
    for hdr in staged.headers:
        raw_target = form_data.get(f"map__{hdr}")
        if raw_target is not None:
            mapping_override[hdr] = str(raw_target).strip()

    staged.suggested_mapping = {**staged.suggested_mapping, **mapping_override}
    locale = await _resolve_view_locale(request, session, current_user)
    preview = await BomImportService.evaluate_preview(
        session,
        staged,
        mapping_override=staged.suggested_mapping,
        locale=locale,
    )
    return await _render_bom_preview_partial(
        request, session, current_user, project=project, preview=preview
    )


@router.post("/projects/{project_id}/bom/import/confirm")
async def confirm_project_bom_import(
    project_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> Response:
    project = await _require_editable_project(session, project_id, current_user)
    form_data = await request.form()
    token = str(form_data.get("token") or "").strip()
    staged = BomImportService.get_staged(token, project_id=project_id)
    if staged is None:
        return _redirect(project_id, error="bom_stage_expired")

    mapping_override: dict[str, str] = {}
    for hdr in staged.headers:
        raw_target = form_data.get(f"map__{hdr}")
        if raw_target is not None:
            mapping_override[hdr] = str(raw_target).strip()

    locale = await _resolve_view_locale(request, session, current_user)
    preview = await BomImportService.evaluate_preview(
        session,
        staged,
        mapping_override=mapping_override or staged.suggested_mapping,
        locale=locale,
    )

    selected_raw = form_data.getlist("selected_row")
    if selected_raw:
        selected_rows: set[int] | None = {
            int(str(x)) for x in selected_raw if str(x).strip().isdigit()
        }
    else:
        selected_rows = {ln.row_index for ln in preview.lines}

    manual_overrides: dict[int, str] = {}
    for k, v in form_data.multi_items():
        if k.startswith("item_override__"):
            idx_str = k.removeprefix("item_override__")
            if idx_str.isdigit() and str(v).strip():
                manual_overrides[int(idx_str)] = str(v).strip()

    raw_action = str(form_data.get("action_mode") or "import_bom").strip().lower()
    action_mode = "push_missing_restock" if raw_action == "push_missing_restock" else "import_bom"
    create_missing = str(form_data.get("create_missing_items") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    flag_restock = str(form_data.get("flag_shortages_on_restock") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    commit_res = await BomImportService.commit_preview(
        session,
        project=project,
        preview=preview,
        selected_rows=selected_rows,
        manual_item_overrides=manual_overrides,
        action_mode=action_mode,  # type: ignore[arg-type]
        create_missing_items=create_missing,
        flag_shortages_on_restock=flag_restock,
        user_id=current_user.id,
    )

    params: dict[str, object] = {"saved": "bom_imported"}
    if commit_res.flagged_restock > 0:
        params["flagged"] = commit_res.flagged_restock
    redirect_resp = _redirect(project_id, **params)
    if request.headers.get("HX-Request") == "true":
        return Response(
            status_code=200,
            headers={"HX-Redirect": str(redirect_resp.headers["location"])},
        )
    return redirect_resp


async def _render_tasks_panel_response(
    request: Request,
    session: AsyncSession,
    current_user: CurrentUserContext,
    project: Project,
    *,
    view_mode: str = "list",
) -> HTMLResponse:
    locale = await _resolve_view_locale(request, session, current_user)
    pid = int(project.id or 0)
    effective_role = await ProjectService.get_effective_project_role(session, project, current_user)
    can_edit_this_project = (
        effective_role in ("owner", "editor") and current_user.has_permission("project:use")
    )
    availability = await ProjectService.compute_availability(session, pid, locale=locale)
    collaborators = await ProjectService.list_collaborators(session, pid)
    project_owner = await session.get(User, project.owner_user_id)
    task_ctx = await _build_task_panel_context(
        session,
        project,
        availability,
        collaborators,
        project_owner,
    )
    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="projects",
        project=availability.project,
        availability=availability,
        can_edit_project=can_edit_this_project,
        task_view_mode=view_mode if view_mode in ("list", "kanban") else "list",
        **task_ctx,
    )
    return templates.TemplateResponse(request, "partials/project_tasks_panel.html", ctx)


@router.get("/projects/{project_id}/tasks/panel", response_class=HTMLResponse)
async def project_tasks_panel(
    project_id: int,
    request: Request,
    view: str = Query(default="list"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if not current_user.has_any_permission("project:read", "project:use", "project:read_public"):
        raise HTTPException(status_code=403, detail="Forbidden")
    project = await ProjectService.get_project(session, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    role = await ProjectService.get_effective_project_role(session, project, current_user)
    if role == "none":
        raise HTTPException(status_code=403, detail="Forbidden")
    return await _render_tasks_panel_response(
        request, session, current_user, project, view_mode=view
    )


@router.post("/projects/{project_id}/tasks")
async def create_project_task(
    project_id: int,
    request: Request,
    title: str = Form(default=""),
    description: str = Form(default=""),
    status: str = Form(default="todo"),
    priority: str = Form(default="medium"),
    milestone: str = Form(default=""),
    due_date: str = Form(default=""),
    assignee_user_id: str = Form(default=""),
    bom_item_id: str = Form(default=""),
    view_mode: str = Form(default="list"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> Response:
    project = await _require_editable_project(session, project_id, current_user)
    parsed_assignee = int(assignee_user_id) if assignee_user_id.strip().isdigit() else None
    parsed_bom = int(bom_item_id) if bom_item_id.strip().isdigit() else None
    try:
        await ProjectService.create_task(
            session,
            project_id,
            title=title,
            description=description,
            status=status,
            priority=priority,
            milestone=milestone,
            due_date=_parse_due_date(due_date),
            assignee_user_id=parsed_assignee,
            bom_item_id=parsed_bom,
            created_by_user_id=current_user.id,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _redirect(project_id, tab="tasks", error=str(exc))

    if request.headers.get("HX-Request") == "true":
        return await _render_tasks_panel_response(
            request, session, current_user, project, view_mode=view_mode
        )
    return _redirect(project_id, tab="tasks", saved="task_created")


@router.post("/projects/{project_id}/tasks/{task_id}/toggle")
async def toggle_project_task(
    project_id: int,
    task_id: int,
    request: Request,
    target_status: str = Form(default=""),
    view_mode: str = Form(default="list"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> Response:
    project = await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.toggle_task_status(
            session,
            project_id,
            task_id,
            target_status=target_status.strip() or None,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _redirect(project_id, tab="tasks", error=str(exc))

    if request.headers.get("HX-Request") == "true":
        return await _render_tasks_panel_response(
            request, session, current_user, project, view_mode=view_mode
        )
    return _redirect(project_id, tab="tasks", saved="task_updated")


@router.post("/projects/{project_id}/tasks/{task_id}/update")
async def update_project_task(
    project_id: int,
    task_id: int,
    request: Request,
    title: str = Form(default=""),
    description: str = Form(default=""),
    status: str = Form(default="todo"),
    priority: str = Form(default="medium"),
    milestone: str = Form(default=""),
    due_date: str = Form(default=""),
    assignee_user_id: str = Form(default=""),
    bom_item_id: str = Form(default=""),
    view_mode: str = Form(default="list"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> Response:
    project = await _require_editable_project(session, project_id, current_user)
    parsed_assignee = int(assignee_user_id) if assignee_user_id.strip().isdigit() else None
    parsed_bom = int(bom_item_id) if bom_item_id.strip().isdigit() else None
    try:
        await ProjectService.update_task(
            session,
            project_id,
            task_id,
            title=title,
            description=description,
            status=status,
            priority=priority,
            milestone=milestone,
            due_date=_parse_due_date(due_date),
            assignee_user_id=parsed_assignee,
            bom_item_id=parsed_bom,
        )
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _redirect(project_id, tab="tasks", error=str(exc))

    if request.headers.get("HX-Request") == "true":
        return await _render_tasks_panel_response(
            request, session, current_user, project, view_mode=view_mode
        )
    return _redirect(project_id, tab="tasks", saved="task_updated")


@router.post("/projects/{project_id}/tasks/{task_id}/delete")
async def delete_project_task(
    project_id: int,
    task_id: int,
    request: Request,
    view_mode: str = Form(default="list"),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> Response:
    project = await _require_editable_project(session, project_id, current_user)
    try:
        await ProjectService.delete_task(session, project_id, task_id)
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _redirect(project_id, tab="tasks", error=str(exc))

    if request.headers.get("HX-Request") == "true":
        return await _render_tasks_panel_response(
            request, session, current_user, project, view_mode=view_mode
        )
    return _redirect(project_id, tab="tasks", saved="task_deleted")


__all__ = ["router"]
