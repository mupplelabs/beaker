"""PCB Inspector v2 — Full-Screen Split-Screen Visual Board Analysis routes & JSON API (Issue #44)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models import Item, PcbAnalysis
from app.routers.views import (
    _base_context,
    _render_forbidden_view,
    templates,
)
from app.schemas.pcb import (
    PcbAddToBomRequest,
    PcbAddToInventoryRequest,
    PcbAnalysisSaveRequest,
    PcbCsvExportRequest,
)
from app.services import (
    CurrentUserContext,
    ImageService,
    InventoryService,
    ProjectService,
    SettingsService,
    get_current_user,
    require_permission,
)
from app.services.pcb_inspector_service import PcbInspectorService

router = APIRouter(tags=["pcb-inspector"])


async def _ensure_pcb_plugin_access(
    session: AsyncSession,
    current_user: CurrentUserContext,
) -> None:
    if not current_user.has_permission("item:read"):
        raise HTTPException(status_code=403, detail="Missing required permission: item:read")
    if not current_user.can_access_plugin("electronics"):
        raise HTTPException(status_code=403, detail="No access to electronics domain plugin.")
    if not await SettingsService.is_plugin_enabled(session, "electronics"):
        raise HTTPException(status_code=403, detail="Electronics plugin is currently disabled.")


@router.get("/tools/pcb-inspector", response_class=HTMLResponse)
async def pcb_inspector_workspace(
    request: Request,
    analysis_id: int | None = Query(default=None),
    project_id: int | None = Query(default=None),
    item_id: int | None = Query(default=None),
    preset: str = Query(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> HTMLResponse:
    if (
        not current_user.has_permission("item:read")
        or not current_user.can_access_plugin("electronics")
        or not await SettingsService.is_plugin_enabled(session, "electronics")
    ):
        return await _render_forbidden_view(
            request,
            session,
            current_user,
            required_permission="item:read",
            detail="Missing required permission: item:read (electronics)",
            active_nav="pcb_inspector",
        )

    initial_analysis: dict[str, Any] | None = None
    can_edit_current = current_user.role.name != "guest"

    if analysis_id is not None:
        rec = await session.get(PcbAnalysis, analysis_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"PCB analysis {analysis_id} not found")
        if not await PcbInspectorService.can_view_analysis(session, rec, current_user):
            return await _render_forbidden_view(
                request,
                session,
                current_user,
                required_permission="project:collaborator",
                detail="Insufficient permissions to view this PCB analysis",
                active_nav="pcb_inspector",
            )
        initial_analysis = await PcbInspectorService.serialize_analysis(session, rec)
        can_edit_current = await PcbInspectorService.can_edit_analysis(session, rec, current_user)

    prefill_item: dict[str, Any] | None = None
    if item_id is not None:
        found_item = await session.get(Item, item_id)
        if found_item is not None:
            prefill_item = {
                "id": found_item.id,
                "name": found_item.name,
                "code": found_item.code or f"#{found_item.id}",
                "image_path": found_item.image_path or "",
            }

    saved_rows = await PcbInspectorService.list_visible_analyses(session, current_user, limit=40)
    saved_summaries = [
        {
            "id": r.id,
            "title": r.title,
            "board_revision": r.board_revision or "",
            "project_id": r.project_id,
            "item_id": r.item_id,
            "image_path": r.image_path or "",
            "components_count": len(r.components_json or []),
            "silkscreen_count": len(r.silkscreen_markers_json or []),
            "traces_count": len(r.trace_overlays_json or []),
            "created_at": r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else "",
        }
        for r in saved_rows
        if r.id is not None
    ]

    visible_projects = await ProjectService.list_visible_projects(session, current_user)
    editable_projects: list[dict[str, Any]] = []
    for proj in visible_projects:
        if proj.id is not None and await ProjectService.can_edit_project(session, proj, current_user):
            editable_projects.append({"id": proj.id, "name": proj.name})

    locations = await InventoryService.list_locations(session)
    loc_options = [{"id": loc.id, "name": loc.name} for loc in locations if loc.id is not None]

    ctx = await _base_context(
        request,
        session,
        current_user,
        active_nav="pcb_inspector",
        initial_analysis=initial_analysis,
        can_edit_analysis=can_edit_current,
        can_save_analysis=current_user.role.name != "guest",
        can_create_item=current_user.has_permission("item:create"),
        saved_pcb_analyses=saved_summaries,
        editable_projects=editable_projects,
        storage_locations=loc_options,
        prefill_project_id=project_id,
        prefill_item=prefill_item,
        prefill_preset=preset.strip(),
    )
    return templates.TemplateResponse(request, "pcb_inspector.html", ctx)


@router.post("/api/pcb-inspector/analyze")
async def api_analyze_pcb(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)

    content_type = (request.headers.get("content-type") or "").lower()
    board_query = ""
    image_bytes: bytes | None = None
    existing_image_path: str | None = None
    project_id: int | None = None
    item_id: int | None = None
    auto_save = False

    if "application/json" in content_type:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Invalid JSON object.")
        board_query = str(body.get("board_query") or "").strip()
        data_url = str(body.get("image_data_url") or "").strip()
        existing_image_path = str(body.get("existing_image_path") or "").strip() or None
        if data_url:
            try:
                image_bytes = ImageService.decode_data_url(data_url)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid image_data_url: {exc}") from exc
        raw_pid = body.get("project_id")
        if raw_pid not in (None, ""):
            project_id = int(raw_pid)
        raw_iid = body.get("item_id")
        if raw_iid not in (None, ""):
            item_id = int(raw_iid)
        auto_save = bool(body.get("auto_save"))
    else:
        form = await request.form()
        board_query = str(form.get("board_query") or "").strip()
        existing_image_path = str(form.get("existing_image_path") or "").strip() or None
        upload = form.get("file") or form.get("image")
        if upload is not None and callable(getattr(upload, "read", None)):
            raw = await upload.read()  # type: ignore[union-attr]
            if isinstance(raw, (bytes, bytearray)) and raw:
                image_bytes = bytes(raw)
        if image_bytes is None:
            data_url = str(form.get("image_data_url") or "").strip()
            if data_url:
                try:
                    image_bytes = ImageService.decode_data_url(data_url)
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=f"Invalid image_data_url: {exc}") from exc
        raw_pid_str = str(form.get("project_id") or "").strip()
        if raw_pid_str.isdigit():
            project_id = int(raw_pid_str)
        raw_iid_str = str(form.get("item_id") or "").strip()
        if raw_iid_str.isdigit():
            item_id = int(raw_iid_str)
        auto_save = str(form.get("auto_save") or "").strip().lower() in ("1", "true", "yes", "on")

    try:
        result = await PcbInspectorService.analyze_board(
            session,
            current_user=current_user,
            board_query=board_query,
            image_bytes=image_bytes,
            existing_image_path=existing_image_path,
            project_id=project_id,
            item_id=item_id,
            auto_save=auto_save,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return JSONResponse({"ok": True, "analysis": result})


@router.get("/api/pcb-inspector/analyses")
async def api_list_pcb_analyses(
    project_id: int | None = Query(default=None),
    item_id: int | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)
    rows = await PcbInspectorService.list_visible_analyses(
        session,
        current_user,
        project_id=project_id,
        item_id=item_id,
    )
    items = [
        {
            "id": r.id,
            "title": r.title,
            "board_revision": r.board_revision,
            "owner_user_id": r.owner_user_id,
            "project_id": r.project_id,
            "item_id": r.item_id,
            "image_path": r.image_path,
            "components_count": len(r.components_json or []),
            "silkscreen_count": len(r.silkscreen_markers_json or []),
            "traces_count": len(r.trace_overlays_json or []),
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    ]
    return JSONResponse({"ok": True, "analyses": items})


@router.get("/api/pcb-inspector/analyses/{analysis_id}")
async def api_get_pcb_analysis(
    analysis_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)
    rec = await session.get(PcbAnalysis, analysis_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"PCB analysis {analysis_id} not found")
    if not await PcbInspectorService.can_view_analysis(session, rec, current_user):
        raise HTTPException(status_code=403, detail="Insufficient permissions to view this PCB analysis.")
    serialized = await PcbInspectorService.serialize_analysis(session, rec)
    serialized["can_edit"] = await PcbInspectorService.can_edit_analysis(session, rec, current_user)
    return JSONResponse({"ok": True, "analysis": serialized})


@router.post("/api/pcb-inspector/analyses")
async def api_create_pcb_analysis(
    payload: PcbAnalysisSaveRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)
    try:
        rec = await PcbInspectorService.save_analysis(
            session,
            current_user=current_user,
            payload=payload,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    serialized = await PcbInspectorService.serialize_analysis(session, rec)
    serialized["can_edit"] = True
    return JSONResponse({"ok": True, "analysis": serialized}, status_code=201)


@router.put("/api/pcb-inspector/analyses/{analysis_id}")
async def api_update_pcb_analysis(
    analysis_id: int,
    payload: PcbAnalysisSaveRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)
    try:
        rec = await PcbInspectorService.save_analysis(
            session,
            current_user=current_user,
            payload=payload,
            analysis_id=analysis_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    serialized = await PcbInspectorService.serialize_analysis(session, rec)
    serialized["can_edit"] = True
    return JSONResponse({"ok": True, "analysis": serialized})


@router.delete("/api/pcb-inspector/analyses/{analysis_id}")
async def api_delete_pcb_analysis(
    analysis_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)
    try:
        await PcbInspectorService.delete_analysis(session, analysis_id, current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return JSONResponse({"ok": True, "deleted_id": analysis_id})


@router.post("/api/pcb-inspector/add-to-inventory")
async def api_pcb_add_to_inventory(
    req: PcbAddToInventoryRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("item:create")),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)
    try:
        item = await PcbInspectorService.add_component_to_inventory(
            session,
            current_user=current_user,
            req=req,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    enriched, _ = await PcbInspectorService.enrich_components_with_inventory(
        session,
        [{"part_name": item.name, "matched_item_id": item.id}],
    )
    stock_info = enriched[0].get("stock") if enriched else None
    return JSONResponse(
        {
            "ok": True,
            "item": {
                "id": item.id,
                "code": item.code,
                "name": item.name,
            },
            "stock": stock_info,
        },
        status_code=201,
    )


@router.post("/api/pcb-inspector/add-to-bom")
async def api_pcb_add_to_bom(
    req: PcbAddToBomRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(require_permission("project:use")),
) -> JSONResponse:
    await _ensure_pcb_plugin_access(session, current_user)
    try:
        outcome = await PcbInspectorService.add_component_to_project_bom(
            session,
            current_user=current_user,
            req=req,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"ok": True, **outcome})


@router.get("/api/pcb-inspector/analyses/{analysis_id}/export-csv")
async def api_export_saved_pcb_bom_csv(
    analysis_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    await _ensure_pcb_plugin_access(session, current_user)
    rec = await session.get(PcbAnalysis, analysis_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"PCB analysis {analysis_id} not found")
    if not await PcbInspectorService.can_view_analysis(session, rec, current_user):
        raise HTTPException(status_code=403, detail="Insufficient permissions to export this PCB analysis.")
    serialized = await PcbInspectorService.serialize_analysis(session, rec)
    filename, csv_body = PcbInspectorService.export_bom_csv(
        rec.title,
        serialized["components"],
        board_revision=rec.board_revision,
    )
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/pcb-inspector/export-csv")
async def api_export_live_pcb_bom_csv(
    payload: PcbCsvExportRequest,
    session: AsyncSession = Depends(get_session),
    current_user: CurrentUserContext = Depends(get_current_user),
) -> Response:
    await _ensure_pcb_plugin_access(session, current_user)
    enriched, _ = await PcbInspectorService.enrich_components_with_inventory(
        session,
        payload.components,
    )
    filename, csv_body = PcbInspectorService.export_bom_csv(
        payload.title,
        enriched,
        board_revision=payload.board_revision,
    )
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


__all__ = ["router"]
